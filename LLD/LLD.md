# Practice Desk — Low-Level Design (LLD)

Detailed engineering design covering the relational data model, server-side RBAC enforcement, background job state machine, deduplication & idempotent retries, citation/bounding-box traceability, and scoped cache invalidation.

---

## 1. Relational Data Model

Every tenant-owned table carries `firm_id` (and `client_id` for workspace-scoped entities) so every query enforces both boundaries explicitly via `ClientScope`. Primary keys are UUIDv4 strings to prevent enumeration.

```mermaid
erDiagram
    firms ||--o{ users : contains
    firms ||--o{ client_workspaces : owns
    users ||--o{ client_memberships : assigned
    client_workspaces ||--o{ client_memberships : grants
    client_workspaces ||--o{ documents : stores
    documents ||--|| document_blobs : raw_bytes
    documents ||--o{ processing_jobs : tracks
    documents ||--o{ document_pages : extracts
    documents ||--o{ document_chunks : indexes
    documents ||--o{ document_parties : graphs
    client_workspaces ||--o{ chat_sessions : scopes
    chat_sessions ||--o{ chat_messages : logs

    firms {
        string id PK
        string name
        datetime created_at
    }
    users {
        string id PK
        string firm_id FK
        string email UK
        string full_name
        string password_hash
        string role
    }
    client_workspaces {
        string id PK
        string firm_id FK
        string name
        int index_version
    }
    client_memberships {
        string id PK
        string firm_id FK
        string client_id FK
        string user_id FK
    }
    documents {
        string id PK
        string firm_id FK
        string client_id FK
        string sha256
        string filename
        string content_type
        string doc_type
        string status
        string stage
        string failed_stage
        json extraction
        json warnings
    }
    processing_jobs {
        string id PK
        string document_id FK
        string firm_id
        string status
        string stage
        int attempts
        int max_attempts
        datetime next_run_at
        string lease_owner
        datetime lease_until
        string fault_inject
    }
    document_pages {
        string id PK
        string document_id FK
        int page_number
        string route
        int rotation_applied
        text text
        json lines
        json tables
        json flagged_regions
    }
    document_chunks {
        string id PK
        string document_id FK
        int page_number
        string kind
        string section_title
        string section_ref
        text parent_context
        text content
        json bbox
        json refs
        bool boilerplate
        bytes embedding
    }
    document_parties {
        string id PK
        string document_id FK
        string role
        string legal_name
        string gstin
        bool gstin_valid_format
        int page_number
        json bbox
    }
```

### Critical Constraints & Indexes
- `documents`: `UNIQUE(firm_id, client_id, sha256)` (`uq_doc_bytes_per_client`) — guarantees exact-bytes deduplication even under concurrent HTTP uploads.
- `client_memberships`: `UNIQUE(client_id, user_id)`.
- `document_pages`: `UNIQUE(document_id, page_number)`.
- `processing_jobs`: composite index `ix_jobs_claim (status, next_run_at)` + `firm_id` index for fast fair claiming.
- Full-text search index:
  - **PostgreSQL:** `GIN (to_tsvector('english', coalesce(section_title, '') || ' ' || content))` on `document_chunks`.
  - **SQLite:** synced FTS5 virtual table `chunks_fts(chunk_id, firm_id, client_id, document_id, section_title, content)`.

---

## 2. Server-Side Access Control & RBAC Matrix

Authentication accepts **either** an `httpOnly`, `SameSite=Lax` JWT session cookie (`pd_session`) paired with a double-submit CSRF header (`X-CSRF-Token` matching `pd_csrf` on `POST`/`PUT`/`PATCH`/`DELETE`), **or** `Authorization: Bearer <token>` for programmatic API/eval clients. Using an `httpOnly` cookie ensures `<img>` page-preview requests and citation deep links enforce full server-side authentication without exposing JWTs in URLs.

| Action / Resource | `owner` / `admin` | `accountant` (assigned client) | `accountant` (unassigned client) | `client_user` (own client) | Other Firm User |
|---|---|---|---|---|---|
| `POST /api/auth/signup` | Creates brand-new isolated firm (never joins an existing firm) | — | — | — | — |
| `POST /api/clients` | Allow (own firm) | `403` | `403` | `403` | `403` |
| `GET/POST/PUT /api/firm/members*` | Allow (own firm only) | `403` | `403` | `403` | `403` |
| `GET /api/ops` | Allow (own firm) | `403` | `403` | `403` | `403` |
| Upload / List / Inspect / Export / Page Image / Retry (failed only; `409` on ready/active) | Allow (any firm client) | Allow | **`403`** | Allow | **`403`** |
| `DELETE /api/clients/{cid}/documents/{id}` | Allow | Allow | **`403`** | **`403`** | **`403`** |
| Chat Sessions & `/chat/ask` | Allow | Allow | **`403`** | Allow | **`403`** |
| Reuse Client A's `session_id` in Client B | **`403`** | **`403`** | **`403`** | **`403`** | **`403`** |

