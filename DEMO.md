# Practice Desk — Reviewer Demo Walkthrough

Step-by-step script covering all **5 required demonstrations** from the assignment brief.

### Seeded Demo Credentials
All seeded accounts share the demo password: **`PracticeDesk#2026`** (also clickable directly from the Login screen).

| Firm (Tenant) | Email | Role | Authorized Client Workspaces |
|---|---|---|---|
| **Apex Advisory LLP** | `owner@apex-demo.test` | Owner | Juniper Transit, Meridian Venue Works, Cedar Fulfilment |
| **Apex Advisory LLP** | `analyst@apex-demo.test` | Accountant | Juniper Transit, Meridian Venue Works, Cedar Fulfilment |
| **Apex Advisory LLP** | `juniper.only@apex-demo.test` | Accountant | **Juniper Transit ONLY** (denied 403 on Meridian & Cedar) |
| **Apex Advisory LLP** | `client.juniper@apex-demo.test` | Client User | **Juniper Transit ONLY** (upload & chat; no delete / no admin) |
| **Summit Tax Partners** | `owner@summit-demo.test` | Owner | Pine Studio (completely separate firm) |

---

## Demo 1 — Digital & Scanned Invoice Extraction + Handwriting & Discrepancies
1. Sign in as **`owner@summit-demo.test`** (Summit Tax Partners → **Pine Studio**).
2. Inspect **`01_text_invoice.pdf`** (digital):
   - Shows 3 structured line items (`11,590.00`), Handling (`300.00`), and `Printed Total: INR 11,890.00` with **Arithmetic Reconciled ✓** and zero false-positive warnings.
   - Exact blue PyMuPDF bounding boxes highlight each row/field when clicked.
3. Inspect **`03_scanned_invoice.png`** (vision scan):
   - Shows **3 line items** summing to `3,240.00` vs **Printed Total `3,250.00`** — flagged prominently with **`reconciliation_mismatch (+10.00)`** while keeping `3,250.00` untouched.
   - **Page Transcription** & amber overlay display the readable handwritten note **`Recheck freight`**.
   - **Warnings & Flags** & red overlay flag the illegible zig-zag scribble without guessing its text.
4. Also check **`timber_invoice_handwritten_rotated.jpg`** (auto-rotated **90° CW**, 16 rows, `printed_total: null` because page 1 has only a page subtotal) or switch to Apex → **Juniper Transit** → **`02_timber_handwritten_scan.pdf`** (24 rows, GSTIN `05DEMOX0205T1ZX`, `+75.00` reconciliation mismatch).

## Demo 2 — Buried Clause in 24-Page Agreement + Conflict/Override + Honest No-Answer
1. Sign in as **`owner@apex-demo.test`** and switch to **Cedar Fulfilment**.
2. Open **Evidence Chat** and click the sample question:
   > *"What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"*
3. Observe:
   - Returns **14 calendar days after the scheduled delivery date**, explicitly noting that **Section 13.2 (Schedule C, Page 13)** overrides the general **30-calendar-day** deadline on Page 1, and that **`01_cold_chain_service_notice.pdf`** explicitly states it does *not* change or state the deadline.
   - Telemetry bar confirms only focused top passages (~2k–3.5k prompt tokens) were sent — **never** the full 24-page agreement.
   - Click the `[02_vendor_agreement_24_pages.pdf · p.13]` citation chip → jumps straight to Page 13 with the exact clause highlighted.
4. Ask an unanswerable question:
   > *"What late-payment interest rate applies under the vendor agreement?"*
   - Returns **`Not found in the indexed documents.`** (`Not Found` badge).

## Demo 3 — Concurrent Upload + Search, Deduplication, Corrupted File Isolation & Fault Recovery
1. Stay in **Evidence Chat** (or **Documents & Queue**) and upload a fresh file (e.g., any PDF or image) — observe immediate **`HTTP 202 Accepted`** while existing Ready documents remain 100% searchable (the chat coverage banner displays `"N doc(s) still processing — excluded until Ready"` until the worker finishes).
2. Re-upload the **exact same bytes** (even renamed) → badge shows **`Deduplicated (Exact Bytes Already Indexed)`**, returning the identical `document_id` with zero duplicate search hits.
3. Upload **`corrupted_invoice_expected_failure.pdf`** alongside a valid PDF → corrupted PDF fails cleanly at **`Failed · extraction`** (`CORRUPTED_PDF`) while the valid sibling finishes **`Ready`**.
4. Select **Demo fault hook: `Fail attempt 1 @ indexing`** and upload a new file → attempt 1 fails transiently, schedules bounded retry (`2s`), and attempt 2 completes **`Ready`** with zero duplicate chunks (visible in **Warnings & Job Trail**).
5. Ask the same chat question twice → observe **`Cache: MISS (vN)`** followed by **`Cache: HIT (vN · retrieval 0ms)`**, then upload/finish a new document → `index_version` increments to `v(N+1)` and the same question automatically recomputes (**`Cache: MISS (vN+1)`**).

## Demo 4 — Repeatable Automated Evaluation & Test Suite
- Run the offline deterministic test suite (`28` tests across tenancy route matrix, XSS/JWT security guards, atomic batch upload, safe retry gating, dedupe, lease fencing & recovery, circuit-breaker OCR fallback, extraction, reconciler, cache):
  ```bash
  pytest -v
  ```
- Run the live 18-check evaluation script against local or deployed URL (generates `eval/EVALUATION_REPORT.md`):
  ```bash
  python eval/run_eval.py --base-url http://127.0.0.1:7860 --fixtures ./demo_fixtures
  ```

## Demo 5 — Two Independent Firms, Client Switching & Strict Access Denial
1. Signed in as **`owner@apex-demo.test`**:
   - Select **Juniper Transit** → ask *"Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?"* → **Northforge Steelworks** (steel), **Cedarline Timber Company** (`05DEMOX0205T1ZX`), **Dockstep Industrial Footwear** (supplier) / **Lockstep Footwear Works** (manufacturer — no GSTIN stated).
   - Switch client dropdown to **Meridian Venue Works** (notice chat history clears cleanly!) → ask *"Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? Cite the supplier's bill and the manufacturer's registration separately."* → **Rivetlane Metals Distribution** (supplier bill `01_steel_distributor_invoice.pdf`, p.1) vs **Arcbeam Rolling Works** + **`05DEMOX0105A1ZX`** (manufacturer registration `03_manufacturer_registration_scan.pdf`, p.1) cited separately!
2. In Meridian, open any document and click **Copy Deep Link** (`/#/c/{meridian_id}/d/{doc_id}?page=1`).
3. Sign out and sign in as **`juniper.only@apex-demo.test`** (same firm, unassigned to Meridian), then open that exact copied link → server returns **`403 Forbidden`** and the UI shows an explicit access-denied banner.
4. Sign in as **`owner@summit-demo.test`** (different firm) and open that same link → server returns **`403 Forbidden`**. While Summit uploads a new file in Pine Studio, Apex's accountants continue querying Juniper/Meridian/Cedar with zero interruption!
