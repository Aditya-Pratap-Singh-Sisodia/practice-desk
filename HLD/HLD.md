# Practice Desk — High-Level Design (HLD)

This document describes how **Practice Desk** works as a deployed prototype today and how the same architecture scales cleanly to **thousands of accountants across independent firms** during GST / tax filing weeks without tenant cross-contamination or noisy-neighbor starvation.

---

## 1. Production-Scale Assumptions

| Dimension | Steady State | Peak Filing Week (Last 5 Days of Month/Quarter) |
|---|---|---|
| Accounting firms (tenants) | 1,000 firms (mix of solo CPAs and 20-seat practices) | 1,000 firms |
| Active users (accountants + client users) | 5,000 active users (~1,200 concurrent) | 5,000 active users (~2,500 concurrent) |
| Client workspaces | 50,000 workspaces (~50 clients/firm avg) | 50,000 workspaces |
| Document inflow | 40,000 docs/day (~120,000 pages/day) | **150,000 docs/day (~450,000 pages/day; ~18 pages/s peak burst)** |
| Document mix | 60% digital PDFs (avg 3p), 40% scans/images/mixed (avg 2p) | 60% digital (~270k pages/day), 40% vision OCR (~180k pages/day) |
| Query traffic | 60,000 Q&A requests/day (~10 QPS peak) | **200,000 Q&A requests/day (~60 QPS sustained, 120 QPS peak)** |
| Repeat-query ratio | ~30–40% (multiple accountants checking same client filing pack) | ~45% |
| Average original file size | 250 KB | 300 KB (~45 GB/day raw inflow; ~1.1 TB/year) |

---

## 2. System Topology & Tenant Boundaries

See [diagrams.md](./diagrams.md) for the full Mermaid topology, tenant isolation boundaries, and scaling diagrams.

### End-to-End Request Paths
1. **Upload Path (Synchronous Ack, Async Processing):**
   - Browser / API client authenticates via JWT (`httpOnly` cookie + CSRF double-submit token, or `Authorization: Bearer`).
   - API verifies `(firm_id, client_id)` authorization via `require_client_access` before touching storage or DB.
   - Sniffs magic bytes (`%PDF-`, PNG, JPEG), enforces size (`25 MB`), batch (`20`), and workspace quota (`50` docs).
   - Computes SHA-256 and enforces exact-bytes deduplication via `UNIQUE(firm_id, client_id, sha256)`.
   - Persists original bytes (Postgres `bytea` in prototype; **S3/GCS with `kms` per-firm encryption prefix `s3://bucket/{firm_id}/{client_id}/{sha256}`** in production) and inserts a `processing_jobs` row.
   - Returns **HTTP `202 Accepted`** immediately with `{document_id, job_id, status: "queued"}` (< 80 ms p95).
2. **Background Extraction & Indexing Path (Isolated Process / Worker Pools):**
   - Workers run in **separate OS processes** (prototype: `python -m app.worker`; production: autoscaled Kubernetes Deployments split into **Digital CPU Pool** and **Vision I/O Pool**).
   - Every PDF page is classified individually (`digital` vs `vision`). Digital pages never pay VLM cost or latency.
   - All network/compute work executes **outside** any DB transaction.
   - Indexing atomically replaces chunks + FTS + `document_parties`, flips `document.status = 'ready'`, and increments `client_workspaces.index_version += 1` inside one short transaction.
3. **Evidence Search & Chat Path (Read-Heavy, Strictly Scoped):**
   - Queries strictly filter `WHERE firm_id = :fid AND client_id = :cid AND doc.status = 'ready'` (+ optional `doc_id`).
   - Checks scoped LRU+TTL retrieval cache (prototype: in-process; production: **Redis Cluster** keyed identically by `sha256(firm_id|client_id|scope_doc_id|index_version|embed_model|chat_model|prompt_version|top_k|norm_query)`).
   - Runs Hybrid RRF (DB FTS + dense cosine) + cross-reference clause expansion + Party Graph (`document_parties`).
   - Sends only focused top-K passages (~2k–4k tokens, never whole 24-page PDFs) wrapped in `<evidence>` data tags to the LLM, then verifies every cited quote server-side before returning.
   - Every citation links to `/api/clients/{client_id}/documents/{doc_id}/pages/{page}/image`, which re-validates firm + client access on every request.

---

## 3. Independent Scaling Strategy

Each plane has a completely different resource bottleneck and scales independently:

