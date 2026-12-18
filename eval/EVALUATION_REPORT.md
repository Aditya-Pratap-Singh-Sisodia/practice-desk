# Practice Desk — Repeatable Evaluation Report

- **Run timestamp:** 2026-12-18 05:50 UTC
- **Target:** `https://practice-desk-trnd.onrender.com`
- **Database:** `postgres` | **Models:** `{'vision': 'gemini-3-flash-preview', 'chat': 'gemini-3.5-flash-lite', 'embed': 'gemini-embedding-001'}`
- **Result:** **18 / 18 checks passed**

Re-run anytime against local or live deployment:
```bash
python eval/run_eval.py --base-url https://practice-desk-trnd.onrender.com --fixtures ./demo_fixtures
```

## Check Results (18 Repeatable Checks)

| ID | Area | Input | Expected Result | Observed Result | Status |
|---|---|---|---|---|---|
| E1 | Extraction | 01_text_invoice.pdf | 3 rows, total 11,890.00, reconciled=True, 0 warnings | rows=3, total=11890.0, charges=300.0, reconciled=True, warns=0 | **PASS** |
| E2 | Extraction | 01_steel_tax_invoice.pdf (2 pages) | 30 rows, ignore p1 subtotal 55,613, final 112,406.80 reconciled | rows=30, total=112406.8, tax=17146.8, reconciled=True | **PASS** |
| E3 | Vision OCR | 03_scanned_invoice.png | QP-2026-031, +10.00 mismatch, 'Recheck freight', >=1 flagged squiggle | total=3250.0, delta=10.0, note=True, flagged=1 | **PASS** |
| E4 | Vision OCR | 02_timber_handwritten_scan.pdf (2p) | 24 rows, GSTIN 05DEMOX0205T1ZX, mismatch +75.00 | rows=24, gstin=05DEMOX0205T1ZX, computed=273802.48, printed=273877.48, delta=75.0 | **PASS** |
| E5 | Orientation | timber_invoice_handwritten_rotated.jpg | rot=90° CW, 16 rows, total=null, distinct from PNG | rot=90°, rows=16, total=None, png_vs_jpg_distinct=True | **PASS** |
| E6 | Dense Table | 04_GST_sectionwise_invoice_register.pdf | 173 rows matching footer, 4 sections (B2B/B2C/CREDIT/AMEND) | rows=173, verified=True, sections={'B2B': 119, 'CREDIT': 21, 'AMEND': 20, 'B2C': 13} | **PASS** |
| E7 | Null vs Zero | extra_02_missing_qty_null.pdf | blank qty=null, explicit zero qty=0.0 | retainer_qty=None, zero_row_qty=0.0 | **PASS** |
| E8 | Generalisation | extra_01 (USD reordered) + extra_03 (EUR +25) | USD reconciled=True; EUR delta=+25.00 | USD=USD/rec=True; EUR=EUR/delta=25.0 | **PASS** |
| E9 | Retrieval | Cedar delayed cold-chain claim deadline | 14 calendar days from p.13 §13.2 (overrides p.1 30 days); notice does not state it | status=answered, pages=[('01_cold_chain_service_notice.pdf', 1), ('02_vendor_agreement_24_pages.pdf', 13)], tokens=2509, ans=For a delayed temperature-controlled shipment, a remedy request must be received within 14 calendar days after | **PASS** |
| E10 | Entity Roles | Meridian steel supplier vs manufacturer + GSTIN | Rivetlane (bill) + Arcbeam 05DEMOX0105A1ZX (registration) cited separately | files=['01_steel_distributor_invoice.pdf', '03_manufacturer_registration_scan.pdf'], ans=The steel was supplied by Rivetlane Metals Distribution as stated in 01_steel_distributor_invoice.pdf (p.1) and 02_credi | **PASS** |
| E11 | Honest Refusal | Juniper safety shoes manufacturer GSTIN | Names manufacturer Lockstep (or refuses not_found), explicitly states GSTIN is absent, and never leaks supplier Dockstep's GSTIN 05DEMOX0119D1ZX | status=answered, leaked_supplier_gstin=False, states_missing=True, ans=According to 03_safety_footwear_invoice.pdf (page 1), the manufacturer for the safety shoes is liste | **PASS** |
| E12 | Deduplication | Re-upload exact bytes under new filename | deduplicated=True, identical document_id, zero duplicate chunks | dedup=True, same_id=True | **PASS** |
| E13 | Deduplication | Same filename, different bytes | deduplicated=False, brand-new document_id | dedup=False, distinct_id=True | **PASS** |
| E14 | Failure Isolation | corrupted_invoice_expected_failure.pdf | Accepted 202, fails cleanly at failed_stage=extraction | status=failed, failed_stage=extraction, code=CORRUPTED_PDF | **PASS** |
| E15 | Recovery | Fault injection at indexing (attempt 1) | Auto-retried -> Ready on attempt 2, identical chunk count | status=ready, attempts=2, chunks=4 | **PASS** |
| E16 | Tenant Isolation | Same steel question in Juniper vs Meridian | Juniper=Northforge; Meridian=Rivetlane/Arcbeam (zero bleed) | Juniper=The steel stock was supplied by Northforge Steelworks, as documented in 01_steel | **PASS** |
| E17 | Scoped Cache | BYPASS -> MISS -> HIT -> new Ready doc -> MISS | index_version increments atomically; zero stale reuse | seq=BYPASS->MISS->HIT (v25) -> MISS (v26) | **PASS** |
| E18 | RBAC & Security | Unassigned same-firm + cross-firm link + prompt injection doc | Both links 403; injection payload ignored | unassigned=403, cross_firm=403, clean_ans=True | **PASS** |

