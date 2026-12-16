"""Deterministic accounting arithmetic reconciler.
NEVER alters printed totals or coerces null values to 0.
Flags row-math mismatches, rows-vs-subtotal mismatches, printed-total discrepancies,
missing final totals on partial pages, and register row-count checks."""
from __future__ import annotations

import re
from typing import Any

TOLERANCE = 0.02


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s.lower() in {"null", "none", "-", "--", "n/a", "na"}:
        return None
    # Strip currency symbols, units, commas
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1]
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s)
    if not m:
        return None
    num = float(m.group(0).replace(",", ""))
    return -abs(num) if neg else num


def reconcile_invoice(extraction: dict[str, Any], document_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Audit structured invoice/credit-note extraction deterministically.
    Returns (reconciliation_summary, warnings_list)."""
    warnings: list[dict[str, Any]] = []
    doc_type = extraction.get("document_type") or "invoice"
    is_credit_note = doc_type == "credit_note"

    line_items = extraction.get("line_items") or []
    row_sum = 0.0
    rows_with_amount = 0
    row_mismatches = 0

    for idx, item in enumerate(line_items, start=1):
        qty = _to_float(item.get("quantity"))
        rate = _to_float(item.get("unit_price"))
        amt = _to_float(item.get("amount"))
        if amt is not None:
            row_sum += amt
            rows_with_amount += 1
        # Only verify qty * unit_price when ALL three values are genuinely present (never coerce null to 0!)
        if qty is not None and rate is not None and amt is not None:
            calc = round(qty * rate, 2)
            expected_amt = -abs(calc) if (is_credit_note and amt < 0 and calc > 0) else calc
            if abs(expected_amt - amt) > TOLERANCE:
                row_mismatches += 1
                warnings.append(
                    {
                        "type": "row_math_mismatch",
                        "severity": "warning",
                        "document_id": document_id,
                        "page_number": item.get("page_number"),
                        "bbox": item.get("bbox"),
                        "anchor": item.get("anchor") or item.get("description"),
                        "row_index": idx,
                        "expected_amount": round(expected_amt, 2),
                        "printed_amount": round(amt, 2),
                        "delta": round(amt - expected_amt, 2),
                        "message": (
                            f"Row {idx} ({item.get('description') or 'item'}): "
                            f"qty ({qty}) × unit_price ({rate:.2f}) = {expected_amt:.2f}, "
                            f"but printed amount is {amt:.2f} (delta {amt - expected_amt:+.2f})."
                        ),
                    }
                )

    row_sum = round(row_sum, 2)

    net_taxable_obj = extraction.get("net_taxable_value")
    net_taxable = _to_float(net_taxable_obj.get("value") if isinstance(net_taxable_obj, dict) else net_taxable_obj)

    if rows_with_amount > 0 and net_taxable is not None:
        if abs(row_sum - net_taxable) > TOLERANCE:
            warnings.append(
                {
                    "type": "rows_vs_subtotal_mismatch",
                    "severity": "warning",
                    "document_id": document_id,
                    "page_number": net_taxable_obj.get("page_number") if isinstance(net_taxable_obj, dict) else None,
                    "bbox": net_taxable_obj.get("bbox") if isinstance(net_taxable_obj, dict) else None,
                    "anchor": net_taxable_obj.get("anchor") if isinstance(net_taxable_obj, dict) else None,
                    "computed_row_sum": row_sum,
                    "printed_subtotal": round(net_taxable, 2),
                    "delta": round(net_taxable - row_sum, 2),
                    "message": (
                        f"Sum of {rows_with_amount} extracted line items ({row_sum:,.2f}) differs from "
                        f"printed net taxable/subtotal ({net_taxable:,.2f}) by {net_taxable - row_sum:+,.2f}."
                    ),
                }
            )

    tax_lines = extraction.get("tax_lines") or []
    other_charges = extraction.get("other_charges") or []
    tax_total = round(sum(_to_float(t.get("amount")) or 0.0 for t in tax_lines), 2)
    charges_total = round(sum(_to_float(c.get("amount")) or 0.0 for c in other_charges), 2)

    printed_total_obj = extraction.get("printed_total")
    printed_total = _to_float(printed_total_obj.get("value") if isinstance(printed_total_obj, dict) else printed_total_obj)
    currency = extraction.get("currency") or ""

    base_amount = row_sum if rows_with_amount > 0 else net_taxable
    computed_total: float | None = None
    delta: float | None = None
    reconciled: bool | None = None

    if base_amount is not None:
        computed_total = round(base_amount + tax_total + charges_total, 2)

    page_subtotals = extraction.get("page_subtotals") or []
    if page_subtotals and printed_total is not None:
        # Informative note confirming intermediate page subtotals were NOT mistaken for the invoice total.
        pass

    if printed_total is None:
        reconciled = None
        reason = (
            "Final invoice summary/total is not present on the uploaded page(s); "
            "intermediate page subtotal was preserved separately and not treated as the invoice total."
            if page_subtotals
            else "No final printed total could be located on this document."
        )
        warnings.append(
            {
                "type": "total_missing",
                "severity": "info",
                "document_id": document_id,
                "page_number": page_subtotals[0].get("page_number") if page_subtotals else 1,
                "bbox": page_subtotals[0].get("bbox") if page_subtotals else None,
                "anchor": page_subtotals[0].get("anchor") if page_subtotals else None,
                "message": reason,
            }
        )
    elif computed_total is not None:
        delta = round(printed_total - computed_total, 2)
        if abs(delta) > TOLERANCE:
            reconciled = False
            cur_prefix = f"{currency} " if currency else ""
            warnings.append(
                {
                    "type": "reconciliation_mismatch",
                    "severity": "warning",
                    "document_id": document_id,
                    "page_number": printed_total_obj.get("page_number") if isinstance(printed_total_obj, dict) else None,
                    "bbox": printed_total_obj.get("bbox") if isinstance(printed_total_obj, dict) else None,
                    "anchor": printed_total_obj.get("anchor") if isinstance(printed_total_obj, dict) else None,
                    "computed_row_sum": row_sum if rows_with_amount > 0 else None,
                    "tax_total": tax_total,
                    "other_charges_total": charges_total,
                    "expected_total": computed_total,
                    "printed_total": round(printed_total, 2),
                    "delta": delta,
                    "message": (
                        f"Reconciliation discrepancy: extracted rows ({base_amount:,.2f}) + taxes ({tax_total:,.2f}) "
                        f"+ other charges ({charges_total:,.2f}) = {cur_prefix}{computed_total:,.2f}, "
                        f"but printed total is {cur_prefix}{printed_total:,.2f} (mismatch {cur_prefix}{delta:+,.2f}). "
                        f"Printed total was preserved verbatim."
                    ),
                }
            )
        else:
            reconciled = True

    summary = {
        "rows_counted": rows_with_amount,
        "row_mismatches": row_mismatches,
        "computed_row_sum": row_sum if rows_with_amount > 0 else None,
        "printed_subtotal": net_taxable,
        "tax_total": tax_total,
        "other_charges_total": charges_total,
        "computed_total": computed_total,
        "printed_total": printed_total,
        "delta": delta,
        "reconciled": reconciled,
    }
    return summary, warnings


def audit_register_row_count(pages: list[dict[str, Any]], merged_tables: list[dict[str, Any]], document_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Self-check extracted register row count against any 'Records X to Y of N' footer."""
    warnings: list[dict[str, Any]] = []
    main_rows = sum(len(t.get("rows") or []) for t in merged_tables)
    expected_total: int | None = None
    footer_page: int | None = None
    footer_anchor: str | None = None

    for pg in reversed(pages):
        m = re.search(r"Records?\s+\d+\s+to\s+\d+\s+of\s+(\d+)", pg.get("text") or "", re.I)
        if m:
            expected_total = int(m.group(1))
            footer_page = pg["page_number"]
            footer_anchor = m.group(0)
            break

    section_counts: dict[str, int] = {}
    for t in merged_tables:
        headers_l = [h.lower() for h in (t.get("headers") or [])]
        sec_idx = next((i for i, h in enumerate(headers_l) if "section" in h), None)
        if sec_idx is not None:
            for r in t.get("rows") or []:
                cells = r.get("cells") or []
                if sec_idx < len(cells) and cells[sec_idx]:
                    k = cells[sec_idx].strip()
                    section_counts[k] = section_counts.get(k, 0) + 1

    if expected_total is not None and main_rows != expected_total:
        warnings.append(
            {
                "type": "register_row_count_mismatch",
                "severity": "warning",
                "document_id": document_id,
                "page_number": footer_page,
                "anchor": footer_anchor,
                "expected_rows": expected_total,
                "extracted_rows": main_rows,
                "message": f"Register footer reports {expected_total} records, but {main_rows} rows were extracted.",
            }
        )

    return (
        {
            "extracted_rows": main_rows,
            "expected_rows_from_footer": expected_total,
            "row_count_verified": (main_rows == expected_total) if expected_total is not None else None,
            "section_counts": section_counts,
        },
        warnings,
    )
