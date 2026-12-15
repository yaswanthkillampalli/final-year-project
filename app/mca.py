"""Stage 3: PostgreSQL MCA Master Data connection & fuzzy company name matcher.

Matches extracted employer names against the PostgreSQL ``companies`` table
while accounting for common hiring-platform alterations:
- Added/omitted/abbreviated legal suffixes (Pvt Ltd, Private Limited, LLP, OPC, Inc, Corp)
- Punctuation, spacing, and initial variations (S.K. vs SK, D&D vs D and D, CamelCase)
- Platform location/tag suffixes ("Acme Corp (Hyderabad)", "Acme - Hiring Partner")
- Shortened brand names ("Zoho" -> "ZOHO CORPORATION PRIVATE LIMITED")
- Minor spelling differences ("Tammanna Marbles" -> "TAMMANA MARBLES PRIVATE LIMITED")

Uses standard B-tree lookups and bounded range scans on ``companies.name_norm``
so queries stay fast on multi-million-row tables, with optional ``pg_trgm`` support
when a trigram index exists in PostgreSQL.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Optional

from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.schemas import MCACompanyInfo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_CIN_RE = re.compile(r"^[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_TRAILING_BRACKETS_RE = re.compile(r"\s*[\(\[][^\)\]]{1,80}[\)\]]\s*$")
_TRAILING_SEP_TAG_RE = re.compile(r"\s+(?:-|\||—|–|@)\s+.*$")
_PARENTHETICAL_LEGAL_RE = re.compile(
    r"\(\s*(?:p|i|ind\.?|opc|india)\s*\)",
    re.IGNORECASE,
)

_PLACEHOLDER_PASSWORDS = frozenset({"", "your_postgres_password_here"})
_PLACEHOLDER_URLS = frozenset(
    {
        "",
        "your_postgres_url_here",
        "postgresql://common:password@localhost:5432/mca_master_data",
    }
)

# Exact token set stripped when companies.name_norm was built in MCA master data.
MCA_STRIPPED_TOKENS = frozenset(
    {"private", "pvt", "limited", "ltd", "llp", "opc", "india"}
)

# Additional trailing/legal tokens stripped only in secondary search variants.
EXTRA_TRAILING_LEGAL_TOKENS = frozenset(
    {"p", "i", "ind", "inc", "incorporated", "corp", "corporation", "co", "llc", "plc", "gmbh"}
)

LEADING_NOISE_PREFIXES = ("m/s ", "m/s. ", "ms ", "the ")

# Common 2-3 letter words that must NOT be expanded into spaced initials ("it" != "i t").
COMMON_SHORT_WORDS = frozenset(
    {
        "ai", "an", "as", "at", "be", "bi", "by", "co", "do", "go", "hr", "id",
        "in", "io", "is", "it", "ml", "my", "no", "of", "on", "or", "pr", "qa",
        "so", "to", "ui", "uk", "up", "us", "ux", "we", "and", "app", "bio",
        "biz", "box", "bus", "car", "day", "dev", "eco", "edu", "end", "fin",
        "fit", "for", "fun", "gen", "hub", "inc", "ind", "inf", "inn", "lab",
        "law", "ltd", "max", "med", "net", "new", "one", "ops", "pay", "pro",
        "pvt", "red", "sun", "sys", "tax", "tea", "the", "top", "web", "zen",
    }
)

SINGULAR_PLURAL_MAP = {
    "technologies": "technology",
    "technology": "technologies",
    "solutions": "solution",
    "solution": "solutions",
    "services": "service",
    "service": "services",
    "industries": "industry",
    "industry": "industries",
    "enterprises": "enterprise",
    "enterprise": "enterprises",
    "systems": "system",
    "system": "systems",
    "marbles": "marble",
    "marble": "marbles",
    "consultants": "consultant",
    "consultant": "consultants",
    "associates": "associate",
    "associate": "associates",
}

# Core corporate descriptor suffixes allowed when matching shortened brand prefixes
# (e.g. "Zoho" -> "ZOHO CORPORATION PRIVATE LIMITED", "Creative Hands HR" -> "... CONSULTANCY").
CORPORATE_DESCRIPTOR_TOKENS = frozenset(
    {
        "corporation",
        "corp",
        "company",
        "consultancy",
        "consulting",
        "technologies",
        "technology",
        "solutions",
        "solution",
        "services",
        "service",
        "industries",
        "industry",
        "enterprises",
        "enterprise",
        "systems",
        "system",
        "software",
        "labs",
        "infotech",
        "group",
        "holdings",
        "ventures",
        "global",
        "lt",
        "d",
    }
)

# High-frequency generic first words where a bare 5-6 char prefix scan would be too broad.
GENERIC_FIRST_WORDS = frozenset(
    {
        "global", "smart", "shree", "shri", "royal", "alpha", "prime", "first",
        "super", "united", "metro", "eagle", "green", "power", "excel", "techno",
        "cyber", "micro", "multi", "inter", "trans", "asian", "bharat", "hindustan",
        "national", "indian", "modern", "apex", "sun", "star", "golden", "silver",
        "sri", "sai", "new", "bright", "future", "digital", "creative", "sunrise",
    }
)

NON_COMPANY_PLACEHOLDERS = frozenset(
    {
        "confidential",
        "anonymous",
        "undisclosed",
        "not disclosed",
        "client",
        "hiring partner",
        "direct company",
        "self employed",
        "freelance",
        "freelancer",
        "recruiter",
        "unknown",
        "na",
        "n a",
        "none",
        "null",
        "company",
        "startup",
        "mnc",
    }
)

INACTIVE_STATUS_MARKERS = (
    "strike off",
    "dissolved",
    "liquidated",
    "amalgamated",
    "converted",
    "dormant",
    "inactive",
)

DEFAULT_MIN_MATCH_SCORE = 0.78
MAX_PREFIX_CANDIDATES = 150


@dataclass(frozen=True)
class MCADatabaseConfig:
    """PostgreSQL connection and search configuration loaded from environment."""

    conninfo: str
    table_name: str
    connect_timeout: int
    min_match_score: float
    configured: bool

    @property
    def signature(self) -> tuple[str, str, int]:
        return (self.conninfo, self.table_name, self.connect_timeout)


def load_mca_config() -> MCADatabaseConfig:
    """Read PostgreSQL MCA connection settings from environment variables."""
    table_name = (os.getenv("MCA_DB_TABLE") or "companies").strip() or "companies"
    connect_timeout = max(1, int(float(os.getenv("MCA_DB_CONNECT_TIMEOUT", "5"))))
    min_match_score = float(
        os.getenv("MCA_DB_MIN_MATCH_SCORE", str(DEFAULT_MIN_MATCH_SCORE))
    )

    db_url = (os.getenv("MCA_DATABASE_URL") or "").strip()
    if db_url and db_url not in _PLACEHOLDER_URLS:
        return MCADatabaseConfig(
            conninfo=db_url,
            table_name=table_name,
            connect_timeout=connect_timeout,
            min_match_score=min_match_score,
            configured=True,
        )

    host = (os.getenv("MCA_DB_HOST") or "localhost").strip()
    port = (os.getenv("MCA_DB_PORT") or "5432").strip()
    dbname = (os.getenv("MCA_DB_NAME") or "mca_master_data").strip()
    user = (os.getenv("MCA_DB_USER") or "common").strip()
    password = (os.getenv("MCA_DB_PASSWORD") or "").strip()
    sslmode = (os.getenv("MCA_DB_SSLMODE") or "").strip()

    configured = bool(
        host
        and dbname
        and user
        and password
        and password not in _PLACEHOLDER_PASSWORDS
    )
    if not configured:
        return MCADatabaseConfig(
            conninfo="",
            table_name=table_name,
            connect_timeout=connect_timeout,
            min_match_score=min_match_score,
            configured=False,
        )

    conn_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": user,
        "password": password,
        "connect_timeout": connect_timeout,
    }
    if sslmode:
        conn_kwargs["sslmode"] = sslmode

    return MCADatabaseConfig(
        conninfo=make_conninfo(**conn_kwargs),
        table_name=table_name,
        connect_timeout=connect_timeout,
        min_match_score=min_match_score,
        configured=True,
    )


def is_mca_db_configured() -> bool:
    """Return True if PostgreSQL MCA credentials are configured in the environment."""
    return load_mca_config().configured


# ---------------------------------------------------------------------------
# Company Name Normalization & Variant Generation
# ---------------------------------------------------------------------------


def _ascii_fold(value: str) -> str:
    """Convert accented/Unicode characters to clean ASCII equivalents."""
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")


def normalize_company_name(name: str) -> str:
    """Normalize an employer name using the exact rules of MCA's ``name_norm`` column."""
    if not name:
        return ""
    folded = _ascii_fold(name).lower()
    alnum_spaced = _NON_ALNUM_RE.sub(" ", folded)
    tokens = [tok for tok in alnum_spaced.split() if tok not in MCA_STRIPPED_TOKENS]
    return " ".join(tokens)


