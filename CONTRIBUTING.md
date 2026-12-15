# Developer & Teammate Contribution Guide

Welcome to the **ORF Job Posting Extractor API** repository. This guide walks you through setting up the backend locally, adding new features or platform extractors cleanly, and following our Git branching, committing, and Pull Request workflow.

---

## 1. Prerequisites

- **Python 3.12+** (`python --version`)
- **Git** (`git --version`)
- A **Google Gemini API key** (for Stage 2B LLM structured fallback when a job page has no JSON-LD)

---

## 2. First-Time Local Setup

### Step 1: Clone the Repository

```powershell
git clone https://github.com/yaswanthkillampalli/final-year-project.git
cd final-year-project
```

### Step 2: Create and Activate a Virtual Environment

**Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

> If PowerShell blocks script execution (`UnauthorizedAccess`), run this once for your user account, then re-run `.\.venv\Scripts\Activate.ps1`:
>
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
> ```

**macOS / Linux (Bash/Zsh):**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### Step 3: Install Python Dependencies

```powershell
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Step 4: Install Playwright Chromium

Playwright + `playwright-stealth` is used for Naukri XHR interception and headless fallback on JS-rendered SPAs or anti-bot pages:

```powershell
playwright install chromium
```

### Step 5: Configure Environment Variables (`.env`)

Copy `.env.example` to `.env` (`.env` is gitignored — **never commit secrets**):

**Windows (PowerShell):**

```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**

```bash
cp .env.example .env
```

Open `.env` and add your Gemini API key:

```env
GEMINI_API_KEY=your_actual_gemini_api_key
```

*(Note: `database/mca_master_data.db` is excluded from Git via `.gitignore` because of its size. If you are working on MCA verification features, request the database file separately and place it at `database/mca_master_data.db`.)*

### Step 6: Verify Everything Works Locally

Run the automated test suite first:

```powershell
pytest -v
```

Start the FastAPI development server:

```powershell
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Verify in a second terminal or browser:

- Health check: `http://localhost:8000/health`
- Interactive Swagger docs: `http://localhost:8000/docs`

Quick test request (PowerShell):

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/api/v1/extract-job" `
  -Method Post `
  -ContentType "application/json" `
  -Body '{"url": "https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3"}'
```

Quick test request (`curl` / Bash):

```bash
curl -X POST http://localhost:8000/api/v1/extract-job \
  -H "Content-Type: application/json" \
  -d '{"url": "https://in.indeed.com/viewjob?jk=61649dcb5dd39ee3"}'
```

---

## 3. Backend Architecture & Where to Add Code

```text
app/
├── main.py               # FastAPI routes (/health, /api/v1/extract-job), CORS, error handlers
├── schemas.py            # Strict Pydantic request/response models (JobDetailsResponse, etc.)
├── fetcher.py            # Stage 1: shared curl_cffi & Playwright stealth transport
├── parser.py             # Stage 2: JSON-LD (extruct), trafilatura + Gemini fallback, ORF regex enrichment
└── platforms/
    ├── __init__.py       # Ordered PLATFORM_REGISTRY & detect_platform(url)
    ├── base.py           # PlatformRules contract, FetchResult, ExtractedDraft, shared helpers
    ├── linkedin.py       # LinkedIn Guest API rules
    ├── naukri.py         # Naukri Playwright XHR interception rules
    ├── indeed.py         # Indeed SSR embedded JSON + DOM fallback rules
    └── generic.py        # Standard boards (Glassdoor, Wellfound, etc.) & ATS career portals
