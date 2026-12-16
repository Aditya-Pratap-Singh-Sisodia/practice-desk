"""Extraction accuracy, multi-page table preservation, reconciliation auditing,
null-vs-zero preservation, bbox conversion, and unfamiliar-layout generalisation tests."""
from __future__ import annotations

import pytest

from app.extraction.reconciler import reconcile_invoice
from app.extraction.router import extract_document
from app.extraction.vision import gemini_box_to_xyxy
from tests.conftest import FIXTURES_DIR


def test_gemini_bbox_ymin_xmin_ymax_xmax_conversion():
    """Gemini returns [ymin, xmin, ymax, xmax] (0..1000); verify strict conversion to [x0, y0, x1, y1]."""
    assert gemini_box_to_xyxy([661, 450, 693, 611]) == [450.0, 661.0, 611.0, 693.0]
    assert gemini_box_to_xyxy([100, 200, 100, 300]) is None  # zero-height degenerate box rejected
    assert gemini_box_to_xyxy(None) is None


def test_reconciler_catches_ct205_and_qp031_discrepancies_without_altering_printed_total():
    # QP-2026-031: rows 2160 + 600 + 480 = 3240 vs printed 3250 (+10.00)
    qp = {
        "document_type": "invoice",
        "currency": "INR",
        "line_items": [
            {"description": "Receipt rolls", "quantity": 12, "unit_price": 180.0, "amount": 2160.0, "page_number": 1},
            {"description": "Packing sleeves", "quantity": 5, "unit_price": 120.0, "amount": 600.0, "page_number": 1},
            {"description": "Ink kits", "quantity": 2, "unit_price": 240.0, "amount": 480.0, "page_number": 1},
        ],
        "tax_lines": [],
        "other_charges": [],
        "printed_total": {"value": 3250.0, "page_number": 1},
    }
    summary, warns = reconcile_invoice(qp, "doc-qp")
    assert summary["reconciled"] is False
    assert summary["computed_total"] == 3240.0
    assert summary["printed_total"] == 3250.0  # preserved verbatim!
    assert summary["delta"] == 10.0
    assert any(w["type"] == "reconciliation_mismatch" for w in warns)

    # CT-205: net taxable 232,036 + IGST 41,766.48 = 273,802.48 vs printed 273,877.48 (+75.00)
    ct = {
        "document_type": "invoice",
        "currency": "INR",
        "line_items": [{"description": "Aggregate", "quantity": None, "unit_price": None, "amount": 232036.0, "page_number": 1}],
        "net_taxable_value": {"value": 232036.0, "page_number": 2},
        "tax_lines": [{"label": "IGST", "amount": 41766.48, "page_number": 2}],
        "other_charges": [],
        "printed_total": {"value": 273877.48, "page_number": 2},
    }
    s2, w2 = reconcile_invoice(ct, "doc-ct")
    assert s2["reconciled"] is False
    assert s2["delta"] == 75.0
    assert s2["printed_total"] == 273877.48
    assert s2["row_mismatches"] == 0  # null qty/unit_price NOT coerced to 0!
    assert any(w["type"] == "reconciliation_mismatch" for w in w2)


