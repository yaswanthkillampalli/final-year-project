"""FastAPI application entrypoint for the ORF Job Posting Extractor service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

load_dotenv()

from app.domain import lookup_domain_info  # noqa: E402
from app.fetcher import JobFetcherError, fetch_job_html  # noqa: E402
from app.mca import (  # noqa: E402
    check_mca_db_health,
    close_mca_pool,
    init_mca_pool,
    lookup_company_in_mca,
)
from app.parser import JobParsingError, parse_job_details  # noqa: E402
from app.schemas import (  # noqa: E402
    ErrorResponse,
    HealthResponse,
    JobDetailsResponse,
    JobExtractRequest,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage PostgreSQL MCA connection pool lifecycle across server startup/shutdown."""
    await init_mca_pool()
    try:
        yield
    finally:
        await close_mca_pool()


app = FastAPI(
    title="ORF Job Posting Extractor API",
    description=(
        "Modular asynchronous FastAPI microservice for extracting structured job "
        "posting metadata and fraud indicators for Online Recruitment Fraud (ORF) detection."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

allowed_origins_env = os.getenv("CORS_ALLOW_ORIGINS", "*")
allowed_origins = [
    origin.strip() for origin in allowed_origins_env.split(",") if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(JobFetcherError)
async def handle_fetcher_error(request: Request, exc: JobFetcherError) -> JSONResponse:
    """Return clean 422 or 502 JSON responses when URL validation or fetching fails."""
    logger.warning(
        "Fetcher error [%s] on %s: %s",
        exc.error_code,
        exc.source_url,
        exc.message,
    )
    payload = ErrorResponse(
        detail=exc.message,
        error_code=exc.error_code,
        source_url=exc.source_url,
        upstream_status=exc.status_code,
    )
    return JSONResponse(status_code=exc.http_status, content=payload.model_dump())


@app.exception_handler(JobParsingError)
async def handle_parsing_error(request: Request, exc: JobParsingError) -> JSONResponse:
    """Return clean 422 JSON response when a fetched page lacks readable job text."""
    logger.warning("Parsing error on %s: %s", exc.source_url, exc.message)
    payload = ErrorResponse(
        detail=exc.message,
        error_code="unparseable_job_page",
        source_url=exc.source_url,
    )
    return JSONResponse(status_code=exc.http_status, content=payload.model_dump())


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Ensure unexpected failures return structured JSON instead of crashing."""
    logger.exception("Unhandled error processing %s", request.url.path, exc_info=exc)
    payload = ErrorResponse(
        detail="An unexpected internal error occurred while extracting job details.",
        error_code="internal_server_error",
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=payload.model_dump(),
    )


@app.get("/health", response_model=HealthResponse, tags=["System"])
async def health_check() -> HealthResponse:
    """Return service health and configuration readiness status."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    gemini_configured = bool(api_key and api_key != "your_gemini_api_key_here")
    mca_db_configured, mca_db_connected = await check_mca_db_health()
    return HealthResponse(
        status="ok",
        service="orf-job-extractor",
        gemini_configured=gemini_configured,
        mca_db_configured=mca_db_configured,
        mca_db_connected=mca_db_connected,
    )


@app.post(
    "/api/v1/extract-job",
    response_model=JobDetailsResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Invalid, expired, or unparseable job URL"},
        502: {"model": ErrorResponse, "description": "Upstream job site blocked or unreachable"},
    },
    tags=["Extraction"],
)
async def extract_job(payload: JobExtractRequest) -> JobDetailsResponse:
    """Fetch a job posting URL, extract metadata, and enrich with MCA & RDAP domain info."""
    fetch_result = await fetch_job_html(payload.url)
    details = await parse_job_details(fetch_result)
    mca_info, domain_info = await asyncio.gather(
        lookup_company_in_mca(
            details.company_name,
            job_location=details.job_location,
        ),
        lookup_domain_info(
            company_website=details.company_website,
            contact_emails=details.contact_emails,
            external_apply_links=details.external_apply_links,
            source_url=details.source_url,
            platform=details.platform,
        ),
    )
    details.mca_company_info = mca_info
    details.domain_info = domain_info
    return details