def _strip_platform_suffixes(raw_name: str) -> str:
    """Remove trailing location/tag annotations often appended by hiring platforms."""
    cleaned = raw_name.strip()
    # Peel trailing bracketed blocks like "(Hyderabad)" or "[India]" while preserving base.
    while True:
        candidate = _TRAILING_BRACKETS_RE.sub("", cleaned).strip()
        if candidate and candidate != cleaned and len(normalize_company_name(candidate)) >= 2:
            cleaned = candidate
        else:
            break
    # Peel trailing " - Bengaluru", " | Hiring Partner", etc.
    sep_candidate = _TRAILING_SEP_TAG_RE.sub("", cleaned).strip()
    if sep_candidate and len(normalize_company_name(sep_candidate)) >= 2:
        cleaned = sep_candidate
    return cleaned


def _strip_leading_prefixes(text: str) -> str:
    """Remove leading business salutations/articles like 'M/s ' or 'The '."""
    lowered = text.strip()
    for prefix in LEADING_NOISE_PREFIXES:
        if lowered.lower().startswith(prefix):
            trimmed = lowered[len(prefix) :].strip()
            if len(normalize_company_name(trimmed)) >= 2:
                return trimmed
    return lowered


def _strip_trailing_legal_tokens(norm_name: str) -> str:
    """Strip secondary legal tokens (Corp, Inc, Co, trailing P/I/Lt D) from normalized text."""
    tokens = norm_name.split()
    if len(tokens) >= 3 and tokens[-2:] == ["lt", "d"]:
        tokens = tokens[:-2]
    while len(tokens) > 1 and tokens[-1] in EXTRA_TRAILING_LEGAL_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def _merge_single_letter_runs(norm_name: str) -> str:
    """Merge consecutive single-letter tokens ('s k granite' -> 'sk granite')."""
    tokens = norm_name.split()
    merged: list[str] = []
    idx = 0
    while idx < len(tokens):
        if len(tokens[idx]) == 1 and tokens[idx].isalpha():
            run = [tokens[idx]]
            while idx + 1 < len(tokens) and len(tokens[idx + 1]) == 1 and tokens[idx + 1].isalpha():
                idx += 1
                run.append(tokens[idx])
            merged.append("".join(run))
        else:
            merged.append(tokens[idx])
        idx += 1
    return " ".join(merged)