def test_unfamiliar_self_generated_layouts(extra_fixtures_dir):
    """Prove layout-agnostic extraction across 3 brand-new synthetic layouts (USD, reordered cols, null qty, EUR mismatch)."""
    # 1. USD + Bill No. + reordered columns (Unit Price | Item Particulars | Amount | Quantity) + Shipping charge
    r1 = extract_document(
        raw_bytes=(extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf").read_bytes(),
        filename="extra_01_usd_reordered_cols.pdf",
        content_type="application/pdf",
        document_id="ex1",
    )
    e1 = r1["extraction"]
    assert e1["currency"] == "USD"
    assert e1["invoice_number"]["value"] == "US-9082"
    assert e1["vendor"]["value"] == "Harbor Crane Logistics LLC"
    assert len(e1["line_items"]) == 2
    assert e1["reconciliation"]["other_charges_total"] == 45.0
    assert e1["reconciliation"]["printed_total"] == 1945.0
    assert e1["reconciliation"]["reconciled"] is True

    # 2. Blank qty MUST be `None` (null), distinct from explicit `0`!
    r2 = extract_document(
        raw_bytes=(extra_fixtures_dir / "extra_02_missing_qty_null.pdf").read_bytes(),
        filename="extra_02_missing_qty_null.pdf",
        content_type="application/pdf",
        document_id="ex2",
    )
    items2 = r2["extraction"]["line_items"]
    assert len(items2) == 3
    retainer = next(i for i in items2 if "retainer" in (i["description"] or "").lower())
    zero_row = next(i for i in items2 if "zero qty" in (i["description"] or "").lower())
    assert retainer["quantity"] is None, "Missing quantity must stay null, never 0!"
    assert retainer["unit_price"] is None
    assert retainer["amount"] == 15000.0
    assert zero_row["quantity"] == 0.0, "Explicit zero quantity must stay 0.0!"
    assert zero_row["amount"] == 0.0
    assert r2["extraction"]["reconciliation"]["reconciled"] is True

    # 3. EUR invoice with intentional +25.00 mismatch on Balance Due
    r3 = extract_document(
        raw_bytes=(extra_fixtures_dir / "extra_03_eur_mismatch.pdf").read_bytes(),
        filename="extra_03_eur_mismatch.pdf",
        content_type="application/pdf",
        document_id="ex3",
    )
    e3 = r3["extraction"]
    assert e3["currency"] == "EUR"
    assert e3["reconciliation"]["reconciled"] is False
    assert e3["reconciliation"]["delta"] == 25.0
    assert e3["reconciliation"]["printed_total"] == 745.0
    assert any(w["type"] == "reconciliation_mismatch" for w in r3["warnings"])


@pytest.mark.skipif(not FIXTURES_DIR.exists(), reason="Local demo_fixtures directory not present")
def test_demo_digital_fixtures_ground_truth():
    # Text invoice (handling charge -> zero false-positive warning)
    r_txt = extract_document(
        raw_bytes=(FIXTURES_DIR / "04_OCR_And_Recovery/01_text_invoice.pdf").read_bytes(),
        filename="01_text_invoice.pdf",
        content_type="application/pdf",
        document_id="d1",
    )
    assert r_txt["extraction"]["invoice_number"]["value"] == "JT-2026-014"
    assert r_txt["extraction"]["reconciliation"]["reconciled"] is True
    assert r_txt["warnings"] == []

    # Multi-page steel invoice (30 rows, page 1 subtotal ignored, exact bboxes)
    r_st = extract_document(
        raw_bytes=(FIXTURES_DIR / "01_Juniper_Transit/01_steel_tax_invoice.pdf").read_bytes(),
        filename="01_steel_tax_invoice.pdf",
        content_type="application/pdf",
        document_id="d2",
    )
    assert r_st["extraction"]["invoice_number"]["value"] == "NST-441"
    assert len(r_st["extraction"]["line_items"]) == 30
    assert r_st["extraction"]["reconciliation"]["printed_total"] == 112406.80
    assert r_st["extraction"]["reconciliation"]["reconciled"] is True
    assert r_st["extraction"]["vendor"]["bbox"] is not None

    # Credit note (negative values preserved)
    r_cn = extract_document(
        raw_bytes=(FIXTURES_DIR / "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf").read_bytes(),
        filename="02_credit_note_with_original_reference.pdf",
        content_type="application/pdf",
        document_id="d3",
    )
    assert r_cn["doc_type"] == "credit_note"
    assert r_cn["extraction"]["reconciliation"]["printed_total"] == -2102.76
    assert r_cn["extraction"]["reconciliation"]["reconciled"] is True

    # 173-row GST section-wise register (footer count self-check == 173)
    r_reg = extract_document(
        raw_bytes=(FIXTURES_DIR / "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf").read_bytes(),
        filename="04_GST_sectionwise_invoice_register.pdf",
        content_type="application/pdf",
        document_id="d4",
    )
    rs = r_reg["extraction"]["register_summary"]
    assert rs["extracted_rows"] == 173
    assert rs["expected_rows_from_footer"] == 173
    assert rs["row_count_verified"] is True
    assert rs["section_counts"]["CREDIT"] == 21
    assert rs["section_counts"]["AMEND"] == 20
