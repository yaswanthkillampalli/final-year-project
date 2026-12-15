"""Indeed platform rules: URL normalization, SSR JSON extraction, and DOM fallback.

Extraction pipeline for Indeed:
1. URL rules: Recognize country/global ``indeed.*`` hosts; normalize search (?vjk=) and
   redirect click (/rc/clk?jk=) links into canonical ``/viewjob?jk=...`` URLs.
2. Stage 1 (Fetch): Standard ``curl_cffi`` TLS fetch of the normalized ``/viewjob`` URL,
   automatically falling back to Playwright Chromium stealth when blocked.
3. Stage 2 (Parse):
   - Priority A1: Extract embedded SSR state from ``window._rootProps``,
     ``window._initialData``, or ``mosaic-provider-jobdetails`` script tags.
   - Priority A2: Fall back to rendered DOM selectors (``data-testid`` & IDs) if embedded
     JSON is missing or incomplete.
4. Stage 4 (Enrichment): Scan ``description_html`` only when extracted via Indeed's
   embedded JSON or DOM selectors so page footer emails (e.g. ``privacy@indeed.com``)
   do not pollute company contact extraction.
"""

from __future__ import annotations

import json
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from app.platforms.base import (
    ExtractedDraft,
    FetchResult,
    PlatformRules,
    clean_text,
    coerce_optional_int,
    extract_host,
    extract_raw_host,
    first_url,
    has_core_fields,
    html_to_clean_text,
    strip_tracking_params,
)


# ---------------------------------------------------------------------------
# Configuration & Rule Constants
# ---------------------------------------------------------------------------

INDEED_HOST_MARKER = "indeed."
INDEED_BOARD_HOSTS = ("indeed.com",)
INDEED_REDIRECT_QUERY_KEYS = ("url", "u", "dest", "redirect", "target")

EMBEDDED_SCRIPT_MARKERS = (
    "jobInfoWrapperModel",
    "preloadedVJData",
    "mosaic-provider-jobdetails",
)
WINDOW_STATE_MARKERS = ("window._rootProps", "window._initialData")
MOSAIC_PROVIDER_KEY = "mosaic-provider-jobdetails"

# Ordered fallback CSS selectors for Playwright-rendered Indeed job pages.
DOM_TITLE_SELECTORS = (
    '[data-testid="jobsearch-JobInfoHeader-title"]',
    "h1.jobsearch-JobInfoHeader-title",
)
DOM_COMPANY_SELECTORS = (
    '[data-testid="inlineHeader-companyName"]',
    '[data-company-name="true"]',
)
DOM_LOCATION_SELECTORS = (
    '[data-testid="inlineHeader-companyLocation"]',
    '[data-testid="job-location"]',
)
DOM_SALARY_SELECTORS = (
    "#salaryInfoAndJobType",
    '[data-testid="jobsearch-OtherJobDetailsContainer"]',
)
DOM_DESCRIPTION_SELECTORS = (
    "#jobDescriptionText",
    ".jobsearch-jobDescriptionText",
)


# ---------------------------------------------------------------------------
# URL Matching, Normalization & Cleanup Rules
# ---------------------------------------------------------------------------


def is_indeed_url(url: str) -> bool:
    """Return True if URL belongs to any regional or global Indeed domain."""
    return INDEED_HOST_MARKER in extract_raw_host(url)


