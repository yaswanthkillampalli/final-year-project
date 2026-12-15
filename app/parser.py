"""Stage 2: Platform-routed extraction, JSON-LD/Gemini fallbacks, and ORF enrichment."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import os
import re
from typing import Any, Optional, Sequence
from urllib.parse import urljoin

import extruct
import trafilatura
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

from app.platforms import (
    ALL_JOB_BOARD_HOSTS,
    get_platform_rules,
    unwrap_platform_redirect_url,
)
from app.platforms.base import (
    ExtractedDraft,
    FetchResult,
    clean_text,
    extract_host,
    first_url,
    has_core_fields,
    html_to_clean_text,
)
from app.platforms.indeed import (
    extract_indeed_vj_data as _extract_indeed_vj_data,
    parse_indeed as _parse_indeed,
    parse_indeed_dom as _parse_indeed_dom,
)
from app.platforms.linkedin import parse_linkedin_guest as _parse_linkedin_guest
from app.platforms.naukri import parse_naukri_payload as _parse_naukri_payload
from app.schemas import JobDetailsResponse

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

EMAIL_REGEX = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
URL_REGEX = re.compile(
    r"https?://[^\s<>\"'\)\]\},;]+",
    re.IGNORECASE,
)

FREE_EMAIL_PROVIDERS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "yahoo.co.in",
        "yahoo.co.uk",
        "ymail.com",
        "rocketmail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "aol.com",
        "icloud.com",
        "me.com",
        "protonmail.com",
        "proton.me",
        "rediffmail.com",
        "gmx.com",
        "mail.com",
        "yandex.com",
        "zoho.com",
    }
)

IGNORED_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "email.com",
        "yourdomain.com",
        "domain.com",
        "sentry.io",
        "wixpress.com",
        "w3.org",
        "schema.org",
    }
)

ASSET_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
)

SUSPICIOUS_EXTERNAL_HOSTS = (
    "docs.google.com/forms",
    "forms.gle",
    "wa.me",
    "api.whatsapp.com",
    "chat.whatsapp.com",
    "t.me",
    "telegram.me",
    "telegram.dog",
    "typeform.com",
    "tally.so",
    "jotform.com",
    "surveymonkey.com",
    "airtable.com/shr",
    "bit.ly",
    "tinyurl.com",
    "rb.gy",
    "shorturl.at",
)

JOB_BOARD_HOSTS = ALL_JOB_BOARD_HOSTS

BOILERPLATE_HOSTS = (
    "schema.org",
    "w3.org",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "twitter.com",
    "x.com",
    "apple.com",
    "play.google.com",
)

PAYMENT_REQUEST_PATTERNS = (
    re.compile(
        r"\b(?:security|refundable|caution|registration|training|processing|"
        r"application|joining|onboarding|verification|documentation|kit|laptop|"
        r"uniform|interview|seat\s*booking)\s+(?:fee|fees|deposit|charges?|amount)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:pay|deposit|transfer|send)\s+(?:a\s+|an\s+)?(?:rs\.?|inr|usd|\$|₹)?\s*\d[\d,]*"
        r"[^.\n]{0,50}\b(?:register|registration|apply|slot|confirm|training|security|"
        r"deposit|onboarding|fee)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:registration|training|security|processing)\s+(?:fee|deposit|charges?)\s+"
        r"(?:is|of|required|mandatory|applicable|payable)\b",
        re.IGNORECASE,
    ),
)

NEGATED_FEE_PATTERN = re.compile(
    r"\b(?:no|zero|without\s+any|never\s+(?:ask|charge|collect|require)|"
    r"do\s+not\s+pay|don'?t\s+pay|not\s+charge|free\s+of\s+(?:cost|charge))\b",
    re.IGNORECASE,
)


class JobParsingError(Exception):
    """Raised when HTML yields no extractable job content."""

    http_status: int = 422

    def __init__(self, message: str, *, source_url: str) -> None:
        super().__init__(message)
        self.message = message
        self.source_url = source_url


# Preserve internal aliases for backward compatibility.
_ExtractedDraft = ExtractedDraft
_clean_text = clean_text
_html_to_clean_text = html_to_clean_text
_extract_host = extract_host
_has_core_fields = has_core_fields


# ---------------------------------------------------------------------------
# Priority B: Generic Schema.org JSON-LD Parser
# ---------------------------------------------------------------------------


def _is_job_posting_type(type_value: Any) -> bool:
    """Return True if a JSON-LD @type value represents schema.org/JobPosting."""
    if isinstance(type_value, str):
        normalized = type_value.strip().lower()
        return (
            normalized == "jobposting"
            or normalized.endswith("/jobposting")
            or normalized.endswith(":jobposting")
        )
    if isinstance(type_value, list):
        return any(_is_job_posting_type(item) for item in type_value)
    return False


def _find_job_posting_node(node: Any) -> Optional[dict[str, Any]]:
    """Recursively locate the first schema.org/JobPosting dict, including in @graph."""
    if isinstance(node, list):
        for item in node:
            found = _find_job_posting_node(item)
            if found:
                return found
        return None

    if isinstance(node, dict):
        if _is_job_posting_type(node.get("@type")):
            return node
        graph = node.get("@graph")
        if graph is not None:
            found = _find_job_posting_node(graph)
            if found:
                return found
        for key, value in node.items():
            if key != "@graph" and isinstance(value, (dict, list)):
                found = _find_job_posting_node(value)
                if found:
                    return found
    return None


def _extract_json_ld_objects(html: str, source_url: str) -> list[dict[str, Any]]:
    """Run extruct for json-ld/opengraph with resilient manual JSON-LD fallback."""
    try:
        extracted = extruct.extract(
            html,
            base_url=source_url,
            syntaxes=["json-ld", "opengraph"],
            errors="ignore",
        )
        json_ld_items = extracted.get("json-ld") or []
        if json_ld_items:
            return json_ld_items
    except Exception as exc:
        logger.warning("extruct failed for %s: %s", source_url, exc)

    # Fallback: parse <script type="application/ld+json"> with strict=False
    soup = BeautifulSoup(html, "lxml")
    items: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            parsed = json.loads(raw, strict=False)
            if isinstance(parsed, dict):
                items.append(parsed)
            elif isinstance(parsed, list):
                items.extend(x for x in parsed if isinstance(x, dict))
        except Exception:
            continue
    return items


def _format_postal_address(address: Any) -> Optional[str]:
    """Convert a schema.org PostalAddress dict or string into a readable location."""
    if isinstance(address, str):
        return clean_text(address)
    if not isinstance(address, dict):
        return None

    parts: list[str] = []
    for key in ("addressLocality", "addressRegion", "addressCountry"):
        val = address.get(key)
        if isinstance(val, dict):
            val = val.get("name")
        cleaned = clean_text(str(val)) if val else None
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    if not parts and address.get("streetAddress"):
        street = clean_text(str(address["streetAddress"]))
        if street:
            parts.append(street)
    return ", ".join(parts) if parts else None


def _format_job_location(job_location: Any, job_location_type: Any) -> Optional[str]:
    """Format JSON-LD jobLocation and jobLocationType into a clean string."""
    locations: list[str] = []
    raw_items = job_location if isinstance(job_location, list) else [job_location]
    for item in raw_items:
        if isinstance(item, str):
            loc = clean_text(item)
            if loc and loc not in locations:
                locations.append(loc)
        elif isinstance(item, dict):
            loc = _format_postal_address(item.get("address") or item)
            if not loc and item.get("name"):
                loc = clean_text(str(item["name"]))
            if loc and loc not in locations:
                locations.append(loc)

    formatted = " | ".join(locations) if locations else None
    is_remote = isinstance(job_location_type, str) and "telecommute" in job_location_type.lower()
    if is_remote:
        return f"Remote ({formatted})" if formatted else "Remote"
    return formatted


def _format_salary(salary_obj: Any) -> Optional[str]:
    """Format JSON-LD baseSalary / estimatedSalary into a human-readable string."""
    if not salary_obj:
        return None
    if isinstance(salary_obj, (str, int, float)):
        return clean_text(str(salary_obj))
    if isinstance(salary_obj, list):
        for item in salary_obj:
            formatted = _format_salary(item)
            if formatted:
                return formatted
        return None
    if not isinstance(salary_obj, dict):
        return None

    currency = clean_text(str(salary_obj.get("currency"))) if salary_obj.get("currency") else ""
    value_obj = salary_obj.get("value")
    unit_text = ""

    if isinstance(value_obj, dict):
        unit_raw = value_obj.get("unitText") or salary_obj.get("unitText")
        unit_text = clean_text(str(unit_raw)) if unit_raw else ""
        min_val = value_obj.get("minValue")
        max_val = value_obj.get("maxValue")
        single_val = value_obj.get("value")
        if min_val is not None and max_val is not None:
            amount = f"{min_val} - {max_val}"
        elif single_val is not None:
            amount = str(single_val)
        elif min_val is not None:
            amount = f"From {min_val}"
        elif max_val is not None:
            amount = f"Up to {max_val}"
        else:
            amount = ""
    elif value_obj is not None:
        amount = str(value_obj)
        unit_raw = salary_obj.get("unitText")
        unit_text = clean_text(str(unit_raw)) if unit_raw else ""
    else:
        return None

    if not amount:
        return None
    prefix = f"{currency} " if currency else ""
    suffix = f" / {unit_text}" if unit_text else ""
    return f"{prefix}{amount}{suffix}".strip()


def _parse_json_ld(html: str, draft: ExtractedDraft) -> bool:
    """Priority B: Extract schema.org/JobPosting metadata from JSON-LD."""
    json_ld_items = _extract_json_ld_objects(html, draft.source_url)
    posting = _find_job_posting_node(json_ld_items)
    if not posting:
        return False

    draft.extraction_method = "json_ld"
    draft.job_title = draft.job_title or clean_text(
        str(posting.get("title") or posting.get("name") or "")
    )
    draft.posted_date = draft.posted_date or clean_text(
        str(posting.get("datePosted") or "")
    )

    emp_type = posting.get("employmentType")
    if isinstance(emp_type, list):
        emp_joined = ", ".join(
            cleaned for item in emp_type if (cleaned := clean_text(str(item)))
        )
        draft.employment_type = draft.employment_type or (emp_joined or None)
    elif emp_type:
        draft.employment_type = draft.employment_type or clean_text(str(emp_type))

    hiring_org = posting.get("hiringOrganization")
    if isinstance(hiring_org, list) and hiring_org:
        hiring_org = hiring_org[0]
    if isinstance(hiring_org, str):
        draft.company_name = draft.company_name or clean_text(hiring_org)
    elif isinstance(hiring_org, dict):
        if hiring_org.get("name"):
            draft.company_name = draft.company_name or clean_text(str(hiring_org["name"]))
        same_as = first_url(
            hiring_org.get("sameAs"),
            excluded_hosts=JOB_BOARD_HOSTS + BOILERPLATE_HOSTS,
            prefer_non_social=True,
        )
        org_url = first_url(hiring_org.get("url"))
        source_host = extract_host(draft.source_url)
        if same_as:
            draft.company_website = draft.company_website or same_as
        if org_url:
            org_host = extract_host(org_url)
            if source_host and org_host == source_host:
                draft.company_profile_url = draft.company_profile_url or org_url
            elif not draft.company_website:
                draft.company_website = org_url

    draft.job_location = draft.job_location or _format_job_location(
        posting.get("jobLocation"),
        posting.get("jobLocationType"),
    )
    draft.salary_mentioned = draft.salary_mentioned or _format_salary(
        posting.get("baseSalary") or posting.get("estimatedSalary")
    )

    raw_desc = posting.get("description")
    if raw_desc and not draft.job_description:
        unescaped_desc = html_lib.unescape(str(raw_desc))
        draft.description_html = unescaped_desc
        draft.job_description = html_to_clean_text(unescaped_desc)

    return has_core_fields(draft)


# ---------------------------------------------------------------------------
# Priority C: Generic Trafilatura + Gemini LLM Structured Fallback
# ---------------------------------------------------------------------------


def _extract_clean_readable_text(html: str) -> str:
    """Extract clean article/posting text via trafilatura with BeautifulSoup fallback."""
    extracted = trafilatura.extract(html)
    if extracted and len(extracted.strip()) >= 80:
        return extracted.strip()
    bs_text = html_to_clean_text(html)
    if extracted and len(extracted.strip()) > len(bs_text):
        return extracted.strip()
    return bs_text


def _extract_page_header_context(html: str) -> str:
    """Extract page title, og:title, and primary h1 so LLM fallback sees stripped headers."""
    soup = BeautifulSoup(html, "lxml")
    hints: list[str] = []
    if soup.title:
        title_txt = clean_text(soup.title.get_text(" ", strip=True))
        if title_txt:
            hints.append(f"Page Title: {title_txt}")
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        og_txt = clean_text(str(og_title["content"]))
        if og_txt and og_txt not in " ".join(hints):
            hints.append(f"OG Title: {og_txt}")
    h1 = soup.find("h1")
    if h1:
        h1_txt = clean_text(h1.get_text(" ", strip=True))
        if h1_txt:
            hints.append(f"Primary Heading: {h1_txt}")
    return "\n".join(hints)


async def _parse_with_gemini(
    cleaned_text: str,
    draft: ExtractedDraft,
    *,
    header_context: str = "",
) -> bool:
    """Priority C: Infer structured JobDetailsResponse fields using Gemini structured outputs."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        logger.warning(
            "GEMINI_API_KEY is not configured; skipping LLM fallback for %s",
            draft.source_url,
        )
        return False

    context_block = f"{header_context}\n\n" if header_context else ""
    prompt = (
        f"Source URL: {draft.source_url}\n"
        f"Platform: {draft.platform}\n\n"
        "Extract structured job posting fields from the following webpage text:\n"
        "---\n"
        f"{context_block}{cleaned_text[:30000]}\n"
        "---"
    )
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=JobDetailsResponse,
        temperature=0.1,
        system_instruction=(
            "You are an expert Online Recruitment Fraud (ORF) data extractor. "
            "Extract job details strictly from the provided webpage text. "
            "Never invent or guess missing values; use null for missing optional string fields. "
            "Set asks_for_money_or_deposit to true ONLY if the posting requests any "
            "registration fee, security deposit, training charge, equipment fee, or upfront "
            "payment from candidates (do not treat standard payroll direct deposit as a fee). "
            "Always leave mca_company_info and domain_info as null."
        ),
    )

    primary_model = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
    candidate_models = [primary_model]
    if primary_model != "gemini-3.5-flash-lite":
        candidate_models.append("gemini-3.5-flash-lite")

    response = None
    client = genai.Client(api_key=api_key)
    for idx, model_name in enumerate(candidate_models):
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            break
        except Exception as exc:
            err_str = str(exc)
            is_not_found = "404" in err_str or "NOT_FOUND" in err_str
            if is_not_found and idx + 1 < len(candidate_models):
                logger.warning(
                    "Model %s unavailable (%s); retrying with %s",
                    model_name,
                    err_str[:160],
                    candidate_models[idx + 1],
                )
                continue
            logger.error("Gemini structured extraction failed for %s: %s", draft.source_url, exc)
            return False

    if response is None:
        return False

    try:
        if isinstance(response.parsed, JobDetailsResponse):
            parsed = response.parsed
        elif isinstance(response.parsed, dict):
            parsed = JobDetailsResponse.model_validate(response.parsed)
        elif response.text:
            parsed = JobDetailsResponse.model_validate_json(response.text)
        else:
            logger.warning("Gemini returned an empty response for %s", draft.source_url)
            return False
    except Exception as exc:
        logger.error("Failed to validate Gemini structured output for %s: %s", draft.source_url, exc)
        return False

    draft.extraction_method = "llm_fallback"
    draft.company_name = clean_text(parsed.company_name) or draft.company_name
    draft.company_profile_url = clean_text(parsed.company_profile_url) or draft.company_profile_url
    draft.company_website = clean_text(parsed.company_website) or draft.company_website
    draft.platform_company_id = clean_text(parsed.platform_company_id) or draft.platform_company_id
    if parsed.platform_reviews_count is not None and draft.platform_reviews_count is None:
        draft.platform_reviews_count = parsed.platform_reviews_count
    draft.job_title = clean_text(parsed.job_title) or draft.job_title
    draft.job_location = clean_text(parsed.job_location) or draft.job_location
    draft.experience_range = clean_text(parsed.experience_range) or draft.experience_range
    draft.employment_type = clean_text(parsed.employment_type) or draft.employment_type
    draft.posted_date = clean_text(parsed.posted_date) or draft.posted_date
    draft.salary_mentioned = clean_text(parsed.salary_mentioned) or draft.salary_mentioned
    draft.asks_for_money_or_deposit = (
        draft.asks_for_money_or_deposit or bool(parsed.asks_for_money_or_deposit)
    )
    if parsed.contact_emails:
        draft.contact_emails.extend(parsed.contact_emails)
    if parsed.external_apply_links:
        draft.external_apply_links.extend(parsed.external_apply_links)

    llm_desc = (parsed.job_description or "").strip()
    draft.job_description = llm_desc if len(llm_desc) >= 40 else (draft.job_description or cleaned_text)
    return has_core_fields(draft)


