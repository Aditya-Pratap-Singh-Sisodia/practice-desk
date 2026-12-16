"""Small-to-big document chunker + party-graph extractor:
- Agreements/notices: split at numbered clauses/sub-sections (e.g. 13.2) with full parent section
  stored in `parent_context`, boilerplate paragraphs tagged, and cross-references (`Section 01`) linked.
- Dense tables: header-preserving row-group chunks (10 rows/chunk with column headers repeated).
- Invoices / registrations / scans: structured entity+reconciliation summary chunk + handwritten notes."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

SECTION_HEAD_RE = re.compile(r"^(\d{1,2})\.\s+([A-Z][^\n]{2,120})$")
SUBSECTION_HEAD_RE = re.compile(r"^(\d{1,2}\.\d{1,2})\s+([A-Z][^\n]{2,120})$")
CROSS_REF_RE = re.compile(
    r"(?:overrides?|amends?|supersedes?|see|under|in|notwithstanding|subject\s+to)[^.\n]{0,70}\bSection\s+0*(\d{1,2}(?:\.\d{1,2})?)\b",
    re.I,
)


def _norm_para(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def _union_boxes(boxes: list[list[float] | None]) -> list[float] | None:
    valid = [b for b in boxes if isinstance(b, list) and len(b) == 4]
    if not valid:
        return None
    return [
        round(min(b[0] for b in valid), 1),
        round(min(b[1] for b in valid), 1),
        round(max(b[2] for b in valid), 1),
        round(max(b[3] for b in valid), 1),
    ]


def _extract_refs(text: str, self_sec: str | None = None) -> list[str]:
    refs: list[str] = []
    for m in CROSS_REF_RE.finditer(text):
        ref = m.group(1).lstrip("0") or "0"
        if ref != self_sec and ref not in refs:
            refs.append(ref)
    return refs


def _build_document_summary_chunk(doc: dict[str, Any], pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    ext = doc.get("extraction") or {}
    doc_type = doc.get("doc_type") or "other"
    filename = doc.get("filename") or "document"
    lines: list[str] = [f"Document: {filename} (type: {doc_type}, pages: {len(pages)})"]

    if doc_type in ("invoice", "credit_note"):
        def _v(k: str):
            f = ext.get(k)
            return f.get("value") if isinstance(f, dict) else f

        if _v("invoice_number"):
            lines.append(f"Invoice / Document number: {_v('invoice_number')}")
        if _v("original_invoice_ref"):
            lines.append(f"Original invoice / PO reference: {_v('original_invoice_ref')}")
        if _v("date"):
            lines.append(f"Date: {_v('date')}")
        if ext.get("currency"):
            lines.append(f"Currency: {ext['currency']}")
        if _v("vendor"):
            g = _v("vendor_gstin")
            lines.append(f"Supplier / Seller / Vendor: {_v('vendor')}" + (f" (GSTIN: {g})" if g else " (GSTIN: not stated)"))
        if _v("buyer"):
            g = _v("buyer_gstin")
            lines.append(f"Buyer / Bill-to: {_v('buyer')}" + (f" (GSTIN: {g})" if g else ""))
        if _v("manufacturer"):
            lines.append(f"Manufacturer listed on document: {_v('manufacturer')}")
        recon = ext.get("reconciliation") or {}
        if recon.get("rows_counted"):
            lines.append(f"Extracted line items: {recon['rows_counted']} rows, row sum: {recon.get('computed_row_sum')}")
        if recon.get("printed_total") is not None:
            lines.append(f"Printed total: {ext.get('currency') or ''} {recon['printed_total']:,.2f}".strip())
        if recon.get("reconciled") is False and recon.get("delta") is not None:
            lines.append(
                f"Reconciliation discrepancy flagged: computed total {recon.get('computed_total'):,.2f} vs "
                f"printed total {recon.get('printed_total'):,.2f} (delta {recon['delta']:+,.2f})."
            )
        # Include top item descriptions so product-category queries ("steel", "timber", "safety shoes") hit directly!
        descs = []
        for it in (ext.get("line_items") or [])[:15]:
            d = (it.get("description") or "").strip()
            if d and d not in descs:
                descs.append(d)
        if descs:
            lines.append("Goods / items supplied: " + "; ".join(descs[:8]))

    elif doc_type == "gst_register":
        rs = ext.get("register_summary") or {}
        lines.append(
            f"GST invoice register: {rs.get('extracted_rows', 0)} tax-line records across {len(pages)} pages. "
            f"Sections: {rs.get('section_counts', {})}"
        )

    parties = ext.get("parties") or []
    for p in parties:
        g_part = f"GSTIN: {p['gstin']}" if p.get("gstin") else "GSTIN: not stated on this document"
        t_part = f" (trade name alias: {p['trade_name']})" if p.get("trade_name") else ""
        lines.append(f"Party [{p['role']}]: {p.get('legal_name') or 'Unknown'}{t_part} | {g_part}")

    # Collect handwritten notes & warnings
    for pg in pages:
        for ln in pg.get("lines") or []:
            if ln.get("kind") == "handwritten":
                lines.append(f"Handwritten note (page {pg['page_number']}): {ln['text']}")
        for fr in pg.get("flagged_regions") or []:
            lines.append(f"Flagged illegible/ambiguous region (page {pg['page_number']}): {fr.get('reason')}")

    if len(lines) <= 1:
        return None
    p1_bbox = (pages[0].get("lines") or [{}])[0].get("bbox") if pages else None
    return {
        "page_number": 1,
        "kind": "summary",
        "section_title": f"Document Summary — {filename}",
        "section_ref": None,
        "parent_context": "\n".join(lines),
        "content": "\n".join(lines),
        "bbox": p1_bbox,
        "line_ids": [],
        "refs": [],
        "boilerplate": False,
    }


def _chunk_agreement_or_prose(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Clause/sub-section chunker with boilerplate detection and parent-section context."""
    # Pass 1: group each page's non-table lines into clause/paragraph blocks
    raw_blocks: list[dict[str, Any]] = []
    current_major_title: str | None = None
    current_major_ref: str | None = None

    for pg in pages:
        pnum = pg["page_number"]
        lines = pg.get("lines") or []
        if not lines and pg.get("text"):
            # Vision page without per-line objects -> split by double newline
            for para in re.split(r"\n\s*\n", pg["text"]):
                para = para.strip()
                if para:
                    raw_blocks.append(
                        {
                            "page_number": pnum,
                            "major_title": current_major_title,
                            "major_ref": current_major_ref,
                            "sub_title": None,
                            "sub_ref": None,
                            "lines": [{"id": f"p{pnum}:t", "text": para, "bbox": None}],
                        }
                    )
            continue

        cur: dict[str, Any] | None = None

        def _flush_cur() -> None:
            nonlocal cur
            if cur and cur["lines"]:
                raw_blocks.append(cur)
            cur = None

        for ln in lines:
            if ln.get("kind") == "table_row":
                _flush_cur()
                continue
            txt = (ln.get("text") or "").strip()
            if not txt:
                continue
            # Skip repetitive tiny page-header / footer chrome lines
            if re.match(r"^Page\s+\d+\s+of\s+\d+$", txt, re.I):
                continue
            if re.match(r"^FICTIONAL QA SAMPLE\b", txt, re.I):
                continue

            m_maj = SECTION_HEAD_RE.match(txt)
            if m_maj:
                _flush_cur()
                current_major_ref = m_maj.group(1).lstrip("0") or "0"
                current_major_title = txt
                continue

            m_sub = SUBSECTION_HEAD_RE.match(txt)
            if m_sub:
                _flush_cur()
                cur = {
                    "page_number": pnum,
                    "major_title": current_major_title,
                    "major_ref": current_major_ref,
                    "sub_title": txt,
                    "sub_ref": m_sub.group(1),
                    "lines": [],
                }
                continue

            if cur is None:
                cur = {
                    "page_number": pnum,
                    "major_title": current_major_title,
                    "major_ref": current_major_ref,
                    "sub_title": None,
                    "sub_ref": None,
                    "lines": [],
                }
            cur["lines"].append(ln)
            # Split long unheaded prose paragraphs every ~700 chars so clauses stay focused
            if not cur["sub_title"] and sum(len(x["text"]) for x in cur["lines"]) >= 700:
                _flush_cur()

        _flush_cur()

    # Pass 2: boilerplate detection (paragraphs repeated identically on >= 3 pages and >= 30% of doc pages)
    page_counts: Counter[str] = Counter()
    for blk in raw_blocks:
        body = _norm_para(" ".join(x["text"] for x in blk["lines"]))
        if len(body) >= 40:
            page_counts[body] += 1
    bp_threshold = max(3, int(len(pages) * 0.30)) if len(pages) >= 4 else 999999

    # Group blocks by major section so each clause gets its parent section as `parent_context`
    section_bodies: dict[str, list[str]] = {}
    for blk in raw_blocks:
        body = " ".join(x["text"] for x in blk["lines"]).strip()
        if not body:
            continue
        sec_key = blk["major_title"] or f"Page {blk['page_number']}"
        is_bp = page_counts[_norm_para(body)] >= bp_threshold
        if not is_bp:
            label = f"{blk['sub_title']}: " if blk["sub_title"] else ""
            section_bodies.setdefault(sec_key, []).append(label + body)

    chunks: list[dict[str, Any]] = []
    for blk in raw_blocks:
        body = " ".join(x["text"] for x in blk["lines"]).strip()
        if not body:
            continue
        is_bp = page_counts[_norm_para(body)] >= bp_threshold
        sec_title = " — ".join(x for x in [blk["major_title"], blk["sub_title"]] if x) or f"Page {blk['page_number']}"
        sec_key = blk["major_title"] or f"Page {blk['page_number']}"
        parent_ctx = "\n".join(section_bodies.get(sec_key) or [body])[:2400]
        sec_ref = blk["sub_ref"] or blk["major_ref"]
        refs = _extract_refs(body, self_sec=blk["major_ref"])
        content = f"{sec_title}\n{body}" if blk["sub_title"] else body

        chunks.append(
            {
                "page_number": blk["page_number"],
                "kind": "clause" if (blk["sub_title"] or blk["major_title"]) else "paragraph",
                "section_title": sec_title[:280],
                "section_ref": sec_ref,
                "parent_context": parent_ctx,
                "content": content,
                "bbox": _union_boxes([x.get("bbox") for x in blk["lines"]]),
                "line_ids": [x.get("id") for x in blk["lines"] if x.get("id")],
                "refs": refs,
                "boilerplate": is_bp,
            }
        )
    return chunks


