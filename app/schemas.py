"""Pydantic request and response schemas for the job extraction API."""

from typing import Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, field_validator

_HTTP_URL_ADAPTER = TypeAdapter(HttpUrl)


class JobExtractRequest(BaseModel):
    """Request payload containing the target job posting URL."""

    url: str = Field(
        ...,
        description="Public HTTP/HTTPS URL of the job posting to extract.",
        examples=["https://www.linkedin.com/jobs/view/4454244013/"],
    )

    @field_validator("url")
    @classmethod
    def validate_http_url(cls, value: str) -> str:
        """Validate that the input is a non-empty HTTP or HTTPS URL."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("URL must not be empty.")
        _HTTP_URL_ADAPTER.validate_python(cleaned)
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("URL must use http or https with a valid hostname.")
        return cleaned


class MCACompanyInfo(BaseModel):
    """Official Indian MCA master registry record and company-name matching metadata."""

    matched: bool = Field(
        default=False,
        description="True when a matching registered company record was found in the MCA database.",
    )
    lookup_status: str = Field(
        default="not_checked",
        description=(
            "Status of the MCA database lookup: 'matched', 'not_found', "
            "'skipped_no_company_name', 'skipped_placeholder', 'not_configured', or 'error'."
        ),
    )
    match_type: Optional[str] = Field(
        default=None,
        description=(
            "Matching strategy that succeeded: 'cin_exact', 'exact_normalized', "
            "'exact_variant', 'prefix_descriptor', 'fuzzy', or 'trigram'."
        ),
    )
    match_score: Optional[float] = Field(
        default=None,
        description="Normalized company name similarity confidence score in [0.0, 1.0].",
    )
    searched_company_name: Optional[str] = Field(
        default=None,
        description="Extracted employer name submitted to the MCA matcher.",
    )
    normalized_query: Optional[str] = Field(
        default=None,
        description="Primary MCA-normalized query string used for matching.",
    )
    cin: Optional[str] = Field(
        default=None,
        description="21-character MCA Corporate Identification Number (CIN).",
    )
    company_name: Optional[str] = Field(
        default=None,
        description="Official registered company name in the MCA database.",
    )
    company_roc_code: Optional[str] = Field(
        default=None,
        description="Registrar of Companies (ROC) jurisdiction code.",
    )
    company_category: Optional[str] = Field(
        default=None,
        description="MCA company category (e.g. 'Company limited by shares').",
    )
    company_subcategory: Optional[str] = Field(
        default=None,
        description="MCA company subcategory (e.g. 'Non-government company').",
    )
    company_class: Optional[str] = Field(
        default=None,
        description="Company class (e.g. 'Private', 'Public', 'One Person Company').",
    )
    authorized_capital: Optional[str] = Field(
        default=None,
        description="Authorized share capital reported in MCA master data.",
    )
    paid_up_capital: Optional[str] = Field(
        default=None,
        description="Paid-up share capital reported in MCA master data.",
    )
    paid_up_capital_num: Optional[float] = Field(
        default=None,
        description="Numeric paid-up capital value from MCA master data.",
    )
    registration_date: Optional[str] = Field(
        default=None,
        description="Company incorporation/registration date (YYYY-MM-DD).",
    )
    registered_office_address: Optional[str] = Field(
        default=None,
        description="Registered office address recorded with MCA.",
    )
    listing_status: Optional[str] = Field(
        default=None,
        description="Stock exchange listing status ('Listed' or 'Unlisted').",
    )
    company_status: Optional[str] = Field(
        default=None,
        description="MCA compliance status (e.g. 'Active', 'Strike Off', 'Inactive for e-filing').",
    )
    company_state_code: Optional[str] = Field(
        default=None,
        description="State of registration in MCA master data.",
    )
    company_origin: Optional[str] = Field(
        default=None,
        description="Whether the entity is an Indian or Foreign company.",
    )
    nic_code: Optional[str] = Field(
        default=None,
        description="National Industrial Classification (NIC) code, if present.",
    )
    industrial_classification: Optional[str] = Field(
        default=None,
        description="MCA industrial classification description.",
    )
    name_norm: Optional[str] = Field(
        default=None,
        description="Canonical normalized company name stored in the MCA database.",
    )


class JobDetailsResponse(BaseModel):
    """Strict structured output returned by the job extraction pipeline."""

    source_url: str = Field(
        ...,
        description="Canonical or submitted URL of the job posting.",
    )
    platform: str = Field(
        ...,
        description=(
            "Detected source platform, e.g. 'linkedin', 'naukri', 'indeed', "
            "'glassdoor', 'wellfound', 'company_career_page', or 'other'."
        ),
    )
    extraction_method: str = Field(
        ...,
        description=(
            "Primary extraction strategy used: 'linkedin_guest_api', "
            "'naukri_xhr_api', 'json_ld', or 'llm_fallback'."
        ),
    )
    company_name: Optional[str] = Field(
        default=None,
        description="Name of the hiring organization or employer.",
    )
    company_profile_url: Optional[str] = Field(
        default=None,
        description="URL to the company's profile on the job board, if available.",
    )
    company_website: Optional[str] = Field(
        default=None,
        description="Official corporate website URL of the hiring organization, if available.",
    )
    platform_company_id: Optional[str] = Field(
        default=None,
        description="Platform-assigned numeric or string company identifier, if available.",
    )
    platform_reviews_count: Optional[int] = Field(
        default=None,
        description="Company review count reported by the job platform or AmbitionBox, if available.",
    )
    job_title: Optional[str] = Field(
        default=None,
        description="Title of the job role being advertised.",
    )
    job_location: Optional[str] = Field(
        default=None,
        description="Job location (city, state, country, or Remote/Hybrid).",
    )
    experience_range: Optional[str] = Field(
        default=None,
        description="Required work experience range stated in the posting (e.g. '0-5 Yrs').",
    )
    employment_type: Optional[str] = Field(
        default=None,
        description="Employment type such as Full-time, Part-time, Contract, or Internship.",
    )
    posted_date: Optional[str] = Field(
        default=None,
        description="Date or relative time string when the job was posted.",
    )
    salary_mentioned: Optional[str] = Field(
        default=None,
        description="Compensation, stipend, or salary range explicitly stated in the posting.",
    )
    contact_emails: list[str] = Field(
        default_factory=list,
        description=(
            "Extracted contact email addresses, annotating free email providers "
            "(e.g. gmail.com, yahoo.com) for fraud analysis."
        ),
    )
    external_apply_links: list[str] = Field(
        default_factory=list,
        description=(
            "Off-platform application or contact links such as Google Forms, "
            "WhatsApp (wa.me), Telegram (t.me), or external apply URLs."
        ),
    )
    asks_for_money_or_deposit: bool = Field(
        default=False,
        description=(
            "True if the posting asks applicants to pay any registration fee, "
            "security deposit, training charge, or upfront payment."
        ),
    )
    job_description: str = Field(
        default="",
        description="Full cleaned text of the job posting description.",
    )
    raw_extraction_success: bool = Field(
        default=False,
        description="Whether core job details were successfully extracted from the page.",
    )
    mca_company_info: Optional[MCACompanyInfo] = Field(
        default=None,
        description="Official Indian MCA company record matched by employer name, if available.",
    )


class HealthResponse(BaseModel):
    """Health check response schema."""

    status: str = Field(default="ok")
    service: str = Field(default="orf-job-extractor")
    gemini_configured: bool = Field(default=False)
    mca_db_configured: bool = Field(default=False)
    mca_db_connected: bool = Field(default=False)


class ErrorResponse(BaseModel):
    """Structured error response schema."""

    detail: str
    error_code: str
    source_url: Optional[str] = None
    upstream_status: Optional[int] = None