def _split_leading_acronym(raw_text: str, norm_name: str) -> Optional[str]:
    """Split a leading 2-3 char uppercase acronym ('SK Granite' -> 's k granite')."""
    raw_words = re.findall(r"[A-Za-z0-9]+", _ascii_fold(raw_text))
    norm_tokens = norm_name.split()
    if not raw_words or len(norm_tokens) < 2:
        return None
    first_raw = raw_words[0]
    first_norm = norm_tokens[0]
    if (
        2 <= len(first_raw) <= 3
        and first_raw.isalpha()
        and first_raw.isupper()
        and first_norm == first_raw.lower()
        and first_norm not in COMMON_SHORT_WORDS
    ):
        split_first = " ".join(first_norm)
        return f"{split_first} {' '.join(norm_tokens[1:])}"
    return None


def _swap_singular_plural(norm_name: str) -> Optional[str]:
    """Produce a variant flipping common singular/plural corporate nouns."""
    tokens = norm_name.split()
    changed = False
    swapped: list[str] = []
    for tok in tokens:
        alt = SINGULAR_PLURAL_MAP.get(tok)
        if alt:
            swapped.append(alt)
            changed = True
        else:
            swapped.append(tok)
    return " ".join(swapped) if changed else None


def build_search_variants(raw_name: str) -> list[tuple[str, str, float]]:
    """Build ranked ``(normalized_variant, match_type, base_weight)`` candidates."""
    cleaned = _ascii_fold(raw_name or "").strip()
    if not cleaned:
        return []

    variants: dict[str, tuple[str, float]] = {}

    def _add(text: Optional[str], match_type: str, weight: float) -> None:
        if not text:
            return
        norm = text.strip()
        if len(norm) < 2:
            return
        existing = variants.get(norm)
        if existing is None or weight > existing[1]:
            variants[norm] = (match_type, weight)

    primary = normalize_company_name(cleaned)
    _add(primary, "exact_normalized", 1.00)

    def _add_stripped_forms(raw_candidate: str, weight: float) -> None:
        no_paren = _PARENTHETICAL_LEGAL_RE.sub(" ", raw_candidate)
        norm = normalize_company_name(no_paren)
        _add(norm, "exact_variant", weight)
        _add(_strip_trailing_legal_tokens(norm), "exact_variant", round(weight - 0.01, 2))

    # Remove parenthetical (P), (I), (Ind.), (OPC), (India) before normalizing.
    _add_stripped_forms(cleaned, 0.97)
    _add(_strip_trailing_legal_tokens(primary), "exact_variant", 0.96)

    # Strip platform location/tag suffixes and leading prefixes ("M/s ", "The ").
    base_raw = _strip_platform_suffixes(cleaned)
    base_no_prefix = _strip_leading_prefixes(base_raw)
    _add_stripped_forms(base_raw, 0.95)
    _add_stripped_forms(base_no_prefix, 0.95)

    # CamelCase splitting ("EntroLabs" -> "entro labs")
    camel_split = _CAMEL_SPLIT_RE.sub(r"\1 \2", base_no_prefix)
    _add_stripped_forms(camel_split, 0.94)

    # "&" -> "and" expansion (platforms often write "&" where MCA spelled "AND")
    for raw_candidate, weight in ((cleaned, 0.96), (base_no_prefix, 0.95)):
        if "&" in raw_candidate:
            _add_stripped_forms(raw_candidate.replace("&", " and "), weight)

    # Initials and conjunction variants across primary/base forms
    seed_norms = list(variants.keys())
    for norm in seed_norms:
        # "&" became space in MCA name_norm, whereas platforms often spell out "and".
        tokens = norm.split()
        if "and" in tokens and len(tokens) >= 3:
            without_and = " ".join(tok for tok in tokens if tok != "and")
            _add(without_and, "exact_variant", 0.95)

        merged_initials = _merge_single_letter_runs(norm)
        if merged_initials != norm:
            _add(merged_initials, "exact_variant", 0.95)

        swapped = _swap_singular_plural(norm)
        if swapped:
            _add(swapped, "exact_variant", 0.95)

    split_acronym = _split_leading_acronym(base_no_prefix, normalize_company_name(base_no_prefix))
    _add(split_acronym, "exact_variant", 0.94)

    return sorted(
        ((norm, m_type, weight) for norm, (m_type, weight) in variants.items()),
        key=lambda item: (-item[2], item[0]),
    )