def _chunk_tables(pages: list[dict[str, Any]], rows_per_chunk: int = 10) -> list[dict[str, Any]]:
    """Header-preserving row-group chunker for dense tables (GST register, invoices, incident logs)."""
    chunks: list[dict[str, Any]] = []
    for pg in pages:
        pnum = pg["page_number"]
        for tbl in pg.get("tables") or []:
            headers = [h.strip() for h in (tbl.get("headers") or [])]
            rows = tbl.get("rows") or []
            if not rows:
                continue
            header_line = " | ".join(headers) if headers else ""
            for start in range(0, len(rows), rows_per_chunk):
                group = rows[start : start + rows_per_chunk]
                row_lines = [" | ".join(r.get("cells") or []) for r in group]
                text = (f"Columns: {header_line}\n" if header_line else "") + "\n".join(row_lines)
                chunks.append(
                    {
                        "page_number": pnum,
                        "kind": "table_rows",
                        "section_title": f"Table (page {pnum}, rows {start + 1}-{start + len(group)})",
                        "section_ref": None,
                        "parent_context": text,
                        "content": text,
                        "bbox": _union_boxes([r.get("bbox") for r in group]) or tbl.get("bbox"),
                        "line_ids": [r.get("id") for r in group if r.get("id")],
                        "refs": [],
                        "boilerplate": False,
                    }
                )
    return chunks


