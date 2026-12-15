"""Naukri platform rules: URL cleaning, XHR API interception, and JSON parsing.

Extraction pipeline for Naukri:
1. URL & ID rules: Recognize ``naukri.com`` URLs, strip tracking query params/fragments,
   and extract the trailing 10-14 digit job ID.
2. Stage 1 (Fetch): Launch unauthenticated Playwright Chromium with stealth, open the
   clean listing URL, and intercept the ``/jobapi/v4/job/{id}`` (or ``v3``) XHR JSON
   while ignoring similar-jobs responses (``searchType=sim``).
3. Stage 2 (Parse): Map ``jobDetails`` JSON into ``ExtractedDraft`` using ``placeholders``
   first, then v4 top-level fallbacks (``locations``, ``salaryDetail``, ``experienceText``),
   plus AmbitionBox review counts and external ``applyRedirectUrl`` links.
4. Stage 4 (Enrichment): Scan ``description_html`` only when fetched via XHR API so
   Naukri page footer emails (e.g. ``support@naukri.com``) are excluded.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.platforms.base import (
    ExtractedDraft,
    FetchBlockedError,
    FetchResult,
    FetchTransport,
    InvalidJobUrlError,
    JobFetcherError,
    PlatformRules,
    clean_text,
    coerce_optional_int,
    extract_raw_host,
    first_url,
    has_core_fields,
    html_to_clean_text,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration & Rule Constants
# ---------------------------------------------------------------------------

NAUKRI_DOMAIN = "naukri.com"
NAUKRI_BASE_URL = "https://www.naukri.com"
NAUKRI_BOARD_HOSTS = ("naukri.com",)
NAUKRI_REDIRECT_QUERY_KEYS = ("url", "u", "dest", "redirect", "target")

NAUKRI_JOB_ID_PATTERN = re.compile(r"-(\d{10,14})$")
NAUKRI_TIMEOUT_MS = int(float(os.getenv("NAUKRI_TIMEOUT_SECONDS", "15")) * 1000)

JOB_API_VERSIONS = ("v4", "v3")
SIMILAR_JOBS_QUERY_MARKER = "searchType=sim"
NOT_FOUND_HTTP_STATUSES = {404, 410}
BLOCKED_HTTP_STATUSES = {403, 429, 503}
BLOCKED_TITLE_MARKERS = ("access denied", "attention required")


# ---------------------------------------------------------------------------
# URL Matching, Cleaning & ID Extraction Rules
# ---------------------------------------------------------------------------


def is_naukri_url(url: str) -> bool:
    """Return True if URL belongs to naukri.com or a subdomain."""
    host = extract_raw_host(url)
    return host == NAUKRI_DOMAIN or host.endswith(f".{NAUKRI_DOMAIN}")


def clean_naukri_url(url: str) -> str:
    """Strip query parameters and fragments from a Naukri job URL."""
    return url.split("?", 1)[0].split("#", 1)[0].rstrip("/")


def extract_naukri_job_id(url: str) -> Optional[str]:
    """Extract the trailing 10-14 digit job ID from a clean Naukri job URL."""
    cleaned = clean_naukri_url(url)
    match = NAUKRI_JOB_ID_PATTERN.search(cleaned)
    return match.group(1) if match else None


def _is_target_job_api_url(res_url: str, job_id: str) -> bool:
    """Return True if response URL is the primary job detail XHR endpoint (not simjobs)."""
    if SIMILAR_JOBS_QUERY_MARKER in res_url:
        return False
    return any(f"/jobapi/{ver}/job/{job_id}" in res_url for ver in JOB_API_VERSIONS)


# ---------------------------------------------------------------------------
# Stage 1: Fetch Rules (Playwright XHR Interception)
# ---------------------------------------------------------------------------


async def _fetch_naukri_job_impl(
    *,
    source_url: str,
    clean_url: str,
    job_id: str,
    transport: FetchTransport,
) -> FetchResult:
    """Intercept Naukri's target jobapi/v4 XHR JSON in an unauthenticated guest browser."""
    logger.info("Fetching Naukri job %s via unauthenticated Playwright XHR interception", job_id)
    observed_api_status: Optional[int] = None
    observed_page_status: Optional[int] = None
    page_html = ""
    payload: Any = None

    try:
        async with transport.open_stealth_page() as page:
            def _track_response(res: Any) -> None:
                nonlocal observed_api_status, observed_page_status
                res_url = getattr(res, "url", "")
                if res_url == clean_url or res_url.startswith(clean_url):
                    observed_page_status = res.status
                if _is_target_job_api_url(res_url, job_id):
                    observed_api_status = res.status

            page.on("response", _track_response)

            def _match_target_job_api(res: Any) -> bool:
                res_url = getattr(res, "url", "")
                return _is_target_job_api_url(res_url, job_id) and res.status == 200

            async with page.expect_response(
                _match_target_job_api,
                timeout=NAUKRI_TIMEOUT_MS,
            ) as response_info:
                goto_resp = await page.goto(
                    clean_url,
                    wait_until="domcontentloaded",
                    timeout=NAUKRI_TIMEOUT_MS,
                )
                if goto_resp is not None and goto_resp.status in NOT_FOUND_HTTP_STATUSES:
                    raise InvalidJobUrlError(
                        f"Naukri job posting {job_id} was not found or has expired (HTTP {goto_resp.status}).",
                        source_url=source_url,
                        status_code=goto_resp.status,
                        error_code="job_not_found",
                    )
                if goto_resp is not None and goto_resp.status in BLOCKED_HTTP_STATUSES:
                    title = (await page.title()).lower()
                    if any(marker in title for marker in BLOCKED_TITLE_MARKERS):
                        raise FetchBlockedError(
                            f"Naukri blocked automated browser access (HTTP {goto_resp.status}).",
                            source_url=source_url,
                            status_code=goto_resp.status,
                            error_code="upstream_blocked",
                        )

            response = await response_info.value
            payload = await response.json()
            try:
                page_html = await page.content()
            except Exception:
                page_html = ""
    except JobFetcherError:
        raise
    except PlaywrightTimeoutError as exc:
        if (
            observed_api_status in NOT_FOUND_HTTP_STATUSES
            or observed_page_status in NOT_FOUND_HTTP_STATUSES
        ):
            status_code = observed_api_status or observed_page_status
            raise InvalidJobUrlError(
                f"Naukri job posting {job_id} was not found or has expired (HTTP {status_code}).",
                source_url=source_url,
                status_code=status_code,
                error_code="job_not_found",
            ) from exc
        timeout_sec = NAUKRI_TIMEOUT_MS / 1000.0
        raise FetchBlockedError(
            f"Timed out after {timeout_sec:g}s waiting for Naukri job API response for job {job_id}.",
            source_url=source_url,
            status_code=observed_api_status or observed_page_status,
            error_code="naukri_xhr_timeout",
        ) from exc
    except Exception as exc:
        raise FetchBlockedError(
            f"Naukri Playwright XHR interception failed for job {job_id}: {type(exc).__name__}: {exc}",
            source_url=source_url,
            status_code=observed_api_status or observed_page_status,
            error_code="naukri_fetch_failed",
        ) from exc

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("jobDetails"), dict)
        or not payload["jobDetails"]
    ):
        raise FetchBlockedError(
            f"Naukri job API response for job {job_id} did not contain valid jobDetails.",
            source_url=source_url,
            status_code=200,
            error_code="naukri_empty_payload",
        )

    return FetchResult(
        html=page_html,
        source_url=source_url,
        final_url=clean_url,
        platform="naukri",
        fetched_via="naukri_xhr_api",
        status_code=200,
        naukri_payload=payload,
    )


