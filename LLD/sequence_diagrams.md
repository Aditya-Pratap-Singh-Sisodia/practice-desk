# Practice Desk — Sequence Diagrams

## 1. Upload-to-Search End-to-End Sequence

```mermaid
sequenceDiagram
    actor User as Accountant (Browser)
    participant API as FastAPI API Process
    participant DB as PostgreSQL (Neon)
    participant Worker as Standalone Worker Process
    participant Gemini as Gemini API (Vision & Embed)

    User->>API: POST /api/clients/{cid}/documents (batch files + cookie + CSRF)
    API->>API: require_client_access(firm_id, cid) + atomic batch validation (bounded stream, magic bytes, quota, SHA-256)
    API->>DB: INSERT documents + document_blobs + processing_jobs (UNIQUE firm,cid,sha256)
    DB-->>API: Committed
    API-->>User: HTTP 202 Accepted {document_id, job_id, status: "queued"}

    Note over User,API: Meanwhile, previously Ready docs remain 100% searchable!

    Worker->>DB: Fair claim (per-firm pg_advisory_xact_lock + FOR UPDATE SKIP LOCKED, attempts++, lease+120s)
    DB-->>Worker: job_id (stage = extraction)
    Worker->>DB: Read document_blobs (outside long write tx)
    Worker->>Worker: Page-level router: Tier 1 (PyMuPDF + gutter tables) vs Tier 2 (Orientation + Vision)
    opt Scanned / image / mixed page
        Worker->>Gemini: generateContent (JSON OCR + handwritten notes + flagged_regions)
        Gemini-->>Worker: Structured page JSON + [ymin,xmin,ymax,xmax] boxes
    end
    Worker->>Worker: Convert bboxes -> [x0,y0,x1,y1], parse structured invoice & reconcile math
    Worker->>DB: Fenced TX (verify lease & doc): DELETE old pages -> INSERT document_pages -> UPDATE stage='indexing'

    Worker->>Worker: Clause/table chunking + boilerplate tag + cross-refs + party graph
    Worker->>Gemini: batchEmbedContents (768-d normalized vectors)
    Gemini-->>Worker: Embeddings
    Worker->>DB: Fenced Atomic TX (verify lease & doc): DELETE old chunks/parties -> INSERT chunks + parties -> status='ready' -> client.index_version += 1 -> job='done'
    DB-->>Worker: Committed

    User->>API: Poll GET /api/clients/{cid}/documents
    API-->>User: Document status="ready", index_version=vN+1
```

---

## 2. Transient Failure & Worker Crash Recovery (Zero Duplicates)

```mermaid
sequenceDiagram
    participant Worker1 as Worker Attempt 1
    participant DB as PostgreSQL
    participant Worker2 as Worker Attempt 2

    Worker1->>DB: Claim job (attempts=1, stage=extraction, lease_until=T+120s)
    Worker1->>DB: Stage 1 extraction commits pages & sets job.stage='indexing'
    Worker1->>Worker1: Stage 2 indexing hits transient error (timeout / 429 / fault_inject)
    Worker1->>DB: schedule_retry: status='queued', stage='indexing', next_run_at=T+2s
    Note over DB: Document is NOT marked ready; existing Ready docs unaffected

    Worker2->>DB: Claim due job at T+2s (attempts=2, stage='indexing')
    Worker2->>Worker2: Computes chunks + embeddings
    Worker2->>DB: Atomic TX: DELETE partial chunks/parties -> INSERT clean set -> status='ready' & index_version++
    Note over DB: Exact same chunk count as a clean run (idempotent!)
```

---

## 3. Scoped Chat, Cache HIT/MISS & Index-Version Invalidation

```mermaid
sequenceDiagram
    actor User as Accountant
    participant API as FastAPI Chat Router
    participant Cache as Scoped LRU+TTL Cache
    participant DB as PostgreSQL
    participant Gemini as Gemini Chat + Embed

    User->>API: POST /api/clients/{cid}/chat/ask ("Claim deadline?")
    API->>DB: Verify client access + read client.index_version (v3) + live coverage counts
    API->>Cache: GET key = sha256(firm|cid|ALL|v3|models|prompt_v|topK|norm_query)
    Cache-->>API: MISS
    API->>Gemini: Embed query (or query_embed_cache HIT)
    API->>DB: Hybrid FTS + Ready chunks + cross-ref expansion + Party Graph (WHERE firm,cid,status='ready')
    API->>Cache: SET key -> ranked evidence & party facts (TTL 900s, max 500)
    Note over API,DB: Read-only DB txn closed before external Gemini HTTP call (no write lock or idle-in-tx held)
    API->>Gemini: Grounded QA JSON prompt (<evidence> untrusted data tags)
    Gemini-->>API: {status, answer, claims[]}
    API->>API: Server-side quote verification against retrieved chunks
    API->>DB: Short TX: INSERT chat_session (if new) + chat_messages + query_log
    API-->>User: Answer + Verified Citations + cache.status="MISS" (v3)

    User->>API: Repeat exact same question
    API->>Cache: GET key (still v3)
    Cache-->>API: HIT (retrieval_ms ~ 0ms, skips DB/FTS/embed!)
    API->>Gemini: Grounded QA synthesis + quote verification
    API-->>User: Answer + Citations + cache.status="HIT" (v3)

    Note over DB: New document finishes indexing -> atomic client.index_version = v4
    User->>API: Repeat exact same question
    API->>Cache: GET key (now v4 -> different SHA-256!)
    Cache-->>API: MISS (stale v3 context is never returned!)
```
