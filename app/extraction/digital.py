"""Tier 1 (digital PDF) extractor:
- Exact normalized [x0, y0, x1, y1] (0..1000) word/line bounding boxes from PyMuPDF.
- Reading-order reconstruction that respects side-by-side header cards (e.g. Supplier | Bill To).
- Layout-agnostic table extraction: bordered grid tables (pdfplumber) + 1D vertical-gutter
  projection for borderless / horizontal-ruled dense tables (such as multi-page invoices and
  173-row GST registers).
- Multi-page table continuation merging with per-row source page traceability."""
from __future__ import annotations

import io
import re
from typing import Any

import fitz
import pdfplumber


def _norm_box(x0: float, y0: float, x1: float, y1: float, w: float, h: float) -> list[float]:
    w = max(1.0, float(w))
    h = max(1.0, float(h))
    return [
        round(max(0.0, min(1000.0, x0 * 1000.0 / w)), 1),
        round(max(0.0, min(1000.0, y0 * 1000.0 / h)), 1),
        round(max(0.0, min(1000.0, x1 * 1000.0 / w)), 1),
        round(max(0.0, min(1000.0, y1 * 1000.0 / h)), 1),
    ]


def _union_box(boxes: list[list[float]]) -> list[float]:
    return [
        round(min(b[0] for b in boxes), 1),
        round(min(b[1] for b in boxes), 1),
        round(max(b[2] for b in boxes), 1),
        round(max(b[3] for b in boxes), 1),
    ]


def _group_words_into_rows(words: list[tuple]) -> list[list[tuple]]:
    """Group PyMuPDF word tuples (x0,y0,x1,y1,text,...) into visual horizontal lines."""
    if not words:
        return []
    sorted_w = sorted(words, key=lambda w: ((w[1] + w[3]) * 0.5, w[0]))
    rows: list[list[tuple]] = []
    for w in sorted_w:
        ym = (w[1] + w[3]) * 0.5
        wh = max(4.0, w[3] - w[1])
        placed = False
        if rows:
            last = rows[-1]
            lym = sum((x[1] + x[3]) * 0.5 for x in last) / len(last)
            lh = sum(max(4.0, x[3] - x[1]) for x in last) / len(last)
            if abs(ym - lym) <= max(3.5, 0.45 * min(wh, lh)):
                last.append(w)
                placed = True
        if not placed:
            rows.append([w])
    for r in rows:
        r.sort(key=lambda w: w[0])
    return rows


def _row_segments(row: list[tuple], gap_pt: float = 10.0) -> list[dict]:
    """Split a visual row into horizontally separated text segments."""
    segs: list[dict] = []
    for w in row:
        if segs and (w[0] - segs[-1]["x1"]) <= gap_pt:
            segs[-1]["words"].append(w)
            segs[-1]["x1"] = max(segs[-1]["x1"], w[2])
            segs[-1]["y0"] = min(segs[-1]["y0"], w[1])
            segs[-1]["y1"] = max(segs[-1]["y1"], w[3])
        else:
            segs.append({"x0": w[0], "y0": w[1], "x1": w[2], "y1": w[3], "words": [w]})
    for s in segs:
        s["text"] = " ".join(x[4] for x in s["words"]).strip()
    return segs


def _is_likely_data_row(row: list[tuple], segs: list[dict]) -> bool:
    if len(segs) >= 3:
        return True
    if len(segs) == 2:
        # 2-column summary table row like "Net taxable value   95,260.00"
        right = segs[1]["text"]
        if re.search(r"^-?(?:INR|USD|EUR|GBP|\$|₹)?\s*[\d,]+\.\d{2}$", right):
            return True
    return False


def _detect_gutter_columns(rows: list[list[tuple]], page_width: float) -> list[tuple[float, float]]:
    """1D whitespace projection across table rows to find true vertical column intervals.
    Handles borderless and horizontal-ruled tables of any column count (4, 5, 7, 12+)."""
    scale = 2  # 0.5pt resolution
    bins = int(page_width * scale) + 4
    occ = [0] * bins
    for row in rows:
        # Merge tightly spaced words within the same cell (gap <= 7pt) so multi-word cells
        # like "Description of goods" or "05-Demo district" stay intact as one column!
        segs = _row_segments(row, gap_pt=7.0)
        for seg in segs:
            a = max(0, int(seg["x0"] * scale))
            b = min(bins - 1, int(seg["x1"] * scale) + 1)
            for i in range(a, b):
                occ[i] += 1

    # Find contiguous occupied spans separated by zero-occupancy gutters >= 3pt (6 bins).
    spans: list[tuple[int, int]] = []
    in_span = False
    start = 0
    for i, c in enumerate(occ):
        if c > 0 and not in_span:
            start = i
            in_span = True
        elif c == 0 and in_span:
            spans.append((start, i))
            in_span = False
    if in_span:
        spans.append((start, bins - 1))

    # Merge spans separated by tiny gaps (< 3pt).
    merged: list[tuple[float, float]] = []
    for a, b in spans:
        xa, xb = a / scale, b / scale
        if merged and (xa - merged[-1][1]) < 3.0:
            merged[-1] = (merged[-1][0], xb)
        else:
            merged.append((xa, xb))
    return merged


