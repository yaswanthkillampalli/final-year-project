# ORF Job Posting Extractor API

Modular, asynchronous Python **FastAPI** microservice that accepts a job posting URL (`POST /api/v1/extract-job`) and returns structured job details in a strict JSON schema for an **Online Recruitment Fraud (ORF)** detection system.

## Project Structure

```text
app/
├── __init__.py
├── main.py               # FastAPI routes (/health, /api/v1/extract-job), CORS, error handlers
├── schemas.py            # Strict Pydantic request/response contracts
├── fetcher.py            # Stage 1: shared curl_cffi TLS & Playwright stealth transport
├── parser.py             # Stage 2: JSON-LD (extruct), trafilatura + Gemini fallback, ORF enrichment
├── mca.py                # Stage 3: PostgreSQL MCA company lookup & fuzzy name matching
├── domain.py             # Stage 3B: RDAP domain registration & age enrichment (rdap.org)
└── platforms/            # Per-platform URL, fetch, parse, and enrichment rules
    ├── __init__.py       # Ordered platform registry & URL detection (detect_platform)
    ├── base.py           # PlatformRules contract, FetchResult/FetchTransport, shared helpers
    ├── linkedin.py       # LinkedIn: Guest jobPosting API fetch + topcard HTML parsing + code#applyUrl
    ├── naukri.py         # Naukri: URL cleaning + Playwright XHR interception + jobDetails JSON parser
    ├── indeed.py         # Indeed: /viewjob normalization + embedded SSR JSON & DOM fallback parser
    └── generic.py        # Standard boards (Glassdoor, Wellfound, Internshala, Foundit) & ATS career pages
tests/
└── test_extractor.py
CONTRIBUTING.md           # Teammate setup, architecture guide, and Git/PR workflow
requirements.txt
.env.example
```

### Platform Rule Structure

Each platform module under `app/platforms/` follows the uniform `PlatformRules` contract in `app/platforms/base.py`:

| Platform | Module | Stage 1 Fetch Strategy | Stage 2 Parse Strategy | Stage 4 Enrichment Scope |
| :--- | :--- | :--- | :--- | :--- |
| **LinkedIn** | `app/platforms/linkedin.py` | Guest `jobPosting` API via `curl_cffi` (Playwright fallback) | BeautifulSoup top-card & criteria selectors (`json_ld` fallback) | Full Guest API HTML + `code#applyUrl` CTA |
| **Naukri** | `app/platforms/naukri.py` | Stealth Playwright XHR interception (`/jobapi/v4/job/{id}`) | `jobDetails` JSON (`placeholders` + v4 fallbacks) | `description_html` only (avoids site footer noise) |
| **Indeed** | `app/platforms/indeed.py` | `/viewjob?jk=` normalization + `curl_cffi` (Playwright fallback) | Embedded SSR JSON (`preloadedVJData` / `mosaic`) + DOM fallback | `description_html` only (avoids site footer noise) |
| **Others / ATS** | `app/platforms/generic.py` | Standard `curl_cffi` + Playwright fallback | Generic Schema.org JSON-LD + Gemini LLM fallback | Full page HTML |

## Setup Instructions

### 1. Activate the Virtual Environment & Install Dependencies

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

*(If creating a fresh environment from scratch: `python -m venv .venv`, activate it, then run `pip install -r requirements.txt`.)*

### 2. Install Playwright Chromium Browser

Playwright is used as the headless stealth fallback for JS-heavy SPAs or pages returning HTTP 403/429/503:

```powershell
playwright install chromium
```

### 3. Configure Environment Variables (`.env`)

Copy `.env.example` to `.env` and set your Google Gemini API key (used by Stage 2B `gemini-2.5-flash` structured fallback when JSON-LD is missing):

```powershell
Copy-Item .env.example .env
```

Edit `.env`:

```env
GEMINI_API_KEY=your_actual_gemini_api_key

# PostgreSQL MCA Master Data Database
MCA_DB_HOST=localhost
MCA_DB_PORT=5432
MCA_DB_NAME=mca_master_data
MCA_DB_USER=common
MCA_DB_PASSWORD=your_postgres_password_here
```

See [.env.example](.env.example) for optional overrides (`GEMINI_MODEL`, `FETCH_TIMEOUT_SECONDS`, `NAUKRI_TIMEOUT_SECONDS`, `CORS_ALLOW_ORIGINS`, `LOG_LEVEL`, `MCA_DB_SSLMODE`, `MCA_DB_TABLE`, `MCA_DATABASE_URL`).

#### Recommended PostgreSQL Indexes (for fast lookups on 3.7M+ rows)

```sql
CREATE INDEX IF NOT EXISTS idx_companies_name_norm ON companies (name_norm);
CREATE INDEX IF NOT EXISTS idx_companies_cin ON companies (cin);
-- Optional: enables Tier 3 pg_trgm similarity search (auto-detected by app/mca.py)
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX IF NOT EXISTS idx_companies_name_norm_trgm ON companies USING gin (name_norm gin_trgm_ops);
```

For adding new platform extractors, backend endpoints, or following the Git branching/PR workflow, see **[CONTRIBUTING.md](CONTRIBUTING.md)**.

### 4. Run the API Server

```powershell
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Interactive Swagger docs are available at `http://localhost:8000/docs`.

## API Endpoints

### `GET /health`

Returns service liveness, Gemini readiness, and MCA PostgreSQL connection status:

```json
{
  "status": "ok",
  "service": "orf-job-extractor",
  "gemini_configured": true,
  "mca_db_configured": true,
  "mca_db_connected": true
}
```

### `POST /api/v1/extract-job`

Request body:

```json
{
  "url": "https://www.linkedin.com/jobs/view/4454244013/"
}
```

Returns `JobDetailsResponse` (`200 OK`, including `mca_company_info` matched from the PostgreSQL `companies` table and `domain_info` fetched via RDAP `https://rdap.org/domain/<domain>`) or structured JSON error (`422` for invalid/expired/unparseable URLs, `502` when blocked upstream).

## Running Tests

```powershell
pytest -v
```
