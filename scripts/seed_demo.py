"""Idempotent demo fixture uploader via the PUBLIC REST API.
Uploads the synthetic demo fixtures into the seeded firms & client workspaces through
POST /api/clients/{client_id}/documents so EVERY document runs through the real
background worker, extraction, reconciliation, chunking, and embedding pipeline.

Usage:
  python scripts/seed_demo.py --base-url http://127.0.0.1:7860 --fixtures ./demo_fixtures
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import httpx

UPLOAD_MAP = [
    (
        "owner@apex-demo.test",
        "Juniper Transit",
        [
            "01_Juniper_Transit/01_steel_tax_invoice.pdf",
            "01_Juniper_Transit/02_timber_handwritten_scan.pdf",
            "01_Juniper_Transit/03_safety_footwear_invoice.pdf",
        ],
    ),
    (
        "owner@apex-demo.test",
        "Meridian Venue Works",
        [
            "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
            "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
            "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
            "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf",
        ],
    ),
    (
        "owner@apex-demo.test",
        "Cedar Fulfilment",
        [
            "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf",
            "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf",
            "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf",
        ],
    ),
    (
        "owner@summit-demo.test",
        "Pine Studio",
        [
            "04_OCR_And_Recovery/01_text_invoice.pdf",
            "04_OCR_And_Recovery/03_scanned_invoice.png",
            "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg",
            "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf",
        ],
    ),
]


def _mime_for(path: str) -> str:
    low = path.lower()
    if low.endswith(".pdf"):
        return "application/pdf"
    if low.endswith(".png"):
        return "image/png"
    return "image/jpeg"


def seed_via_api(base_url: str, fixtures_dir: str, password: str, wait_timeout_s: int = 360) -> None:
    base = base_url.rstrip("/")
    client = httpx.Client(timeout=120.0)
    tokens: dict[str, tuple[str, dict[str, str]]] = {}

    for email in sorted({e for e, _, _ in UPLOAD_MAP}):
        r = client.post(f"{base}/api/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        data = r.json()
        cmap = {c["name"]: c["id"] for c in data["clients"]}
        tokens[email] = (data["access_token"], cmap)
        print(f"[auth] Logged in {email} ({data['firm']['name']}) -> clients: {list(cmap.keys())}")

    tracked: list[tuple[str, str, str, str]] = []  # (email, client_id, doc_id, filename)
    for email, client_name, rel_files in UPLOAD_MAP:
        tok, cmap = tokens[email]
        cid = cmap.get(client_name)
        if not cid:
            print(f"[warn] Workspace '{client_name}' not found for {email}")
            continue
        for rel in rel_files:
            full = os.path.join(fixtures_dir, rel)
            if not os.path.exists(full):
                print(f"[skip] Missing fixture: {full}")
                continue
            fname = os.path.basename(full)
            with open(full, "rb") as fh:
                files = [("files", (fname, fh.read(), _mime_for(full)))]
            r = client.post(
                f"{base}/api/clients/{cid}/documents",
                headers={"Authorization": f"Bearer {tok}"},
                files=files,
            )
            r.raise_for_status()
            item = r.json()["results"][0]
            print(f"  [upload] {client_name} / {fname} -> status={item['status']} dedup={item['deduplicated']} doc={item['document_id'][:8]}")
            tracked.append((email, cid, item["document_id"], fname))

    print(f"\n[wait] Waiting for {len(tracked)} documents to finish background processing...")
    deadline = time.monotonic() + wait_timeout_s
    while time.monotonic() < deadline:
        pending = 0
        for email, cid, doc_id, fname in tracked:
            tok, _ = tokens[email]
            r = client.get(
                f"{base}/api/clients/{cid}/documents/{doc_id}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            if r.status_code == 200:
                st = r.json()["status"]
                if st in ("queued", "processing"):
                    pending += 1
        if pending == 0:
            break
        print(f"  ... {pending} still processing ...")
        time.sleep(3.0)

    print("\n[summary]")
    for email, cid, doc_id, fname in tracked:
        tok, _ = tokens[email]
        d = client.get(f"{base}/api/clients/{cid}/documents/{doc_id}", headers={"Authorization": f"Bearer {tok}"}).json()
        print(
            f"  {fname:46s} | status={d['status']:7s} | type={str(d.get('doc_type')):16s} | "
            f"pages={str(d.get('page_count')):2s} | warns={len(d.get('warnings') or [])}"
            + (f" | err={d.get('failed_stage')}:{d.get('error_code')}" if d["status"] == "failed" else "")
        )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:7860")
    ap.add_argument("--fixtures", default="./demo_fixtures")
    ap.add_argument("--password", default=os.getenv("DEMO_PASSWORD", "PracticeDesk#2026"))
    ap.add_argument("--timeout", type=int, default=420)
    args = ap.parse_args()
    seed_via_api(args.base_url, args.fixtures, args.password, args.timeout)
