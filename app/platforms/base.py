"""Shared contracts, data models, and pure helpers for platform rule modules."""

from __future__ import annotations

import html as html_lib
from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Coroutine, Optional, TypeVar
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from bs4 import BeautifulSoup

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Stage 1 Errors & FetchResult Contract
# ---------------------------------------------------------------------------


class JobFetcherError(Exception):
    """Base error raised when fetching a job posting fails."""

    http_status: int = 502

    def __init__(
        self,
        message: str,
        *,
        source_url: str,
        status_code: Optional[int] = None,
        error_code: str = "fetch_failed",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.source_url = source_url
        self.status_code = status_code
        self.error_code = error_code


class InvalidJobUrlError(JobFetcherError):
    """Raised when the provided URL cannot resolve to a valid job posting."""

    http_status: int = 422

    def __init__(
        self,
        message: str,
        *,
        source_url: str,
        status_code: Optional[int] = None,
        error_code: str = "invalid_job_url",
    ) -> None:
        super().__init__(
            message,
            source_url=source_url,
            status_code=status_code,
            error_code=error_code,
        )


class FetchBlockedError(JobFetcherError):
    """Raised when upstream anti-bot protection or network errors block fetching."""

    http_status: int = 502

    def __init__(
        self,
        message: str,
        *,
        source_url: str,
        status_code: Optional[int] = None,
        error_code: str = "upstream_blocked",
    ) -> None:
        super().__init__(
            message,
            source_url=source_url,
            status_code=status_code,
            error_code=error_code,
        )


@dataclass(frozen=True)
class FetchResult:
    """Container for fetched HTML/API payload and transport metadata."""

    html: str
    source_url: str
    final_url: str
    platform: str
    fetched_via: str  # "linkedin_guest_api", "naukri_xhr_api", "curl_cffi", or "playwright"
    status_code: int
    naukri_payload: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class FetchTransport:
    """Shared HTTP/browser transport callbacks injected into platform fetch rules."""

    curl_get: Callable[..., Awaitable[Any]]
    resolve_redirect_url: Callable[[str], Awaitable[str]]
    fetch_with_playwright: Callable[..., Awaitable[FetchResult]]
    fetch_standard: Callable[..., Awaitable[FetchResult]]
    open_stealth_page: Callable[[], AbstractAsyncContextManager[Any]]
    run_playwright_task: Callable[[Callable[[], Coroutine[Any, Any, T]]], Awaitable[T]]
    is_blocked_html: Callable[[str], bool]


# ---------------------------------------------------------------------------
# Stage 2 Extraction Draft & Shared Parsing Utilities
# ---------------------------------------------------------------------------


@dataclass
class ExtractedDraft:
    """Mutable draft populated progressively through Priority A/B/C extraction."""

    source_url: str
    platform: str
    extraction_method: str = "unparsed"
    company_name: Optional[str] = None
    company_profile_url: Optional[str] = None
    company_website: Optional[str] = None
    platform_company_id: Optional[str] = None
    platform_reviews_count: Optional[int] = None
    job_title: Optional[str] = None
    job_location: Optional[str] = None
    experience_range: Optional[str] = None
    employment_type: Optional[str] = None
    posted_date: Optional[str] = None
    salary_mentioned: Optional[str] = None
    contact_emails: list[str] = field(default_factory=list)
    external_apply_links: list[str] = field(default_factory=list)
    asks_for_money_or_deposit: bool = False
    job_description: str = ""
    description_html: str = ""
    raw_extraction_success: bool = False


def clean_text(value: Optional[str]) -> Optional[str]:
    """Collapse excessive inline whitespace while returning None for empty strings."""
    if not value:
        return None
    cleaned = " ".join(value.split()).strip()
    return cleaned or None


def html_to_clean_text(raw_html: Optional[str]) -> str:
    """Strip HTML tags and normalize line breaks for readable job descriptions."""
    if not raw_html:
        return ""
    unescaped = html_lib.unescape(raw_html)
    soup = BeautifulSoup(unescaped, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    raw_text = soup.get_text(separator="\n")
    lines = [" ".join(line.split()) for line in raw_text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def extract_raw_host(url: str) -> str:
    """Return lowercase hostname without port (retaining subdomains such as www)."""
    netloc = urlparse(url).netloc.lower()
    return netloc.split(":", 1)[0]


def extract_host(url: str) -> str:
    """Return lowercase hostname without port or leading 'www.'."""
    host = extract_raw_host(url)
    return host[4:] if host.startswith("www.") else host


def has_core_fields(draft: ExtractedDraft) -> bool:
    """Check whether extraction yielded both company_name and job_description."""
    return bool(draft.company_name and draft.job_description.strip())


def coerce_optional_int(value: Any) -> Optional[int]:
    """Safely convert an integer or numeric string (e.g. '1,234') to int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    cleaned = str(value).replace(",", "").strip()
    if cleaned.isdigit():
        return int(cleaned)
    return None


def first_url(
    value: Any,
    *,
    excluded_hosts: tuple[str, ...] = (),
    prefer_non_social: bool = False,
) -> Optional[str]:
    """Extract the first HTTP/HTTPS URL from a string or list of strings."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned.startswith(("http://", "https://")) else None
    if isinstance(value, list):
        urls = [
            found
            for item in value
            if (
                found := first_url(
                    item,
                    excluded_hosts=excluded_hosts,
                    prefer_non_social=prefer_non_social,
                )
            )
        ]
        if not urls:
            return None
        if prefer_non_social and excluded_hosts:
            for candidate in urls:
                host = extract_host(candidate)
                if not any(host == s or host.endswith(f".{s}") for s in excluded_hosts):
                    return candidate
        return urls[0]
    return None


def strip_tracking_params(url: Optional[str], *, host_marker: str) -> Optional[str]:
    """Remove tracking query/fragment parameters when the URL host matches host_marker."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if not parsed.scheme:
        return cleaned
    if host_marker in parsed.netloc.lower():
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    return cleaned


# ---------------------------------------------------------------------------
# Base Platform Rules Contract
# ---------------------------------------------------------------------------


class PlatformRules(ABC):
    """Contract encapsulating URL, fetch, parse, and enrichment rules for a platform."""

    name: str
    board_hosts: tuple[str, ...] = ()
    redirect_query_keys: tuple[str, ...] = ()
    requires_custom_redirect_fetch: bool = False
    allow_json_ld_fallback: bool = True

    @abstractmethod
    def matches_url(self, url: str) -> bool:
        """Return True when the given job posting URL belongs to this platform."""

    def normalize_url(self, url: str) -> str:
        """Normalize or clean the URL before fetching (override per platform if needed)."""
        return url

    async def fetch(
        self,
        url: str,
        *,
        source_url: str,
        transport: FetchTransport,
    ) -> FetchResult:
        """Stage 1: Fetch raw job posting HTML or payload using this platform's strategy."""
        target_url = self.normalize_url(url)
        return await transport.fetch_standard(
            target_url,
            source_url=source_url,
            platform=self.name,
        )

    def parse(self, fetch_result: FetchResult, draft: ExtractedDraft) -> bool:
        """Stage 2 (Priority A): Parse platform-specific HTML/API data into draft."""
        return False

    def select_enrichment_html(
        self,
        fetch_result: FetchResult,
        draft: ExtractedDraft,
    ) -> str:
        """Stage 4: Select the HTML fragment scanned for emails and external apply links."""
        return fetch_result.html

    def extract_extra_apply_links(self, html: str, source_url: str) -> list[str]:
        """Stage 4: Extract any platform-specific CTA apply URLs from HTML."""
        return []

    def unwrap_redirect_url(self, url: str) -> Optional[str]:
        """Stage 4: Unwrap platform redirect wrapper URLs when explicit target params exist."""
        if not self.redirect_query_keys:
            return None
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        for key in self.redirect_query_keys:
            values = params.get(key)
            if values and values[0].startswith(("http://", "https://")):
                return unquote(values[0])
        return None
