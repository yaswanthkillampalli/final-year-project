"""LinkedIn platform rules: URL matching, Guest API fetching, and HTML parsing.

Extraction pipeline for LinkedIn:
1. URL & ID rules: Recognize ``linkedin.com``, subdomains, and ``lnkd.in`` short links;
   extract numeric job IDs from ``/jobs/view/...``, query parameters, or short paths.
2. Stage 1 (Fetch): Resolve short URLs if needed, fetch the unauthenticated Guest
   ``jobPosting`` API via ``curl_cffi``, and fall back to Playwright Chromium on block/failure.
3. Stage 2 (Parse): Parse Guest API HTML markup using LinkedIn top-card selectors; if
   Playwright returned a full page instead, ``app.parser`` falls back to JSON-LD / Gemini.
4. Stage 4 (Enrichment): Scan full Guest API HTML and extract hidden ``code#applyUrl`` CTAs.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from bs4 import BeautifulSoup, Tag

from app.platforms.base import (
    ExtractedDraft,
    FetchResult,
    FetchTransport,
    InvalidJobUrlError,
    PlatformRules,
    clean_text,
    extract_raw_host,
    has_core_fields,
    html_to_clean_text,
    strip_tracking_params,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration & Rule Constants
# ---------------------------------------------------------------------------

LINKEDIN_DOMAIN = "linkedin.com"
LINKEDIN_SHORT_DOMAIN = "lnkd.in"
LINKEDIN_BOARD_HOSTS = ("linkedin.com", "licdn.com")
LINKEDIN_REDIRECT_QUERY_KEYS = ("url", "u", "dest", "redirect", "target")

LINKEDIN_JOB_ID_QUERY_KEYS = ("currentJobId", "jobId", "trkJobId")
LINKEDIN_JOB_ID_PATTERNS = (
    re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d{5,})(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"(?:[?&](?:currentJobId|jobId|trkJobId)=)(\d{5,})", re.IGNORECASE),
    re.compile(r"/(?:comm/)?jobs/(?:[^/?#]+/)*?(\d{6,})(?:[/?#]|$)", re.IGNORECASE),
)

GUEST_API_URL_TEMPLATE = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
CANONICAL_VIEW_URL_TEMPLATE = "https://www.linkedin.com/jobs/view/{job_id}/"
GUEST_MIN_HTML_CHARS = 500
NOT_FOUND_HTTP_STATUSES = {404, 410}

# CSS selectors for the unauthenticated LinkedIn Guest jobPosting HTML fragment.
TITLE_SELECTORS = (".top-card-layout__title", "h1.topcard__title")
ORG_NAME_LINK_SELECTOR = ".topcard__org-name-link"
LOCATION_BULLET_SELECTOR = ".topcard__flavor--bullet"
APPLICANT_COUNT_CLASS = "num-applicants__caption"
POSTED_TIME_SELECTOR = ".posted-time-ago__text"
DESCRIPTION_SELECTORS = (".show-more-less-html__markup", ".description__text")
CRITERIA_ITEM_SELECTOR = ".description__job-criteria-item"
CRITERIA_HEADER_SELECTOR = ".description__job-criteria-subheader"
CRITERIA_TEXT_SELECTOR = ".description__job-criteria-text"
SALARY_SELECTORS = (".compensation__salary", ".salary")
APPLY_CODE_SELECTOR = "code#applyUrl"


# ---------------------------------------------------------------------------
# URL Matching, ID Extraction & Cleanup Rules
# ---------------------------------------------------------------------------


def is_linkedin_url(url: str) -> bool:
    """Return True if URL belongs to LinkedIn or LinkedIn shortener domains."""
    host = extract_raw_host(url)
    return (
        host == LINKEDIN_DOMAIN
        or host.endswith(f".{LINKEDIN_DOMAIN}")
        or host == LINKEDIN_SHORT_DOMAIN
    )


def extract_linkedin_job_id(url: str) -> Optional[str]:
    """Extract the numeric LinkedIn job ID from standard, query, or short URLs."""
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(url)
    query_params = parse_qs(parsed.query)
    for key in LINKEDIN_JOB_ID_QUERY_KEYS:
        values = query_params.get(key)
        if values and values[0].isdigit():
            return values[0]

    for pattern in LINKEDIN_JOB_ID_PATTERNS:
        match = pattern.search(url)
        if match:
            return match.group(1)
    return None


def strip_linkedin_tracking(url: Optional[str]) -> Optional[str]:
    """Remove LinkedIn tracking query params (e.g. trk) from company profile URLs."""
    return strip_tracking_params(url, host_marker=LINKEDIN_DOMAIN)


# ---------------------------------------------------------------------------
# Stage 1: Fetch Rules
# ---------------------------------------------------------------------------


async def fetch_linkedin_job(
    url: str,
    *,
    source_url: str,
    transport: FetchTransport,
) -> FetchResult:
    """Fetch a LinkedIn job via the guest jobPosting API with Playwright fallback."""
    target_url = url
    job_id = extract_linkedin_job_id(target_url)

    if not job_id:
        resolved = await transport.resolve_redirect_url(target_url)
        if resolved != target_url:
            target_url = resolved
            job_id = extract_linkedin_job_id(target_url)

    if not job_id:
        raise InvalidJobUrlError(
            "Could not extract a numeric LinkedIn job ID from the provided URL.",
            source_url=source_url,
            error_code="missing_linkedin_job_id",
        )

    guest_url = GUEST_API_URL_TEMPLATE.format(job_id=job_id)
    canonical_view_url = CANONICAL_VIEW_URL_TEMPLATE.format(job_id=job_id)

    try:
        resp = await transport.curl_get(
            guest_url,
            headers={"Referer": "https://www.linkedin.com/"},
        )
        status_code = resp.status_code
        html = resp.text or ""
    except Exception as exc:
        logger.warning("LinkedIn guest API request error for %s: %s", job_id, exc)
        return await transport.fetch_with_playwright(
            canonical_view_url,
            source_url=source_url,
            platform="linkedin",
        )

    if status_code in NOT_FOUND_HTTP_STATUSES:
        raise InvalidJobUrlError(
            f"LinkedIn job posting {job_id} was not found or has been removed (HTTP {status_code}).",
            source_url=source_url,
            status_code=status_code,
            error_code="job_not_found",
        )

    if (
        status_code == 200
        and len(html.strip()) >= GUEST_MIN_HTML_CHARS
        and not transport.is_blocked_html(html)
    ):
        return FetchResult(
            html=html,
            source_url=source_url,
            final_url=guest_url,
            platform="linkedin",
            fetched_via="linkedin_guest_api",
            status_code=status_code,
        )

    logger.warning(
        "LinkedIn guest API returned status=%s len=%d for %s; falling back to Playwright",
        status_code,
        len(html.strip()),
        job_id,
    )
    return await transport.fetch_with_playwright(
        canonical_view_url,
        source_url=source_url,
        platform="linkedin",
    )


# ---------------------------------------------------------------------------
# Stage 2: Parse Rules (Priority A)
# ---------------------------------------------------------------------------


def _select_first(soup: BeautifulSoup, selectors: tuple[str, ...]) -> Optional[Tag]:
    """Return the first matching element across ordered CSS selector fallbacks."""
    for selector in selectors:
        found = soup.select_one(selector)
        if found is not None:
            return found
    return None


def _extract_location_from_bullets(soup: BeautifulSoup) -> Optional[str]:
    """Extract location from LinkedIn bullets, skipping applicant-count captions."""
    # LinkedIn reuses .topcard__flavor--bullet for both location and applicant count.
    for bullet in soup.select(LOCATION_BULLET_SELECTOR):
        classes = bullet.get("class") or []
        if APPLICANT_COUNT_CLASS in classes:
            continue
        candidate = clean_text(bullet.get_text(" ", strip=True))
        if candidate and "applicant" not in candidate.lower():
            return candidate
    return None


def _extract_employment_type(soup: BeautifulSoup) -> Optional[str]:
    """Read Employment type from LinkedIn's job-criteria list."""
    for item in soup.select(CRITERIA_ITEM_SELECTOR):
        header = item.select_one(CRITERIA_HEADER_SELECTOR)
        value = item.select_one(CRITERIA_TEXT_SELECTOR)
        if not header or not value:
            continue
        if "employment type" in header.get_text(" ", strip=True).lower():
            return clean_text(value.get_text(" ", strip=True))
    return None