async def fetch_naukri_job(
    url: str,
    *,
    source_url: str,
    transport: FetchTransport,
) -> FetchResult:
    """Validate Naukri job ID and intercept target XHR JSON with loop safety."""
    clean_url = clean_naukri_url(url)
    job_id = extract_naukri_job_id(clean_url)
    if not job_id:
        raise InvalidJobUrlError(
            "Could not extract a trailing 10-14 digit Naukri job ID from the provided URL.",
            source_url=source_url,
            error_code="missing_naukri_job_id",
        )
    return await transport.run_playwright_task(
        lambda: _fetch_naukri_job_impl(
            source_url=source_url,
            clean_url=clean_url,
            job_id=job_id,
            transport=transport,
        )
    )


# ---------------------------------------------------------------------------
# Stage 2: Parse Rules (Priority A - XHR JSON Mapping)
# ---------------------------------------------------------------------------


def _extract_ambition_reviews_count(
    payload: dict[str, Any],
    job_details: dict[str, Any],
) -> Optional[int]:
    """Extract AmbitionBox review count across v3/v4 Naukri payload shapes."""
    ambition_data = job_details.get("ambitionBoxData")
    if not isinstance(ambition_data, dict):
        ambition_details = payload.get("ambitionBoxDetails")
        if isinstance(ambition_details, dict):
            company_info = ambition_details.get("companyInfo")
            ambition_data = company_info if isinstance(company_info, dict) else ambition_details
        else:
            ambition_data = {}
    return coerce_optional_int(ambition_data.get("ReviewsCount"))


def _apply_placeholder_fields(job_details: dict[str, Any], draft: ExtractedDraft) -> None:
    """Map Naukri's placeholders array (location, salary, experience) into draft."""
    for item in job_details.get("placeholders") or []:
        if not isinstance(item, dict):
            continue
        p_type = str(item.get("type") or "").strip().lower()
        p_label = clean_text(str(item.get("label") or item.get("value") or ""))
        if not p_label:
            continue
        if p_type == "location" and not draft.job_location:
            draft.job_location = p_label
        elif p_type == "salary" and not draft.salary_mentioned:
            if p_label.lower() != "not disclosed":
                draft.salary_mentioned = p_label
        elif p_type == "experience" and not draft.experience_range:
            draft.experience_range = p_label


