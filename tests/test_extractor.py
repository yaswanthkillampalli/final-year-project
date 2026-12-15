"""Unit and integration tests for the ORF job extraction service."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.fetcher import (
    FetchBlockedError,
    FetchResult,
    InvalidJobUrlError,
    _run_playwright_task,
    clean_naukri_url,
    detect_platform,
    extract_linkedin_job_id,
    extract_naukri_job_id,
    fetch_job_html,
    normalize_indeed_url,
)
from app.main import app
from app.parser import parse_job_details
from app.schemas import JobDetailsResponse


# ---------------------------------------------------------------------------
# URL routing & platform detection tests
# ---------------------------------------------------------------------------


def test_extract_linkedin_job_id_variants() -> None:
    assert extract_linkedin_job_id("https://www.linkedin.com/jobs/view/4454244013/") == "4454244013"
    assert (
        extract_linkedin_job_id(
            "https://in.linkedin.com/jobs/view/php-developer-at-entro-labs-4454244013?trk=public_jobs"
        )
        == "4454244013"
    )
    assert (
        extract_linkedin_job_id(
            "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4454244013"
        )
        == "4454244013"
    )
    assert extract_linkedin_job_id("https://www.linkedin.com/jobs/4454244013") == "4454244013"
    assert extract_linkedin_job_id("https://www.linkedin.com/comm/jobs/view/4454244013") == "4454244013"
    assert extract_linkedin_job_id("https://www.linkedin.com/jobs/search/?keywords=python") is None


def test_detect_platform() -> None:
    assert detect_platform("https://www.linkedin.com/jobs/view/4454244013/") == "linkedin"
    assert detect_platform("https://www.naukri.com/job-listings-123") == "naukri"
    assert detect_platform("https://in.indeed.com/viewjob?jk=abc") == "indeed"
    assert detect_platform("https://www.glassdoor.co.in/Job/123.htm") == "glassdoor"
    assert detect_platform("https://wellfound.com/jobs/123") == "wellfound"
    assert detect_platform("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/123") == "company_career_page"
    assert detect_platform("https://careers.acme.com/role/42") == "company_career_page"
    assert detect_platform("https://random-startup.io/opening") == "other"


# ---------------------------------------------------------------------------
# Stage 1 Fetcher tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_linkedin_uses_guest_api() -> None:
    sample_html = "<html><body>" + ("<div class='top-card-layout__title'>Dev</div>" * 40) + "</body></html>"
    fake_resp = SimpleNamespace(
        status_code=200,
        text=sample_html,
        url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4454244013",
    )

    with patch("app.fetcher._curl_get", new=AsyncMock(return_value=fake_resp)) as mock_get:
        result = await fetch_job_html("https://www.linkedin.com/jobs/view/4454244013/")

    mock_get.assert_awaited_once()
    called_url = mock_get.await_args.args[0]
    assert called_url == "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4454244013"
    assert result.platform == "linkedin"
    assert result.fetched_via == "linkedin_guest_api"


@pytest.mark.asyncio
async def test_fetch_linkedin_missing_id_raises_422() -> None:
    fake_resp = SimpleNamespace(status_code=200, text="<html></html>", url="https://www.linkedin.com/jobs/")
    with patch("app.fetcher._curl_get", new=AsyncMock(return_value=fake_resp)):
        with pytest.raises(InvalidJobUrlError) as exc_info:
            await fetch_job_html("https://www.linkedin.com/jobs/search/?keywords=python")
    assert exc_info.value.http_status == 422


@pytest.mark.asyncio
async def test_fetch_standard_triggers_playwright_on_403_and_minimal_html() -> None:
    blocked_resp = SimpleNamespace(status_code=403, text="Forbidden", url="https://www.indeed.com/viewjob?jk=1")
    pw_result = FetchResult(
        html="<html><body><h1>Engineer</h1>" + ("x" * 2000) + "</body></html>",
        source_url="https://www.indeed.com/viewjob?jk=1",
        final_url="https://www.indeed.com/viewjob?jk=1",
        platform="indeed",
        fetched_via="playwright",
        status_code=200,
    )

    with (
        patch("app.fetcher._curl_get", new=AsyncMock(return_value=blocked_resp)),
        patch("app.fetcher._fetch_with_playwright", new=AsyncMock(return_value=pw_result)) as mock_pw,
    ):
        result = await fetch_job_html("https://www.indeed.com/viewjob?jk=1")

    mock_pw.assert_awaited_once()
    assert result.fetched_via == "playwright"

    # Minimal SPA HTML (< 1500 chars) should also trigger Playwright
    spa_resp = SimpleNamespace(
        status_code=200,
        text="<html><body><div id='root'></div><script src='/app.js'></script></body></html>",
        url="https://www.glassdoor.com/job-123",
    )
    with (
        patch("app.fetcher._curl_get", new=AsyncMock(return_value=spa_resp)),
        patch("app.fetcher._fetch_with_playwright", new=AsyncMock(return_value=pw_result)) as mock_pw2,
    ):
        result2 = await fetch_job_html("https://www.glassdoor.com/job-123")

    mock_pw2.assert_awaited_once()
    assert result2.fetched_via == "playwright"


# ---------------------------------------------------------------------------
# Stage 2 Parser & Enrichment tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_linkedin_guest_html() -> None:
    guest_html = """
    <html><body>
      <h2 class="top-card-layout__title">PHP DEVELOPER</h2>
      <a class="topcard__org-name-link" href="https://in.linkedin.com/company/entrolabs?trk=public_jobs_topcard-org-name">
        Entro Labs IT Solutions Pvt Ltd
      </a>
      <span class="topcard__flavor topcard__flavor--bullet">Vijayawada, Andhra Pradesh, India</span>
      <span class="topcard__flavor topcard__flavor--bullet num-applicants__caption">Over 200 applicants</span>
      <span class="posted-time-ago__text">4 months ago</span>
      <div class="show-more-less-html__markup">
        <p>Proficiency in PHP, MySQL, and REST APIs.</p>
        <p>Send CV to hr.recruiter@gmail.com or careers@entrolabs.com</p>
        <p>Apply via https://forms.gle/xyz123 or https://wa.me/919999999999</p>
      </div>
      <ul class="description__job-criteria-list">
        <li class="description__job-criteria-item">
          <h3 class="description__job-criteria-subheader">Employment type</h3>
          <span class="description__job-criteria-text">Full-time</span>
        </li>
      </ul>
    </body></html>
    """
    fetch_res = FetchResult(
        html=guest_html,
        source_url="https://www.linkedin.com/jobs/view/4454244013/",
        final_url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4454244013",
        platform="linkedin",
        fetched_via="linkedin_guest_api",
        status_code=200,
    )

    parsed = await parse_job_details(fetch_res)
    assert parsed.extraction_method == "linkedin_guest_api"
    assert parsed.job_title == "PHP DEVELOPER"
    assert parsed.company_name == "Entro Labs IT Solutions Pvt Ltd"
    assert parsed.company_profile_url == "https://in.linkedin.com/company/entrolabs"
    assert parsed.job_location == "Vijayawada, Andhra Pradesh, India"
    assert parsed.posted_date == "4 months ago"
    assert parsed.employment_type == "Full-time"
    assert "hr.recruiter@gmail.com [free_provider]" in parsed.contact_emails
    assert "careers@entrolabs.com" in parsed.contact_emails
    assert "https://forms.gle/xyz123" in parsed.external_apply_links
    assert "https://wa.me/919999999999" in parsed.external_apply_links
    assert parsed.asks_for_money_or_deposit is False
    assert parsed.raw_extraction_success is True


@pytest.mark.asyncio
async def test_parse_json_ld_nested_graph_and_fraud_signals() -> None:
    json_ld_payload = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebSite", "name": "Example Jobs"},
            {
                "@type": "JobPosting",
                "title": "Data Entry Executive",
                "datePosted": "2026-12-01",
                "employmentType": ["FULL_TIME", "REMOTE"],
                "hiringOrganization": {
                    "@type": "Organization",
                    "name": "QuickCash Staffing",
                    "sameAs": "https://quickcashstaffing.example.org",
                    "url": "https://www.indeed.com/cmp/QuickCash",
                },
                "jobLocation": {
                    "@type": "Place",
                    "address": {
                        "@type": "PostalAddress",
                        "addressLocality": "Bengaluru",
                        "addressRegion": "Karnataka",
                        "addressCountry": "IN",
                    },
                },
                "baseSalary": {
                    "@type": "MonetaryAmount",
                    "currency": "INR",
                    "value": {
                        "@type": "QuantitativeValue",
                        "minValue": 25000,
                        "maxValue": 40000,
                        "unitText": "MONTH",
                    },
                },
                "description": (
                    "<p>Work from home opportunity.</p>"
                    "<p>A refundable security deposit of Rs. 1500 is mandatory for kit dispatch.</p>"
                    "<p>Contact hr.quickcash@yahoo.com or join https://t.me/quickcashjobs</p>"
                ),
            },
        ],
    }
    html = (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(json_ld_payload)}</script>'
        "</head><body><h1>Data Entry Executive</h1></body></html>"
    )
    fetch_res = FetchResult(
        html=html,
        source_url="https://www.indeed.com/viewjob?jk=abc",
        final_url="https://www.indeed.com/viewjob?jk=abc",
        platform="indeed",
        fetched_via="curl_cffi",
        status_code=200,
    )

    parsed = await parse_job_details(fetch_res)
    assert parsed.extraction_method == "json_ld"
    assert parsed.company_name == "QuickCash Staffing"
    assert parsed.company_website == "https://quickcashstaffing.example.org"
    assert parsed.company_profile_url == "https://www.indeed.com/cmp/QuickCash"
    assert parsed.job_title == "Data Entry Executive"
    assert parsed.job_location == "Bengaluru, Karnataka, IN"
    assert parsed.employment_type == "FULL_TIME, REMOTE"
    assert parsed.posted_date == "2026-12-01"
    assert parsed.salary_mentioned == "INR 25000 - 40000 / MONTH"
    assert parsed.asks_for_money_or_deposit is True
    assert "hr.quickcash@yahoo.com [free_provider]" in parsed.contact_emails
    assert "https://t.me/quickcashjobs" in parsed.external_apply_links
    assert parsed.raw_extraction_success is True


@pytest.mark.asyncio
async def test_parse_llm_fallback_with_gemini_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key")
    plain_html = """
    <html><body><article>
      <h1>Backend Python Intern</h1>
      <p>NovaTech Labs is hiring a Backend Python Intern in Pune (Hybrid).</p>
      <p>Stipend: INR 25,000/month. Benefits include payroll direct deposit and health cover.</p>
      <p>We never ask for any registration fee. Email jobs@novatech.io or fill https://docs.google.com/forms/d/e/123/viewform</p>
      <img src="/logo@2x.png" alt="logo"/>
    </article></body></html>
    """
    fetch_res = FetchResult(
        html=plain_html,
        source_url="https://careers.novatech.io/jobs/python-intern",
        final_url="https://careers.novatech.io/jobs/python-intern",
        platform="company_career_page",
        fetched_via="curl_cffi",
        status_code=200,
    )

    mock_gemini_resp = JobDetailsResponse(
        source_url="https://careers.novatech.io/jobs/python-intern",
        platform="company_career_page",
        extraction_method="llm_fallback",
        company_name="NovaTech Labs",
        company_profile_url=None,
        company_website="https://novatech.io",
        job_title="Backend Python Intern",
        job_location="Pune (Hybrid)",
        employment_type="Internship",
        posted_date=None,
        salary_mentioned="INR 25,000/month",
        contact_emails=["jobs@novatech.io"],
        external_apply_links=[],
        asks_for_money_or_deposit=False,
        job_description=(
            "NovaTech Labs is hiring a Backend Python Intern in Pune (Hybrid). "
            "Stipend: INR 25,000/month. Benefits include payroll direct deposit. "
            "We never ask for any registration fee."
        ),
        raw_extraction_success=True,
    )

    fake_generate = AsyncMock(return_value=SimpleNamespace(parsed=mock_gemini_resp, text=""))
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = fake_generate

    with patch("app.parser.genai.Client", return_value=fake_client):
        parsed = await parse_job_details(fetch_res)

    fake_generate.assert_awaited_once()
    assert parsed.extraction_method == "llm_fallback"
    assert parsed.company_name == "NovaTech Labs"
    assert parsed.salary_mentioned == "INR 25,000/month"
    assert parsed.asks_for_money_or_deposit is False
    assert parsed.contact_emails == ["jobs@novatech.io"]
    assert "https://docs.google.com/forms/d/e/123/viewform" in parsed.external_apply_links
    assert parsed.raw_extraction_success is True


# ---------------------------------------------------------------------------
# FastAPI endpoint tests
# ---------------------------------------------------------------------------


def test_health_endpoint_and_cors() -> None:
    client = TestClient(app)
    resp = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == "orf-job-extractor"
    assert "gemini_configured" in body
    assert resp.headers.get("access-control-allow-origin") == "*"


def test_extract_job_endpoint_validation_and_blocked_error() -> None:
    client = TestClient(app)

    bad_resp = client.post("/api/v1/extract-job", json={"url": "not-a-valid-url"})
    assert bad_resp.status_code == 422

    with patch(
        "app.main.fetch_job_html",
        new=AsyncMock(
            side_effect=FetchBlockedError(
                "Blocked by Cloudflare",
                source_url="https://example.com/job/1",
                status_code=403,
            )
        ),
    ):
        blocked_resp = client.post(
            "/api/v1/extract-job",
            json={"url": "https://example.com/job/1"},
        )
    assert blocked_resp.status_code == 502
    data = blocked_resp.json()
    assert data["error_code"] == "upstream_blocked"
    assert data["upstream_status"] == 403


@pytest.mark.asyncio
async def test_parse_llm_fallback_graceful_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    html = """
    <html><body><main>
      <h1>Operations Associate</h1>
      <p>Pay a registration fee of Rs. 999 to confirm your interview slot.</p>
      <p>Contact hiring.ops@gmail.com or apply at https://wa.me/918888888888</p>
    </main></body></html>
    """
    fetch_res = FetchResult(
        html=html,
        source_url="https://unknown-site.example/job/99",
        final_url="https://unknown-site.example/job/99",
        platform="other",
        fetched_via="curl_cffi",
        status_code=200,
    )
    parsed = await parse_job_details(fetch_res)
    assert parsed.extraction_method == "llm_fallback"
    assert parsed.raw_extraction_success is False
    assert parsed.asks_for_money_or_deposit is True
    assert "hiring.ops@gmail.com [free_provider]" in parsed.contact_emails
    assert "https://wa.me/918888888888" in parsed.external_apply_links


def test_spa_playwright_fallback_integration_local_server() -> None:
    """Verify real curl_cffi -> <1500 char SPA -> real Playwright Stealth -> JSON-LD."""
    spa_html = """<!doctype html>