| Component | Bottleneck | Prototype Implementation | Production Scaling Mechanism |
|---|---|---|---|
| **API / Chat Service** | Async HTTP I/O, JSON serialization, DB reads | Uvicorn FastAPI process (`app/main.py`) | Stateless horizontal pods behind ALB/NGINX; autoscale on p95 latency / active connections (3 → 30 pods). |
| **Digital Extraction Workers** | CPU (PyMuPDF + coordinate table parsing) | Separate OS process (`python -m app.worker`) | Dedicated CPU worker deployment; autoscale via KEDA on `digital_queue_oldest_age_s` (2 → 20 pods). |
| **Vision OCR Workers** | External VLM latency & rate limits (I/O-bound) | Separate worker slots with per-firm fairness | Dedicated async OCR worker deployment consuming an OCR-only queue; bounded by global VLM quota + per-firm token buckets (4 → 40 pods). |
| **Database (Metadata + Queue)** | Transactional writes + scoped reads | Neon Serverless PostgreSQL (`FOR UPDATE SKIP LOCKED`) | Primary Postgres + Read Replicas for chat/document list reads; queue offloaded to SQS FIFO / Redis Streams once throughput > 500 jobs/sec. |
| **Search & Vector Index** | Lexical + cosine top-K per workspace | Postgres GIN `tsvector` + float32 vectors (or SQLite FTS5 locally) | Postgres + `pgvector` HNSW (partitioned by `firm_id` / filtered by `client_id`) up to ~50M chunks; OpenSearch / Qdrant multi-tenant collections beyond 50M chunks. |
| **Object & Page Render Store** | Storage & image egress | Postgres `bytea` + on-demand PyMuPDF LRU | S3 Standard + Intelligent-Tiering for originals; on-demand Lambda/image-proxy cached behind short-TTL private CloudFront signed URLs. |
| **Retrieval & Embedding Cache** | Memory & repeated-query traffic | In-process `ScopedLRUCache` (500 entries, 15m TTL) | Shared Redis Cluster (`allkeys-lru`, 15m TTL, same `index_version`-prefixed keys). |

---

## 4. Observability: Detecting Growing Backlogs & Slower Queries

The prototype already exposes real-time firm telemetry at `GET /api/ops` (rendered in the **Ops & Telemetry** UI tab). In production, these exact metrics export to Prometheus/OpenTelemetry with alerting SLOs:

| Signal | Metric Name | Warning Alert | Critical / Page Alert | Automated Mitigation |
|---|---|---|---|---|
| **Backlog age (most sensitive!)** | `pd_queue_oldest_queued_age_seconds{tier}` | `> 180s` (digital) / `> 300s` (vision) | `> 600s` | KEDA scales worker pool up; notify ops if VLM quota saturated. |
| **Queue depth & inflow vs drain** | `pd_queue_depth{tier}`, `pd_jobs_completed_per_min` | Enqueue rate > drain rate for 10 min | Depth > 10,000 | Trigger burst workers; apply per-firm OCR throttling. |
| **Stale lease / crash rate** | `pd_jobs_lease_recovered_total` | `> 5 / 5 min` | `> 20 / 5 min` | Inspect OOMKills / PDF parser crash on specific poison file. |
| **Stage failure rate** | `pd_jobs_failed_total{stage=extraction\|indexing}` | `> 3%` over 10 min | `> 10%` | Distinguish corrupt user uploads (4xx-class) from infra/indexing faults. |
| **Query latency** | `pd_chat_latency_ms{quantile="0.95"}` | `p95 > 3,000 ms` | `p95 > 6,000 ms` | Check DB slow-query log, cache hit rate drop, and LLM upstream latency. |
| **Cache efficiency** | `pd_retrieval_cache_hit_rate` | `< 20%` during business hours | Redis errors > 1% | Check cache memory pressure / unexpected `index_version` churn. |
| **Upstream VLM/LLM health** | `pd_llm_breaker_state`, `pd_llm_429_rate` | `429 > 5%` | `breaker == open` | Auto-route to fallback model or local OCR; switch chat to extractive fallback. |

---

## 5. Bounding OCR Work & Noisy-Neighbor Protection

During filing week, one large firm may drop 500 scanned bills at once while a solo CPA uploads a single urgent invoice. Four layered guards prevent starvation:

1. **Per-Firm Active-Job Concurrency Cap (implemented in prototype):**
   - `MAX_ACTIVE_JOBS_PER_FIRM` (default `2` per worker pool; e.g. `10` at production scale) guarantees one firm can never occupy all global worker slots.
   - The claim query (`_pick_fair_firm_order`) sorts eligible firms by **(fewest currently running jobs, oldest queued job)** — weighted fair queuing at the DB layer!
   - On PostgreSQL, each firm claim runs inside a short transaction guarded by a per-firm `pg_advisory_xact_lock` (one firm lock per transaction, eliminating deadlock risk) before re-checking active count and executing `FOR UPDATE SKIP LOCKED`, preventing distributed worker pools from racing past `MAX_ACTIVE_JOBS_PER_FIRM`.
2. **Tiered Queue Separation (Digital vs Vision):**
   - At scale, digital PDFs (< 0.2s/page, CPU-only) and scanned vision pages (~2–4s/page, external VLM) consume separate queues so an OCR backlog **never delays clean digital PDFs**.
3. **Per-Firm OCR Token Bucket (Production):**
   - Redis sliding-window token bucket per `firm_id`: e.g., **30 vision pages/min sustained, 120-page burst** (configurable per plan). Excess vision pages stay `queued` with a clear ETA rather than burning global VLM RPM quota.
