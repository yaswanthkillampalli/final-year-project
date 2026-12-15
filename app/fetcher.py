"""Stage 1: Shared HTTP/Playwright transport and platform-routed HTML fetching."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Coroutine, Optional, TypeVar

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

from app.platforms import (
    ATS_CAREER_DOMAINS,
    detect_platform,
    detect_platform_rules,
)
from app.platforms.base import (
    FetchBlockedError,
    FetchResult,
    FetchTransport,
    InvalidJobUrlError,
    JobFetcherError,
    extract_raw_host,
)
from app.platforms.indeed import normalize_indeed_url
from app.platforms.linkedin import (
    LINKEDIN_JOB_ID_PATTERNS,
    extract_linkedin_job_id,
    is_linkedin_url,
)
from app.platforms.naukri import (
    NAUKRI_JOB_ID_PATTERN,
    NAUKRI_TIMEOUT_MS,
    clean_naukri_url,
    extract_naukri_job_id,
)

logger = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_FETCH_TIMEOUT_SECONDS = float(os.getenv("FETCH_TIMEOUT_SECONDS", "15"))
MIN_VALID_HTML_CHARS = 1500
FALLBACK_HTTP_STATUSES = {401, 403, 429, 500, 502, 503, 504}
NOT_FOUND_HTTP_STATUSES = {404, 410}

REALISTIC_HEADERS = {
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

# Preserve internal name for callers/tests referencing _extract_host directly.
_extract_host = extract_raw_host


def _is_blocked_html(html: str) -> bool:
    """Detect common anti-bot / WAF challenge shells without flagging real jobs."""
    if not html or not html.strip():
        return True

    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    block_titles = (
        "just a moment",
        "attention required! | cloudflare",
        "access denied",
        "pardon our interruption",
        "verify you are human",
        "human verification",
        "robot or human",
    )
    if any(marker in title for marker in block_titles):
        return True

    lowered = html.lower()
    challenge_markers = (
        "cf-browser-verification",
        "__cf_chl_",
        "challenge-platform",
        "px-captcha",
        "datadome",
        "g-recaptcha",
        "h-captcha",
        "verify you are human",
    )
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    visible_len = len(soup.get_text(" ", strip=True))
    return visible_len < 2500 and any(marker in lowered for marker in challenge_markers)


async def _curl_get(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
    allow_redirects: bool = True,
):
    """Perform an async GET request impersonating Chrome TLS fingerprint."""
    merged_headers = {**REALISTIC_HEADERS, **(headers or {})}
    async with AsyncSession(impersonate="chrome") as session:
        return await session.get(
            url,
            headers=merged_headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )


async def _resolve_redirect_url(url: str) -> str:
    """Follow redirects on short URLs (e.g. lnkd.in) to obtain the canonical URL."""
    try:
        resp = await _curl_get(url, allow_redirects=True)
        return str(resp.url) if getattr(resp, "url", None) else url
    except Exception as exc:
        logger.warning("Redirect resolution failed for %s: %s", url, exc)
        return url


def _run_in_proactor_loop(coro_factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run a Playwright coroutine on a dedicated Windows ProactorEventLoop."""
    loop = asyncio.ProactorEventLoop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro_factory())
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


async def _run_playwright_task(coro_factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Execute Playwright safely even when uvicorn --reload uses SelectorEventLoop on Windows."""
    if sys.platform == "win32" and isinstance(
        asyncio.get_running_loop(), asyncio.SelectorEventLoop
    ):
        return await asyncio.to_thread(_run_in_proactor_loop, coro_factory)
    return await coro_factory()


@asynccontextmanager
async def _open_stealth_page() -> AsyncIterator[Any]:
    """Launch a fresh unauthenticated Chromium context with playwright-stealth."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chromium",
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--log-level=3",
            ],
        )
        try:
            version = browser.version or "136.0.0.0"
            major_ver = version.split(".", 1)[0]
            user_agent = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36"
            )
            sec_ch_ua = (
                f'"Chromium";v="{major_ver}", "Not:A-Brand";v="99", "Google Chrome";v="{major_ver}"'
            )
            context = await browser.new_context(
                user_agent=user_agent,
                viewport={"width": 1366, "height": 768},
                locale="en-US",
                extra_http_headers={
                    "sec-ch-ua": sec_ch_ua,
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "accept-language": "en-US,en;q=0.9",
                },
            )
            await Stealth(
                navigator_user_agent_override=user_agent,
                sec_ch_ua_override=sec_ch_ua,
            ).apply_stealth_async(context)
            page = await context.new_page()
            yield page
        finally:
            await browser.close()