<html>
<head><title>Careers SPA</title></head>
<body>
  <div id="app">Loading job...</div>
  <script>
    setTimeout(() => {
      const ld = document.createElement('script');
      ld.type = 'application/ld+json';
      ld.text = JSON.stringify({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Security Analyst",
        "datePosted": "2026-12-10",
        "employmentType": "FULL_TIME",
        "hiringOrganization": {
          "@type": "Organization",
          "name": "ShieldSec India",
          "sameAs": "https://shieldsec.example.com"
        },
        "jobLocation": {
          "@type": "Place",
          "address": {
            "@type": "PostalAddress",
            "addressLocality": "Hyderabad",
            "addressCountry": "IN"
          }
        },
        "description": "<p>Join our SOC team. Send resume to jobs@shieldsec.example.com</p>"
      });
      document.head.appendChild(ld);
      document.getElementById('app').innerText = 'Security Analyst at ShieldSec India';
    }, 50);
  </script>
</body>
</html>"""
    assert len(spa_html) < 1500

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = spa_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/extract-job",
            json={"url": f"http://127.0.0.1:{port}/careers/security-analyst"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["platform"] == "company_career_page"
        assert data["extraction_method"] == "json_ld"
        assert data["company_name"] == "ShieldSec India"
        assert data["job_title"] == "Security Analyst"
        assert data["job_location"] == "Hyderabad, IN"
        assert data["contact_emails"] == ["jobs@shieldsec.example.com"]
        assert data["raw_extraction_success"] is True
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Naukri XHR Interception & Parser tests
# ---------------------------------------------------------------------------


def test_naukri_url_cleaning_and_job_id_extraction() -> None:
    raw = (
        "https://www.naukri.com/job-listings-fullstack-developer-creative-hands-hr-"
        "hyderabad-chennai-bengaluru-0-to-5-years-141226002472"
        "?src=jddesktop&sid=17973209964376833&xp=1&px=1"
    )
    cleaned = clean_naukri_url(raw)
    assert "?" not in cleaned
    assert extract_naukri_job_id(raw) == "141226002472"
    assert extract_naukri_job_id(cleaned + "/") == "141226002472"
    assert extract_naukri_job_id("https://www.naukri.com/jobs-in-bangalore") is None


@pytest.mark.asyncio
async def test_fetch_naukri_missing_id_raises_422() -> None:
    with pytest.raises(InvalidJobUrlError) as exc_info:
        await fetch_job_html("https://www.naukri.com/jobs-in-hyderabad")
    assert exc_info.value.http_status == 422


@pytest.mark.asyncio
async def test_fetch_naukri_intercepts_v4_and_ignores_simjobs() -> None:
    url = (
        "https://www.naukri.com/job-listings-fullstack-developer-creative-hands-hr-"
        "hyderabad-chennai-bengaluru-0-to-5-years-141226002472?src=jddesktop"
    )
    sim_resp = SimpleNamespace(
        url="https://www.naukri.com/jobapi/v2/search/simjobs/141226002472?noOfResults=6&searchType=sim",
        status=200,
    )
    sim_v4_resp = SimpleNamespace(
        url="https://www.naukri.com/jobapi/v4/job/141226002472?searchType=sim",
        status=200,
    )
    target_payload = {
        "jobDetails": {
            "title": "Fullstack Developer",
            "companyDetail": {"name": "Creative Hands HR"},
            "companyId": 4426402,
            "description": "<p>React and .NET Core role.</p>",
        }
    }
    target_resp = SimpleNamespace(
        url="https://www.naukri.com/jobapi/v4/job/141226002472?microsite=y&brandedConsultantJd=true",
        status=200,
        json=AsyncMock(return_value=target_payload),
    )

    class _FakePage:
        def __init__(self) -> None:
            self.goto_url = ""

        def on(self, event: str, cb: object) -> None:
            return None

        @asynccontextmanager
        async def expect_response(self, predicate: object, timeout: int = 15000):
            assert predicate(sim_resp) is False
            assert predicate(sim_v4_resp) is False
            assert predicate(target_resp) is True
            yield SimpleNamespace(value=AsyncMock(return_value=target_resp)())

        async def goto(self, target: str, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:
            self.goto_url = target

        async def content(self) -> str:
            return "<html><body>Naukri</body></html>"

    fake_page = _FakePage()

    @asynccontextmanager
    async def _fake_open_stealth_page():
        yield fake_page

    with patch("app.fetcher._open_stealth_page", new=_fake_open_stealth_page):
        result = await fetch_job_html(url)

    assert "?" not in fake_page.goto_url
    assert result.platform == "naukri"
    assert result.fetched_via == "naukri_xhr_api"
    assert result.naukri_payload == target_payload


@pytest.mark.asyncio
async def test_fetch_naukri_timeout_raises_502() -> None:
    url = "https://www.naukri.com/job-listings-test-role-141226002472?src=jddesktop"

    class _TimeoutPage:
        def on(self, event: str, cb: object) -> None:
            return None

        @asynccontextmanager
        async def expect_response(self, predicate: object, timeout: int = 15000):
            raise PlaywrightTimeoutError("Timeout 15000ms exceeded")
            yield  # pragma: no cover

        async def goto(self, target: str, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:
            return None

    @asynccontextmanager
    async def _fake_open_stealth_page():
        yield _TimeoutPage()

    with patch("app.fetcher._open_stealth_page", new=_fake_open_stealth_page):
        with pytest.raises(FetchBlockedError) as exc_info:
            await fetch_job_html(url)
    assert exc_info.value.http_status == 502
    assert exc_info.value.error_code == "naukri_xhr_timeout"


@pytest.mark.asyncio
async def test_parse_naukri_payload_placeholders_and_fallbacks() -> None:
    # Case 1: placeholders + ambitionBoxData + companyName fallback + ORF flags
    payload_placeholders = {
        "jobDetails": {
            "title": "Data Associate",
            "companyName": "Acme Hiring Partners",
            "companyId": 998877,
            "ambitionBoxData": {"ReviewsCount": 42},
            "placeholders": [
                {"type": "location", "label": "Mumbai, Pune"},
                {"type": "salary", "label": "3-5 Lacs P.A."},
                {"type": "experience", "label": "0-2 Yrs"},
            ],
            "jobDescription": (
                "<p>Pay a refundable security deposit of Rs. 2000 for onboarding.</p>"
                "<p>Send CV to talent.desk@gmail.com or https://wa.me/919999999999</p>"
            ),
        }
    }
    res1 = FetchResult(
        html="<html><body><footer>support@naukri.com</footer></body></html>",
        source_url="https://www.naukri.com/job-listings-data-associate-123456789012",
        final_url="https://www.naukri.com/job-listings-data-associate-123456789012",
        platform="naukri",
        fetched_via="naukri_xhr_api",
        status_code=200,
        naukri_payload=payload_placeholders,
    )
    parsed1 = await parse_job_details(res1)
    assert parsed1.extraction_method == "naukri_xhr_api"
    assert parsed1.company_name == "Acme Hiring Partners"
    assert parsed1.platform_company_id == "998877"
    assert parsed1.platform_reviews_count == 42
    assert parsed1.job_location == "Mumbai, Pune"
    assert parsed1.salary_mentioned == "3-5 Lacs P.A."
    assert parsed1.experience_range == "0-2 Yrs"
    assert parsed1.asks_for_money_or_deposit is True
    assert parsed1.contact_emails == ["talent.desk@gmail.com [free_provider]"]
    assert parsed1.external_apply_links == ["https://wa.me/919999999999"]
    assert parsed1.raw_extraction_success is True

    # Case 2: real v4 schema shape (companyDetail.name, locations, salaryDetail, experienceText)
    payload_v4 = {
        "jobDetails": {
            "title": "Fullstack Developer",
            "companyDetail": {"name": "Creative Hands HR", "websiteUrl": ""},
            "companyId": 4426402,
            "locations": [{"label": "Hyderabad"}, {"label": "Chennai"}, {"label": "Bengaluru"}],
            "salaryDetail": {"salaryText": "2-4 Lacs P.A.", "hideSalary": False},
            "experienceText": "0-5 Yrs",
            "employmentType": "Full Time, Permanent",
            "createdDate": "2026-12-14 09:41:19",
            "companyPageUrl": "creative-hands-hr-overview-900242",
            "description": "<p><strong>We are hiring Full Stack Developers</strong></p>",
        }
    }
    res2 = FetchResult(
        html="",
        source_url="https://www.naukri.com/job-listings-fullstack-developer-141226002472",
        final_url="https://www.naukri.com/job-listings-fullstack-developer-141226002472",
        platform="naukri",
        fetched_via="naukri_xhr_api",
        status_code=200,
        naukri_payload=payload_v4,
    )
    parsed2 = await parse_job_details(res2)
    assert parsed2.company_name == "Creative Hands HR"
    assert parsed2.platform_company_id == "4426402"
    assert parsed2.platform_reviews_count is None
    assert parsed2.job_location == "Hyderabad, Chennai, Bengaluru"
    assert parsed2.salary_mentioned == "2-4 Lacs P.A."
    assert parsed2.experience_range == "0-5 Yrs"
    assert parsed2.employment_type == "Full Time, Permanent"
    assert parsed2.posted_date == "2026-12-14 09:41:19"
    assert parsed2.company_profile_url == "https://www.naukri.com/creative-hands-hr-overview-900242"
    assert parsed2.raw_extraction_success is True


@pytest.mark.asyncio
async def test_fetch_naukri_403_access_denied_raises_502() -> None:
    url = "https://www.naukri.com/job-listings-test-role-141226002472"

    class _BlockedPage:
        def on(self, event: str, cb: object) -> None:
            return None

        @asynccontextmanager
        async def expect_response(self, predicate: object, timeout: int = 15000):
            yield SimpleNamespace(value=AsyncMock())

        async def goto(self, target: str, wait_until: str = "domcontentloaded", timeout: int = 15000):
            return SimpleNamespace(status=403)

        async def title(self) -> str:
            return "Access Denied"

    @asynccontextmanager
    async def _fake_open_stealth_page():
        yield _BlockedPage()

    with patch("app.fetcher._open_stealth_page", new=_fake_open_stealth_page):
        with pytest.raises(FetchBlockedError) as exc_info:
            await fetch_job_html(url)
    assert exc_info.value.http_status == 502
    assert exc_info.value.error_code == "upstream_blocked"


def test_run_playwright_task_bridges_selector_loop_on_windows() -> None:
    import asyncio
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows SelectorEventLoop test")

    async def _inner() -> str:
        return type(asyncio.get_running_loop()).__name__

    selector_loop = asyncio.SelectorEventLoop()
    try:
        asyncio.set_event_loop(selector_loop)
        loop_name = selector_loop.run_until_complete(_run_playwright_task(_inner))
    finally:
        asyncio.set_event_loop(None)
        selector_loop.close()

    assert "Proactor" in loop_name


# ---------------------------------------------------------------------------
# Indeed Extraction & Gemini Model Fallback tests
# ---------------------------------------------------------------------------


def test_normalize_indeed_url() -> None:
    view_url = "https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3&from=shareddesktop_copy"
    assert normalize_indeed_url(view_url) == view_url
    assert (
        normalize_indeed_url("https://in.indeed.com/jobs?q=python&vjk=61649dcb5dd39ee3")
        == "https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3"
    )
    assert (
        normalize_indeed_url("https://www.indeed.com/rc/clk?jk=abc123def456")
        == "https://www.indeed.com/viewjob?jk=abc123def456"
    )


@pytest.mark.asyncio
async def test_parse_indeed_embedded_json() -> None:
    root_props = {
        "url": "https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3",
        "preloadedVJData": {
            "jobTitle": "Management Trainee",
            "jobLocation": "Delhi, Delhi",
            "salaryInfoModel": {"salaryText": "₹4,25,000 - ₹7,50,000 a year"},
            "jobMetadataFooterModel": {"age": "14 days ago"},
            "originalJobLinkModel": {"href": "https://external-apply.example.com/apply"},
            "jobInfoWrapperModel": {
                "jobInfoModel": {
                    "jobInfoHeaderModel": {
                        "jobTitle": "Management Trainee",
                        "companyName": "Meridian",
                        "companyOverviewLink": "https://in.indeed.com/cmp/Meridian?from=mobviewjob",
                        "formattedLocation": "Delhi, Delhi",
                        "encryptedFccCompanyId": "fcc123",
                        "companyReviewModel": {
                            "ratingsModel": {"count": 220},
                        },
                    },
                    "jobDescriptionSectionModel": {
                        "jobDetailsSection": {
                            "jobTypes": [{"label": "Full-time"}],
                        }
                    },
                    "sanitizedJobDescription": (
                        "<p>Management Trainee role.</p>"
                        "<p>Pay: ₹425,000.00 - ₹750,000.00 per year.</p>"
                        "<p>Contact hr.meridian@gmail.com</p>"
                    ),
                }
            },
        },
    }
    html = (
        "<html><head><title>Management Trainee - Indeed.com</title></head>"
        f"<body><script>window._rootProps = {json.dumps(root_props)};</script>"
        "<footer><a href='https://in.indeed.com/support'>privacy@indeed.com</a></footer>"
        "</body></html>"
    )
    fetch_res = FetchResult(
        html=html,
        source_url="https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3&from=shareddesktop_copy",
        final_url="https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3&from=shareddesktop_copy",
        platform="indeed",
        fetched_via="curl_cffi",
        status_code=200,
    )
    parsed = await parse_job_details(fetch_res)
    assert parsed.extraction_method == "indeed_embedded_json"
    assert parsed.company_name == "Meridian"
    assert parsed.company_profile_url == "https://in.indeed.com/cmp/Meridian"
    assert parsed.platform_company_id == "fcc123"
    assert parsed.platform_reviews_count == 220
    assert parsed.job_title == "Management Trainee"
    assert parsed.job_location == "Delhi, Delhi"
    assert parsed.employment_type == "Full-time"
    assert parsed.posted_date == "14 days ago"
    assert parsed.salary_mentioned == "₹4,25,000 - ₹7,50,000 a year"
    assert parsed.contact_emails == ["hr.meridian@gmail.com [free_provider]"]
    assert parsed.external_apply_links == ["https://external-apply.example.com/apply"]
    assert parsed.raw_extraction_success is True


@pytest.mark.asyncio
async def test_parse_indeed_dom_fallback() -> None:
    dom_html = """
    <html><body>
      <h1 data-testid="jobsearch-JobInfoHeader-title">Support Engineer</h1>
      <div data-testid="inlineHeader-companyName">
        <a href="/cmp/CloudOps?from=vj">CloudOps Pvt Ltd</a>
      </div>
      <div data-testid="inlineHeader-companyLocation">Pune, Maharashtra</div>
      <div id="salaryInfoAndJobType">₹6,00,000 a year</div>
      <div id="jobDescriptionText"><p>Support enterprise customers.</p></div>
    </body></html>
    """
    fetch_res = FetchResult(
        html=dom_html,
        source_url="https://in.indeed.com/viewjob?jk=abcdef123456",
        final_url="https://in.indeed.com/viewjob?jk=abcdef123456",
        platform="indeed",
        fetched_via="playwright",
        status_code=200,
    )
    parsed = await parse_job_details(fetch_res)
    assert parsed.extraction_method == "indeed_dom"
    assert parsed.job_title == "Support Engineer"
    assert parsed.company_name == "CloudOps Pvt Ltd"
    assert parsed.company_profile_url == "https://in.indeed.com/cmp/CloudOps"
    assert parsed.job_location == "Pune, Maharashtra"
    assert parsed.salary_mentioned == "₹6,00,000 a year"
    assert parsed.raw_extraction_success is True


@pytest.mark.asyncio
async def test_gemini_retries_with_flash_lite_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    plain_html = (
        "<html><head><title>Python Dev - Orbit Systems</title></head>"
        "<body><main><p>Orbit Systems is hiring a Python Dev in Kochi. "
        "Responsibilities include building REST APIs and microservices.</p></main></body></html>"
    )
    fetch_res = FetchResult(
        html=plain_html,
        source_url="https://orbit.example.com/careers/python-dev",
        final_url="https://orbit.example.com/careers/python-dev",
        platform="company_career_page",
        fetched_via="curl_cffi",
        status_code=200,
    )

    mock_resp = JobDetailsResponse(
        source_url=fetch_res.source_url,
        platform="company_career_page",
        extraction_method="llm_fallback",
        company_name="Orbit Systems",
        job_title="Python Dev",
        job_location="Kochi",
        job_description="Orbit Systems is hiring a Python Dev in Kochi.",
        raw_extraction_success=True,
    )

    called_models: list[str] = []

    async def _fake_generate(*, model: str, contents: str, config: object):
        called_models.append(model)
        if model == "gemini-2.5-flash":
            raise RuntimeError("404 NOT_FOUND. gemini-2.5-flash is no longer available")
        return SimpleNamespace(parsed=mock_resp, text="")

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = _fake_generate

    with patch("app.parser.genai.Client", return_value=fake_client):
        parsed = await parse_job_details(fetch_res)

    assert called_models == ["gemini-2.5-flash", "gemini-3.5-flash-lite"]
    assert parsed.company_name == "Orbit Systems"
    assert parsed.raw_extraction_success is True


# ---------------------------------------------------------------------------
# Modular Platform Rules & Registry tests
# ---------------------------------------------------------------------------


def test_platform_registry_resolution_and_redirect_unwrapping() -> None:
    from app.platforms import (
        ALL_JOB_BOARD_HOSTS,
        INDEED_PLATFORM,
        LINKEDIN_PLATFORM,
        NAUKRI_PLATFORM,
        OTHER_PLATFORM,
        detect_platform_rules,
        get_platform_rules,
        unwrap_platform_redirect_url,
    )

    assert detect_platform_rules("https://www.linkedin.com/jobs/view/123/") is LINKEDIN_PLATFORM
    assert detect_platform_rules("https://www.naukri.com/job-listings-123") is NAUKRI_PLATFORM
    assert detect_platform_rules("https://in.indeed.com/viewjob?jk=abc") is INDEED_PLATFORM
    assert get_platform_rules("unknown_board") is OTHER_PLATFORM

    assert "linkedin.com" in ALL_JOB_BOARD_HOSTS
    assert "naukri.com" in ALL_JOB_BOARD_HOSTS
    assert "indeed.com" in ALL_JOB_BOARD_HOSTS

    wrapped_li = "https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fcareers.acme.com%2Fapply"
    assert unwrap_platform_redirect_url(wrapped_li) == "https://careers.acme.com/apply"

    non_board = "https://careers.acme.com/apply?url=https%3A%2F%2Fexternal.example.com"
    assert unwrap_platform_redirect_url(non_board) == non_board


@pytest.mark.asyncio
async def test_linkedin_code_apply_url_and_redirect_rerouting() -> None:
    guest_html = """
    <html><body>
      <h2 class="top-card-layout__title">Platform Engineer</h2>
      <a class="topcard__org-name-link" href="https://www.linkedin.com/company/acme?trk=abc">Acme Corp</a>
      <div class="show-more-less-html__markup"><p>Build reliable backend systems.</p></div>
      <code id="applyUrl" style="display:none">"https://jobs.lever.co/acme/123"</code>
    </body></html>
    """
    fetch_res = FetchResult(
        html=guest_html,
        source_url="https://www.linkedin.com/jobs/view/9999999999/",
        final_url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/9999999999",
        platform="linkedin",
        fetched_via="linkedin_guest_api",
        status_code=200,
    )
    parsed = await parse_job_details(fetch_res)
    assert parsed.external_apply_links == ["https://jobs.lever.co/acme/123"]

    # Standard fetch following a shortener redirect to LinkedIn should invoke LinkedIn rules
    short_resp = SimpleNamespace(
        status_code=200,
        text="<html></html>",
        url="https://www.linkedin.com/jobs/view/4454244013/",
    )
    li_guest_resp = SimpleNamespace(
        status_code=200,
        text="<html><body>" + ("<div class='top-card-layout__title'>Dev</div>" * 40) + "</body></html>",
        url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4454244013",
    )

    with patch("app.fetcher._curl_get", new=AsyncMock(side_effect=[short_resp, li_guest_resp])):
        redirected = await fetch_job_html("https://short.example/go")

    assert redirected.platform == "linkedin"
    assert redirected.fetched_via == "linkedin_guest_api"


# ---------------------------------------------------------------------------
# Stage 3: MCA PostgreSQL Search & Enrichment tests
# ---------------------------------------------------------------------------


def test_mca_normalization_and_variant_generation() -> None:
    from app.mca import build_search_variants, normalize_company_name

    assert normalize_company_name("S.K.GRANITE INDUSTRIES PVT LTD") == "s k granite industries"
    assert normalize_company_name("YASH MINES AND MARBLES (INDIA) PRIVATE LIMITED") == "yash mines and marbles"
    assert normalize_company_name("SNIGAM MINING SERVICES (OPC) PRIVATE LIMITED") == "snigam mining services"
    assert normalize_company_name("ASPI COLONISERS LLP") == "aspi colonisers"

    sk_variants = [v[0] for v in build_search_variants("SK Granite Industries Pvt. Ltd.")]
    assert "sk granite industries" in sk_variants
    assert "s k granite industries" in sk_variants

    yash_variants = [v[0] for v in build_search_variants("Yash Mines & Marbles (Madhya Pradesh)")]
    assert "yash mines and marbles" in yash_variants

    camel_variants = [v[0] for v in build_search_variants("M/s EntroLabs IT Solutions (P) Ltd.")]
    assert "entro labs it solutions" in camel_variants


def test_mca_candidate_scoring_and_tie_breakers() -> None:
    from app.mca import select_best_mca_match

    candidates = [
        {
            "cin": "U14101MP1984PTC002482",
            "companyname": "S.K.GRANITE INDUSTRIES PVT LTD",
            "companystatus": "Strike Off",
            "companystatecode": "madhya pradesh",
            "name_norm": "s k granite industries",
            "paidup_num": 50000.0,
        },
        {
            "cin": "U72200TG2020PTC111111",
            "companyname": "S.K. GRANITE INDUSTRIES INDIA PRIVATE LIMITED",
            "companystatus": "Active",
            "companystatecode": "telangana",
            "name_norm": "s k granite industries",
            "paidup_num": 1000000.0,
        },
    ]
    # Active company wins exact-score tie over Strike Off
    match = select_best_mca_match("SK Granite Industries", candidates)
    assert match is not None
    assert match[0]["cin"] == "U72200TG2020PTC111111"
    assert match[2] == "exact_variant"

    # Brand prefix expansion ("Zoho" -> "ZOHO CORPORATION PRIVATE LIMITED")
    zoho_rows = [
        {
            "cin": "U72900TN2010PTC077000",
            "companyname": "ZOHO CORPORATION PRIVATE LIMITED",
            "companystatus": "Active",
            "name_norm": "zoho corporation",
            "paidup_num": 5000000.0,
        }
    ]
    zoho_match = select_best_mca_match("Zoho", zoho_rows)
    assert zoho_match is not None
    assert zoho_match[2] == "prefix_descriptor"

    # Typo resilience ("Tammanna Marbles" -> "TAMMANA MARBLES PRIVATE LIMITED")
    tammana_rows = [
        {
            "cin": "U14101MP1997PTC012547",
            "companyname": "TAMMANA MARBLES PRIVATE LIMITED",
            "companystatus": "Strike Off",
            "name_norm": "tammana marbles",
            "paidup_num": 4000.0,
        }
    ]
    typo_match = select_best_mca_match("Tammanna Marbles Pvt Ltd", tammana_rows)
    assert typo_match is not None
    assert typo_match[2] == "fuzzy"
    assert typo_match[1] >= 0.90

    # Guard against false positives when query contains extra substantive tokens
    creative_rows = [
        {
            "cin": "U36942TN2021PTC146514",
            "companyname": "CREATIVE HANDS INDIA PRIVATE LIMITED",
            "companystatus": "Active",
            "name_norm": "creative hands",
            "paidup_num": 100000.0,
        }
    ]
    assert select_best_mca_match("Creative Hands HR", creative_rows) is None


@pytest.mark.asyncio
async def test_mca_lookup_statuses_and_mocked_postgres_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.mca import lookup_company_in_mca

    # Empty and placeholder employer names skip DB lookup cleanly
    empty_res = await lookup_company_in_mca(None)
    assert empty_res.matched is False
    assert empty_res.lookup_status == "skipped_no_company_name"

    placeholder_res = await lookup_company_in_mca("Confidential")
    assert placeholder_res.matched is False
    assert placeholder_res.lookup_status == "skipped_placeholder"

    # Missing password returns not_configured without opening a DB socket
    monkeypatch.delenv("MCA_DATABASE_URL", raising=False)
    monkeypatch.setenv("MCA_DB_PASSWORD", "")
    unconfigured_res = await lookup_company_in_mca("S. Goenka Marbles Limited")
    assert unconfigured_res.matched is False
    assert unconfigured_res.lookup_status == "not_configured"

    # Configured DB executes query via pool and maps all 19 MCA columns
    monkeypatch.setenv("MCA_DB_HOST", "localhost")
    monkeypatch.setenv("MCA_DB_PORT", "5432")
    monkeypatch.setenv("MCA_DB_NAME", "mca_master_data")
    monkeypatch.setenv("MCA_DB_USER", "common")
    monkeypatch.setenv("MCA_DB_PASSWORD", "test-secret")

    sample_row = {
        "cin": "U14101MP2005PLC017746",
        "companyname": "S. GOENKA MARBLES LIMITED",
        "companyroccode": "ROC Gwalior",
        "companycategory": "Company limited by shares",
        "companysubcategory": "Non-government company",
        "companyclass": "Public",
        "authorizedcapital": "9150000.00",
        "paidupcapital": "9138000.00",
        "companyregistrationdate_date": "2005-06-27",
        "registered_office_address": "RAJUL ARCADE RUSSEL CHOWK,JABALPUR,Madhya Pradesh,000000-India",
        "listingstatus": "Unlisted",
        "companystatus": "Active",
        "companystatecode": "madhya pradesh",
        "company_origin": "India",
        "nic_code": None,
        "companyindustrialclassification": "Mining and Quarrying",
        "name_norm": "s goenka marbles",
        "reg_date": "2005-06-27",
        "paidup_num": 9138000.0,
    }

    class _FakeCursor:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, query: object, params: object = None) -> None:
            self.calls.append(str(query))

        def fetchall(self) -> list[dict[str, object]]:
            return [sample_row]

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    class _FakePool:
        def connection(self) -> _FakeConn:
            return _FakeConn()

    with patch("app.mca._get_or_create_pool", return_value=_FakePool()):
        matched_res = await lookup_company_in_mca("S Goenka Marbles Ltd")

    assert matched_res.matched is True
    assert matched_res.lookup_status == "matched"
    assert matched_res.match_type == "exact_normalized"
    assert matched_res.match_score == 1.0
    assert matched_res.cin == "U14101MP2005PLC017746"
    assert matched_res.company_name == "S. GOENKA MARBLES LIMITED"
    assert matched_res.company_roc_code == "ROC Gwalior"
    assert matched_res.company_status == "Active"
    assert matched_res.company_origin == "India"
    assert matched_res.paid_up_capital_num == 9138000.0
    assert matched_res.registration_date == "2005-06-27"
    assert matched_res.industrial_classification == "Mining and Quarrying"


def test_extract_job_endpoint_includes_mca_company_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas import MCACompanyInfo

    monkeypatch.delenv("MCA_DATABASE_URL", raising=False)
    monkeypatch.setenv("MCA_DB_PASSWORD", "")

    fake_fetch = FetchResult(
        html=(
            "<html><body>"
            "<h2 class='top-card-layout__title'>PHP DEVELOPER</h2>"
            "<a class='topcard__org-name-link' href='https://in.linkedin.com/company/entrolabs'>"
            "Entro Labs IT Solutions Pvt Ltd</a>"
            "<div class='show-more-less-html__markup'><p>Build REST APIs in PHP.</p></div>"
            "</body></html>"
        ),
        source_url="https://www.linkedin.com/jobs/view/4454244013/",
        final_url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4454244013",
        platform="linkedin",
        fetched_via="linkedin_guest_api",
        status_code=200,
    )
    fake_mca = MCACompanyInfo(
        matched=True,
        lookup_status="matched",
        match_type="exact_normalized",
        match_score=1.0,
        searched_company_name="Entro Labs IT Solutions Pvt Ltd",
        normalized_query="entro labs it solutions",
        cin="U72200AP2015PTC097811",
        company_name="ENTRO LABS IT SOLUTIONS PRIVATE LIMITED",
        company_status="Active",
        company_state_code="andhra pradesh",
        paid_up_capital_num=7150000.0,
    )

    client = TestClient(app)
    with (
        patch("app.main.fetch_job_html", new=AsyncMock(return_value=fake_fetch)),
        patch("app.main.lookup_company_in_mca", new=AsyncMock(return_value=fake_mca)),
    ):
        resp = client.post(
            "/api/v1/extract-job",
            json={"url": "https://www.linkedin.com/jobs/view/4454244013/"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["company_name"] == "Entro Labs IT Solutions Pvt Ltd"
    assert body["mca_company_info"]["matched"] is True
    assert body["mca_company_info"]["cin"] == "U72200AP2015PTC097811"
    assert body["mca_company_info"]["company_status"] == "Active"

    health = client.get("/health").json()
    assert health["mca_db_configured"] is False
    assert health["mca_db_connected"] is False


# ---------------------------------------------------------------------------
# Stage 3B: RDAP Domain Lookup tests
# ---------------------------------------------------------------------------


def test_domain_resolution_and_apex_extraction() -> None:
    from app.domain import extract_registrable_domain, resolve_company_domain

    assert extract_registrable_domain("https://www.yashcodes.tech/careers") == ("yashcodes.tech", False)
    assert extract_registrable_domain("careers.entrolabs.com") == ("entrolabs.com", False)
    assert extract_registrable_domain("hr.acme.co.in") == ("acme.co.in", False)
    assert extract_registrable_domain("http://127.0.0.1:8000/job") == (None, True)
    assert extract_registrable_domain("shieldsec.example.com") == (None, True)

    # Prefer company_website first
    assert resolve_company_domain(
        company_website="https://www.yashcodes.tech",
        contact_emails=["hr@othercorp.com"],
        source_url="https://www.linkedin.com/jobs/view/123/",
        platform="linkedin",
    ) == ("yashcodes.tech", "company_website", False)

    # Skip free_provider emails and pick corporate email domain
    assert resolve_company_domain(
        company_website=None,
        contact_emails=["scam@gmail.com [free_provider]", "careers@entrolabs.com"],
        source_url="https://www.linkedin.com/jobs/view/123/",
        platform="linkedin",
    ) == ("entrolabs.com", "contact_email", False)

    # Skip Google Forms / ATS links and resolve corporate external apply link
    assert resolve_company_domain(
        external_apply_links=[
            "https://forms.gle/abc",
            "https://acme.greenhouse.io/jobs/1",
            "https://careers.yashcodes.tech/apply",
        ],
        source_url="https://www.naukri.com/job-listings-123",
        platform="naukri",
    ) == ("yashcodes.tech", "external_apply_link", False)

    # Never query job board or ATS host from source_url
    assert resolve_company_domain(
        source_url="https://www.linkedin.com/jobs/view/4454244013/",
        platform="linkedin",
    ) == (None, None, False)
    assert resolve_company_domain(
        source_url="https://acme.wd5.myworkdayjobs.com/Careers/job/123",
        platform="company_career_page",
    ) == (None, None, False)


@pytest.mark.asyncio
async def test_lookup_domain_info_rdap_parsing_and_error_handling() -> None:
    from app.domain import lookup_domain_info

    sample_rdap = {
        "objectClassName": "domain",
        "handle": "DO_772cdaaedfc452600b9aca1efb343234-RADIX",
        "ldhName": "yashcodes.tech",
        "status": ["client transfer prohibited"],
        "secureDNS": {"delegationSigned": False},
        "nameservers": [
            {"ldhName": "lars.ns.cloudflare.com"},
            {"ldhName": "kinsley.ns.cloudflare.com"},
        ],
        "events": [
            {"eventAction": "registration", "eventDate": "2026-05-09T04:28:40.023Z"},
            {"eventAction": "expiration", "eventDate": "2027-05-09T04:28:40.023Z"},
            {"eventAction": "last changed", "eventDate": "2026-05-14T04:30:05.381Z"},
        ],
        "entities": [
            {
                "roles": ["registrant"],
                "vcardArray": [
                    "vcard",
                    [
                        ["version", {}, "text", "4.0"],
                        ["org", {}, "text", "REDACTED FOR PRIVACY"],
                        ["adr", {"cc": "IN"}, "text", ["", "", "", "", "MH", "", ""]],
                    ],
                ],
            },
            {
                "roles": ["registrar"],
                "handle": "1913",
                "publicIds": [{"type": "IANA Registrar ID", "identifier": "1913"}],
                "vcardArray": [
                    "vcard",
                    [
                        ["version", {}, "text", "4.0"],
                        ["fn", {}, "text", "Namify Domains Inc"],
                    ],
                ],
                "entities": [
                    {
                        "roles": ["abuse"],
                        "vcardArray": [
                            "vcard",
                            [
                                ["version", {}, "text", "4.0"],
                                ["email", {}, "text", "abuse@namify.tech"],
                            ],
                        ],
                    }
                ],
            },
        ],
    }

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.get = AsyncMock(
        return_value=SimpleNamespace(status_code=200, json=lambda: sample_rdap)
    )

    with patch("app.domain.httpx.AsyncClient", return_value=fake_client):
        info = await lookup_domain_info(
            company_website="https://yashcodes.tech",
        )

    assert info.found is True
    assert info.lookup_status == "found"
    assert info.domain == "yashcodes.tech"
    assert info.domain_source == "company_website"
    assert info.rdap_url == "https://rdap.org/domain/yashcodes.tech"
    assert info.registrar_name == "Namify Domains Inc"
    assert info.registrar_iana_id == "1913"
    assert info.registrant_organization is None  # redacted value filtered out
    assert info.registrant_country == "IN"
    assert info.abuse_contact_email == "abuse@namify.tech"
    assert info.registration_date == "2026-05-09T04:28:40.023Z"
    assert info.expiration_date == "2027-05-09T04:28:40.023Z"
    assert info.domain_age_days is not None and info.domain_age_days >= 0
    assert info.nameservers == ["lars.ns.cloudflare.com", "kinsley.ns.cloudflare.com"]
    assert info.dnssec_signed is False

    # 404 yields not_found cleanly
    fake_client.get = AsyncMock(return_value=SimpleNamespace(status_code=404))
    with patch("app.domain.httpx.AsyncClient", return_value=fake_client):
        missing = await lookup_domain_info(company_website="https://missing-domain-xyz.com")
    assert missing.found is False
    assert missing.lookup_status == "not_found"

    # Reserved/local domain skips RDAP call cleanly
    reserved = await lookup_domain_info(
        contact_emails=["jobs@shieldsec.example.com"],
        source_url="http://127.0.0.1:8000/careers/dev",
        platform="company_career_page",
    )
    assert reserved.found is False
    assert reserved.lookup_status == "skipped_reserved_domain"


def test_extract_job_endpoint_attaches_domain_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas import DomainInfo, MCACompanyInfo

    monkeypatch.delenv("MCA_DATABASE_URL", raising=False)
    monkeypatch.setenv("MCA_DB_PASSWORD", "")

    fake_fetch = FetchResult(
        html=(
            "<html><body>"
            "<h2 class='top-card-layout__title'>Backend Engineer</h2>"
            "<a class='topcard__org-name-link' href='https://www.linkedin.com/company/yashcodes'>YashCodes</a>"
            "<div class='show-more-less-html__markup'><p>Contact hr@yashcodes.tech to apply.</p></div>"
            "</body></html>"
        ),
        source_url="https://www.linkedin.com/jobs/view/1234567890/",
        final_url="https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/1234567890",
        platform="linkedin",
        fetched_via="linkedin_guest_api",
        status_code=200,
    )
    fake_mca = MCACompanyInfo(matched=False, lookup_status="not_configured")
    fake_domain = DomainInfo(
        found=True,
        lookup_status="found",
        domain="yashcodes.tech",
        domain_source="contact_email",
        rdap_url="https://rdap.org/domain/yashcodes.tech",
        registrar_name="Namify Domains Inc",
        registration_date="2026-05-09T04:28:40.023Z",
        domain_age_days=220,
    )

    client = TestClient(app)
    with (
        patch("app.main.fetch_job_html", new=AsyncMock(return_value=fake_fetch)),
        patch("app.main.lookup_company_in_mca", new=AsyncMock(return_value=fake_mca)),
        patch("app.main.lookup_domain_info", new=AsyncMock(return_value=fake_domain)),
    ):
        resp = client.post(
            "/api/v1/extract-job",
            json={"url": "https://www.linkedin.com/jobs/view/1234567890/"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["domain_info"]["found"] is True
    assert body["domain_info"]["domain"] == "yashcodes.tech"
    assert body["domain_info"]["registrar_name"] == "Namify Domains Inc"