# ---------------------------------------------------------------------------
# Candidate Scoring & Ranking
# ---------------------------------------------------------------------------


def _next_prefix(prefix: str) -> Optional[str]:
    """Compute a collation-safe strict upper bound for B-tree range prefix queries."""
    chars = list(prefix.rstrip())
    while chars:
        ch = chars.pop()
        if "0" <= ch < "9":
            chars.append(chr(ord(ch) + 1))
            return "".join(chars)
        if ch == "9":
            chars.append("a")
            return "".join(chars)
        if "a" <= ch < "z":
            chars.append(chr(ord(ch) + 1))
            return "".join(chars)
        # ch == "z" or separator: carry left by popping
    return None


def _build_prefix_queries(raw_name: str, variants: list[tuple[str, str, float]]) -> list[tuple[str, Optional[str]]]:
    """Build up to 3 selective B-tree prefix ranges ``(lower, upper)`` for Tier 2 search."""
    if not variants:
        return []

    seen: set[str] = set()
    ranges: list[tuple[str, Optional[str]]] = []

    def _push(prefix: str) -> None:
        cleaned = " ".join(prefix.split()).strip()
        if len(cleaned) < 4 or cleaned in seen:
            return
        seen.add(cleaned)
        ranges.append((cleaned, _next_prefix(cleaned)))

    base_stripped = normalize_company_name(_strip_leading_prefixes(_strip_platform_suffixes(raw_name)))
    primary = variants[0][0]
    lead = base_stripped or primary

    # 1. Full normalized prefix (catches "Zoho" -> "zoho corporation",
    #    "Creative Hands HR" -> "creative hands hr consultancy",
    #    "Jainsons Marble Allied Products" -> "... lt d").
    _push(lead)
    if primary != lead:
        _push(primary)

    tokens = lead.split()
    # 2. First word + 3-char prefix of second word (catches typos in 2nd+ word).
    if len(tokens) >= 2 and len(tokens[0]) >= 3 and len(tokens[1]) >= 3:
        _push(f"{tokens[0]} {tokens[1][:3]}")

    # 3. Stem of first long word (catches typos after char 5/6 in first word).
    if tokens and len(tokens[0]) >= 5 and tokens[0] not in GENERIC_FIRST_WORDS:
        stem_len = 6 if len(tokens[0]) >= 6 else 5
        _push(tokens[0][:stem_len])

    # 4. Merged-initials prefix when different ("s k granite" -> "sk granite").
    merged = _merge_single_letter_runs(lead)
    if merged != lead:
        _push(merged)

    return ranges[:4]