def normalize_indeed_url(url: str) -> str:
    """Normalize Indeed search (?vjk=) or click (/rc/clk?jk=) URLs to /viewjob?jk=..."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    if parsed.path.rstrip("/") == "/viewjob" and params.get("jk"):
        return url
    jk_values = params.get("vjk") or params.get("jk")
    if jk_values and jk_values[0].strip():
        jk = jk_values[0].strip()
        return f"{parsed.scheme}://{parsed.netloc}/viewjob?jk={jk}"
    return url


def strip_indeed_tracking(url: Optional[str]) -> Optional[str]:
    """Strip tracking query parameters from Indeed company overview URLs."""
    return strip_tracking_params(url, host_marker=INDEED_HOST_MARKER)


# ---------------------------------------------------------------------------
# Stage 2: Parse Rules (Priority A1 - Embedded SSR JSON)
# ---------------------------------------------------------------------------


def _extract_window_state_vj(txt: str, decoder: json.JSONDecoder) -> Optional[dict[str, Any]]:
    """Decode window._rootProps or window._initialData JSON blocks when present."""
    for marker in WINDOW_STATE_MARKERS:
        pos = txt.find(marker)
        while pos != -1:
            brace_idx = txt.find("{", pos)
            if brace_idx != -1:
                try:
                    decoded, _ = decoder.raw_decode(txt, brace_idx)
                    if isinstance(decoded, dict):
                        vj = decoded.get("preloadedVJData") or decoded.get(
                            "viewJobClientSideModel"
                        )
                        if isinstance(vj, dict) and (
                            "jobInfoWrapperModel" in vj or "jobTitle" in vj
                        ):
                            return vj
                        if "jobInfoWrapperModel" in decoded:
                            return decoded
                except Exception:
                    pass
            pos = txt.find(marker, pos + len(marker))
    return None


def _extract_mosaic_vj(txt: str, decoder: json.JSONDecoder) -> Optional[dict[str, Any]]:
    """Decode mosaic.providerData['mosaic-provider-jobdetails'] JSON when present."""
    mosaic_pos = txt.find(MOSAIC_PROVIDER_KEY)
    if mosaic_pos == -1:
        return None
    brace_idx = txt.find("{", mosaic_pos)
    if brace_idx == -1:
        return None
    try:
        decoded, _ = decoder.raw_decode(txt, brace_idx)
        if isinstance(decoded, dict):
            model = (decoded.get("metaData") or {}).get("mosaicProviderJobDetailsModel")
            if isinstance(model, dict) and model:
                return model
    except Exception:
        pass
    return None


def extract_indeed_vj_data(html: str) -> Optional[dict[str, Any]]:
    """Extract embedded SSR viewjob JSON state from Indeed script tags."""
    soup = BeautifulSoup(html, "lxml")
    decoder = json.JSONDecoder()

    for script in soup.find_all("script"):
        txt = script.string or script.get_text() or ""
        if not txt or not any(marker in txt for marker in EMBEDDED_SCRIPT_MARKERS):
            continue

        vj = _extract_window_state_vj(txt, decoder)
        if vj:
            return vj

        mosaic = _extract_mosaic_vj(txt, decoder)
        if mosaic:
            return mosaic

    return None


def _extract_embedded_salary(
    vj: dict[str, Any],
    job_details_sec: dict[str, Any],
) -> Optional[str]:
    """Extract formatted salary text or min/max range from Indeed salaryInfoModel."""
    sal_model = vj.get("salaryInfoModel")
    if not isinstance(sal_model, dict):
        sal_model = job_details_sec.get("salaryInfoModel")
    if not isinstance(sal_model, dict):
        return None

    sal_text = clean_text(str(sal_model.get("salaryText") or ""))
    if sal_text:
        return sal_text

    if sal_model.get("salaryMin") or sal_model.get("salaryMax"):
        curr = clean_text(str(sal_model.get("salaryCurrency") or "")) or ""
        s_min = sal_model.get("salaryMin")
        s_max = sal_model.get("salaryMax")
        s_type = clean_text(str(sal_model.get("salaryType") or "")) or ""
        amount = f"{s_min} - {s_max}" if s_min and s_max else str(s_min or s_max)
        return f"{curr} {amount}".strip() + (f" / {s_type}" if s_type else "")

    return None


def _extract_embedded_employment_type(
    jw: dict[str, Any],
    header: dict[str, Any],
    job_details_sec: dict[str, Any],
) -> Optional[str]:
    """Extract employment types from Indeed jobDetailsSection, header, or metadata."""
    job_types_raw = job_details_sec.get("jobTypes") or header.get("jobTypes") or []
    job_types = [
        lbl
        for item in job_types_raw
        if isinstance(item, dict) and (lbl := clean_text(str(item.get("label") or "")))
    ]
    if job_types:
        return ", ".join(dict.fromkeys(job_types))
    meta_header = jw.get("jobMetadataHeaderModel")
    if isinstance(meta_header, dict) and meta_header.get("jobType"):
        return clean_text(str(meta_header.get("jobType")))
    return None


def _extract_embedded_external_links(
    vj: dict[str, Any],
    footer: dict[str, Any],
) -> list[str]:
    """Extract external original-job apply URLs outside Indeed domains."""
    links: list[str] = []
    for link_container in (
        vj.get("originalJobLinkModel"),
        vj.get("viewJobButtonLinkContainerModel"),
        footer.get("originalJobLink"),
    ):
        if isinstance(link_container, dict):
            candidate = first_url(
                link_container.get("href")
                or link_container.get("url")
                or link_container.get("viewJobButtonLink")
            )
        else:
            candidate = first_url(link_container)
        if candidate and INDEED_HOST_MARKER not in extract_host(candidate):
            links.append(candidate)
    return links


def _parse_indeed_embedded_json(vj: dict[str, Any], draft: ExtractedDraft) -> bool:
    """Populate ExtractedDraft from Indeed's embedded SSR JSON object."""
    jw_wrapper = vj.get("jobInfoWrapperModel")
    jw = (
        jw_wrapper.get("jobInfoModel")
        if isinstance(jw_wrapper, dict)
        else vj.get("jobInfoModel")
    )
    if not isinstance(jw, dict):
        jw = vj if "jobInfoHeaderModel" in vj or "sanitizedJobDescription" in vj else {}

    header = jw.get("jobInfoHeaderModel") if isinstance(jw.get("jobInfoHeaderModel"), dict) else {}
    desc_sec = (
        jw.get("jobDescriptionSectionModel")
        if isinstance(jw.get("jobDescriptionSectionModel"), dict)
        else {}
    )
    job_details_sec = (
        desc_sec.get("jobDetailsSection")
        if isinstance(desc_sec.get("jobDetailsSection"), dict)
        else {}
    )
    company_review = (
        header.get("companyReviewModel")
        if isinstance(header.get("companyReviewModel"), dict)
        else {}
    )
    footer = (
        vj.get("jobMetadataFooterModel")
        if isinstance(vj.get("jobMetadataFooterModel"), dict)
        else {}
    )

    draft.extraction_method = "indeed_embedded_json"
    draft.job_title = clean_text(str(header.get("jobTitle") or vj.get("jobTitle") or ""))
    draft.company_name = clean_text(
        str(
            header.get("companyName")
            or company_review.get("companyName")
            or header.get("parentCompanyName")
            or ""
        )
    )
    draft.company_profile_url = strip_indeed_tracking(
        first_url(header.get("companyOverviewLink"))
        or first_url(company_review.get("desktopCompanyLink"))
    )
    fcc_id = header.get("encryptedFccCompanyId")
    if fcc_id and str(fcc_id).strip():
        draft.platform_company_id = str(fcc_id).strip()

    ratings_model = (
        company_review.get("ratingsModel")
        if isinstance(company_review.get("ratingsModel"), dict)
        else (header.get("ratingsModel") if isinstance(header.get("ratingsModel"), dict) else {})
    )
    draft.platform_reviews_count = coerce_optional_int(ratings_model.get("count"))

    loc = clean_text(
        str(
            header.get("formattedLocation")
            or vj.get("jobLocation")
            or vj.get("trueJobLocation")
            or ""
        )
    )
    if header.get("remoteLocation") is True:
        if not loc:
            loc = "Remote"
        elif "remote" not in loc.lower():
            loc = f"Remote ({loc})"
    draft.job_location = loc

    draft.salary_mentioned = _extract_embedded_salary(vj, job_details_sec)
    draft.employment_type = _extract_embedded_employment_type(jw, header, job_details_sec)
    draft.posted_date = clean_text(str(footer.get("age") or vj.get("datePublished") or ""))

    raw_desc = str(jw.get("sanitizedJobDescription") or "")
    if raw_desc:
        draft.description_html = raw_desc
        draft.job_description = html_to_clean_text(raw_desc)

    draft.external_apply_links.extend(_extract_embedded_external_links(vj, footer))
    return has_core_fields(draft)


