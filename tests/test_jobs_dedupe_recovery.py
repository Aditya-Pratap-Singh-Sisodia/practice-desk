"""Background job queue, deduplication, failure isolation, transient recovery,
stale-lease crash recovery, and per-firm fairness tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal
from app.models import Document, DocumentChunk, ProcessingJob
from app.worker.__main__ import drain_all, run_once
from app.worker.queue import claim_next_job, recover_stale_leases
from tests.conftest import FIXTURES_DIR, auth_headers, client_id_by_name, login_token, upload_fixture


def test_upload_validation_magic_bytes_and_quota(client, extra_fixtures_dir):
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")

    # Reject non-PDF/PNG/JPEG masked with a .pdf filename (magic byte check!)
    r = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(tok),
        files=[("files", ("fake.pdf", b"hello world not a pdf", "application/pdf"))],
    )
    assert r.status_code == 415

    # Reject empty file
    r2 = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(tok),
        files=[("files", ("empty.pdf", b"", "application/pdf"))],
    )
    assert r2.status_code == 400

    # Enforce per-workspace document cap cleanly
    s = get_settings()
    s.max_docs_per_client = 2
    assert upload_fixture(client, tok, juniper_id, extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf").status_code == 202
    assert upload_fixture(client, tok, juniper_id, extra_fixtures_dir / "extra_02_missing_qty_null.pdf").status_code == 202
    r3 = upload_fixture(client, tok, juniper_id, extra_fixtures_dir / "extra_03_eur_mismatch.pdf")
    assert r3.status_code == 400
    assert "limit" in r3.json()["detail"].lower()


def test_exact_byte_dedupe_and_same_filename_different_bytes(client, extra_fixtures_dir):
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")

    f1 = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    f2 = extra_fixtures_dir / "extra_02_missing_qty_null.pdf"

    # First upload -> 202 queued, not deduplicated
    r1 = upload_fixture(client, tok, juniper_id, f1, filename="invoice.pdf")
    assert r1.status_code == 202
    item1 = r1.json()["results"][0]
    assert item1["deduplicated"] is False
    drain_all()

    with SessionLocal() as db:
        chunks_after_first = db.scalar(
            select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == item1["document_id"])
        )
    assert chunks_after_first > 0

    # Uploading exact same bytes again (even under a different filename!) -> deduplicated, zero new chunks
    r1_dup = upload_fixture(client, tok, juniper_id, f1, filename="renamed_copy.pdf")
    assert r1_dup.status_code == 202
    item_dup = r1_dup.json()["results"][0]
    assert item_dup["deduplicated"] is True
    assert item_dup["document_id"] == item1["document_id"]
    drain_all()

    with SessionLocal() as db:
        chunks_after_dup = db.scalar(
            select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == item1["document_id"])
        )
    assert chunks_after_dup == chunks_after_first

    # Uploading DIFFERENT bytes with the EXACT SAME filename -> brand-new document_id!
    r2 = upload_fixture(client, tok, juniper_id, f2, filename="invoice.pdf")
    assert r2.status_code == 202
    item2 = r2.json()["results"][0]
    assert item2["deduplicated"] is False
    assert item2["document_id"] != item1["document_id"]


def test_corrupted_pdf_fails_at_extraction_without_blocking_batch(client, extra_fixtures_dir):
    tok, data = login_token(client, "owner@summit-demo.test")
    pine_id = client_id_by_name(data, "Pine Studio")

    bad_bytes = (
        (FIXTURES_DIR / "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf").read_bytes()
        if (FIXTURES_DIR / "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf").exists()
        else b"%PDF-1.4\nSynthetic truncated invoice for recovery testing.\n"
    )
    good_f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"

    # Batch upload BOTH corrupted PDF (starts with valid %PDF-1.4 header) and valid PDF
    r = client.post(
        f"/api/clients/{pine_id}/documents",
        headers=auth_headers(tok),
        files=[
            ("files", ("corrupted_invoice.pdf", bad_bytes, "application/pdf")),
            ("files", (good_f.name, good_f.read_bytes(), "application/pdf")),
        ],
    )
    assert r.status_code == 202
    res = r.json()["results"]
    bad_id, good_id = res[0]["document_id"], res[1]["document_id"]

    drain_all()

    bad_detail = client.get(f"/api/clients/{pine_id}/documents/{bad_id}", headers=auth_headers(tok)).json()
    good_detail = client.get(f"/api/clients/{pine_id}/documents/{good_id}", headers=auth_headers(tok)).json()

    assert bad_detail["status"] == "failed"
    assert bad_detail["failed_stage"] == "extraction"
    assert bad_detail["error_code"] == "CORRUPTED_PDF"
    # Valid sibling processed cleanly to Ready!
    assert good_detail["status"] == "ready"

    # Re-uploading the exact bytes of a failed document safely requeues the SAME document_id
    reup = client.post(
        f"/api/clients/{pine_id}/documents",
        headers=auth_headers(tok),
        files=[("files", ("corrupted_invoice.pdf", bad_bytes, "application/pdf"))],
    )
    assert reup.status_code == 202
    assert reup.json()["results"][0]["document_id"] == bad_id
    assert reup.json()["results"][0]["requeued_from_failed"] is True


def test_transient_fault_recovery_produces_zero_duplicate_chunks(client, extra_fixtures_dir):
    """Simulate a transient error during indexing: attempt 1 fails & schedules retry;
    attempt 2 succeeds and leaves the EXACT same chunk count as a clean run."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    meridian_id = client_id_by_name(data, "Meridian Venue Works")
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"

    # Clean baseline in Juniper
    clean_id = upload_fixture(client, tok, juniper_id, f).json()["results"][0]["document_id"]
    drain_all()

    # Fault-injected upload at indexing in Meridian
    fault_id = upload_fixture(client, tok, meridian_id, f, fault_inject="indexing").json()["results"][0]["document_id"]

    # Attempt 1 runs extraction -> commits pages -> hits simulated transient error at indexing -> schedules retry
    assert run_once("w1") is True
    mid = client.get(f"/api/clients/{meridian_id}/documents/{fault_id}", headers=auth_headers(tok)).json()
    assert mid["status"] == "queued"
    assert mid["job"]["attempts"] == 1
    assert mid["job"]["stage"] == "indexing"

    # Fast-forward next_run_at so test doesn't sleep 2s
    with SessionLocal() as db:
        job = db.scalar(select(ProcessingJob).where(ProcessingJob.document_id == fault_id))
        job.next_run_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        db.commit()

    # Attempt 2 resumes at indexing -> succeeds cleanly!
    assert run_once("w1") is True
    done = client.get(f"/api/clients/{meridian_id}/documents/{fault_id}", headers=auth_headers(tok)).json()
    assert done["status"] == "ready"
    assert done["job"]["attempts"] == 2

    with SessionLocal() as db:
        clean_chunks = db.scalar(select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == clean_id))
        fault_chunks = db.scalar(select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == fault_id))
    assert fault_chunks == clean_chunks and fault_chunks > 0