def _score_variant_pair(
    variant_norm: str,
    base_weight: float,
    variant_match_type: str,
    cand_norm: str,
) -> tuple[float, str]:
    """Compute similarity score and match_type between one query variant and candidate."""
    if not cand_norm:
        return 0.0, "none"

    if cand_norm == variant_norm:
        return base_weight, variant_match_type

    # Prefix expansion: candidate starts with full query followed by extra words.
    if cand_norm.startswith(f"{variant_norm} "):
        remainder = cand_norm[len(variant_norm) + 1 :].split()
        if remainder and all(tok in CORPORATE_DESCRIPTOR_TOKENS for tok in remainder):
            return round(min(0.92, base_weight - 0.08), 4), "prefix_descriptor"

    q_tokens = variant_norm.split()
    c_tokens = cand_norm.split()
    if not q_tokens or not c_tokens:
        return 0.0, "none"

    seq_ratio = SequenceMatcher(None, variant_norm, cand_norm).ratio()

    # Guard single-token queries from matching unrelated multi-word companies.
    if len(q_tokens) == 1:
        if len(c_tokens) == 1 and seq_ratio >= 0.84:
            return round(seq_ratio * base_weight * 0.96, 4), "fuzzy"
        return 0.0, "none"

    # Multi-token fuzzy matching: prevent dropped query words (e.g. "Creative Hands HR" -> "Creative Hands")
    # while allowing spelling typos when token structure aligns.
    if len(q_tokens) == len(c_tokens):
        pair_sims = [
            SequenceMatcher(None, qt, ct).ratio() for qt, ct in zip(q_tokens, c_tokens)
        ]
        mean_token_sim = sum(pair_sims) / len(pair_sims)
        if min(pair_sims) >= 0.65 and mean_token_sim >= 0.80 and seq_ratio >= 0.80:
            blended = (0.65 * seq_ratio) + (0.35 * mean_token_sim)
            return round(min(0.95, blended * base_weight), 4), "fuzzy"
        return 0.0, "none"

    if len(c_tokens) == len(q_tokens) + 1:
        q_set = set(q_tokens)
        c_set = set(c_tokens)
        overlap = len(q_set & c_set)
        token_coverage = overlap / len(c_tokens)
        first_sim = SequenceMatcher(None, q_tokens[0], c_tokens[0]).ratio()
        if first_sim >= 0.82 and overlap >= len(q_tokens) - 1 and seq_ratio >= 0.84:
            blended = (0.65 * seq_ratio) + (0.35 * token_coverage)
            if blended >= 0.78:
                return round(min(0.90, blended * base_weight), 4), "fuzzy"

    return 0.0, "none"


def score_candidate(
    variants: list[tuple[str, str, float]],
    candidate_row: dict[str, Any],
) -> tuple[float, str]:
    """Score one MCA database row across all generated query variants."""
    cand_norm = (candidate_row.get("name_norm") or "").strip() or normalize_company_name(
        str(candidate_row.get("companyname") or "")
    )
    if not cand_norm:
        return 0.0, "none"

    best_score = 0.0
    best_type = "none"
    for variant_norm, variant_type, weight in variants:
        score, match_type = _score_variant_pair(variant_norm, weight, variant_type, cand_norm)
        if score > best_score:
            best_score = score
            best_type = match_type
    return best_score, best_type


def _candidate_rank_key(
    row: dict[str, Any],
    score: float,
    *,
    job_location: Optional[str],
) -> tuple[float, int, int, int, float]:
    """Tie-breaker prioritizing score, Active status, state match, and paid-up capital."""
    status = str(row.get("companystatus") or "").strip().lower()
    is_active = 1 if "active" in status and "inactive" not in status else 0
    not_struck = 0 if any(marker in status for marker in INACTIVE_STATUS_MARKERS) else 1

    state_code = str(row.get("companystatecode") or "").strip().lower()
    loc_match = 1 if (state_code and job_location and state_code in job_location.lower()) else 0

    paidup = row.get("paidup_num")
    try:
        paidup_val = float(paidup) if paidup is not None else 0.0
    except (TypeError, ValueError):
        paidup_val = 0.0

    # Round score to 2 decimals so Active companies win ties among equivalent matches.
    return (round(score, 2), is_active, not_struck, loc_match, paidup_val)


