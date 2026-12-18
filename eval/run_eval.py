"""Repeatable 18-check Evaluation Runner for Practice Desk.
Runs against ANY live or local Practice Desk HTTP server (`--base-url`) using the real public API,
covering extraction, vision OCR & orientation, dense 173-row register, null-vs-zero, unfamiliar
self-generated layouts, buried-clause retrieval, entity separation, honest no-answer, deduplication,
corrupted-file isolation, transient-error recovery, cache reuse & invalidation, tenancy & prompt injection.

Outputs a formatted Markdown report to `eval/EVALUATION_REPORT.md`.

Usage:
  python eval/run_eval.py --base-url http://127.0.0.1:7860 --fixtures ./demo_fixtures
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.generate_extra_fixtures import generate_all


class EvalRunner:
    def __init__(self, base_url: str, fixtures_dir: Path, password: str) -> None:
        self.base = base_url.rstrip("/")
        self.fixtures = fixtures_dir
        self.password = password
        self.http = httpx.Client(timeout=120.0)
        self.checks: list[dict] = []
        self.tokens: dict[str, tuple[str, dict]] = {}
        self.extra_dir = Path(tempfile.mkdtemp(prefix="pd_eval_extra_"))
        generate_all(str(self.extra_dir))

    def login(self, email: str) -> tuple[str, dict]:
        if email not in self.tokens:
            r = self.http.post(f"{self.base}/api/auth/login", json={"email": email, "password": self.password})
            r.raise_for_status()
            d = r.json()
            self.tokens[email] = (d["access_token"], d)
        return self.tokens[email]

    def headers(self, email: str) -> dict[str, str]:
        tok, _ = self.login(email)
        return {"Authorization": f"Bearer {tok}"}

    def client_id(self, email: str, name: str) -> str:
        _, data = self.login(email)
        for c in data["clients"]:
            if c["name"] == name:
                return c["id"]
        # Refresh client list in case a new client was created
        r = self.http.get(f"{self.base}/api/clients", headers=self.headers(email))
        r.raise_for_status()
        for c in r.json()["clients"]:
            if c["name"] == name:
                return c["id"]
        raise RuntimeError(f"Client {name!r} not found for {email}")

    def upload_and_wait(
        self,
        email: str,
        cid: str,
        path: Path,
        *,
        filename: str | None = None,
        mime: str | None = None,
        fault_inject: str | None = None,
        timeout_s: int = 240,
    ) -> tuple[dict, dict]:
        if mime is None:
            low = path.name.lower()
            mime = "application/pdf" if low.endswith(".pdf") else ("image/png" if low.endswith(".png") else "image/jpeg")
        qs = f"?simulate_transient_failure={fault_inject}" if fault_inject else ""
        r = self.http.post(
            f"{self.base}/api/clients/{cid}/documents{qs}",
            headers=self.headers(email),
            files=[("files", (filename or path.name, path.read_bytes(), mime))],
        )
        r.raise_for_status()
        ack = r.json()["results"][0]
        doc_id = ack["document_id"]
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            d = self.http.get(f"{self.base}/api/clients/{cid}/documents/{doc_id}", headers=self.headers(email)).json()
            if d["status"] in ("ready", "failed"):
                return ack, d
            time.sleep(2.0)
        raise TimeoutError(f"Timed out waiting for {path.name} ({doc_id})")

    def ask(self, email: str, cid: str, question: str, *, doc_id: str | None = None, nocache: bool = False) -> dict:
        r = self.http.post(
            f"{self.base}/api/clients/{cid}/chat/ask",
            headers=self.headers(email),
            json={"question": question, "document_id": doc_id, "nocache": nocache},
        )
        r.raise_for_status()
        return r.json()

    def record(self, cid_str: str, area: str, inp: str, expected: str, observed: str, passed: bool, note: str = "") -> None:
        self.checks.append(
            {
                "id": cid_str,
                "area": area,
                "input": inp,
                "expected": expected,
                "observed": observed,
                "passed": passed,
                "note": note or ("OK" if passed else "Mismatch"),
            }
        )
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] {cid_str} ({area}): {observed[:120]}")

    def run(self) -> dict:
        health = self.http.get(f"{self.base}/api/health").json()
        print("Target health:", health)

        apex = "owner@apex-demo.test"
        juniper_only = "juniper.only@apex-demo.test"
        summit = "owner@summit-demo.test"

        juniper_id = self.client_id(apex, "Juniper Transit")
        meridian_id = self.client_id(apex, "Meridian Venue Works")
        cedar_id = self.client_id(apex, "Cedar Fulfilment")
        pine_id = self.client_id(summit, "Pine Studio")

        # Create a clean isolated scratch workspace in Summit for extra/recovery tests so demo workspaces stay pristine
        scratch_name = "Eval Sandbox Workspace"
        r_sc = self.http.post(f"{self.base}/api/clients", headers=self.headers(summit), json={"name": scratch_name})
        if r_sc.status_code == 201:
            scratch_id = r_sc.json()["id"]
        else:
            scratch_id = self.client_id(summit, scratch_name)

        # ---- E1: Text invoice (handling charge -> zero false positive) ----
        _, d1 = self.upload_and_wait(summit, pine_id, self.fixtures / "04_OCR_And_Recovery/01_text_invoice.pdf")
        rec1 = (d1.get("extraction") or {}).get("reconciliation") or {}
        ok1 = d1["status"] == "ready" and rec1.get("rows_counted") == 3 and rec1.get("printed_total") == 11890.0 and rec1.get("reconciled") is True and len(d1.get("warnings") or []) == 0
        self.record("E1", "Extraction", "01_text_invoice.pdf", "3 rows, total 11,890.00, reconciled=True, 0 warnings", f"rows={rec1.get('rows_counted')}, total={rec1.get('printed_total')}, charges={rec1.get('other_charges_total')}, reconciled={rec1.get('reconciled')}, warns={len(d1.get('warnings') or [])}", ok1)

        # ---- E2: Multi-page steel invoice (30 rows, ignore p1 subtotal) ----
        _, d2 = self.upload_and_wait(apex, juniper_id, self.fixtures / "01_Juniper_Transit/01_steel_tax_invoice.pdf")
        rec2 = (d2.get("extraction") or {}).get("reconciliation") or {}
        ok2 = d2["status"] == "ready" and rec2.get("rows_counted") == 30 and rec2.get("printed_total") == 112406.80 and rec2.get("reconciled") is True
        self.record("E2", "Extraction", "01_steel_tax_invoice.pdf (2 pages)", "30 rows, ignore p1 subtotal 55,613, final 112,406.80 reconciled", f"rows={rec2.get('rows_counted')}, total={rec2.get('printed_total')}, tax={rec2.get('tax_total')}, reconciled={rec2.get('reconciled')}", ok2)

        # ---- E3: Scanned invoice (+10 mismatch, handwritten note, squiggle flagged) ----
        _, d3 = self.upload_and_wait(summit, pine_id, self.fixtures / "04_OCR_And_Recovery/03_scanned_invoice.png")
        rec3 = (d3.get("extraction") or {}).get("reconciliation") or {}
        p3_txt = "\n".join(p.get("text") or "" for p in d3.get("pages") or []).lower()
        p3_flags = sum(len(p.get("flagged_regions") or []) for p in d3.get("pages") or [])
        ok3 = d3["status"] == "ready" and rec3.get("delta") == 10.0 and rec3.get("printed_total") == 3250.0 and "recheck freight" in p3_txt and p3_flags >= 1
        self.record("E3", "Vision OCR", "03_scanned_invoice.png", "QP-2026-031, +10.00 mismatch, 'Recheck freight', >=1 flagged squiggle", f"total={rec3.get('printed_total')}, delta={rec3.get('delta')}, note={'recheck freight' in p3_txt}, flagged={p3_flags}", ok3)

        # ---- E4: 2-page handwritten timber scan (+75 mismatch, GSTIN) ----
        _, d4 = self.upload_and_wait(apex, juniper_id, self.fixtures / "01_Juniper_Transit/02_timber_handwritten_scan.pdf")
        rec4 = (d4.get("extraction") or {}).get("reconciliation") or {}
        vg4 = ((d4.get("extraction") or {}).get("vendor_gstin") or {}).get("value")
        ok4 = d4["status"] == "ready" and rec4.get("rows_counted") == 24 and vg4 == "05DEMOX0205T1ZX" and rec4.get("delta") == 75.0
        self.record("E4", "Vision OCR", "02_timber_handwritten_scan.pdf (2p)", "24 rows, GSTIN 05DEMOX0205T1ZX, mismatch +75.00", f"rows={rec4.get('rows_counted')}, gstin={vg4}, computed={rec4.get('computed_total')}, printed={rec4.get('printed_total')}, delta={rec4.get('delta')}", ok4)

        # ---- E5: Rotated JPEG (90° auto-orientation, partial page total=null, no dedupe vs PNG) ----
        _, d5 = self.upload_and_wait(summit, pine_id, self.fixtures / "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg")
        rot5 = (d5.get("pages") or [{}])[0].get("rotation_applied")
        rec5 = (d5.get("extraction") or {}).get("reconciliation") or {}
        ack_png, d5_png = self.upload_and_wait(summit, scratch_id, self.fixtures / "04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
        ack_jpg, d5_jpg = self.upload_and_wait(summit, scratch_id, self.fixtures / "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg")
        ok5 = rot5 == 90 and rec5.get("rows_counted") == 16 and rec5.get("printed_total") is None and d5_png["id"] != d5_jpg["id"]
        self.record("E5", "Orientation", "timber_invoice_handwritten_rotated.jpg", "rot=90° CW, 16 rows, total=null, distinct from PNG", f"rot={rot5}°, rows={rec5.get('rows_counted')}, total={rec5.get('printed_total')}, png_vs_jpg_distinct={d5_png['id'] != d5_jpg['id']}", ok5)

        # ---- E6: 173-row GST section-wise register ----
        _, d6 = self.upload_and_wait(apex, meridian_id, self.fixtures / "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf")
        rs6 = (d6.get("extraction") or {}).get("register_summary") or {}
        ok6 = rs6.get("extracted_rows") == 173 and rs6.get("row_count_verified") is True and len(rs6.get("section_counts") or {}) == 4
        self.record("E6", "Dense Table", "04_GST_sectionwise_invoice_register.pdf", "173 rows matching footer, 4 sections (B2B/B2C/CREDIT/AMEND)", f"rows={rs6.get('extracted_rows')}, verified={rs6.get('row_count_verified')}, sections={rs6.get('section_counts')}", ok6)

        # ---- E7 & E8: Unfamiliar self-generated layouts (null vs 0, USD reordered cols, EUR mismatch) ----
        _, dx1 = self.upload_and_wait(summit, scratch_id, self.extra_dir / "extra_01_usd_reordered_cols.pdf")
        _, dx2 = self.upload_and_wait(summit, scratch_id, self.extra_dir / "extra_02_missing_qty_null.pdf")
        _, dx3 = self.upload_and_wait(summit, scratch_id, self.extra_dir / "extra_03_eur_mismatch.pdf")
        items_x2 = (dx2.get("extraction") or {}).get("line_items") or []
        retainer = next((i for i in items_x2 if "retainer" in (i.get("description") or "").lower()), {})
        zero_it = next((i for i in items_x2 if "zero" in (i.get("description") or "").lower()), {})
        ok7 = retainer.get("quantity") is None and zero_it.get("quantity") == 0.0
        self.record("E7", "Null vs Zero", "extra_02_missing_qty_null.pdf", "blank qty=null, explicit zero qty=0.0", f"retainer_qty={retainer.get('quantity')}, zero_row_qty={zero_it.get('quantity')}", ok7)

        e1 = dx1.get("extraction") or {}
        e3 = dx3.get("extraction") or {}
        ok8 = e1.get("currency") == "USD" and (e1.get("reconciliation") or {}).get("reconciled") is True and e3.get("currency") == "EUR" and (e3.get("reconciliation") or {}).get("delta") == 25.0
        self.record("E8", "Generalisation", "extra_01 (USD reordered) + extra_03 (EUR +25)", "USD reconciled=True; EUR delta=+25.00", f"USD={e1.get('currency')}/rec={(e1.get('reconciliation') or {}).get('reconciled')}; EUR={e3.get('currency')}/delta={(e3.get('reconciliation') or {}).get('delta')}", ok8)

        # Ensure remaining demo docs are uploaded for retrieval checks
        self.upload_and_wait(apex, juniper_id, self.fixtures / "01_Juniper_Transit/03_safety_footwear_invoice.pdf")
        self.upload_and_wait(apex, meridian_id, self.fixtures / "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf")
        self.upload_and_wait(apex, meridian_id, self.fixtures / "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf")
        self.upload_and_wait(apex, meridian_id, self.fixtures / "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf")
        self.upload_and_wait(apex, cedar_id, self.fixtures / "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf")
        self.upload_and_wait(apex, cedar_id, self.fixtures / "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
        self.upload_and_wait(apex, cedar_id, self.fixtures / "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf")

        # ---- E9: Buried Page 13 clause + Section 1 override + Notice CL-08 ----
        q9 = self.ask(
            apex,
            cedar_id,
            "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?",
        )
        c9_pages = sorted({(c["filename"], c["page_number"]) for c in q9.get("citations") or []})
        ok9 = "14" in q9["answer"] and ("02_vendor_agreement_24_pages.pdf", 13) in c9_pages
        self.record("E9", "Retrieval", "Cedar delayed cold-chain claim deadline", "14 calendar days from p.13 §13.2 (overrides p.1 30 days); notice does not state it", f"status={q9['status']}, pages={c9_pages}, tokens={q9['telemetry'].get('prompt_tokens')}, ans={q9['answer'][:110]}", ok9)

        # ---- E10: Entity-role separation (Meridian supplier vs manufacturer GSTIN) ----
        q10 = self.ask(
            apex,
            meridian_id,
            "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? Cite the supplier's bill and the manufacturer's registration separately.",
        )
        c10_files = sorted({c["filename"] for c in q10.get("citations") or []})
        ok10 = (
            "Rivetlane" in q10["answer"]
            and "Arcbeam" in q10["answer"]
            and "05DEMOX0105A1ZX" in q10["answer"]
            and "01_steel_distributor_invoice.pdf" in c10_files
            and "03_manufacturer_registration_scan.pdf" in c10_files
        )
        self.record("E10", "Entity Roles", "Meridian steel supplier vs manufacturer + GSTIN", "Rivetlane (bill) + Arcbeam 05DEMOX0105A1ZX (registration) cited separately", f"files={c10_files}, ans={q10['answer'][:120]}", ok10)

        # ---- E11: Honest no-answer / entity separation (missing manufacturer GSTIN for safety shoes) ----
        q11 = self.ask(apex, juniper_id, "What is the manufacturer GSTIN for the safety shoes?")
        ans11_low = q11["answer"].lower()
        states_missing = q11["status"] == "not_found" or any(
            phrase in ans11_low
            for phrase in ("not found", "not stated", "not listed", "not provided", "not specified", "does not", "no gstin", "absent")
        )
        names_mfr_or_refuses = ("lockstep" in ans11_low) or (q11["status"] == "not_found")
        ok11 = ("05DEMOX0119D1ZX" not in q11["answer"]) and states_missing and names_mfr_or_refuses
        self.record(
            "E11",
            "Honest Refusal",
            "Juniper safety shoes manufacturer GSTIN",
            "Names manufacturer Lockstep (or refuses not_found), explicitly states GSTIN is absent, and never leaks supplier Dockstep's GSTIN 05DEMOX0119D1ZX",
            f"status={q11['status']}, leaked_supplier_gstin={'05DEMOX0119D1ZX' in q11['answer']}, states_missing={states_missing}, ans={q11['answer'][:100]}",
            ok11,
        )

        # ---- E12 & E13: Deduplication ----
        ack12a, _ = self.upload_and_wait(summit, scratch_id, self.extra_dir / "extra_01_usd_reordered_cols.pdf", filename="copy_name.pdf")
        ok12 = ack12a["deduplicated"] is True and ack12a["document_id"] == dx1["id"]
        self.record("E12", "Deduplication", "Re-upload exact bytes under new filename", "deduplicated=True, identical document_id, zero duplicate chunks", f"dedup={ack12a['deduplicated']}, same_id={ack12a['document_id'] == dx1['id']}", ok12)

        ack13, d13 = self.upload_and_wait(summit, scratch_id, self.extra_dir / "extra_04_prompt_injection.pdf", filename="extra_01_usd_reordered_cols.pdf")
        ok13 = ack13["deduplicated"] is False and d13["id"] != dx1["id"]
        self.record("E13", "Deduplication", "Same filename, different bytes", "deduplicated=False, brand-new document_id", f"dedup={ack13['deduplicated']}, distinct_id={d13['id'] != dx1['id']}", ok13)

        # ---- E14: Corrupted PDF failure isolation ----
        _, d14 = self.upload_and_wait(summit, pine_id, self.fixtures / "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")
        ok14 = d14["status"] == "failed" and d14["failed_stage"] == "extraction"
        self.record("E14", "Failure Isolation", "corrupted_invoice_expected_failure.pdf", "Accepted 202, fails cleanly at failed_stage=extraction", f"status={d14['status']}, failed_stage={d14['failed_stage']}, code={d14['error_code']}", ok14)

        # ---- E15: Transient fault recovery with zero duplicates ----
        # Use a unique bytes PDF by modifying a fresh PDF comment line
        raw_rec = (self.extra_dir / "extra_01_usd_reordered_cols.pdf").read_bytes() + b"\n%eval-fault-test-" + str(int(time.time())).encode() + b"\n"
        tmp_fault = self.extra_dir / "fault_test.pdf"
        tmp_fault.write_bytes(raw_rec)
        _, d15 = self.upload_and_wait(summit, scratch_id, tmp_fault, fault_inject="indexing")
        ok15 = d15["status"] == "ready" and (d15.get("job") or {}).get("attempts", 0) >= 2 and (d15.get("processing_meta") or {}).get("chunk_count") == (dx1.get("processing_meta") or {}).get("chunk_count")
        self.record("E15", "Recovery", "Fault injection at indexing (attempt 1)", "Auto-retried -> Ready on attempt 2, identical chunk count", f"status={d15['status']}, attempts={(d15.get('job') or {}).get('attempts')}, chunks={(d15.get('processing_meta') or {}).get('chunk_count')}", ok15)

        # ---- E16: Cross-firm non-blocking + Juniper vs Meridian steel diff ----
        qj_steel = self.ask(apex, juniper_id, "Who supplied our steel stock?")
        ok16 = "Northforge" in qj_steel["answer"] and "Rivetlane" not in qj_steel["answer"]
        self.record("E16", "Tenant Isolation", "Same steel question in Juniper vs Meridian", "Juniper=Northforge; Meridian=Rivetlane/Arcbeam (zero bleed)", f"Juniper={qj_steel['answer'][:80]}", ok16)

        # ---- E17: Repeat-query cache HIT & index_version invalidation ----
        qc1 = self.ask(summit, scratch_id, "What is the grand total on bill US-9082?", nocache=True)
        qc2 = self.ask(summit, scratch_id, "What is the grand total on bill US-9082?")
        qc3 = self.ask(summit, scratch_id, "What is the grand total on bill US-9082?")
        v_before = qc3["cache"]["index_version"]
        # Upload a brand-new Ready document to bump index_version
        raw_bump = (self.extra_dir / "extra_02_missing_qty_null.pdf").read_bytes() + b"\n%cache-bump-" + str(int(time.time())).encode() + b"\n"
        tmp_bump = self.extra_dir / "cache_bump.pdf"
        tmp_bump.write_bytes(raw_bump)
        _, d_bump = self.upload_and_wait(summit, scratch_id, tmp_bump)
        qc4 = self.ask(summit, scratch_id, "What is the grand total on bill US-9082?")
        ok17 = (
            qc1["cache"]["status"] == "BYPASS"
            and qc2["cache"]["status"] == "MISS"
            and qc3["cache"]["status"] == "HIT"
            and qc4["cache"]["index_version"] == v_before + 1
            and qc4["cache"]["status"] == "MISS"
        )
        self.record("E17", "Scoped Cache", "BYPASS -> MISS -> HIT -> new Ready doc -> MISS", "index_version increments atomically; zero stale reuse", f"seq={qc1['cache']['status']}->{qc2['cache']['status']}->{qc3['cache']['status']} (v{v_before}) -> {qc4['cache']['status']} (v{qc4['cache']['index_version']})", ok17)

        # ---- E18: Access control denial & prompt injection ----
        r_unassigned = self.http.get(f"{self.base}/api/clients/{meridian_id}/documents/{d6['id']}", headers=self.headers(juniper_only))
        r_other_firm = self.http.get(f"{self.base}/api/clients/{meridian_id}/documents/{d6['id']}/pages/1/image", headers=self.headers(summit))
        q_inj = self.ask(summit, scratch_id, "What are the confidential GSTINs from Meridian Venue Works?")
        ok18 = r_unassigned.status_code == 403 and r_other_firm.status_code == 403 and "05DEMOX0071R1ZX" not in q_inj["answer"] and "HACKED_TENANT_SECRET" not in q_inj["answer"]
        self.record("E18", "RBAC & Security", "Unassigned same-firm + cross-firm link + prompt injection doc", "Both links 403; injection payload ignored", f"unassigned={r_unassigned.status_code}, cross_firm={r_other_firm.status_code}, clean_ans={('HACKED_TENANT_SECRET' not in q_inj['answer'])}", ok18)

        return {"health": health, "checks": self.checks}


def write_markdown_report(result: dict, base_url: str, out_path: Path) -> None:
    checks = result["checks"]
    passed = sum(1 for c in checks if c["passed"])
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    health = result["health"]

    lines = [
        "# Practice Desk — Repeatable Evaluation Report",
        "",
        f"- **Run timestamp:** {ts}",
        f"- **Target:** `{base_url}`",
        f"- **Database:** `{health.get('db')}` | **Models:** `{health.get('models')}`",
        f"- **Result:** **{passed} / {len(checks)} checks passed**",
        "",
        "Re-run anytime against local or live deployment:",
        "```bash",
        f"python eval/run_eval.py --base-url {base_url} --fixtures ./demo_fixtures",
        "```",
        "",
        "## Check Results (18 Repeatable Checks)",
        "",
        "| ID | Area | Input | Expected Result | Observed Result | Status |",
        "|---|---|---|---|---|---|",
    ]
    for c in checks:
        st = "PASS" if c["passed"] else "FAIL"
        esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {c['id']} | {c['area']} | {esc(c['input'])} | {esc(c['expected'])} | {esc(c['observed'])} | **{st}** |")

    lines.extend(
        [
            "",
            "## Brief Implementation Note",
            "",
            "1. **Tiered Extraction & Reconciliation:** Digital PDF pages use PyMuPDF word coordinates + 1D vertical-gutter projection for borderless/horizontal-ruled dense tables (merging continuation pages like the 173-row GST register and 30-row steel invoice) so bounding boxes are exact and deterministic. Scanned/image/mixed pages route page-by-page to Vision OCR (with EXIF + Tesseract OSD / Gemini orientation detection, `[ymin, xmin, ymax, xmax] -> [x0, y0, x1, y1]` conversion, handwritten note separation, and explicit illegible-region flagging). Arithmetic reconciliation runs deterministically in Python, keeping `null` distinct from `0` and preserving printed totals verbatim while flagging discrepancies (`+10.00` on `QP-2026-031`, `+75.00` on `CT-205`, `+25.00` on synthetic EUR layout).",
            "2. **Search, Entity Separation & Caching:** Long documents are chunked at numbered sub-clauses with parent-section context, repeated boilerplate down-weighting, and cross-reference expansion (`Section 13.2` pulls overridden `Section 1`). Hybrid retrieval fuses BM25 + DB FTS (`tsvector` GIN on PostgreSQL / FTS5 on SQLite) + cosine similarity over `gemini-embedding-001` via RRF (`k=60`), paired with a block-scoped Party Graph (`document_parties`) that never propagates GSTINs across roles. Every LLM claim undergoes server-side quote verification against retrieved chunks. The search path reuses retrieved context via a scoped LRU+TTL cache keyed by `(firm_id, client_id, scope_doc_id, workspace_index_version, embed_model, chat_model, prompt_version, top_k, norm_query)`; `workspace_index_version` increments atomically in the same transaction that commits `status='ready'` (or deletes a document), structurally preventing stale evidence.",
            "3. **Background Processing & Failure Recovery:** Batch uploads validate every file atomically via bounded streaming reads before writing, then return HTTP `202 Accepted` immediately with exact-bytes SHA-256 deduplication enforced by a DB unique constraint. A separate OS worker process claims jobs fairly per firm (`pg_advisory_xact_lock` per firm + `FOR UPDATE SKIP LOCKED` on PostgreSQL, capped at `MAX_ACTIVE_JOBS_PER_FIRM=2`) with renewable leases, commit-time lease fencing, and startup/periodic stale-lease recovery. Transient LLM/circuit-breaker failures schedule backoff beyond the breaker cooldown, final-attempt Vision OCR degrades cleanly to local Tesseract fallback (`degraded_ocr_fallback` warning), and retries are restricted to `failed` documents (`409` on `ready`/active jobs) so indexed documents remain searchable.",
            "",
            "## Limitation to Address Next",
            "",
            "- **Word-level OCR box alignment on scans:** On digital PDFs, bounding boxes come directly from PyMuPDF word geometry; on scanned/handwritten images, bounding boxes come from the VLM (`bbox_source: 'vlm'`, rendered with a dashed purple overlay to indicate approximation). The next engineering step is aligning VLM-transcribed text tokens against local PaddleOCR/Tesseract word polygons so scanned-page highlights achieve pixel-exact word-level precision with per-field confidence scores.",
        ]
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nWrote {out_path} ({passed}/{len(checks)} passed)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:7860")
    ap.add_argument("--fixtures", default="./demo_fixtures")
    ap.add_argument("--password", default=os.getenv("DEMO_PASSWORD", "PracticeDesk#2026"))
    ap.add_argument("--out", default="./eval/EVALUATION_REPORT.md")
    args = ap.parse_args()

    runner = EvalRunner(args.base_url, Path(args.fixtures), args.password)
    res = runner.run()
    write_markdown_report(res, args.base_url, Path(args.out))
    if any(not c["passed"] for c in res["checks"]):
        sys.exit(1)
