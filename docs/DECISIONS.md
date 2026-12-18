# Architecture & Implementation Decisions (ADR-Lite)

Concise record of the key trade-offs made in Practice Desk so every choice is transparent and easy to discuss or evolve.

### ADR-01: Managed PostgreSQL (Neon) in Production + SQLite for Offline Tests
- **Context:** Free container hosts like Hugging Face Spaces and Render use ephemeral local disks; storing SQLite on container disk loses uploads and jobs on restart.
- **Decision:** Run Neon Serverless PostgreSQL in production (`FOR UPDATE SKIP LOCKED`, `tsvector` GIN full-text index, `bytea` blobs for prototype scale) while keeping SQLite WAL + FTS5 behind a thin dialect branch for zero-config local dev and CI. GitHub Actions runs `pytest` against **both** SQLite and a real PostgreSQL service container.
- **Trade-off:** Keeping raw bytes in `document_blobs` works cleanly for a prototype (< 50 MB total) with zero extra vendor keys, while `HLD/HLD.md` maps `document_blobs` 1:1 to S3 + CloudFront at scale.

### ADR-02: Separate OS Worker Process (`python -m app.worker`)
- **Context:** Running PDF parsing / table extraction in threads inside Uvicorn contends on Python's GIL and degrades chat latency when another firm uploads a batch.
- **Decision:** Run FastAPI (`uvicorn`) and the background worker (`python -m app.worker`) as two separate OS processes inside the container (`start.sh`), communicating solely through PostgreSQL.
- **Trade-off:** Slightly more startup wiring than in-process threads, but gives genuine isolation for Demo #5 ("one firm queries while another uploads") and mirrors production Kubernetes worker pools.

### ADR-03: `httpOnly` Cookie JWT + CSRF (with Bearer Fallback)
- **Context:** The Evidence Viewer renders page images via `<img src="/api/clients/{cid}/documents/{id}/pages/{p}/image">`. Standard `<img>` tags cannot attach `Authorization: Bearer` headers, and putting tokens in query strings leaks credentials into logs and referrer headers.
- **Decision:** Store the JWT in an `httpOnly`, `SameSite=Lax` cookie (`pd_session`) paired with a double-submit CSRF header (`X-CSRF-Token`) on state-changing browser requests, while still supporting `Authorization: Bearer` for programmatic API/eval clients.

### ADR-04: Deterministic Coordinate Geometry for Digital Tables & BBoxes
- **Context:** Testing `pdfplumber`'s default line detector against the real fixtures revealed that horizontal-ruled/shaded accounting tables (such as the 173-row GST register and 30-row steel invoice) lack vertical grid lines and collapsed into a single column. Meanwhile, asking VLMs for bounding boxes on digital PDFs introduces coordinate jitter and wastes tokens.
- **Decision:** Use PyMuPDF word geometry + 1D vertical-gutter projection for digital tables and reading-order card splitting (left column top-to-bottom before right column). When Gemini assists with unfamiliar invoice layouts, it returns text anchors that the server resolves deterministically to exact PyMuPDF word boxes. For vision scans, Gemini's `[ymin, xmin, ymax, xmax]` boxes are strictly converted to `[x0, y0, x1, y1]` and visually distinguished with a dashed purple border.

### ADR-05: Block-Scoped Party Graph Alongside Hybrid RAG
- **Context:** Accounting questions frequently contrast near-identical entities across roles (e.g., supplier *Dockstep* vs manufacturer *Lockstep*, or distributor *Rivetlane* vs manufacturer *Arcbeam* whose GSTIN sits in a separate scanned registration).
- **Decision:** Extract a structured `document_parties` table at index time with a strict rule: **a GSTIN binds only to the entity in the same labelled block** and never propagates across roles. Chat injects matching Ready-doc party facts alongside hybrid RRF chunks and enforces server-side quote verification.

### ADR-06: Cache Prepared Retrieval Context (Not Final LLM Prose)
- **Context:** Caching final LLM answers risks freezing a suboptimal phrasing or bypassing model/prompt updates, whereas skipping caching wastes embedding and DB retrieval work on repeated queries.
- **Decision:** Cache (a) query embeddings and (b) retrieved ranked context + cross-refs + party facts, keyed by `firm_id | client_id | scope_doc_id | workspace_index_version | embed_model | chat_model | prompt_version | top_k | norm_query`. Incrementing `index_version` atomically inside the `status='ready'` (and `DELETE`) commit makes stale evidence structurally impossible.

### ADR-07: Lease Fencing, Breaker-Aligned Backoff & Untrusted-Data UI Hardening
- **Context:** In multi-worker production setups, a paused worker can lose its lease and wake up to commit stale pages, a 60s circuit breaker outage would burn short 2s/6s retries before recovery, and raw document strings rendered inside inline JS attributes risk stored XSS.
- **Decision:** Every worker stage commit and failure handler re-checks `job.status == 'running' AND job.lease_owner == worker_id` (`FOR UPDATE` on Postgres) and document existence before writing; transient LLM retries respect `breaker.cooldown_remaining_s()` and degrade Vision OCR to local Tesseract fallback on the final attempt; `POST /retry` returns `409 Conflict` for `ready` or active jobs; and the SPA encodes all inline-handler arguments via `attrJson()` (`esc(JSON.stringify(v))` with single quotes escaped) inside double-quoted attributes.

### Known Limitations & Next Steps
1. **Scanned-page bounding-box precision:** Vision bounding boxes (`bbox_source: "vlm"`) are approximate (~±1–2%). Next step: align VLM tokens with Tesseract/PaddleOCR word polygons for pixel-exact highlights and per-field confidence scores.
2. **In-process cache across multiple API replicas:** The prototype uses an in-process LRU+TTL cache; horizontally scaling the API tier requires swapping the `ScopedLRUCache` backend to Redis with the exact same `index_version`-prefixed keys.
3. **Async backfill of embeddings after prolonged outage:** If the Gemini embedding API is down across all 3 retry attempts, a document gracefully finishes indexing in `lexical_only_fallback` mode so accountants aren't blocked; a scheduled backfill job would populate dense vectors once the circuit breaker closes.