# ---------------------------------------------------------------------------
# Stage 2: Parse Rules (Priority A2 - Rendered DOM Fallback)
# ---------------------------------------------------------------------------


def _select_first(soup: BeautifulSoup, selectors: tuple[str, ...]) -> Optional[Tag]:
    """Return the first matching element across ordered CSS selector fallbacks."""
    for selector in selectors:
        found = soup.select_one(selector)
        if found is not None:
            return found
    return None


def parse_indeed_dom(html: str, draft: ExtractedDraft) -> bool:
    """Fallback DOM parser for Playwright-rendered Indeed job pages."""
    soup = BeautifulSoup(html, "lxml")

    title_el = _select_first(soup, DOM_TITLE_SELECTORS)
    company_el = _select_first(soup, DOM_COMPANY_SELECTORS)
    location_el = _select_first(soup, DOM_LOCATION_SELECTORS)
    salary_el = _select_first(soup, DOM_SALARY_SELECTORS)
    desc_el = _select_first(soup, DOM_DESCRIPTION_SELECTORS)

    if not (title_el or company_el or desc_el):
        return False

    draft.extraction_method = "indeed_dom"
    if title_el:
        draft.job_title = draft.job_title or clean_text(title_el.get_text(" ", strip=True))
    if company_el:
        draft.company_name = draft.company_name or clean_text(company_el.get_text(" ", strip=True))
        cmp_link = company_el.select_one('a[href*="/cmp/"]') or (
            company_el
            if company_el.name == "a" and "/cmp/" in (company_el.get("href") or "")
            else None
        )
        if cmp_link and cmp_link.get("href"):
            draft.company_profile_url = draft.company_profile_url or strip_indeed_tracking(
                urljoin(draft.source_url, cmp_link["href"])
            )
    if location_el:
        draft.job_location = draft.job_location or clean_text(location_el.get_text(" ", strip=True))
    if salary_el:
        draft.salary_mentioned = draft.salary_mentioned or clean_text(
            salary_el.get_text(" ", strip=True)
        )
    if desc_el:
        draft.description_html = str(desc_el)
        draft.job_description = html_to_clean_text(draft.description_html)

    return has_core_fields(draft)