def parse_linkedin_guest(html: str, draft: ExtractedDraft) -> bool:
    """Priority A (LinkedIn): Parse LinkedIn guest jobPosting API HTML with BeautifulSoup."""
    soup = BeautifulSoup(html, "lxml")

    title_el = _select_first(soup, TITLE_SELECTORS)
    org_el = soup.select_one(ORG_NAME_LINK_SELECTOR)
    desc_el = _select_first(soup, DESCRIPTION_SELECTORS)

    if not (title_el or org_el or desc_el):
        return False

    draft.extraction_method = "linkedin_guest_api"
    if title_el:
        draft.job_title = clean_text(title_el.get_text(" ", strip=True))
    if org_el:
        draft.company_name = clean_text(org_el.get_text(" ", strip=True))
        draft.company_profile_url = strip_linkedin_tracking(org_el.get("href"))

    draft.job_location = _extract_location_from_bullets(soup)

    posted_el = soup.select_one(POSTED_TIME_SELECTOR)
    if posted_el:
        draft.posted_date = clean_text(posted_el.get_text(" ", strip=True))

    if desc_el:
        draft.description_html = str(desc_el)
        draft.job_description = html_to_clean_text(draft.description_html)

    draft.employment_type = _extract_employment_type(soup)

    salary_el = _select_first(soup, SALARY_SELECTORS)
    if salary_el:
        draft.salary_mentioned = clean_text(salary_el.get_text(" ", strip=True))

    return has_core_fields(draft)


def extract_linkedin_apply_code_links(html: str) -> list[str]:
    """Extract off-platform apply URL embedded in LinkedIn's hidden code#applyUrl tag."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    apply_code = soup.select_one(APPLY_CODE_SELECTOR)
    if apply_code and apply_code.string:
        raw_code_url = apply_code.string.strip().strip('"')
        if raw_code_url.startswith(("http://", "https://")):
            return [raw_code_url]
    return []


# ---------------------------------------------------------------------------
# Platform Rule Set Definition
# ---------------------------------------------------------------------------


class LinkedInPlatform(PlatformRules):
    """Encapsulated URL, fetch, parse, and enrichment rules for LinkedIn."""

    name = "linkedin"
    board_hosts = LINKEDIN_BOARD_HOSTS
    redirect_query_keys = LINKEDIN_REDIRECT_QUERY_KEYS
    requires_custom_redirect_fetch = True

    def matches_url(self, url: str) -> bool:
        return is_linkedin_url(url)

    async def fetch(
        self,
        url: str,
        *,
        source_url: str,
        transport: FetchTransport,
    ) -> FetchResult:
        return await fetch_linkedin_job(url, source_url=source_url, transport=transport)

    def parse(self, fetch_result: FetchResult, draft: ExtractedDraft) -> bool:
        return parse_linkedin_guest(fetch_result.html, draft)

    def extract_extra_apply_links(self, html: str, source_url: str) -> list[str]:
        return extract_linkedin_apply_code_links(html)


LINKEDIN_PLATFORM = LinkedInPlatform()