def _apply_v4_field_fallbacks(job_details: dict[str, Any], draft: ExtractedDraft) -> None:
    """Apply top-level v4 fields when placeholders omit location, salary, or experience."""
    if not draft.job_location and isinstance(job_details.get("locations"), list):
        loc_labels = [
            lbl
            for loc in job_details["locations"]
            if isinstance(loc, dict) and (lbl := clean_text(str(loc.get("label") or "")))
        ]
        if loc_labels:
            draft.job_location = ", ".join(dict.fromkeys(loc_labels))

    if not draft.salary_mentioned and isinstance(job_details.get("salaryDetail"), dict):
        salary_detail = job_details["salaryDetail"]
        if not salary_detail.get("hideSalary"):
            sal_text = clean_text(
                str(salary_detail.get("salaryText") or salary_detail.get("label") or "")
            )
            if sal_text and sal_text.lower() != "not disclosed":
                draft.salary_mentioned = sal_text

    if not draft.experience_range:
        exp_text = clean_text(str(job_details.get("experienceText") or ""))
        if exp_text:
            draft.experience_range = exp_text
        elif (
            job_details.get("minimumExperience") is not None
            and job_details.get("maximumExperience") is not None
        ):
            draft.experience_range = (
                f"{job_details['minimumExperience']}-{job_details['maximumExperience']} Yrs"
            )


def parse_naukri_payload(payload: dict[str, Any], draft: ExtractedDraft) -> bool:
    """Priority A (Naukri): Map intercepted /jobapi/v4/job/{id} JSON to draft."""
    job_details = payload.get("jobDetails")
    if not isinstance(job_details, dict) or not job_details:
        return False

    draft.extraction_method = "naukri_xhr_api"
    draft.job_title = clean_text(str(job_details.get("title") or ""))

    company_detail = job_details.get("companyDetail")
    if not isinstance(company_detail, dict):
        company_detail = {}

    draft.company_name = clean_text(
        str(company_detail.get("name") or job_details.get("companyName") or "")
    )
    company_id = job_details.get("companyId")
    if company_id is not None and str(company_id).strip():
        draft.platform_company_id = str(company_id).strip()

    draft.platform_reviews_count = _extract_ambition_reviews_count(payload, job_details)

    _apply_placeholder_fields(job_details, draft)
    _apply_v4_field_fallbacks(job_details, draft)

    draft.employment_type = clean_text(str(job_details.get("employmentType") or ""))
    draft.posted_date = clean_text(str(job_details.get("createdDate") or ""))
    draft.company_website = first_url(company_detail.get("websiteUrl"))

    company_page_url = clean_text(str(job_details.get("companyPageUrl") or ""))
    if company_page_url:
        draft.company_profile_url = (
            company_page_url
            if company_page_url.startswith(("http://", "https://"))
            else f"{NAUKRI_BASE_URL}/{company_page_url.lstrip('/')}"
        )

    raw_desc = str(job_details.get("description") or job_details.get("jobDescription") or "")
    company_details_html = str(company_detail.get("details") or "")
    combined_desc_html = raw_desc
    if company_details_html and company_details_html not in raw_desc:
        combined_desc_html = f"{raw_desc}\n{company_details_html}" if raw_desc else company_details_html

    draft.description_html = combined_desc_html
    draft.job_description = html_to_clean_text(raw_desc)

    apply_redirect = first_url(job_details.get("applyRedirectUrl"))
    if apply_redirect:
        draft.external_apply_links.append(apply_redirect)

    return has_core_fields(draft)


# ---------------------------------------------------------------------------
# Platform Rule Set Definition
# ---------------------------------------------------------------------------


class NaukriPlatform(PlatformRules):
    """Encapsulated URL, XHR interception fetch, parse, and enrichment rules for Naukri."""

    name = "naukri"
    board_hosts = NAUKRI_BOARD_HOSTS
    redirect_query_keys = NAUKRI_REDIRECT_QUERY_KEYS
    requires_custom_redirect_fetch = True

    def matches_url(self, url: str) -> bool:
        return is_naukri_url(url)

    def normalize_url(self, url: str) -> str:
        return clean_naukri_url(url)

    async def fetch(
        self,
        url: str,
        *,
        source_url: str,
        transport: FetchTransport,
    ) -> FetchResult:
        return await fetch_naukri_job(url, source_url=source_url, transport=transport)

    def parse(self, fetch_result: FetchResult, draft: ExtractedDraft) -> bool:
        if fetch_result.naukri_payload is None:
            return False
        return parse_naukri_payload(fetch_result.naukri_payload, draft)

    def select_enrichment_html(
        self,
        fetch_result: FetchResult,
        draft: ExtractedDraft,
    ) -> str:
        if fetch_result.fetched_via == "naukri_xhr_api" and draft.description_html:
            return draft.description_html
        return fetch_result.html


NAUKRI_PLATFORM = NaukriPlatform()