def test_stale_lease_crash_recovery_and_bounded_attempts(client, extra_fixtures_dir):
    """If a worker dies mid-job and leaves a stale lease, recovery requeues it safely;
    once max_attempts is reached, crash-looping stops with status=failed."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    doc_id = upload_fixture(client, tok, juniper_id, f).json()["results"][0]["document_id"]

    # Claim job as dead-worker-1, then expire its lease (simulating SIGKILL mid-job)
    jid = claim_next_job("dead-worker-1")
    assert jid is not None
    with SessionLocal() as db:
        job = db.get(ProcessingJob, jid)
        job.lease_until = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
        db.commit()

    assert recover_stale_leases() == 1
    # Now healthy worker finishes it once
    drain_all("healthy-worker")
    d = client.get(f"/api/clients/{juniper_id}/documents/{doc_id}", headers=auth_headers(tok)).json()
    assert d["status"] == "ready"

    # Crash-loop guard: if attempts == max_attempts and lease expires, mark permanently failed (no infinite loop!)
    f2 = extra_fixtures_dir / "extra_02_missing_qty_null.pdf"
    doc2_id = upload_fixture(client, tok, juniper_id, f2).json()["results"][0]["document_id"]
    jid2 = claim_next_job("crasher")
    with SessionLocal() as db:
        job2 = db.get(ProcessingJob, jid2)
        job2.attempts = job2.max_attempts
        job2.lease_until = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
        db.commit()
    assert recover_stale_leases() == 1
    d2 = client.get(f"/api/clients/{juniper_id}/documents/{doc2_id}", headers=auth_headers(tok)).json()
    assert d2["status"] == "failed"
    assert d2["error_code"] == "LEASE_EXPIRED"


def test_per_firm_fairness_prevents_starvation(client, extra_fixtures_dir):
    """When Firm A has jobs running at its per-firm cap (2), Firm B's job is claimed immediately."""
    apex_tok, apex_data = login_token(client, "owner@apex-demo.test")
    summit_tok, summit_data = login_token(client, "owner@summit-demo.test")
    juniper_id = client_id_by_name(apex_data, "Juniper Transit")
    pine_id = client_id_by_name(summit_data, "Pine Studio")

    # Enqueue 3 jobs for Firm A (Apex) first, then 1 job for Firm B (Summit)
    for fn in ["extra_01_usd_reordered_cols.pdf", "extra_02_missing_qty_null.pdf", "extra_03_eur_mismatch.pdf"]:
        assert upload_fixture(client, apex_tok, juniper_id, extra_fixtures_dir / fn).status_code == 202
    assert upload_fixture(client, summit_tok, pine_id, extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf").status_code == 202

    # Claim 3 concurrent slots (cap per firm = 2): slot 1=Apex, slot 2=Summit (fewest running!), slot 3=Apex!
    j1 = claim_next_job("slot-1")
    j2 = claim_next_job("slot-2")
    j3 = claim_next_job("slot-3")
    with SessionLocal() as db:
        firms = [db.get(ProcessingJob, j).firm_id for j in (j1, j2, j3)]
    assert summit_data["firm"]["id"] in firms[:2], "Firm B should never wait behind Firm A's backlog!"
    assert firms.count(apex_data["firm"]["id"]) <= get_settings().max_active_jobs_per_firm
