# Practice Desk — High-Level Architecture Diagrams

## 1. End-to-End System Topology & Trust Boundaries

```mermaid
flowchart TB
    subgraph Clients["Client Layer (Browser SPA / API Clients)"]
        U1["Firm A: Owner / Accountant / Client User"]
        U2["Firm B: Independent Accounting Practice"]
    end

    subgraph Edge["API & Tenant Enforcement Plane (Stateless Horizontal Scale)"]
        GW["HTTPS Reverse Proxy + Rate Limiter"]
        API["FastAPI Server\nJWT (httpOnly Cookie + CSRF / Bearer)\nrequire_client_access(firm_id, client_id)"]
        OPS["/api/ops Telemetry\n(Queue Age, p95 Latency, Cache Hit, Breaker)"]
    end

    subgraph Data["Tenant-Scoped Persistence Plane (Every Row Carries firm_id + client_id)"]
        PG[("PostgreSQL (Neon / HA Prod)\nFirms, Users, Clients, Memberships\nDocuments, Jobs (SKIP LOCKED)\nPages, Chunks (tsvector GIN + Vectors)\nParty Graph, Chat Sessions")]
        OBJ[("Blob / Object Store\nPrototype: document_blobs bytea\nProd: S3 s3://bucket/firm/client/sha256")]
        CACHE[("Scoped LRU+TTL Cache\nPrototype: In-Process LRU\nProd: Redis Cluster\nKey: firm|client|scope|index_version|models|query")]
    end

    subgraph Workers["Isolated Background Worker Plane (Separate OS Process / K8s Pools)"]
        CLAIM["Fair Per-Firm Claimer\nCap: MAX_ACTIVE_JOBS_PER_FIRM\nRenewable Leases + Stale-Lease Recovery"]
        ROUTER["Page-Level Tiered Router"]
        T1["Tier 1: Digital PDF Engine\nPyMuPDF Words + Gutter Table Extractor\nExact [x0,y0,x1,y1] BBoxes"]
        T2["Tier 2: Vision OCR Engine\nOrientation Fix + Gemini Vision\nHandwriting + Illegible Region Flags\nTesseract Fallback"]
        AUDIT["Layout-Agnostic Invoice Parser\n+ Deterministic Arithmetic Reconciler"]
        IDX["Small-to-Big Chunker + Party Graph\n+ Gemini Batch Embeddings\nAtomic Commit: status=ready & index_version++"]
    end

    subgraph External["External AI Dependencies (Circuit-Breaker Protected)"]
        VLM["Gemini Vision & Chat Models\n(Primary + Fallback Chain)"]
        EMB["Gemini Embedding Model (768-d)"]
    end

    U1 --> GW
    U2 --> GW
    GW --> API
    API --> OPS
    API -->|Auth, RBAC, 202 Upload, Ready-Only Search| PG
    API -->|Original Bytes & Auth-Gated Page PNGs| OBJ
    API -->|Context & Query-Embedding Cache| CACHE
    API -->|Grounded Q&A + Quote Verification| VLM
    API -->|Query Embedding| EMB

    PG -->|Fair SKIP LOCKED Claim| CLAIM
    CLAIM --> ROUTER
    OBJ --> ROUTER
    ROUTER -->|Digital Pages| T1
    ROUTER -->|Scanned / Image / Mixed Pages| T2
    T2 <-->|Breaker + Fallback| VLM
    T1 --> AUDIT
    T2 --> AUDIT
    AUDIT --> IDX
    IDX <-->|Batch Embed / Lexical Fallback| EMB
    IDX -->|Atomic Replace + Ready Flip + v++| PG
```

---

## 2. Multi-Tenant Isolation & RBAC Boundary Model

```mermaid
flowchart LR
    subgraph FirmA["Tenant 1: Apex Advisory LLP (firm_id = A)"]
        OA["Owner / Admin\n(Firm-wide client access)"]
        AA["Accountant A\n(Assigned: Juniper, Meridian, Cedar)"]
        AJ["Accountant B\n(Assigned: Juniper ONLY)"]
        CJ["Client User\n(Assigned: Juniper ONLY\nNo Delete / No Admin)"]

        W1["Workspace: Juniper Transit\nindex_version = vN"]
        W2["Workspace: Meridian Venue Works\nindex_version = vM"]
        W3["Workspace: Cedar Fulfilment\nindex_version = vK"]

        OA --> W1 & W2 & W3
        AA --> W1 & W2 & W3
        AJ --> W1
        CJ --> W1
        AJ -. "403 Forbidden (server enforced)" .-> W2
        CJ -. "403 Forbidden (server enforced)" .-> W2
    end

    subgraph FirmB["Tenant 2: Summit Tax Partners (firm_id = B)"]
        OB["Owner\n(Firm B only)"]
        W4["Workspace: Pine Studio"]
        OB --> W4
    end

    OB -. "403 Forbidden (cross-firm denied on API, images, exports, citations)" .-> W2
    OA -. "403 Forbidden" .-> W4
```

---

## 3. Production Queue Fairness, Backpressure & Alerting Architecture

```mermaid
flowchart LR
    UP["Batch Uploads (All Firms)"] --> API["API Tier\nMagic-Byte Check + SHA-256 Dedupe\nHTTP 202 Accepted"]
    API --> Q_DIG["Digital Extraction Queue\n(Fast CPU Path ~0.2s/page)"]
    API --> Q_OCR["Vision OCR Queue\n(Per-Firm Token Bucket:\n30 pages/min sustained, 120 burst)"]

    Q_DIG --> W_DIG["Digital Worker Pool\n(Autoscale on oldest_age > 180s)"]
    Q_OCR --> W_OCR["Vision Worker Pool\n(Per-Firm Active Cap + Fair Claim)\n(Autoscale on oldest_age > 300s)"]

    W_OCR --> CB{"Gemini Circuit Breaker"}
    CB -->|Closed / Half-Open| GEM["Gemini Vision API\n(Primary -> Fallback Model)"]
    CB -->|Open / 429 Saturated| BACKOFF["Bounded Exponential Backoff\nOR Local Tesseract OCR Fallback\n(Never Blocks Digital Queue)"]

    W_DIG --> MET["Metrics & Alerts\noldest_queued_age_s\nfailed_by_stage\nchat_p95_ms\ncache_hit_rate"]
    W_OCR --> MET
```