def select_best_mca_match(
    raw_query: str,
    candidates: list[dict[str, Any]],
    *,
    job_location: Optional[str] = None,
    min_score: float = DEFAULT_MIN_MATCH_SCORE,
) -> Optional[tuple[dict[str, Any], float, str]]:
    """Evaluate candidate rows and return ``(best_row, score, match_type)`` or ``None``."""
    variants = build_search_variants(raw_query)
    if not variants or not candidates:
        return None

    best_entry: Optional[tuple[dict[str, Any], float, str]] = None
    best_key: Optional[tuple[float, int, int, int, float]] = None

    for row in candidates:
        score, match_type = score_candidate(variants, row)
        if score < min_score:
            continue
        rank_key = _candidate_rank_key(row, score, job_location=job_location)
        if best_key is None or rank_key > best_key:
            best_key = rank_key
            best_entry = (row, round(score, 4), match_type)

    return best_entry


# ---------------------------------------------------------------------------
# PostgreSQL Pool & Queries
# ---------------------------------------------------------------------------

_pool_lock = threading.Lock()
_pool: Optional[ConnectionPool] = None
_pool_signature: Optional[tuple[str, str, int]] = None
_has_trgm_index_cache: Optional[bool] = None


def _qualified_table_identifier(table_name: str) -> sql.Composed:
    """Safely quote a schema-qualified or bare PostgreSQL table identifier."""
    if not _TABLE_NAME_RE.match(table_name):
        raise ValueError(f"Invalid MCA_DB_TABLE identifier: {table_name!r}")
    parts = table_name.split(".")
    return sql.SQL(".").join(sql.Identifier(part) for part in parts)


def _split_schema_and_table(table_name: str) -> tuple[Optional[str], str]:
    """Return ``(schema_or_none, table)`` from a validated table string."""
    if "." in table_name:
        schema, table = table_name.split(".", 1)
        return schema, table
    return None, table_name


def _select_columns_sql(table_ident: sql.Composed) -> sql.Composed:
    """Build the common SELECT projection matching the MCA ``companies`` schema."""
    return sql.SQL(
        """
        SELECT
            cin,
            companyname,
            companyroccode,
            companycategory,
            companysubcategory,
            companyclass,
            authorizedcapital,
            paidupcapital,
            companyregistrationdate_date,
            registered_office_address,
            listingstatus,
            companystatus,
            companystatecode,
            "companyindian/foreign company" AS company_origin,
            nic_code,
            companyindustrialclassification,
            name_norm,
            reg_date,
            paidup_num
        FROM {table}
        """
    ).format(table=table_ident)


def _get_or_create_pool(config: MCADatabaseConfig) -> ConnectionPool:
    """Return an active psycopg ConnectionPool matching the current config."""
    global _pool, _pool_signature, _has_trgm_index_cache
    with _pool_lock:
        if _pool is not None and _pool_signature != config.signature:
            try:
                _pool.close()
            except Exception:
                pass
            _pool = None
            _has_trgm_index_cache = None

        if _pool is None:
            _pool = ConnectionPool(
                conninfo=config.conninfo,
                min_size=1,
                max_size=5,
                open=True,
                timeout=float(config.connect_timeout),
                check=ConnectionPool.check_connection,
                kwargs={"row_factory": dict_row, "autocommit": True},
            )
            _pool_signature = config.signature
            _has_trgm_index_cache = None
        return _pool


def _detect_trgm_index(conn: Any, table_name: str) -> bool:
    """Check once whether PostgreSQL has a pg_trgm GIN/GiST index on the companies table."""
    global _has_trgm_index_cache
    if _has_trgm_index_cache is not None:
        return _has_trgm_index_cache

    schema, table = _split_schema_and_table(table_name)
    try:
        with conn.cursor() as cur:
            if schema:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_indexes
                        WHERE schemaname = %s
                          AND tablename = %s
                          AND (indexdef ILIKE '%%gin_trgm_ops%%' OR indexdef ILIKE '%%gist_trgm_ops%%')
                    ) AS has_trgm
                    """,
                    (schema, table),
                )
            else:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_indexes
                        WHERE schemaname = current_schema()
                          AND tablename = %s
                          AND (indexdef ILIKE '%%gin_trgm_ops%%' OR indexdef ILIKE '%%gist_trgm_ops%%')
                    ) AS has_trgm
                    """,
                    (table,),
                )
            row = cur.fetchone()
            _has_trgm_index_cache = bool(row and row.get("has_trgm"))
    except Exception as exc:
        logger.debug("pg_trgm index detection skipped: %s", exc)
        _has_trgm_index_cache = False
    return _has_trgm_index_cache