tests/
└── test_extractor.py     # Unit and integration tests
```

### Important Design Rules (Read Before Editing)

1. **Keep `JobDetailsResponse` backward-compatible**: When adding fields in `app/schemas.py`, always give new fields defaults (e.g., `Optional[str] = None`) so existing extractors and API consumers do not break.
2. **Never crash with HTTP 500 on external site blocks**: Raise `InvalidJobUrlError` (`422`) for invalid/expired URLs or `FetchBlockedError` (`502`) for upstream blocks/timeouts. `app/main.py` automatically serializes them into `ErrorResponse`.
3. **Always run Playwright through `transport.run_playwright_task(...)` / `transport.open_stealth_page()`**: On Windows, `uvicorn --reload` uses `SelectorEventLoop`, which breaks `async_playwright()` unless bridged to `ProactorEventLoop` via `app/fetcher.py`.
4. **Never leak site footer links/emails**: If a platform renders recommended jobs or support emails (`support@board.com`) in its full page HTML, override `select_enrichment_html(...)` on its `PlatformRules` class to return `draft.description_html`.

---

### How to Add a Standard Job Board (JSON-LD + Gemini Fallback Only)

If the new site only needs domain detection and already works with standard `curl_cffi` → Playwright fallback + Schema.org JSON-LD / Gemini:

1. Open `app/platforms/generic.py` and add a `StandardBoardPlatform` instance:

```python
MYBOARD_PLATFORM = StandardBoardPlatform(
    name="myboard",
    board_hosts=("myboard.com",),
    exact_hosts=("myboard.com",),
)
```

2. Export and register it in `app/platforms/__init__.py` inside `PLATFORM_REGISTRY` **before** `COMPANY_CAREER_PAGE_PLATFORM` and `OTHER_PLATFORM` (order matters because `COMPANY_CAREER_PAGE_PLATFORM` matches `/jobs/` paths!).
3. Add a test case in `tests/test_extractor.py` for `detect_platform(...)`.

---

### How to Add a Custom Platform Extractor (Fetch + Parse Rules)

If the new platform needs custom headers, XHR interception, or custom HTML/JSON parsing:

#### Step 1: Create `app/platforms/<platform_name>.py`

Subclass `PlatformRules` from `app.platforms.base`:

```python
"""Custom platform rules for ExampleJobs."""

from __future__ import annotations

from bs4 import BeautifulSoup

from app.platforms.base import (
    ExtractedDraft,
    FetchResult,
    PlatformRules,
    clean_text,
    extract_raw_host,
    has_core_fields,
    html_to_clean_text,
)


class ExampleJobsPlatform(PlatformRules):
    name = "examplejobs"
    board_hosts = ("examplejobs.com",)

    def matches_url(self, url: str) -> bool:
        host = extract_raw_host(url)
        return host == "examplejobs.com" or host.endswith(".examplejobs.com")

    def parse(self, fetch_result: FetchResult, draft: ExtractedDraft) -> bool:
        soup = BeautifulSoup(fetch_result.html, "lxml")
        title_el = soup.select_one("h1.job-title")
        company_el = soup.select_one(".company-name")
        desc_el = soup.select_one(".job-description")

        if not (title_el or company_el or desc_el):
            return False

        draft.extraction_method = "examplejobs_html"
        if title_el:
            draft.job_title = clean_text(title_el.get_text(" ", strip=True))
        if company_el:
            draft.company_name = clean_text(company_el.get_text(" ", strip=True))
        if desc_el:
            draft.description_html = str(desc_el)
            draft.job_description = html_to_clean_text(draft.description_html)

        return has_core_fields(draft)

    def select_enrichment_html(self, fetch_result: FetchResult, draft: ExtractedDraft) -> str:
        # Optional: scope email/link regex extraction to job description only
        return draft.description_html or fetch_result.html


EXAMPLEJOBS_PLATFORM = ExampleJobsPlatform()
```

*(Need custom Stage 1 fetching? Override `async def fetch(self, url, *, source_url, transport: FetchTransport) -> FetchResult` — see `app/platforms/naukri.py` or `app/platforms/linkedin.py` as reference.)*

#### Step 2: Register in `app/platforms/__init__.py`

Import `EXAMPLEJOBS_PLATFORM` and place it inside `PLATFORM_REGISTRY` **before** `COMPANY_CAREER_PAGE_PLATFORM`:

```python
from app.platforms.examplejobs import EXAMPLEJOBS_PLATFORM

