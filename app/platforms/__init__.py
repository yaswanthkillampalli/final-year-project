"""Central platform registry, URL classification, and shared platform rule lookup."""

from __future__ import annotations

from app.platforms.base import PlatformRules
from app.platforms.generic import (
    ATS_CAREER_DOMAINS,
    COMPANY_CAREER_PAGE_PLATFORM,
    FOUNDIT_PLATFORM,
    GLASSDOOR_PLATFORM,
    INTERNSHALA_PLATFORM,
    OTHER_PLATFORM,
    WELLFOUND_PLATFORM,
)
from app.platforms.indeed import INDEED_PLATFORM
from app.platforms.linkedin import LINKEDIN_PLATFORM
from app.platforms.naukri import NAUKRI_PLATFORM

# Ordered precedence matters:
# 1. Dedicated job platforms (LinkedIn, Naukri, Indeed)
# 2. Standard recognized job boards (Glassdoor, Wellfound, Internshala, Foundit)
# 3. Corporate career pages / ATS portals (checked after boards because board URLs contain /jobs/)
# 4. Catch-all fallback ("other")
PLATFORM_REGISTRY: tuple[PlatformRules, ...] = (
    LINKEDIN_PLATFORM,
    NAUKRI_PLATFORM,
    INDEED_PLATFORM,
    GLASSDOOR_PLATFORM,
    WELLFOUND_PLATFORM,
    INTERNSHALA_PLATFORM,
    FOUNDIT_PLATFORM,
    COMPANY_CAREER_PAGE_PLATFORM,
    OTHER_PLATFORM,
)

PLATFORMS_BY_NAME: dict[str, PlatformRules] = {
    rules.name: rules for rules in PLATFORM_REGISTRY
}

ALL_JOB_BOARD_HOSTS: tuple[str, ...] = tuple(
    dict.fromkeys(host for rules in PLATFORM_REGISTRY for host in rules.board_hosts)
)


def detect_platform_rules(url: str) -> PlatformRules:
    """Resolve the matching PlatformRules instance for a job posting URL."""
    for rules in PLATFORM_REGISTRY:
        if rules.matches_url(url):
            return rules
    return OTHER_PLATFORM


def detect_platform(url: str) -> str:
    """Classify the source platform name from a job posting URL."""
    return detect_platform_rules(url).name


def get_platform_rules(platform_name: str) -> PlatformRules:
    """Look up PlatformRules by platform identifier, defaulting to OTHER_PLATFORM."""
    return PLATFORMS_BY_NAME.get(platform_name, OTHER_PLATFORM)


def unwrap_platform_redirect_url(url: str) -> str:
    """Unwrap job board redirect wrappers using the matching platform's query-key rules."""
    rules = detect_platform_rules(url)
    unwrapped = rules.unwrap_redirect_url(url)
    return unwrapped if unwrapped is not None else url


__all__ = [
    "ALL_JOB_BOARD_HOSTS",
    "ATS_CAREER_DOMAINS",
    "COMPANY_CAREER_PAGE_PLATFORM",
    "FOUNDIT_PLATFORM",
    "GLASSDOOR_PLATFORM",
    "INDEED_PLATFORM",
    "INTERNSHALA_PLATFORM",
    "LINKEDIN_PLATFORM",
    "NAUKRI_PLATFORM",
    "OTHER_PLATFORM",
    "PLATFORMS_BY_NAME",
    "PLATFORM_REGISTRY",
    "WELLFOUND_PLATFORM",
    "detect_platform",
    "detect_platform_rules",
    "get_platform_rules",
    "unwrap_platform_redirect_url",
]
