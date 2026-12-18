# Practice Desk — Document Intelligence for Accountants

Self-serve multi-tenant SaaS for accounting practices to organize client workspaces, process dense invoices, registers, scans, and long agreements asynchronously in the background, audit arithmetic discrepancies deterministically, and answer plain-language questions with verifiable page-and-bounding-box citations.

---

## Live Demo & Reviewer Quick-Start

- **Live Demo URL:** https://practice-desk-trnd.onrender.com *(free-tier Render cold start may take ~30–50s on first visit; all seeded demo accounts below work directly on the login screen)*
- **Step-by-step walkthrough of all 5 assignment demos:** [DEMO.md](./DEMO.md)
- **Automated Evaluation Report (18 repeatable checks):** [eval/EVALUATION_REPORT.md](./eval/EVALUATION_REPORT.md)
- **Design Documentation:**
  - High-Level Design & Capacity Plan: [HLD/HLD.md](./HLD/HLD.md) · [HLD/diagrams.md](./HLD/diagrams.md)
  - Low-Level Design, API Contract & Sequences: [LLD/LLD.md](./LLD/LLD.md) · [LLD/api_contract.md](./LLD/api_contract.md) · [LLD/sequence_diagrams.md](./LLD/sequence_diagrams.md)
  - Architecture Decision Record & Known Limitations: [docs/DECISIONS.md](./docs/DECISIONS.md)

### Seeded Demo Accounts (`PracticeDesk#2026`)
| Firm (Tenant) | Email | Role | Assigned Client Workspaces |
|---|---|---|---|
| **Apex Advisory LLP** | `owner@apex-demo.test` | Owner | Juniper Transit, Meridian Venue Works, Cedar Fulfilment |
| **Apex Advisory LLP** | `analyst@apex-demo.test` | Accountant | Juniper Transit, Meridian Venue Works, Cedar Fulfilment |
| **Apex Advisory LLP** | `juniper.only@apex-demo.test` | Accountant | **Juniper Transit only** (`403` on Meridian & Cedar) |
| **Apex Advisory LLP** | `client.juniper@apex-demo.test` | Client User | **Juniper Transit only** (upload & chat; no delete/admin) |
| **Summit Tax Partners** | `owner@summit-demo.test` | Owner | Pine Studio (independent firm) |

Self-serve signup (`POST /api/auth/signup`) always creates a **brand-new isolated firm** (including 1-person solo practices) and can never attach to an existing firm.

---

## Architecture Highlights

1. **Strict Multi-Tenancy & Client RBAC (`app/tenancy.py`, `app/security.py`):**
   - Server-side `require_client_access` enforces both `firm_id` and `client_id` membership on every upload, status check, extraction detail, JSON export, rendered page image, retry, delete, and chat endpoint.
   - Sessions use an `httpOnly`, `SameSite=Lax` JWT cookie + double-submit `X-CSRF-Token` header (plus `Authorization: Bearer` for API/eval clients), so `<img src="/api/clients/.../pages/N/image">` enforces full RBAC without leaking tokens in URLs.
   - Switching clients resets chat state and rejects cross-workspace `session_id` reuse with `403`.
2. **Tiered Extraction & Deterministic Reconciliation (`app/extraction/`):**
   - **Tier 1 (Digital PDFs):** PyMuPDF word geometry + 1D vertical-gutter table projection (handles borderless/horizontal-ruled multi-page tables like the 173-row GST register and 30-row steel invoice) + side-by-side header card reading order + exact normalized `[x0, y0, x1, y1]` bboxes.
   - **Tier 2 (Scans, Images & Mixed Pages):** Page-level routing + auto-orientation (EXIF → Tesseract OSD → Gemini orientation pre-pass) + Gemini Vision structured OCR with explicit `[ymin, xmin, ymax, xmax] → [x0, y0, x1, y1]` conversion, handwritten note separation, and explicit illegible-region flagging (never guessing scribbles).
   - **Reconciliation Auditor (`reconciler.py`):** Deterministically audits per-row math, multi-page row sums vs net taxable, and `rows + taxes + other_charges` vs `printed_total` without ever mutating printed totals or coercing `null` to `0`.
3. **Durable Background Worker Process (`app/worker/`):**
   - Runs as a **separate OS process** (`python -m app.worker`), keeping API & chat responsive during heavy uploads.
   - Fair per-firm job claiming (`pg_advisory_xact_lock` per firm + `FOR UPDATE SKIP LOCKED` on PostgreSQL, capped at `MAX_ACTIVE_JOBS_PER_FIRM=2`), renewable leases + commit-time lease fencing + periodic stale-lease recovery, bounded retries (`max_attempts=3`, breaker-aware backoff + final-attempt Vision OCR fallback), atomic batch validation, exact-bytes SHA-256 deduplication (`UNIQUE(firm_id, client_id, sha256)`), and atomic readiness commits.