# ---------------------------------------------------------------------------
# Stage 4: ORF Regex & Fraud Indicator Enrichment
# ---------------------------------------------------------------------------


def _format_contact_email(raw_email: str) -> Optional[str]:
    """Normalize an email address and flag free email providers for ORF scoring."""
    stripped = raw_email.strip().lower()
    if stripped.endswith("[free_provider]"):
        stripped = stripped[: -len("[free_provider]")].strip()
    if "@" not in stripped:
        return None
    local_part, domain = stripped.rsplit("@", 1)
    if not local_part or not domain or "." not in domain:
        return None
    if domain in IGNORED_EMAIL_DOMAINS:
        return None
    if any(domain == board or domain.endswith(f".{board}") for board in JOB_BOARD_HOSTS):
        return None
    if local_part in {"noreply", "no-reply", "donotreply", "do-not-reply"}:
        return None
    if stripped.endswith(ASSET_EXTENSIONS):
        return None
    if domain in FREE_EMAIL_PROVIDERS:
        return f"{stripped} [free_provider]"
    return stripped


def _extract_contact_emails(
    job_description: str,
    full_html: str,
    existing_emails: list[str],
) -> list[str]:
    """Extract and deduplicate contact emails from description text and HTML."""
    candidates: list[str] = list(existing_emails)
    candidates.extend(EMAIL_REGEX.findall(job_description))

    soup = BeautifulSoup(full_html, "lxml")
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0].strip()
            if addr:
                candidates.append(addr)

    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    visible_text = soup.get_text(" ", strip=True)
    candidates.extend(EMAIL_REGEX.findall(visible_text))

    seen_raw: set[str] = set()
    formatted_emails: list[str] = []
    for candidate in candidates:
        formatted = _format_contact_email(candidate)
        if not formatted:
            continue
        raw_key = formatted.split(" ", 1)[0]
        if raw_key not in seen_raw:
            seen_raw.add(raw_key)
            formatted_emails.append(formatted)
    return formatted_emails