def build_chunks_and_parties(
    doc: dict[str, Any],
    pages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Produce all searchable chunks and structured party-graph records for a document."""
    chunks: list[dict[str, Any]] = []

    summary_chunk = _build_document_summary_chunk(doc, pages)
    if summary_chunk:
        chunks.append(summary_chunk)

    prose_chunks = _chunk_agreement_or_prose(pages)
    chunks.extend(prose_chunks)

    table_chunks = _chunk_tables(pages, rows_per_chunk=10)
    # On 24-page agreements, skip boilerplate 4-row control tables that repeat identical structure on every page
    if doc.get("doc_type") == "agreement":
        for tc in table_chunks:
            if "Control | Record key | Owner | Handling" in tc["content"]:
                tc["boilerplate"] = True
    chunks.extend(table_chunks)

    # Deduplicate party-graph records per (role, legal_name)
    parties_out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for pt in (doc.get("extraction") or {}).get("parties") or []:
        role = (pt.get("role") or "").strip().lower()
        name = (pt.get("legal_name") or "").strip() or None
        if not role or (not name and not pt.get("gstin")):
            continue
        key = (role, (name or "").lower())
        if key in seen:
            continue
        seen.add(key)
        parties_out.append(
            {
                "role": role,
                "legal_name": name,
                "gstin": pt.get("gstin"),
                "gstin_valid_format": pt.get("gstin_valid_format"),
                "page_number": pt.get("page_number") or 1,
                "bbox": pt.get("bbox"),
                "anchor": pt.get("anchor"),
            }
        )

    return chunks, parties_out