**Defense in Depth:**
1. Every `/api/clients/{client_id}/...` route depends on `require_client_access`, returning `ClientScope(firm_id, client_id, user)`.
2. `scope.get_document(db, doc_id)` and page-image lookups always filter by `(firm_id, client_id)`.
3. Production startup (`COOKIE_SECURE=true`) enforces `validate_security_config()`, refusing to boot with default/weak `JWT_SECRET`.
4. Frontend (`app/static/app.js`) treats all uploaded document text as untrusted data: `esc()` escapes `& < > " '` and all inline handler arguments use `attrJson()` inside double-quoted attributes, preventing stored XSS via document content.
5. `tests/test_tenancy_rbac.py::test_cross_firm_and_unassigned_same_firm_route_matrix` dynamically inspects `app.routes` and verifies **every** client-scoped route returns `403` to both cross-firm and same-firm unassigned callers.

---

## 3. Job State Machine, Fairness, Deduplication & Retry Rules

### State Machine

```mermaid
stateDiagram-v2
    [*] --> Queued: HTTP 202 Upload / Manual Retry
    Queued --> Processing_Extracting: Fair Claim (attempts += 1, lease += 120s)
    Processing_Extracting --> Processing_Indexing: Pages & Extraction Committed
    Processing_Extracting --> Queued: Transient Error & attempts < max_attempts (max(backoff, breaker_cooldown))
    Processing_Extracting --> Processing_Indexing: Final-Attempt Vision Degrades to OCR Fallback
    Processing_Extracting --> Failed_Extraction: Permanent Error (Corrupt/Encrypted/PageLimit) OR attempts >= max_attempts
    Processing_Indexing --> Ready: Atomic Commit (Chunks + FTS + Parties + index_version += 1)
    Processing_Indexing --> Queued: Transient Error & attempts < max_attempts
    Processing_Indexing --> Failed_Indexing: attempts >= max_attempts
    Processing_Extracting --> Queued: Worker Crash -> Lease Expired & attempts < max_attempts
    Processing_Indexing --> Queued: Worker Crash -> Lease Expired & attempts < max_attempts
    Failed_Extraction --> Queued: Manual Retry or Re-upload Exact Bytes
    Failed_Indexing --> Queued: Manual Retry (resumes at indexing)
```

### Deduplication Rules
1. **Exact same bytes, same workspace, doc is `queued`/`processing`/`ready`:** returns existing `document_id` with `deduplicated: true`. Zero new rows, zero duplicate chunks or search hits. Concurrent identical uploads are guarded by `UNIQUE(firm_id, client_id, sha256)` + `IntegrityError` recovery.
2. **Exact same bytes, same workspace, existing doc is `failed`:** re-queues the existing `document_id` (`requeued_from_failed: true`) without duplicating the document record.
3. **Same filename, different bytes (including PNG vs rotated JPEG of the same scan):** different SHA-256 → creates a brand-new `document_id`. Filename is never a dedupe key.