def _unwrap_redirect_url(url: str) -> str:
    """Unwrap job board redirect wrappers using platform-specific query rules."""
    return unwrap_platform_redirect_url(url)


def _is_external_apply_candidate(
    url: str,
    *,
    source_host: str,
    from_description: bool,
    from_apply_cta: bool,
) -> bool:
    """Determine if a URL is a relevant off-platform or suspicious apply link."""
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        return False

    lowered = cleaned.lower()
    if any(lowered.split("?", 1)[0].endswith(ext) for ext in ASSET_EXTENSIONS):
        return False

    host = extract_host(cleaned)
    if not host:
        return False

    if any(pattern in lowered for pattern in SUSPICIOUS_EXTERNAL_HOSTS):
        return True

    if any(board in host for board in BOILERPLATE_HOSTS):
        return False

    # Ignore internal navigation/auth links on the originating job board.
    if source_host and (host == source_host or host.endswith(f".{source_host}")):
        return False
    if any(host == board or host.endswith(f".{board}") for board in JOB_BOARD_HOSTS):
        if any(auth in lowered for auth in ("/login", "/signup", "/uas/", "/company/", "/jobs/view/")):
            return False
        if not from_description:
            return False

    return from_description or from_apply_cta


def _extract_external_apply_links(
    job_description: str,
    description_html: str,
    full_html: str,
    source_url: str,
    existing_links: list[str],
    *,
    extra_cta_links: Sequence[str] = (),
) -> list[str]:
    """Extract off-platform apply links (Google Forms, WhatsApp, Telegram, external ATS)."""
    source_host = extract_host(source_url)
    candidates: list[tuple[str, bool, bool]] = []

    for link in existing_links:
        candidates.append((link, True, False))

    for match in URL_REGEX.findall(job_description):
        candidates.append((match.rstrip(".,;:)\"'>"), True, False))

    if description_html:
        desc_soup = BeautifulSoup(description_html, "lxml")
        for a_tag in desc_soup.find_all("a", href=True):
            abs_url = urljoin(source_url, a_tag["href"].strip())
            candidates.append((abs_url, True, False))

    full_soup = BeautifulSoup(full_html, "lxml")
    for a_tag in full_soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urljoin(source_url, href)
        lowered = abs_url.lower()
        is_suspicious = any(pattern in lowered for pattern in SUSPICIOUS_EXTERNAL_HOSTS)
        classes = " ".join(a_tag.get("class") or []).lower()
        tag_text = a_tag.get_text(" ", strip=True).lower()
        is_apply_cta = (
            "apply" in classes
            or "apply" in (a_tag.get("id") or "").lower()
            or ("apply" in tag_text and len(tag_text) <= 40)
        ) and not any(
            auth in lowered for auth in ("/login", "/signup", "cold-join", "session_redirect")
        )
        if is_suspicious or is_apply_cta:
            candidates.append((abs_url, False, is_apply_cta))

    for cta_link in extra_cta_links:
        candidates.append((cta_link, False, True))

    for tag in full_soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    visible_text = full_soup.get_text(" ", strip=True)
    for match in URL_REGEX.findall(visible_text):
        cleaned_url = match.rstrip(".,;:)\"'>")
        if any(pattern in cleaned_url.lower() for pattern in SUSPICIOUS_EXTERNAL_HOSTS):
            candidates.append((cleaned_url, True, False))

    seen: set[str] = set()
    results: list[str] = []
    for raw_url, from_desc, from_cta in candidates:
        unwrapped = _unwrap_redirect_url(raw_url).rstrip(".,;:)")
        if not _is_external_apply_candidate(
            unwrapped,
            source_host=source_host,
            from_description=from_desc,
            from_apply_cta=from_cta,
        ):
            continue
        if unwrapped not in seen:
            seen.add(unwrapped)
            results.append(unwrapped)
    return results