def parse_indeed(html: str, draft: ExtractedDraft) -> bool:
    """Priority A (Indeed): Extract embedded SSR viewjob JSON or rendered DOM."""
    vj = extract_indeed_vj_data(html)
    if vj and _parse_indeed_embedded_json(vj, draft):
        return True
    return parse_indeed_dom(html, draft)


# ---------------------------------------------------------------------------
# Platform Rule Set Definition
# ---------------------------------------------------------------------------


class IndeedPlatform(PlatformRules):
    """Encapsulated URL normalization, SSR JSON/DOM parse, and enrichment rules for Indeed."""

    name = "indeed"
    board_hosts = INDEED_BOARD_HOSTS
    redirect_query_keys = INDEED_REDIRECT_QUERY_KEYS

    def matches_url(self, url: str) -> bool:
        return is_indeed_url(url)

    def normalize_url(self, url: str) -> str:
        return normalize_indeed_url(url)

    def parse(self, fetch_result: FetchResult, draft: ExtractedDraft) -> bool:
        return parse_indeed(fetch_result.html, draft)

    def select_enrichment_html(
        self,
        fetch_result: FetchResult,
        draft: ExtractedDraft,
    ) -> str:
        if (
            draft.extraction_method in {"indeed_embedded_json", "indeed_dom"}
            and draft.description_html
        ):
            return draft.description_html
        return fetch_result.html


INDEED_PLATFORM = IndeedPlatform()