def _fetch_candidates_sync(
    config: MCADatabaseConfig,
    raw_name: str,
    variants: list[tuple[str, str, float]],
    *,
    job_location: Optional[str],
) -> Optional[tuple[dict[str, Any], float, str]]:
    """Run tiered PostgreSQL lookup synchronously inside a worker thread."""
    pool = _get_or_create_pool(config)
    table_ident = _qualified_table_identifier(config.table_name)
    select_base = _select_columns_sql(table_ident)

    variant_strings = [v[0] for v in variants]
    seen_cins: set[str] = set()
    candidates: list[dict[str, Any]] = []

    def _extend_unique(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            cin = str(row.get("cin") or "")
            key = cin or str(row.get("companyname") or "")
            if key and key not in seen_cins:
                seen_cins.add(key)
                candidates.append(row)

    with pool.connection() as conn:
        with conn.cursor() as cur:
            # Tier 0: Direct 21-char CIN match if caller supplied a CIN.
            cin_candidate = raw_name.strip().upper()
            if _CIN_RE.match(cin_candidate):
                cur.execute(
                    sql.SQL("{select_base} WHERE cin = %s LIMIT 5").format(select_base=select_base),
                    (cin_candidate,),
                )
                cin_rows = cur.fetchall()
                if cin_rows:
                    return cin_rows[0], 1.0, "cin_exact"

            # Tier 1: Exact B-tree match across all normalized variants.
            if variant_strings:
                cur.execute(
                    sql.SQL("{select_base} WHERE name_norm = ANY(%s) LIMIT 50").format(
                        select_base=select_base
                    ),
                    (variant_strings,),
                )
                _extend_unique(cur.fetchall())

            best = select_best_mca_match(
                raw_name,
                candidates,
                job_location=job_location,
                min_score=config.min_match_score,
            )
            if best and best[1] >= 0.93:
                return best

            # Tier 2: Bounded B-tree range scans on name_norm for prefixes & minor typos.
            for lower, upper in _build_prefix_queries(raw_name, variants):
                if upper is not None:
                    cur.execute(
                        sql.SQL(
                            "{select_base} WHERE name_norm >= %s AND name_norm < %s LIMIT %s"
                        ).format(select_base=select_base),
                        (lower, upper, MAX_PREFIX_CANDIDATES),
                    )
                else:
                    cur.execute(
                        sql.SQL("{select_base} WHERE name_norm >= %s LIMIT %s").format(
                            select_base=select_base
                        ),
                        (lower, MAX_PREFIX_CANDIDATES),
                    )
                _extend_unique(cur.fetchall())
                best = select_best_mca_match(
                    raw_name,
                    candidates,
                    job_location=job_location,
                    min_score=config.min_match_score,
                )
                if best and best[1] >= 0.90:
                    return best

            # Tier 3: Optional pg_trgm similarity search (only if trigram index is present).
            if best is None and variants and _detect_trgm_index(conn, config.table_name):
                primary_norm = variants[0][0]
                cur.execute(
                    sql.SQL(
                        "{select_base} WHERE name_norm %% %s "
                        "ORDER BY similarity(name_norm, %s) DESC LIMIT 25"
                    ).format(select_base=select_base),
                    (primary_norm, primary_norm),
                )
                trgm_rows = cur.fetchall()
                _extend_unique(trgm_rows)
                best = select_best_mca_match(
                    raw_name,
                    candidates,
                    job_location=job_location,
                    min_score=config.min_match_score,
                )
                if best and best[2] == "fuzzy":
                    best = (best[0], best[1], "trigram")

    return best


def _clean_opt_str(value: Any) -> Optional[str]:
    """Convert non-empty values to stripped string, otherwise None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _row_to_mca_info(
    row: dict[str, Any],
    *,
    searched_name: str,
    normalized_query: str,
    match_score: float,
    match_type: str,
) -> MCACompanyInfo:
    """Map a PostgreSQL ``companies`` row dict into ``MCACompanyInfo``."""
    paidup_num_raw = row.get("paidup_num")
    try:
        paidup_num = float(paidup_num_raw) if paidup_num_raw is not None else None
    except (TypeError, ValueError):
        paidup_num = None

    reg_date = _clean_opt_str(row.get("companyregistrationdate_date")) or _clean_opt_str(
        row.get("reg_date")
    )

    return MCACompanyInfo(
        matched=True,
        lookup_status="matched",
        match_type=match_type,
        match_score=match_score,
        searched_company_name=searched_name,
        normalized_query=normalized_query,
        cin=_clean_opt_str(row.get("cin")),
        company_name=_clean_opt_str(row.get("companyname")),
        company_roc_code=_clean_opt_str(row.get("companyroccode")),
        company_category=_clean_opt_str(row.get("companycategory")),
        company_subcategory=_clean_opt_str(row.get("companysubcategory")),
        company_class=_clean_opt_str(row.get("companyclass")),
        authorized_capital=_clean_opt_str(row.get("authorizedcapital")),
        paid_up_capital=_clean_opt_str(row.get("paidupcapital")),
        paid_up_capital_num=paidup_num,
        registration_date=reg_date,
        registered_office_address=_clean_opt_str(row.get("registered_office_address")),
        listing_status=_clean_opt_str(row.get("listingstatus")),
        company_status=_clean_opt_str(row.get("companystatus")),
        company_state_code=_clean_opt_str(row.get("companystatecode")),
        company_origin=_clean_opt_str(
            row.get("company_origin") or row.get("companyindian/foreign company")
        ),
        nic_code=_clean_opt_str(row.get("nic_code")),
        industrial_classification=_clean_opt_str(row.get("companyindustrialclassification")),
        name_norm=_clean_opt_str(row.get("name_norm")),
    )


def _init_pool_sync() -> bool:
    """Initialize pool and verify connectivity synchronously."""
    config = load_mca_config()
    if not config.configured:
        return False
    pool = _get_or_create_pool(config)
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    return True


def _close_pool_sync() -> None:
    """Close the active PostgreSQL connection pool if open."""
    global _pool, _pool_signature, _has_trgm_index_cache
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.close()
            finally:
                _pool = None
                _pool_signature = None
                _has_trgm_index_cache = None


async def init_mca_pool() -> bool:
    """Open and verify the PostgreSQL connection pool during application startup."""
    config = load_mca_config()
    if not config.configured:
        logger.info("MCA PostgreSQL database not configured; skipping startup connection.")
        return False
    try:
        ok = await asyncio.to_thread(_init_pool_sync)
        if ok:
            logger.info("Connected to MCA PostgreSQL database (%s).", config.table_name)
        return ok
    except Exception as exc:
        logger.warning("Could not connect to MCA PostgreSQL database at startup: %s", exc)
        return False


async def close_mca_pool() -> None:
    """Close the PostgreSQL connection pool during application shutdown."""
    await asyncio.to_thread(_close_pool_sync)


async def check_mca_db_health() -> tuple[bool, bool]:
    """Return ``(configured, connected)`` for the health check endpoint."""
    config = load_mca_config()
    if not config.configured:
        return False, False
    try:
        connected = await asyncio.to_thread(_init_pool_sync)
        return True, connected
    except Exception as exc:
        logger.warning("MCA PostgreSQL health check failed: %s", exc)
        return True, False


async def lookup_company_in_mca(
    company_name: Optional[str],
    *,
    job_location: Optional[str] = None,
) -> MCACompanyInfo:
    """Look up an extracted employer name in the MCA PostgreSQL database."""
    cleaned_name = " ".join((company_name or "").split()).strip()
    if not cleaned_name:
        return MCACompanyInfo(
            matched=False,
            lookup_status="skipped_no_company_name",
        )

    primary_norm = normalize_company_name(cleaned_name)
    raw_lower_alnum = " ".join(_NON_ALNUM_RE.sub(" ", _ascii_fold(cleaned_name).lower()).split())
    if (
        primary_norm in NON_COMPANY_PLACEHOLDERS
        or raw_lower_alnum in NON_COMPANY_PLACEHOLDERS
        or len(primary_norm) < 2
    ):
        return MCACompanyInfo(
            matched=False,
            lookup_status="skipped_placeholder",
            searched_company_name=cleaned_name,
            normalized_query=primary_norm or None,
        )

    config = load_mca_config()
    if not config.configured:
        return MCACompanyInfo(
            matched=False,
            lookup_status="not_configured",
            searched_company_name=cleaned_name,
            normalized_query=primary_norm,
        )

    variants = build_search_variants(cleaned_name)
    try:
        match = await asyncio.to_thread(
            _fetch_candidates_sync,
            config,
            cleaned_name,
            variants,
            job_location=job_location,
        )
    except Exception as exc:
        logger.warning("MCA lookup failed for %r: %s", cleaned_name, exc)
        return MCACompanyInfo(
            matched=False,
            lookup_status="error",
            searched_company_name=cleaned_name,
            normalized_query=primary_norm,
        )

    if not match:
        return MCACompanyInfo(
            matched=False,
            lookup_status="not_found",
            searched_company_name=cleaned_name,
            normalized_query=primary_norm,
        )

    row, score, match_type = match
    return _row_to_mca_info(
        row,
        searched_name=cleaned_name,
        normalized_query=primary_norm,
        match_score=score,
        match_type=match_type,
    )