4. **Hard Input Guardrails (implemented in prototype):**
   - `25 MB` max file size, `60` pages max per PDF, `50` docs per client workspace, `40M` pixel decompression-bomb cap, and strict magic-byte validation at the edge.

---

## 6. Degraded Mode: Slow or Unavailable OCR / Model Dependencies

Practice Desk treats every external AI API as an unreliable dependency:

1. **Circuit Breaker (`app/llm.py`):**
   - Tracks consecutive transient errors (`429`, `5xx`, timeouts). After `5` consecutive failures, opens for `60s` (`half_open` probe afterward).
2. **Multi-Model Fallback Chain (`app/config.py`, `app/llm.py`):**
   - Vision OCR (`gemini-3-flash-preview`) and grounded Q&A / invoice structuring (`gemini-3.5-flash-lite`) automatically fall back across `gemini-3.1-flash-lite → gemini-3-flash-preview → gemini-flash-lite-latest` on retryable `429`/`5xx`/`404` responses before tripping the circuit breaker.
3. **Extraction Path Under Outage:**
   - **Digital PDFs** continue extracting and indexing at 100% speed (zero dependency on Vision OCR; embeddings degrade cleanly to `lexical_only_fallback` on the final retry attempt and can be backfilled once the embedding API recovers).
   - **Vision/Scanned PDFs**: on early attempts (`attempts < max_attempts`), transient LLM or open-breaker errors schedule `next_run_at` using `max(base_backoff, retry_after_s, breaker.cooldown_remaining_s())` so retries wait out a 60s breaker cooldown instead of burning all attempts immediately. If the outage persists through the final attempt (`attempts == max_attempts`), Vision OCR degrades gracefully to local Tesseract `ocr_fallback` (when installed) and attaches a `degraded_ocr_fallback` warning so reviewers know to verify the scan rather than losing the job silently.
4. **Chat Path Under Outage:**
   - Retrieval continues via DB FTS + existing stored vectors (previously indexed documents stay 100% searchable!).
   - If the chat LLM breaker is open, `app/retrieval/qa.py` switches seamlessly to **extractive cited fallback** — returning verified top passages, party-graph facts, and exact clickable citations with a `degraded_mode: "llm_unavailable"` banner.

---

## 7. Storage, Indexing & Cost Trade-Offs

### Trade-Off Summary

| Decision | Prototype Choice | Production Choice | Why / Trade-Off |
|---|---|---|---|
| **Original Files** | Postgres `bytea` (`document_blobs`) | **S3 / R2** + lifecycle archival | Zero extra vendor setup in prototype (~3 MB demo data) while surviving container restarts on HF Spaces; S3 cuts cost by >10× at TB scale (`$0.023/GB-mo`). |
| **Page Preview PNGs** | On-demand PyMuPDF render + 80-item LRU | On-demand render + private CloudFront cache | Avoids storing 5–10× larger raster PNGs for pages no accountant ever opens. |
| **Search Index** | Postgres `tsvector` GIN + `float32` cosine (SQLite FTS5 locally) | Postgres + `pgvector` HNSW → OpenSearch/Qdrant >50M chunks | Single transactional store gives **ACID atomic readiness** (zero dual-write drift between DB status and search index!). Move to dedicated vector DB only when chunk count exceeds single-cluster RAM (~50M chunks). |
| **Extraction Pipeline** | Tiered: PyMuPDF/gutter-table for digital + Gemini Vision for scans | Same tiered router + batch VLM API for bulk non-urgent scans | **60% of accounting PDFs are digital exports** (Tally, Zoho, GST portal). Routing them through Tier 1 saves ~60% of VLM cost and gives pixel-exact bboxes instead of approximate VLM boxes. |
| **Cache Granularity** | Cache **retrieval + assembled context** + query embedding (not final LLM prose) | Same in Redis | Avoids freezing a bad answer while eliminating embedding + DB/vector work on repeat queries. `index_version` in key makes invalidation O(1) and race-free. |

### Estimated Production Monthly Cost (5,000 Accountants / 1,000 Firms)
Assuming ~1.5M docs/month (~4.5M pages/month; 40% = 1.8M vision pages) and ~2.5M queries/month (35% cache hit rate):
- **Compute (API + Digital + OCR K8s nodes):** ~$450/mo
- **Managed PostgreSQL (HA Primary + Read Replica + storage):** ~$380/mo
- **Redis Cluster (cache + rate-limit token buckets):** ~$90/mo
- **S3 Object Storage (2 TB + egress):** ~$65/mo
- **Vision OCR + Embeddings + Grounded Chat (Flash-tier pricing, digital-first routing, compact 3k-token RAG context):** ~$420–$650/mo
- **Total:** **~$1,400–$1,650 / month** ≈ **\$0.28–\$0.33 per active accountant / month** (comfortably profitable at typical accounting SaaS ARPU of \$25–\$50/seat).