4. **Small-to-Big Hybrid Retrieval, Party Graph & Scoped Cache (`app/retrieval/`):**
   - Clause/sub-section chunking with parent-section context, boilerplate down-weighting, and cross-reference expansion (`Section 13.2` pulls overridden `Section 1`).
   - Hybrid RRF (`k=60`) combining DB FTS (`tsvector` GIN on Postgres / FTS5 on SQLite) + BM25 + `gemini-embedding-001` cosine similarity, paired with a block-scoped Party Graph (`document_parties`) that never leaks a supplier's GSTIN onto a manufacturer.
   - Prompt-injection-hardened `<evidence>` wrapping + server-side quote verification + two-gate honest `"Not found in the indexed documents."` refusal + circuit-breaker extractive fallback.
   - Scoped LRU+TTL retrieval & embedding cache keyed by `firm_id | client_id | scope_doc_id | workspace_index_version | embed_model | chat_model | prompt_version | top_k | norm_query`; `index_version` bumps atomically when any document becomes `Ready` or is deleted.

---

## Documented Input Limits

| Limit | Default | Behavior When Exceeded |
|---|---|---|
| Accepted formats | PDF, PNG, JPEG (verified by magic bytes, not extension) | Rejected with `HTTP 415` |
| Max file size | `25 MB` per file | Rejected with `HTTP 413` |
| Max PDF pages | `60` pages per PDF | Marked `Failed (extraction)` with `PAGE_LIMIT_EXCEEDED` |
| Max batch size | `20` files per upload request | Rejected with `HTTP 400` |
| Max docs per client workspace | `50` documents | Rejected with `HTTP 400` |
| Max image pixels | `40,000,000` pixels (decompression-bomb guard) | Marked `Failed (extraction)` |
| Encrypted / damaged PDFs | Rejected cleanly at extraction stage | Marked `Failed (extraction)` without disrupting sibling jobs |

---

## Running Locally

### 1. Setup
```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Optional: set GEMINI_API_KEY and/or DATABASE_URL (defaults to local SQLite WAL + FTS5)
```

### 2. Start the API Server and Standalone Worker (Two Terminals)
```bash
# Terminal 1 — FastAPI API & Web UI
uvicorn app.main:app --host 127.0.0.1 --port 7860

# Terminal 2 — Isolated Background Worker Process
python -m app.worker
```
*(Or set `RUN_WORKER_IN_PROCESS=true` in `.env` for single-terminal local dev.)*

Open **http://127.0.0.1:7860**.

### 3. Seed Demo Fixtures Through the Public API (Optional)
```bash
python scripts/seed_demo.py --base-url http://127.0.0.1:7860 --fixtures ./path/to/UBI_SDE_Dense_Demo_Fixtures
```

---

## Running Tests & Repeatable Evaluation

### Automated Unit & Integration Tests (Offline & Deterministic)
```bash
pytest -v
```
Tests run against SQLite by default and against PostgreSQL when `TEST_DATABASE_URL` is set (both run automatically in `.github/workflows/ci.yml`). Includes `28` offline tests (0 skips with synthetic `demo_fixtures/` included in the repo): automated route-coverage verifying every tenant endpoint returns `403` to cross-firm and unassigned callers, stored-XSS handler encoding checks, atomic batch validation, safe `409` retry gating, lease fencing, circuit-breaker backoff & OCR degradation, plus 4 self-generated unfamiliar-layout PDFs (`scripts/generate_extra_fixtures.py`).

### Live 18-Check Evaluation Suite
```bash
python eval/run_eval.py --base-url http://127.0.0.1:7860 --fixtures ./path/to/UBI_SDE_Dense_Demo_Fixtures
```
Writes observed pass/fail evidence to `eval/EVALUATION_REPORT.md`.

---

## Deployment (Render Free Docker / Self-Hosted Docker / HF Spaces Pro)

The `Dockerfile` bundles Python 3.12, `tesseract-ocr` (+ `osd`), and `start.sh` (running both `uvicorn` and `python -m app.worker`).

1. **Render (Free Docker Tier via `render.yaml` Blueprint — Recommended):**
   - In Render Dashboard → **New + → Blueprint**, connect this public GitHub repository (`render.yaml` is auto-detected).
   - Provide `DATABASE_URL` (Neon/Supabase Postgres) and `GEMINI_API_KEY`; `JWT_SECRET` is auto-generated and `COOKIE_SECURE=true` is pre-configured.
2. **Hugging Face Spaces (Docker SDK — requires HF Pro for Docker/Gradio runtime):**
   - Create a Docker Space, set Secrets `DATABASE_URL`, `GEMINI_API_KEY`, `JWT_SECRET`, and `COOKIE_SECURE=true`, and expose `app_port: 7860`.

---

## Tools, Libraries & External APIs Disclosure

- **Backend & Storage:** FastAPI, Uvicorn, SQLAlchemy 2.0, `psycopg` (Neon PostgreSQL in production / SQLite WAL + FTS5 locally), `PyJWT`, `bcrypt`, `httpx`.
- **Document Processing:** `PyMuPDF` (`fitz`), `pdfplumber`, `Pillow`, `pytesseract` / Tesseract OCR (optional local OSD + fallback), `reportlab` (synthetic extra-fixture generator for generalisation testing).
- **External AI APIs:** Google Gemini REST API (`gemini-3-flash-preview` dedicated to Vision OCR; `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite` / `gemini-3-flash-preview` fallback for grounded JSON Q&A & layout-agnostic parsing; `gemini-embedding-001` at 768 dimensions for dense retrieval). All demo fixtures are synthetic; no personal or real financial data is committed or transmitted.
- **Development Assistance:** Built and verified with AI coding assistance (Antigravity); all code, extraction math, tests, and evaluation runs were executed and inspected end-to-end.