def _detect_money_or_deposit_request(text: str) -> bool:
    """Detect explicit upfront fee or deposit requests while ignoring negations/payroll."""
    if not text:
        return False
    for line in text.splitlines():
        if "direct deposit" in line.lower() and "security deposit" not in line.lower():
            continue
        if NEGATED_FEE_PATTERN.search(line):
            continue
        if any(pattern.search(line) for pattern in PAYMENT_REQUEST_PATTERNS):
            return True
    return False


# ---------------------------------------------------------------------------
# Stage 2 Orchestrator
# ---------------------------------------------------------------------------


async def parse_job_details(fetch_result: FetchResult) -> JobDetailsResponse:
    """Run Priority A/B/C extraction and regex enrichment to build JobDetailsResponse."""
    rules = get_platform_rules(fetch_result.platform)
    draft = ExtractedDraft(
        source_url=fetch_result.source_url,
        platform=fetch_result.platform,
    )

    priority_success = await asyncio.to_thread(rules.parse, fetch_result, draft)
    if not priority_success and rules.allow_json_ld_fallback and fetch_result.html:
        priority_success = await asyncio.to_thread(
            _parse_json_ld,
            fetch_result.html,
            draft,
        )

    cleaned_fallback_text = ""
    if not priority_success:
        cleaned_fallback_text = await asyncio.to_thread(
            _extract_clean_readable_text,
            fetch_result.html,
        )
        if not cleaned_fallback_text.strip() and not draft.job_description.strip():
            raise JobParsingError(
                "No readable job content could be extracted from the fetched page.",
                source_url=fetch_result.source_url,
            )

        header_context = await asyncio.to_thread(
            _extract_page_header_context,
            fetch_result.html,
        )
        llm_ok = await _parse_with_gemini(
            cleaned_fallback_text,
            draft,
            header_context=header_context,
        )
        if not draft.job_description.strip():
            draft.job_description = cleaned_fallback_text
        if draft.extraction_method == "unparsed":
            draft.extraction_method = "llm_fallback"
        draft.raw_extraction_success = llm_ok or has_core_fields(draft)
    else:
        draft.raw_extraction_success = True

    # Stage 4: Regex Enrichment (Always Run)
    enrichment_html = rules.select_enrichment_html(fetch_result, draft)
    extra_cta_links = rules.extract_extra_apply_links(
        enrichment_html,
        fetch_result.source_url,
    )
    draft.contact_emails = _extract_contact_emails(
        draft.job_description,
        enrichment_html,
        draft.contact_emails,
    )
    draft.external_apply_links = _extract_external_apply_links(
        draft.job_description,
        draft.description_html,
        enrichment_html,
        fetch_result.source_url,
        draft.external_apply_links,
        extra_cta_links=extra_cta_links,
    )
    draft.asks_for_money_or_deposit = (
        draft.asks_for_money_or_deposit
        or _detect_money_or_deposit_request(draft.job_description)
        or _detect_money_or_deposit_request(cleaned_fallback_text)
    )

    return JobDetailsResponse(
        source_url=draft.source_url,
        platform=draft.platform,
        extraction_method=draft.extraction_method,
        company_name=draft.company_name,
        company_profile_url=draft.company_profile_url,
        company_website=draft.company_website,
        platform_company_id=draft.platform_company_id,
        platform_reviews_count=draft.platform_reviews_count,
        job_title=draft.job_title,
        job_location=draft.job_location,
        experience_range=draft.experience_range,
        employment_type=draft.employment_type,
        posted_date=draft.posted_date,
        salary_mentioned=draft.salary_mentioned,
        contact_emails=draft.contact_emails,
        external_apply_links=draft.external_apply_links,
        asks_for_money_or_deposit=draft.asks_for_money_or_deposit,
        job_description=draft.job_description,
        raw_extraction_success=draft.raw_extraction_success,
    )