### Idempotency, Lease Fencing & Crash-Survival Rules
- **Increment `attempts` at claim time** (not on error), guaranteeing even a worker `SIGKILL` crash loop stops cleanly at `max_attempts = 3`.
- **Safe retry gating (`POST /retry`):** Returns `409 Conflict` if the document is already `ready` (so previously indexed documents never disappear from search or leave stale cache entries) or already has an active `queued`/`running` job (preventing duplicate concurrent jobs). Only `failed` documents may be manually retried.
- **Breaker-aware retry backoff & final-attempt fallback:** Transient LLM/429/breaker-open errors set `next_run_at = now + max(base_backoff, retry_after_s, breaker.cooldown_remaining_s())` so jobs do not exhaust retries during a 60s breaker cooldown. On the final attempt (`attempts == max_attempts`), Vision OCR degrades gracefully to local Tesseract `ocr_fallback` (emitting a `degraded_ocr_fallback` warning), mirroring embedding degradation to `lexical_only_fallback`.
- **Distributed per-firm fairness:** On PostgreSQL, `claim_next_job` acquires a single-firm `pg_advisory_xact_lock` per short claim transaction (deadlock-free), re-checks the firm's active count against `MAX_ACTIVE_JOBS_PER_FIRM`, and claims with `FOR UPDATE SKIP LOCKED`.
- **Commit-time lease fencing & mid-job deletion guard:** Both Stage 1 and Stage 2 commits (as well as `schedule_retry` and `fail_permanent`) lock the job row (`FOR UPDATE` on Postgres) and verify `job.status == 'running' AND job.lease_owner == worker_id` and that the `Document` still exists. A slow worker that lost its lease—or whose document was deleted mid-flight—aborts silently without overwriting newer work or scheduling spurious retries.
- **Stage 1 (`extraction`):** runs PDF parsing / Vision OCR / reconciliation *outside* any DB transaction, then opens a short fenced transaction: `DELETE document_pages WHERE document_id = :id` → insert new pages → update `documents` metadata & `job.stage = 'indexing'`.
- **Stage 2 (`indexing`):** chunks text/tables and calls Gemini `batchEmbedContents` *outside* any DB transaction, then opens **one atomic fenced transaction**: `DELETE document_chunks / chunks_fts / document_parties` → insert fresh rows → flip `documents.status = 'ready'` → increment `client_workspaces.index_version += 1` → mark `processing_jobs.status = 'done'`.
- **No long DB transactions on `/chat/ask`:** Chat validation runs read-only, releases the DB transaction before external embedding/LLM HTTP calls, and creates the `ChatSession` + `ChatMessage` + `QueryLog` rows in one short commit afterward.
- **What survives a restart:** All documents, raw blobs (`document_blobs`), job queue state, extracted pages, chunks, parties, and chat history live in PostgreSQL (Neon). On worker restart, `recover_stale_leases()` resets any `running` job whose `lease_until < now` back to `queued` (or `failed` if `attempts >= max_attempts`).

---

## 4. Citation, Bounding-Box & Entity-Role Mapping

### Canonical Coordinate System
Every stored bounding box uses normalized `[x0, y0, x1, y1]` on a `0..1000` scale relative to the **post-orientation** page image served by `/pages/{page_number}/image`:
- **Digital PDFs (`bbox_source: "pdf_text"`):** extracted directly from PyMuPDF word rectangles. Even when Gemini assists with unfamiliar invoice headers, scalar fields return `anchor` text that the server maps deterministically back to exact PyMuPDF word bboxes via `locate_anchor()`.
- **Vision OCR (`bbox_source: "vlm"`):** Gemini returns `[ymin, xmin, ymax, xmax]` (0..1000). `gemini_box_to_xyxy()` strictly converts it to `[x0, y0, x1, y1]` after rotating the image upright, and the UI renders vision boxes with a dashed purple border to denote approximation.

### Citation Traceability & Verification
Every answer claim returned by `app/retrieval/qa.py` must reference an `evidence_id` (`E1..Ek` or `P1..Pm`) from the retrieved passages and provide a verbatim `quote`. Before returning HTTP `200`, `_verify_quote_in_text()` verifies the quote against the actual retrieved chunk text; unverified claims are dropped, and if no verified citations survive, the answer degrades to `"Not found in the indexed documents."`.

Each verified citation includes:
- `document_id`, `filename`, `page_number` (1-based), `section_title`, `quote`, `parent_context`, `bbox`, `chunk_id`, and `deep_link` (`#/c/{client_id}/d/{doc_id}?page={page_number}`).

---

## 5. Scoped Search Cache & Invalidation Design

- **What is reused:** Two bounded LRU+TTL layers (`app/retrieval/cache.py`):
  1. `query_embed_cache`: caches query embeddings keyed by `sha256(firm_id | client_id | embed_model | norm_query)`.
  2. `retrieval_cache`: caches ranked evidence chunks, cross-referenced clauses, and party-graph facts keyed by:
     ```text
     sha256(firm_id | client_id | scope_doc_id_or_ALL | workspace_index_version |
            embed_model | chat_model | prompt_version | top_k | normalized_query)
     ```
- **Limits:** `max_entries = 500` (LRU eviction), `ttl_s = 900` (15 minutes), explicit bypass via `nocache: true`.
- **Observability:** Every `/chat/ask` response returns `cache: {status: "HIT"|"MISS"|"BYPASS", key_prefix, index_version, retrieval_ms, saved_ms, embed_cache_status, ttl_s, max_entries}`.
- **Invalidation guarantees (zero stale evidence):**
  - New document becomes `Ready` → `workspace.index_version += 1` inside the same DB commit → key changes immediately → guaranteed `MISS`.
  - Document deleted → `workspace.index_version += 1` inside the delete commit → guaranteed `MISS`.
  - Filter changes (`scope_doc_id`), model changes (`embed_model`/`chat_model`), or prompt changes (`prompt_version`) → all included in the key → guaranteed `MISS`.
  - Final LLM prose is intentionally not cached across requests, avoiding frozen hallucinations while still skipping redundant DB/FTS/embedding/ranking work on repeats.