def _split_row_into_columns(row: list[tuple], cols: list[tuple[float, float]]) -> list[str]:
    cells: list[list[str]] = [[] for _ in cols]
    for w in row:
        wx_mid = (w[0] + w[2]) * 0.5
        best_idx = 0
        best_dist = 1e9
        for i, (cx0, cx1) in enumerate(cols):
            if cx0 - 2.0 <= wx_mid <= cx1 + 2.0:
                best_idx = i
                best_dist = 0.0
                break
            d = min(abs(wx_mid - cx0), abs(wx_mid - cx1))
            if d < best_dist:
                best_dist = d
                best_idx = i
        cells[best_idx].append(w[4])
    return [" ".join(c).strip() for c in cells]


def _extract_tables_from_rows(
    rows: list[list[tuple]],
    page_w: float,
    page_h: float,
    page_num: int,
) -> tuple[list[dict], set[int]]:
    """Detect contiguous multi-column table bands among visual rows.
    Returns (tables, set_of_row_indices_consumed_by_tables)."""
    tables: list[dict] = []
    used_indices: set[int] = set()
    n = len(rows)
    i = 0

    # Pre-check each row's segment count at gap=8pt.
    row_segs = [_row_segments(r, gap_pt=8.0) for r in rows]

    while i < n:
        segs = row_segs[i]
        # Candidate table start: either >= 3 columns, OR a 2-column summary table with numeric right column
        if len(segs) >= 3:
            # Scan forward while rows have >= 3 segments OR >= 2 segments aligned with columns
            j = i + 1
            while j < n:
                r_segs = row_segs[j]
                row_text = " ".join(w[4] for w in rows[j])
                # Stop if we hit a clear prose/footer line spanning most of the page as 1 segment
                if len(r_segs) == 1 and (r_segs[0]["x1"] - r_segs[0]["x0"]) > page_w * 0.45:
                    break
                if len(r_segs) < 2:
                    break
                # Stop if vertical gap from previous row is huge (> 24pt -> new section)
                prev_y1 = max(w[3] for w in rows[j - 1])
                curr_y0 = min(w[1] for w in rows[j])
                if curr_y0 - prev_y1 > 26.0:
                    break
                # Stop on repeated section banner text
                if re.match(r"^(Page subtotal|Records \d+ to \d+|Tax and settlement)", row_text, re.I):
                    break
                j += 1

            band_len = j - i
            # Require at least 3 rows (1 header + >=2 data rows) and >= 3 projected columns
            if band_len >= 3:
                band_rows = rows[i:j]
                cols = _detect_gutter_columns(band_rows, page_w)
                if len(cols) >= 3:
                    # Verify that the band actually uses >= 3 columns on average (not a 2-col card!)
                    non_empty_counts = [
                        sum(1 for c in _split_row_into_columns(r, cols) if c)
                        for r in band_rows
                    ]
                    if sum(1 for c in non_empty_counts if c >= 3) >= max(2, band_len // 2):
                        header = _split_row_into_columns(band_rows[0], cols)
                        t_rows = []
                        all_boxes = []
                        for r_offset, r in enumerate(band_rows[1:], start=1):
                            cells = _split_row_into_columns(r, cols)
                            if not any(cells):
                                continue
                            rb = _norm_box(
                                min(w[0] for w in r),
                                min(w[1] for w in r),
                                max(w[2] for w in r),
                                max(w[3] for w in r),
                                page_w,
                                page_h,
                            )
                            all_boxes.append(rb)
                            t_rows.append(
                                {
                                    "id": f"p{page_num}:t{len(tables) + 1}:r{r_offset}",
                                    "page_number": page_num,
                                    "cells": cells,
                                    "bbox": rb,
                                }
                            )
                        hb = _norm_box(
                            min(w[0] for w in band_rows[0]),
                            min(w[1] for w in band_rows[0]),
                            max(w[2] for w in band_rows[0]),
                            max(w[3] for w in band_rows[0]),
                            page_w,
                            page_h,
                        )
                        all_boxes.insert(0, hb)
                        tables.append(
                            {
                                "id": f"p{page_num}:t{len(tables) + 1}",
                                "page_number": page_num,
                                "headers": header,
                                "rows": t_rows,
                                "bbox": _union_box(all_boxes),
                                "source": "coordinate_gutter",
                            }
                        )
                        used_indices.update(range(i, j))
                        i = j
                        continue

        # Check 2-column summary table (e.g., "Tax and settlement summary | Amount INR" followed by key-amount rows)
        if len(segs) == 2 and re.search(r"summary|amount|total|tax", " ".join(s["text"] for s in segs), re.I):
            j = i + 1
            while j < n:
                r_segs = row_segs[j]
                if len(r_segs) != 2:
                    break
                prev_y1 = max(w[3] for w in rows[j - 1])
                curr_y0 = min(w[1] for w in rows[j])
                if curr_y0 - prev_y1 > 24.0:
                    break
                if not re.search(r"-?[\d,]+\.\d{2}", r_segs[1]["text"]):
                    break
                j += 1
            if j - i >= 2:
                band_rows = rows[i:j]
                header = [s["text"] for s in row_segs[i]]
                t_rows = []
                all_boxes = []
                for r_offset, r in enumerate(band_rows[1:], start=1):
                    r_segs = row_segs[i + r_offset]
                    rb = _norm_box(
                        min(w[0] for w in r),
                        min(w[1] for w in r),
                        max(w[2] for w in r),
                        max(w[3] for w in r),
                        page_w,
                        page_h,
                    )
                    all_boxes.append(rb)
                    t_rows.append(
                        {
                            "id": f"p{page_num}:t{len(tables) + 1}:r{r_offset}",
                            "page_number": page_num,
                            "cells": [r_segs[0]["text"], r_segs[1]["text"]],
                            "bbox": rb,
                        }
                    )
                hb = _norm_box(
                    min(w[0] for w in band_rows[0]),
                    min(w[1] for w in band_rows[0]),
                    max(w[2] for w in band_rows[0]),
                    max(w[3] for w in band_rows[0]),
                    page_w,
                    page_h,
                )
                all_boxes.insert(0, hb)
                tables.append(
                    {
                        "id": f"p{page_num}:t{len(tables) + 1}",
                        "page_number": page_num,
                        "headers": header,
                        "rows": t_rows,
                        "bbox": _union_box(all_boxes),
                        "source": "summary_table",
                    }
                )
                used_indices.update(range(i, j))
                i = j
                continue

        i += 1

    return tables, used_indices


def _extract_bordered_tables_pdfplumber(raw_pdf: bytes, page_idx: int, page_w: float, page_h: float) -> list[dict]:
    """Use pdfplumber ONLY when explicit vertical+horizontal grid lines define a multi-column table."""
    tables: list[dict] = []
    try:
        with pdfplumber.open(io.BytesIO(raw_pdf)) as pdf:
            pg = pdf.pages[page_idx]
            found = pg.find_tables({"vertical_strategy": "lines", "horizontal_strategy": "lines"})
            for tidx, tbl in enumerate(found):
                data = tbl.extract()
                if not data or len(data) < 2:
                    continue
                col_count = max(len(r) for r in data)
                if col_count < 2:
                    continue
                headers = [(c or "").replace("\n", " ").strip() for c in data[0]]
                t_rows = []
                for ridx, r in enumerate(data[1:], start=1):
                    cells = [(c or "").replace("\n", " ").strip() for c in r]
                    if not any(cells):
                        continue
                    row_bbox = tbl.rows[ridx].bbox if ridx < len(tbl.rows) else tbl.bbox
                    t_rows.append(
                        {
                            "id": f"p{page_idx + 1}:grid{tidx + 1}:r{ridx}",
                            "page_number": page_idx + 1,
                            "cells": cells,
                            "bbox": _norm_box(*row_bbox, page_w, page_h),
                        }
                    )
                if t_rows:
                    tables.append(
                        {
                            "id": f"p{page_idx + 1}:grid{tidx + 1}",
                            "page_number": page_idx + 1,
                            "headers": headers,
                            "rows": t_rows,
                            "bbox": _norm_box(*tbl.bbox, page_w, page_h),
                            "source": "pdfplumber_grid",
                        }
                    )
    except Exception:
        return []
    return tables


def _emit_reading_order_lines(
    rows: list[list[tuple]],
    table_row_indices: set[int],
    page_w: float,
    page_h: float,
    page_num: int,
) -> list[dict]:
    """Build reading-order lines. When consecutive non-table rows form a clean two-column card
    layout (e.g. SUPPLIER on left, BILL TO / REFERENCE on right with a vertical gutter),
    emit left column top-to-bottom followed by right column top-to-bottom so entity fields
    never cross-contaminate across columns!"""
    lines: list[dict] = []
    n = len(rows)
    mid_x = page_w * 0.48
    i = 0

    def _add_line(words: list[tuple], kind: str = "printed") -> None:
        txt = " ".join(w[4] for w in words).strip()
        if not txt:
            return
        lines.append(
            {
                "id": f"p{page_num}:L{len(lines) + 1}",
                "text": txt,
                "bbox": _norm_box(
                    min(w[0] for w in words),
                    min(w[1] for w in words),
                    max(w[2] for w in words),
                    max(w[3] for w in words),
                    page_w,
                    page_h,
                ),
                "kind": kind,
                "source": "pdf_text",
            }
        )

    while i < n:
        if i in table_row_indices:
            _add_line(rows[i], kind="table_row")
            i += 1
            continue

        # Check if a contiguous band of non-table rows splits cleanly into left & right cards.
        j = i
        two_col_rows = 0
        while j < n and j not in table_row_indices:
            left_w = [w for w in rows[j] if w[2] <= mid_x + 12.0]
            right_w = [w for w in rows[j] if w[0] >= mid_x - 12.0]
            spanning = [w for w in rows[j] if w[0] < mid_x - 12.0 and w[2] > mid_x + 12.0]
            if spanning:
                break
            if left_w and right_w and (min(w[0] for w in right_w) - max(w[2] for w in left_w)) >= 18.0:
                two_col_rows += 1
                j += 1
            elif j > i and (left_w or right_w):
                # Allow 1-sided continuation line inside the card if vertically close
                prev_y1 = max(w[3] for w in rows[j - 1])
                curr_y0 = min(w[1] for w in rows[j])
                if curr_y0 - prev_y1 <= 18.0:
                    j += 1
                else:
                    break
            else:
                break

        if two_col_rows >= 2 and (j - i) >= 2:
            left_band: list[list[tuple]] = []
            right_band: list[list[tuple]] = []
            for k in range(i, j):
                lw = [w for w in rows[k] if (w[0] + w[2]) * 0.5 < mid_x]
                rw = [w for w in rows[k] if (w[0] + w[2]) * 0.5 >= mid_x]
                if lw:
                    left_band.append(lw)
                if rw:
                    right_band.append(rw)
            for lw in left_band:
                _add_line(lw, kind="printed")
            for rw in right_band:
                _add_line(rw, kind="printed")
            i = j
            continue

        _add_line(rows[i], kind="printed")
        i += 1

    return lines


def extract_digital_page(raw_pdf: bytes, doc: fitz.Document, page_idx: int) -> dict[str, Any]:
    page = doc[page_idx]
    page_num = page_idx + 1
    page_w = float(page.rect.width)
    page_h = float(page.rect.height)
    words = page.get_text("words")
    rows = _group_words_into_rows(words)

    tables, table_row_indices = _extract_tables_from_rows(rows, page_w, page_h, page_num)

    # Also check explicit bordered grid tables if coordinate detector found nothing.
    if not tables:
        bordered = _extract_bordered_tables_pdfplumber(raw_pdf, page_idx, page_w, page_h)
        if bordered:
            tables = bordered

    lines = _emit_reading_order_lines(rows, table_row_indices, page_w, page_h, page_num)
    text_out = "\n".join(ln["text"] for ln in lines)

    return {
        "page_number": page_num,
        "route": "digital",
        "rotation_applied": 0,
        "width": page_w,
        "height": page_h,
        "text": text_out,
        "lines": lines,
        "tables": tables,
        "flagged_regions": [],
    }


def merge_multipage_tables(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge tables that share identical normalized headers across consecutive pages
    (e.g. 2-page invoices, 7-page 173-row GST register) while keeping every row's page_number & bbox."""
    merged: list[dict[str, Any]] = []
    for pg in pages:
        for tbl in pg.get("tables") or []:
            headers = [h.strip() for h in (tbl.get("headers") or [])]
            sig = tuple(h.lower() for h in headers)
            if merged and tuple(h.lower() for h in merged[-1]["headers"]) == sig and len(sig) >= 3:
                merged[-1]["rows"].extend(tbl.get("rows") or [])
                if pg["page_number"] not in merged[-1]["pages"]:
                    merged[-1]["pages"].append(pg["page_number"])
            else:
                merged.append(
                    {
                        "id": f"merged:{len(merged) + 1}",
                        "headers": headers,
                        "pages": [pg["page_number"]],
                        "rows": list(tbl.get("rows") or []),
                        "source": tbl.get("source", "table"),
                    }
                )
    return merged