PLATFORM_REGISTRY: tuple[PlatformRules, ...] = (
    LINKEDIN_PLATFORM,
    NAUKRI_PLATFORM,
    INDEED_PLATFORM,
    EXAMPLEJOBS_PLATFORM,
    # ... standard boards ...
    COMPANY_CAREER_PAGE_PLATFORM,
    OTHER_PLATFORM,
)
```

#### Step 3: Write Unit Tests in `tests/test_extractor.py`

Mock network/browser calls (do not depend on live external URLs inside `pytest`), test `detect_platform`, `parse_job_details`, and error handling (`422` / `502`), then run:

```powershell
pytest -v
```

---

### How to Add a New API Endpoint or Verification Module (e.g., MCA Check / Auth)

1. Add request/response Pydantic models in `app/schemas.py`.
2. Implement business logic in a focused module under `app/` (for example `app/mca.py` or `app/auth.py`).
3. Wire the route or dependency in `app/main.py`.
4. Add `TestClient` tests in `tests/test_extractor.py` (or a new `tests/test_<module>.py`) and update `.env.example` if you introduce new environment variables.

---

## 4. Git Workflow: Branching, Committing & Pull Requests

**Golden rule:** Never commit or push directly to `main`. Every change goes through a feature/fix branch and a Pull Request (PR).

### Branch Naming Convention

| Prefix | Use For | Example |
| :--- | :--- | :--- |
| `feat/` | New features, new platform extractors, new endpoints | `feat/glassdoor-parser` |
| `fix/` | Bug fixes | `fix/naukri-salary-parse` |
| `refactor/` | Code cleanup without behavior change | `refactor/parser-helpers` |
| `test/` | Adding or fixing tests | `test/indeed-edge-cases` |
| `docs/` | Documentation updates | `docs/setup-guide` |

### Step 1: Sync `main` and Create a Branch

```powershell
git checkout main
git pull origin main
git checkout -b feat/your-short-feature-name
```

### Step 2: Develop, Test, and Check What Changed

Before staging anything, run tests and inspect `git status`:

```powershell
pytest -v
git status
```

> Double-check that `.env`, `debug.log`, `__pycache__/`, and `database/mca_master_data.db` are **NOT** listed in `git status`.

### Step 3: Stage & Commit Using Conventional Commits

Format: `<type>(<scope>): <short imperative summary>`

Good commit messages:
- `feat(platforms): add custom extractor for foundit`
- `fix(indeed): parse remote work location label`
- `feat(api): add MCA company verification endpoint`
- `test(naukri): add unit test for 410 expired job`
- `docs: add teammate setup and PR instructions`

Stage and commit your files:

```powershell
git add app/ tests/ requirements.txt
git commit -m "feat(platforms): add custom extractor for foundit"
```

### Step 4: Sync With Latest `main` Before Pushing

If teammates merged changes into `main` while you were working:

```powershell
git fetch origin
git rebase origin/main
```

*(If a merge conflict occurs, resolve the conflict in your editor, run `git add <file>`, then `git rebase --continue`, and re-run `pytest -v`.)*

### Step 5: Push Your Branch and Open a Pull Request (PR)

Push your branch to GitHub:

```powershell
git push -u origin feat/your-short-feature-name
```

**Option A — Open PR on GitHub Web UI:**
1. Open `https://github.com/yaswanthkillampalli/final-year-project` in your browser.
2. Click **Compare & pull request** on the banner for your pushed branch.
3. Set **base:** `main` ← **compare:** `feat/your-short-feature-name`.
4. Fill in the PR description using this checklist:

```markdown
## Summary
- What this PR adds or fixes

## Changes
- `app/platforms/...`: ...
- `tests/...`: ...

## Verification
- [ ] `pytest -v` passes locally (paste summary, e.g. `25 passed`)
- [ ] Tested live endpoint via `/docs` or `curl` (attach sample JSON if schema/output changed)
- [ ] Verified `.env` or secrets are not included
```

5. Request review from a teammate, wait for approval, and merge into `main`.

**Option B — Open PR via GitHub CLI (`gh`), if installed:**

```powershell
gh pr create --base main --title "feat(platforms): add custom extractor for foundit" --body "Adds Foundit rules and unit tests. Verified with pytest -v."
```

### Step 6: Clean Up After Your PR Is Merged

```powershell
git checkout main
git pull origin main
git branch -d feat/your-short-feature-name
```
