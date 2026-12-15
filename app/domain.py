"""Stage 3B: RDAP domain registration & age enrichment via rdap.org.

Resolves the employer's corporate domain from extracted job metadata (website,
corporate email, external apply link, or direct company career site) while
ignoring job boards, third-party ATS portals, URL shorteners, and free email
providers, then fetches registration metadata from ``https://rdap.org/domain/<domain>``.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

import httpx

from app.parser import BOILERPLATE_HOSTS, FREE_EMAIL_PROVIDERS, SUSPICIOUS_EXTERNAL_HOSTS
from app.platforms import ALL_JOB_BOARD_HOSTS, ATS_CAREER_DOMAINS
from app.schemas import DomainInfo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

DEFAULT_RDAP_BASE_URL = "https://rdap.org/domain"
DEFAULT_RDAP_TIMEOUT_SECONDS = float(os.getenv("RDAP_TIMEOUT_SECONDS", "8"))

MULTI_PART_PUBLIC_SUFFIXES = frozenset(
    {
        "co.in",
        "org.in",
        "net.in",
        "ac.in",
        "gov.in",
        "edu.in",
        "res.in",
        "firm.in",
        "gen.in",
        "ind.in",
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "net.uk",
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "co.nz",
        "co.jp",
        "ne.jp",
        "or.jp",
        "com.sg",
        "com.my",
        "com.br",
        "com.mx",
        "co.za",
        "com.tr",
        "com.hk",
        "com.tw",
        "com.cn",
        "co.kr",
        "com.pk",
        "com.bd",
        "com.np",
    }
)

RESERVED_TLDS = frozenset({"local", "internal", "localhost", "test", "invalid", "example"})
RESERVED_DOMAINS = frozenset({"example.com", "example.org", "example.net"})

REDACTED_VALUES = frozenset(
    {
        "",
        "redacted for privacy",
        "data redacted",
        "not disclosed",
        "statutory masking enabled",
    }
)

SUSPICIOUS_HOST_NAMES = tuple(
    item.split("/", 1)[0].lower() for item in SUSPICIOUS_EXTERNAL_HOSTS
)

# Hosts whose domain patterns identify third-party job boards rather than employers.
BOARD_HOST_SUBSTRINGS = ("indeed.", "glassdoor.", "foundit.")


# ---------------------------------------------------------------------------
# Domain Extraction & Selection
# ---------------------------------------------------------------------------


def _normalize_hostname(url_or_host: Optional[str]) -> Optional[str]:
    """Extract lowercase hostname without port or trailing dot from URL or host."""
    if not url_or_host:
        return None
    raw = url_or_host.strip()
    if not raw:
        return None
    if "://" in raw:
        host = urlparse(raw).netloc
    else:
        host = raw.split("/", 1)[0]
    host = host.rsplit("@", 1)[-1].split(":", 1)[0].strip(".").lower()
    return host or None


def _is_ip_address(host: str) -> bool:
    """Return True if host is an IPv4 or IPv6 literal."""
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _is_reserved_host(host: str) -> bool:
    """Return True for localhost, raw IPs, or RFC-reserved/internal test domains."""
    if host == "localhost" or _is_ip_address(host):
        return True
    labels = [lbl for lbl in host.split(".") if lbl]
    if len(labels) < 2:
        return True
    if labels[-1] in RESERVED_TLDS:
        return True
    apex_two = ".".join(labels[-2:])
    return apex_two in RESERVED_DOMAINS


def extract_registrable_domain(url_or_host: Optional[str]) -> tuple[Optional[str], bool]:
    """Return ``(apex_domain, is_reserved)`` from a URL or hostname."""
    host = _normalize_hostname(url_or_host)
    if not host:
        return None, False
    if _is_reserved_host(host):
        return None, True

    labels = [lbl for lbl in host.split(".") if lbl]
    if len(labels) >= 3 and ".".join(labels[-2:]) in MULTI_PART_PUBLIC_SUFFIXES:
        return ".".join(labels[-3:]), False
    return ".".join(labels[-2:]), False


def _is_excluded_employer_host(host: str) -> bool:
    """Return True if host belongs to a job board, ATS portal, form host, or free mail."""
    if any(host == b or host.endswith(f".{b}") for b in ALL_JOB_BOARD_HOSTS):
        return True
    if any(marker in host for marker in BOARD_HOST_SUBSTRINGS):
        return True
    if any(ats in host for ats in ATS_CAREER_DOMAINS):
        return True
    if any(host == s or host.endswith(f".{s}") for s in SUSPICIOUS_HOST_NAMES):
        return True
    if any(host == b or host.endswith(f".{b}") for b in BOILERPLATE_HOSTS):
        return True
    if host in FREE_EMAIL_PROVIDERS:
        return True
    return False


def resolve_company_domain(
    *,
    company_website: Optional[str] = None,
    contact_emails: Sequence[str] = (),
    external_apply_links: Sequence[str] = (),
    source_url: Optional[str] = None,
    platform: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], bool]:
    """Select the employer's registrable domain and its source field.

    Returns ``(domain, domain_source, saw_reserved_only)``.
    """
    candidates: list[tuple[Optional[str], str]] = []

    if company_website:
        candidates.append((company_website, "company_website"))

    for raw_email in contact_emails:
        cleaned = raw_email.strip().lower()
        if "[free_provider]" in cleaned or "@" not in cleaned:
            continue
        email_domain = cleaned.split(" ", 1)[0].rsplit("@", 1)[-1]
        candidates.append((email_domain, "contact_email"))

    for link in external_apply_links:
        candidates.append((link, "external_apply_link"))

    if source_url and platform in {"company_career_page", "other"}:
        candidates.append((source_url, "source_url"))

    saw_reserved = False
    for candidate, source_label in candidates:
        host = _normalize_hostname(candidate)
        if not host:
            continue
        if _is_excluded_employer_host(host):
            continue
        apex, is_reserved = extract_registrable_domain(host)
        if is_reserved:
            saw_reserved = True
            continue
        if apex:
            return apex, source_label, False

    return None, None, saw_reserved


# ---------------------------------------------------------------------------
# RDAP Payload Parsing
# ---------------------------------------------------------------------------


def _parse_vcard(vcard_array: Any) -> dict[str, str]:
    """Extract normalized fn, org, email, and country from an RDAP jCard/vCard array."""
    result: dict[str, str] = {}
    if not isinstance(vcard_array, list) or len(vcard_array) < 2:
        return result
    props = vcard_array[1]
    if not isinstance(props, list):
        return result

    for entry in props:
        if not isinstance(entry, list) or len(entry) < 4:
            continue
        prop_name = str(entry[0] or "").strip().lower()
        params = entry[1] if isinstance(entry[1], dict) else {}
        value = entry[3]

        if prop_name in {"fn", "org", "email"} and isinstance(value, str):
            text = " ".join(value.split()).strip()
            if text and text.lower() not in REDACTED_VALUES and prop_name not in result:
                result[prop_name] = text
        elif prop_name == "adr":
            cc = str(params.get("cc") or "").strip()
            if not cc and isinstance(value, list) and value:
                last_item = value[-1]
                if isinstance(last_item, str):
                    cc = last_item.strip()
            if cc and cc.lower() not in REDACTED_VALUES and "country" not in result:
                result["country"] = cc

    return result


def _walk_entities(entities: Any) -> list[dict[str, Any]]:
    """Flatten top-level and nested RDAP entities in breadth/depth order."""
    flat: list[dict[str, Any]] = []
    if not isinstance(entities, list):
        return flat
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        flat.append(ent)
        nested = ent.get("entities")
        if isinstance(nested, list):
            flat.extend(_walk_entities(nested))
    return flat


def _extract_iana_id(entity: dict[str, Any]) -> Optional[str]:
    """Extract IANA Registrar ID from publicIds or numeric handle."""
    for pub_id in entity.get("publicIds") or []:
        if not isinstance(pub_id, dict):
            continue
        id_type = str(pub_id.get("type") or "").lower()
        identifier = str(pub_id.get("identifier") or "").strip()
        if "iana" in id_type and identifier:
            return identifier
    handle = str(entity.get("handle") or "").strip()
    return handle if handle.isdigit() else None


def _compute_domain_age_days(registration_date: Optional[str]) -> Optional[int]:
    """Compute non-negative age in days from an ISO-8601 RDAP event timestamp."""
    if not registration_date:
        return None
    try:
        normalized = registration_date.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).days
        return max(0, age)
    except Exception:
        return None


def parse_rdap_payload(
    payload: dict[str, Any],
    *,
    domain: str,
    domain_source: Optional[str],
    rdap_url: str,
) -> DomainInfo:
    """Convert an RDAP domain JSON object into a structured ``DomainInfo`` response."""
    registration_date: Optional[str] = None
    expiration_date: Optional[str] = None
    last_changed_date: Optional[str] = None

    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        action = str(event.get("eventAction") or "").strip().lower()
        event_date = str(event.get("eventDate") or "").strip() or None
        if not event_date:
            continue
        if action == "registration" and not registration_date:
            registration_date = event_date
        elif action == "expiration" and not expiration_date:
            expiration_date = event_date
        elif action in {"last changed", "last update"} and not last_changed_date:
            last_changed_date = event_date

    registrar_name: Optional[str] = None
    registrar_iana_id: Optional[str] = None
    registrant_org: Optional[str] = None
    registrant_country: Optional[str] = None
    abuse_email: Optional[str] = None

    for entity in _walk_entities(payload.get("entities")):
        roles = {str(r).strip().lower() for r in (entity.get("roles") or [])}
        vcard = _parse_vcard(entity.get("vcardArray"))

        if "registrar" in roles:
            if not registrar_name:
                registrar_name = vcard.get("fn") or vcard.get("org")
            if not registrar_iana_id:
                registrar_iana_id = _extract_iana_id(entity)

        if "abuse" in roles and not abuse_email and vcard.get("email"):
            abuse_email = vcard["email"]

        if "registrant" in roles:
            if not registrant_org:
                registrant_org = vcard.get("org") or vcard.get("fn")
            if not registrant_country:
                registrant_country = vcard.get("country")

    statuses = [
        str(s).strip()
        for s in (payload.get("status") or [])
        if s and str(s).strip()
    ]
    nameservers = [
        str(ns["ldhName"]).strip().lower()
        for ns in (payload.get("nameservers") or [])
        if isinstance(ns, dict) and ns.get("ldhName")
    ]
    secure_dns = payload.get("secureDNS")
    dnssec_signed = (
        bool(secure_dns.get("delegationSigned"))
        if isinstance(secure_dns, dict) and secure_dns.get("delegationSigned") is not None
        else None
    )

    return DomainInfo(
        found=True,
        lookup_status="found",
        domain=domain,
        domain_source=domain_source,
        rdap_url=rdap_url,
        ldh_name=str(payload.get("ldhName") or "").strip() or None,
        handle=str(payload.get("handle") or "").strip() or None,
        registration_date=registration_date,
        expiration_date=expiration_date,
        last_changed_date=last_changed_date,
        domain_age_days=_compute_domain_age_days(registration_date),
        registrar_name=registrar_name,
        registrar_iana_id=registrar_iana_id,
        registrant_organization=registrant_org,
        registrant_country=registrant_country,
        abuse_contact_email=abuse_email,
        status=list(dict.fromkeys(statuses)),
        nameservers=list(dict.fromkeys(nameservers)),
        dnssec_signed=dnssec_signed,
    )


# ---------------------------------------------------------------------------
# Public Async Lookup Entrypoint
# ---------------------------------------------------------------------------


async def lookup_domain_info(
    *,
    company_website: Optional[str] = None,
    contact_emails: Sequence[str] = (),
    external_apply_links: Sequence[str] = (),
    source_url: Optional[str] = None,
    platform: Optional[str] = None,
) -> DomainInfo:
    """Resolve the employer's domain and fetch registration metadata from rdap.org."""
    domain, domain_source, saw_reserved = resolve_company_domain(
        company_website=company_website,
        contact_emails=contact_emails,
        external_apply_links=external_apply_links,
        source_url=source_url,
        platform=platform,
    )
    if not domain:
        status = "skipped_reserved_domain" if saw_reserved else "skipped_no_domain"
        return DomainInfo(found=False, lookup_status=status)

    base_url = (os.getenv("RDAP_BASE_URL") or DEFAULT_RDAP_BASE_URL).strip().rstrip("/")
    timeout = float(os.getenv("RDAP_TIMEOUT_SECONDS", str(DEFAULT_RDAP_TIMEOUT_SECONDS)))
    rdap_url = f"{base_url}/{domain}"

    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=timeout,
            headers={"Accept": "application/rdap+json, application/json"},
        ) as client:
            resp = await client.get(rdap_url)
    except Exception as exc:
        logger.warning("RDAP lookup failed for %s: %s", domain, exc)
        return DomainInfo(
            found=False,
            lookup_status="error",
            domain=domain,
            domain_source=domain_source,
            rdap_url=rdap_url,
        )

    if resp.status_code == 404:
        return DomainInfo(
            found=False,
            lookup_status="not_found",
            domain=domain,
            domain_source=domain_source,
            rdap_url=rdap_url,
        )

    if resp.status_code != 200:
        logger.warning("RDAP returned HTTP %s for %s", resp.status_code, domain)
        return DomainInfo(
            found=False,
            lookup_status="error",
            domain=domain,
            domain_source=domain_source,
            rdap_url=rdap_url,
        )

    try:
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("RDAP response JSON is not an object")
    except Exception as exc:
        logger.warning("RDAP JSON decode failed for %s: %s", domain, exc)
        return DomainInfo(
            found=False,
            lookup_status="error",
            domain=domain,
            domain_source=domain_source,
            rdap_url=rdap_url,
        )

    return parse_rdap_payload(
        payload,
        domain=domain,
        domain_source=domain_source,
        rdap_url=rdap_url,
    )
