"""Standard job boards, ATS/corporate career pages, and catch-all platform rules.

Platforms defined here do not require custom Stage 1/2 adapters—they use the
standard ``curl_cffi`` -> Playwright stealth fetcher and Priority B (JSON-LD) /
Priority C (Gemini LLM) parser pipeline:
- Standard job boards: Glassdoor, Wellfound (AngelList), Internshala, Foundit.
- Corporate career pages & ATS providers: Workday, Greenhouse, Lever, Ashby, etc.
- Catch-all ``other`` platform for unrecognized domains.
"""

from __future__ import annotations

from urllib.parse import urlparse

from app.platforms.base import PlatformRules, extract_raw_host


# ---------------------------------------------------------------------------
# Configuration & Rule Constants
# ---------------------------------------------------------------------------

ATS_CAREER_DOMAINS = (
    "myworkdayjobs.com",
    "workday.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "icims.com",
    "taleo.net",
    "bamboohr.com",
    "workable.com",
    "jobvite.com",
    "zohorecruit.",
    "darwinbox.",
    "keka.",
    "recruitee.com",
    "rippling-ats.com",
)

CAREER_HOST_PREFIXES = ("careers.", "jobs.", "career.")
CAREER_PATH_SEGMENTS = ("/careers", "/career/", "/jobs/", "/job/")


# ---------------------------------------------------------------------------
# Standard Job Boards (Domain Rules Only)
# ---------------------------------------------------------------------------


class StandardBoardPlatform(PlatformRules):
    """Rule set for recognized job boards using standard fetch and JSON-LD/LLM parsing."""

    def __init__(
        self,
        *,
        name: str,
        board_hosts: tuple[str, ...],
        exact_hosts: tuple[str, ...] = (),
        host_substrings: tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.board_hosts = board_hosts
        self._exact_hosts = exact_hosts
        self._host_substrings = host_substrings

    def matches_url(self, url: str) -> bool:
        host = extract_raw_host(url)
        if any(host == h or host.endswith(f".{h}") for h in self._exact_hosts):
            return True
        return any(marker in host for marker in self._host_substrings)


GLASSDOOR_PLATFORM = StandardBoardPlatform(
    name="glassdoor",
    board_hosts=("glassdoor.com",),
    host_substrings=("glassdoor.",),
)

WELLFOUND_PLATFORM = StandardBoardPlatform(
    name="wellfound",
    board_hosts=("wellfound.com", "angel.co"),
    exact_hosts=("wellfound.com", "angel.co"),
)

INTERNSHALA_PLATFORM = StandardBoardPlatform(
    name="internshala",
    board_hosts=("internshala.com",),
    exact_hosts=("internshala.com",),
)

FOUNDIT_PLATFORM = StandardBoardPlatform(
    name="foundit",
    board_hosts=("foundit.in",),
    host_substrings=("foundit.",),
)


# ---------------------------------------------------------------------------
# ATS & Corporate Career Pages
# ---------------------------------------------------------------------------


class CompanyCareerPagePlatform(PlatformRules):
    """Rule set for ATS-hosted portals and company career subdomains/paths."""

    name = "company_career_page"

    def matches_url(self, url: str) -> bool:
        parsed = urlparse(url)
        host = extract_raw_host(url)
        path = parsed.path.lower()

        if any(ats in host for ats in ATS_CAREER_DOMAINS):
            return True
        if host.startswith(CAREER_HOST_PREFIXES):
            return True
        return any(seg in path for seg in CAREER_PATH_SEGMENTS)


COMPANY_CAREER_PAGE_PLATFORM = CompanyCareerPagePlatform()


# ---------------------------------------------------------------------------
# Catch-All Fallback Platform
# ---------------------------------------------------------------------------


class OtherPlatform(PlatformRules):
    """Fallback rule set when a URL does not match any known board or career portal."""

    name = "other"

    def matches_url(self, url: str) -> bool:
        return True


OTHER_PLATFORM = OtherPlatform()
