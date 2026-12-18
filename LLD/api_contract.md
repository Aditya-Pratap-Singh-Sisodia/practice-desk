# Practice Desk — REST API & Extraction Output Contract

Base URL: `http://127.0.0.1:7860` (or deployed HTTPS URL). All authenticated endpoints accept either the `pd_session` httpOnly cookie (+ `X-CSRF-Token` header on mutating methods) or `Authorization: Bearer <access_token>`.

---

## 1. Authentication & Tenant Onboarding

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/health` | Public | Liveness check, DB dialect (`postgres`/`sqlite`), active models. |
| `POST` | `/api/auth/signup` | Public | Self-serve signup: creates a **brand-new isolated firm** + `owner` user + optional initial client workspace. Returns `201`. |
| `POST` | `/api/auth/login` | Public | Email/password sign-in; sets `pd_session` + `pd_csrf` cookies and returns `{access_token, csrf_token, user, firm, clients}`. |
| `POST` | `/api/auth/logout` | Cookie/Bearer | Clears session cookies. |
| `GET` | `/api/auth/me` | Required | Active `{user, firm, clients}` (filtered to authorized workspaces). |
| `GET` | `/api/auth/demo-accounts` | Public | Lists synthetic demo accounts when `SEED_DEMO_TENANTS=true`. |

## 2. Firm, Client Workspaces & Ops

| Method | Path | Role | Description |
|---|---|---|---|
| `GET` | `/api/clients` | Any authenticated | Lists accessible client workspaces with `index_version` and doc status counts. |
| `POST` | `/api/clients` | `owner`, `admin` | Creates a client workspace inside the caller's firm (`201`). |
| `GET` | `/api/firm/members` | `owner`, `admin` | Lists firm users and their assigned `client_ids`. |
| `POST` | `/api/firm/members` | `owner`, `admin` | Adds `admin`, `accountant`, or `client_user` inside the caller's firm (`201`). |
| `PUT` | `/api/firm/members/{user_id}/clients` | `owner`, `admin` | Updates assigned client workspaces for a firm member (rejects cross-firm IDs with `403`). |
| `GET` | `/api/ops` | `owner`, `admin` | Live firm backlog depth, oldest queued age, failure counts by stage, 24h query p50/p95, cache hit rate, and Gemini circuit-breaker state. |

## 3. Documents & Extraction (All enforce `require_client_access`)

| Method | Path | Status | Description |
|---|---|---|---|
| `POST` | `/api/clients/{client_id}/documents` | `202` | Multipart batch upload (`files[]`). Atomically validates every file via bounded streaming reads (magic bytes PDF/PNG/JPEG, 25 MB limit, 50-doc workspace quota) before writing anything to the DB (rejects invalid batches cleanly with `400`/`413`/`415` and zero partial commits), then applies SHA-256 exact-bytes dedupe. Optional query `?simulate_transient_failure=extraction\|indexing` for recovery testing. |
| `GET` | `/api/clients/{client_id}/documents` | `200` | Lists workspace documents with live status (`queued`/`processing`/`ready`/`failed`), `stage`, `failed_stage`, `error_code`, `warnings_count`, and job attempt history. |
| `GET` | `/api/clients/{client_id}/documents/{doc_id}` | `200` | Full inspectable extraction: structured invoice/register fields, reconciliation audit, parties, warnings, and per-page transcription/lines/tables/flagged regions. |
| `GET` | `/api/clients/{client_id}/documents/{doc_id}/export` | `200` | Full JSON extraction contract (`?download=1` adds `Content-Disposition: attachment`). |
| `GET` | `/api/clients/{client_id}/documents/{doc_id}/pages/{page_number}/image` | `200` | Server-side RBAC-checked PNG render matching stored normalized bbox coordinates (after rotation correction). |
| `POST` | `/api/clients/{client_id}/documents/{doc_id}/retry` | `202` / `409` | Enqueues safe idempotent retry for `failed` documents (`?stage=extraction\|indexing`). Returns `409 Conflict` if the document is already `ready` (preserving searchability & cache consistency) or has an active `queued`/`running` job. |
| `DELETE` | `/api/clients/{client_id}/documents/{doc_id}` | `200` | Deletes document & atomically increments `index_version` (denied `403` to `client_user`). |

## 4. Scoped Evidence Chat (All enforce `require_client_access`)

| Method | Path | Status | Description |
|---|---|---|---|
| `GET` | `/api/clients/{client_id}/chat/sessions` | `200` | Lists the authenticated user's chat sessions strictly inside `client_id`. |
| `POST` | `/api/clients/{client_id}/chat/sessions` | `201` | Creates a new client-isolated chat session. |
| `GET` | `/api/clients/{client_id}/chat/sessions/{session_id}/messages` | `200` | Returns message history for a session bound to `(firm_id, client_id, user_id)`. |
| `POST` | `/api/clients/{client_id}/chat/ask` | `200` | Body: `{question, session_id?, document_id?, nocache?}`. Searches ONLY `ready` docs in `(firm_id, client_id)` (or single `document_id`), returns grounded answer, verified citations, workspace coverage counts, cache status (`HIT`/`MISS`/`BYPASS`), and token/latency telemetry. |

---

## 5. Structured Extraction & Export JSON Contract

Example response from `GET /api/clients/{client_id}/documents/{doc_id}/export`:

```json
{
  "id": "uuid",
  "firm_id": "uuid",
  "client_id": "uuid",
  "filename": "02_timber_handwritten_scan.pdf",
  "doc_type": "invoice",
  "status": "ready",
  "stage": "ready",
  "failed_stage": null,
  "page_count": 2,
  "extraction": {
    "document_type": "invoice",
    "vendor": { "value": "Cedarline Timber Company", "page_number": 1, "bbox": [58.0, 134.0, 305.0, 148.0], "anchor": "Legal name: Cedarline Timber Company", "bbox_source": "vlm" },
    "vendor_gstin": { "value": "05DEMOX0205T1ZX", "page_number": 1, "bbox": [58.0, 150.0, 275.0, 163.0], "anchor": "05DEMOX0205T1ZX", "bbox_source": "vlm" },
    "buyer": { "value": "Juniper Transit", "page_number": 1, "bbox": [58.0, 270.0, 200.0, 283.0], "anchor": "Name: Juniper Transit", "bbox_source": "vlm" },
    "manufacturer": { "value": "Cedarline Timber Company", "page_number": 1, "bbox": [520.0, 302.0, 770.0, 315.0], "anchor": "Manufacturer: Cedarline Timber Company", "bbox_source": "vlm" },
    "invoice_number": { "value": "CT-205", "page_number": 1, "bbox": [520.0, 134.0, 680.0, 148.0], "anchor": "Document no.: CT-205", "bbox_source": "vlm" },
    "date": { "value": "02 DEC 2026", "page_number": 1, "bbox": [68.0, 74.0, 240.0, 88.0], "anchor": "02 DEC 2026", "bbox_source": "vlm" },
    "currency": "INR",
    "line_items": [
      {
        "id": "p1:vt1:r1",
        "sku": "CT-001",
        "description": "Kiln-dried pine board / lot 07",
        "hsn": "4407",
        "quantity": 10.0,
        "unit": "EA",
        "unit_price": 353.0,
        "tax_rate": "18%",
        "amount": 3530.0,
        "page_number": 1,
        "bbox": [41.0, 384.0, 955.0, 405.0],
        "anchor": "CT-001 | Kiln-dried pine board / lot 07 | 4407 | 10 EA | 353.00 | 18% | 3,530.00",
        "bbox_source": "vlm"
      }
    ],
    "page_subtotals": [{ "page_number": 1, "amount": 139876.0, "label": "Page subtotal" }],
    "net_taxable_value": { "value": 232036.0, "page_number": 2, "bbox": [680.0, 588.0, 820.0, 603.0] },
    "tax_lines": [{ "label": "IGST on taxable rows", "amount": 41766.48, "page_number": 2 }],
    "other_charges": [],
    "printed_total": { "value": 273877.48, "page_number": 2, "bbox": [680.0, 628.0, 820.0, 643.0] },
    "reconciliation": {
      "rows_counted": 24,
      "row_mismatches": 0,
      "computed_row_sum": 232036.0,
      "printed_subtotal": 232036.0,
      "tax_total": 41766.48,
      "other_charges_total": 0.0,
      "computed_total": 273802.48,
      "printed_total": 273877.48,
      "delta": 75.0,
      "reconciled": false
    }
  },
  "warnings": [
    {
      "type": "reconciliation_mismatch",
      "severity": "warning",
      "document_id": "uuid",
      "page_number": 2,
      "expected_total": 273802.48,
      "printed_total": 273877.48,
      "delta": 75.0,
      "message": "Reconciliation discrepancy: extracted rows (232,036.00) + taxes (41,766.48) + other charges (0.00) = INR 273,802.48, but printed total is INR 273,877.48 (mismatch INR +75.00). Printed total was preserved verbatim."
    }
  ],
  "parties": [
    { "role": "supplier", "legal_name": "Cedarline Timber Company", "gstin": "05DEMOX0205T1ZX", "gstin_valid_format": true, "page_number": 1 }
  ],
  "pages": [
    {
      "page_number": 1,
      "route": "vision",
      "rotation_applied": 0,
      "text": "...",
      "lines": [],
      "tables": [],
      "flagged_regions": [],
      "image_url": "/api/clients/{client_id}/documents/{doc_id}/pages/1/image"
    }
  ]
}
```