async def _fetch_with_playwright_impl(
    url: str,
    *,
    source_url: str,
    platform: str,
) -> FetchResult:
    """Launch headless Chromium with playwright-stealth and extract rendered DOM."""
    logger.info("Falling back to Playwright Chromium for %s", url)
    try:
        async with _open_stealth_page() as page:
            response = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=25000,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except PlaywrightTimeoutError:
                # SPAs with persistent beacons may never reach networkidle;
                # allow brief hydration before reading rendered HTML.
                await page.wait_for_timeout(2000)

            html = await page.content()
            final_url = page.url or url
            status_code = response.status if response is not None else 200
    except JobFetcherError:
        raise
    except Exception as exc:
        raise FetchBlockedError(
            f"Playwright fallback failed while loading {url}: {type(exc).__name__}: {exc}",
            source_url=source_url,
            error_code="playwright_failed",
        ) from exc

    if status_code in NOT_FOUND_HTTP_STATUSES:
        raise InvalidJobUrlError(
            f"Job posting returned HTTP {status_code} (not found or expired).",
            source_url=source_url,
            status_code=status_code,
            error_code="job_not_found",
        )

    if status_code in FALLBACK_HTTP_STATUSES or _is_blocked_html(html) or len(html.strip()) < 300:
        raise FetchBlockedError(
            f"Target URL blocked automated access after Playwright fallback (HTTP {status_code}).",
            source_url=source_url,
            status_code=status_code,
            error_code="upstream_blocked",
        )

    return FetchResult(
        html=html,
        source_url=source_url,
        final_url=final_url,
        platform=platform,
        fetched_via="playwright",
        status_code=status_code,
    )


async def _fetch_with_playwright(
    url: str,
    *,
    source_url: str,
    platform: str,
) -> FetchResult:
    """Run Playwright DOM extraction with Windows SelectorEventLoop safety."""
    return await _run_playwright_task(
        lambda: _fetch_with_playwright_impl(
            url,
            source_url=source_url,
            platform=platform,
        )
    )


async def _fetch_standard_job(url: str, *, source_url: str, platform: str) -> FetchResult:
    """Fetch standard job board / career page HTML with curl_cffi and Playwright fallback."""
    should_fallback = False
    fallback_reason = ""
    status_code = 0
    html = ""
    final_url = url

    try:
        resp = await _curl_get(url)
        status_code = resp.status_code
        html = resp.text or ""
        final_url = str(resp.url) if getattr(resp, "url", None) else url
    except Exception as exc:
        should_fallback = True
        fallback_reason = f"curl_cffi request error: {exc}"
        logger.warning("curl_cffi failed for %s: %s", url, exc)

    if final_url != url:
        redirected_rules = detect_platform_rules(final_url)
        if redirected_rules.requires_custom_redirect_fetch:
            return await redirected_rules.fetch(
                final_url,
                source_url=source_url,
                transport=_build_transport(),
            )
        if platform == "other":
            platform = redirected_rules.name

    if not should_fallback:
        if status_code in NOT_FOUND_HTTP_STATUSES and len(html.strip()) >= MIN_VALID_HTML_CHARS:
            raise InvalidJobUrlError(
                f"Job posting returned HTTP {status_code} (not found or expired).",
                source_url=source_url,
                status_code=status_code,
                error_code="job_not_found",
            )

        if status_code in FALLBACK_HTTP_STATUSES:
            should_fallback = True
            fallback_reason = f"HTTP {status_code}"
        elif len(html.strip()) < MIN_VALID_HTML_CHARS:
            should_fallback = True
            fallback_reason = f"minimal HTML ({len(html.strip())} chars)"
        elif _is_blocked_html(html):
            should_fallback = True
            fallback_reason = "anti-bot challenge detected"

    if should_fallback:
        logger.info("Triggering Playwright fallback for %s (%s)", url, fallback_reason)
        return await _fetch_with_playwright(
            url,
            source_url=source_url,
            platform=platform,
        )

    if status_code >= 400:
        raise FetchBlockedError(
            f"Upstream server returned HTTP {status_code} for {url}.",
            source_url=source_url,
            status_code=status_code,
            error_code="upstream_http_error",
        )

    return FetchResult(
        html=html,
        source_url=source_url,
        final_url=final_url,
        platform=platform,
        fetched_via="curl_cffi",
        status_code=status_code,
    )


def _build_transport() -> FetchTransport:
    """Assemble transport callbacks at call time so test mocks on app.fetcher.* apply."""
    return FetchTransport(
        curl_get=_curl_get,
        resolve_redirect_url=_resolve_redirect_url,
        fetch_with_playwright=_fetch_with_playwright,
        fetch_standard=_fetch_standard_job,
        open_stealth_page=_open_stealth_page,
        run_playwright_task=_run_playwright_task,
        is_blocked_html=_is_blocked_html,
    )


async def fetch_job_html(url: str) -> FetchResult:
    """Route the job URL to the matching platform rules and return raw HTML/API payload."""
    rules = detect_platform_rules(url)
    return await rules.fetch(url, source_url=url, transport=_build_transport())


__all__ = [
    "ATS_CAREER_DOMAINS",
    "DEFAULT_FETCH_TIMEOUT_SECONDS",
    "FALLBACK_HTTP_STATUSES",
    "FetchBlockedError",
    "FetchResult",
    "InvalidJobUrlError",
    "JobFetcherError",
    "LINKEDIN_JOB_ID_PATTERNS",
    "MIN_VALID_HTML_CHARS",
    "NAUKRI_JOB_ID_PATTERN",
    "NAUKRI_TIMEOUT_MS",
    "NOT_FOUND_HTTP_STATUSES",
    "REALISTIC_HEADERS",
    "clean_naukri_url",
    "detect_platform",
    "extract_linkedin_job_id",
    "extract_naukri_job_id",
    "fetch_job_html",
    "is_linkedin_url",
    "normalize_indeed_url",
]