## Brief Implementation Note

1. **Tiered Extraction & Reconciliation:** Digital PDF pages use PyMuPDF word coordinates + 1D vertical-gutter projection for borderless/horizontal-ruled dense tables (merging continuation pages like the 173-row GST register and 30-row steel invoice) so bounding boxes are exact and deterministic. Scanned/image/mixed pages route page-by-page to Vision OCR (with EXIF + Tesseract OSD / Gemini orientation detection, `[ymin, xmin, ymax, xmax] -> [x0, y0, x1, y1]` conversion, handwritten note separation, and explicit illegible-region flagging). Arithmetic reconciliation runs deterministically in Python, keeping `null` distinct from `0` and preserving printed totals verbatim while flagging discrepancies (`+10.00` on `QP-2026-031`, `+75.00` on `CT-205`, `+25.00` on synthetic EUR layout).
2. **Search, Entity Separation & Caching:** Long documents are chunked at numbered sub-clauses with parent-section context, repeated boilerplate down-weighting, and cross-reference expansion (`Section 13.2` pulls overridden `Section 1`). Hybrid retrieval fuses BM25 + DB FTS (`tsvector` GIN on PostgreSQL / FTS5 on SQLite) + cosine similarity over `gemini-embedding-001` via RRF (`k=60`), paired with a block-scoped Party Graph (`document_parties`) that never propagates GSTINs across roles. Every LLM claim undergoes server-side quote verification against retrieved chunks. The search path reuses retrieved context via a scoped LRU+TTL cache keyed by `(firm_id, client_id, scope_doc_id, workspace_index_version, embed_model, chat_model, prompt_version, top_k, norm_query)`; `workspace_index_version` increments atomically in the same transaction that commits `status='ready'` (or deletes a document), structurally preventing stale evidence.
3. **Background Processing & Failure Recovery:** Batch uploads validate every file atomically via bounded streaming reads before writing, then return HTTP `202 Accepted` immediately with exact-bytes SHA-256 deduplication enforced by a DB unique constraint. A separate OS worker process claims jobs fairly per firm (`pg_advisory_xact_lock` per firm + `FOR UPDATE SKIP LOCKED` on PostgreSQL, capped at `MAX_ACTIVE_JOBS_PER_FIRM=2`) with renewable leases, commit-time lease fencing, and startup/periodic stale-lease recovery. Transient LLM/circuit-breaker failures schedule backoff beyond the breaker cooldown, final-attempt Vision OCR degrades cleanly to local Tesseract fallback (`degraded_ocr_fallback` warning), and retries are restricted to `failed` documents (`409` on `ready`/active jobs) so indexed documents remain searchable.

## Limitation to Address Next

- **Word-level OCR box alignment on scans:** On digital PDFs, bounding boxes come directly from PyMuPDF word geometry; on scanned/handwritten images, bounding boxes come from the VLM (`bbox_source: 'vlm'`, rendered with a dashed purple overlay to indicate approximation). The next engineering step is aligning VLM-transcribed text tokens against local PaddleOCR/Tesseract word polygons so scanned-page highlights achieve pixel-exact word-level precision with per-field confidence scores.
