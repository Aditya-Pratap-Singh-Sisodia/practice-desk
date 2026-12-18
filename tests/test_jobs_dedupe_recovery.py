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


def test_retry_blocks_ready_and_active_docs_but_allows_failed(client, extra_fixtures_dir):
    """Retrying a Ready or in-flight document must return 409 Conflict (keeping Ready docs searchable
    and preventing duplicate concurrent jobs), while retrying a Failed document returns 202."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"

    doc_id = upload_fixture(client, tok, juniper_id, f).json()["results"][0]["document_id"]

    # 1. Active queued job -> 409 Conflict (no duplicate concurrent job created)
    r_queued = client.post(f"/api/clients/{juniper_id}/documents/{doc_id}/retry", headers=auth_headers(tok))
    assert r_queued.status_code == 409

    # 2. Drain to Ready -> 409 Conflict, document stays Ready & searchable
    drain_all()
    r_ready = client.post(f"/api/clients/{juniper_id}/documents/{doc_id}/retry", headers=auth_headers(tok))
    assert r_ready.status_code == 409
    d = client.get(f"/api/clients/{juniper_id}/documents/{doc_id}", headers=auth_headers(tok)).json()
    assert d["status"] == "ready"

    # 3. Failed document -> 202 Accepted and re-queued cleanly
    bad_up = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(tok),
        files=[("files", ("broken.pdf", b"%PDF-1.7\n%%CORRUPT_BODY", "application/pdf"))],
    )
    assert bad_up.status_code == 202
    bad_id = bad_up.json()["results"][0]["document_id"]
    drain_all()
    assert client.get(f"/api/clients/{juniper_id}/documents/{bad_id}", headers=auth_headers(tok)).json()["status"] == "failed"

    r_failed = client.post(f"/api/clients/{juniper_id}/documents/{bad_id}/retry", headers=auth_headers(tok))
    assert r_failed.status_code == 202
    assert r_failed.json()["status"] == "queued"


def test_batch_upload_validation_is_atomic(client, extra_fixtures_dir):
    """If any file in a batch is unsupported or oversized, NO earlier files in that batch are committed."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    good_f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"

    # Mixed batch: valid PDF followed by unsupported TXT -> 415 and 0 docs created
    r_bad_batch = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(tok),
        files=[
            ("files", (good_f.name, good_f.read_bytes(), "application/pdf")),
            ("files", ("invalid.txt", b"not a pdf", "text/plain")),
        ],
    )
    assert r_bad_batch.status_code == 415
    docs_after = client.get(f"/api/clients/{juniper_id}/documents", headers=auth_headers(tok)).json()["documents"]
    assert len(docs_after) == 0

    # Oversized payload rejected cleanly with 413 via bounded streaming read -> 0 docs created
    s = get_settings()
    orig_max = s.max_file_bytes
    try:
        s.max_file_bytes = 512
        r_big = client.post(
            f"/api/clients/{juniper_id}/documents",
            headers=auth_headers(tok),
            files=[("files", (good_f.name, good_f.read_bytes(), "application/pdf"))],
        )
        assert r_big.status_code == 413
    finally:
        s.max_file_bytes = orig_max
    docs_after_big = client.get(f"/api/clients/{juniper_id}/documents", headers=auth_headers(tok)).json()["documents"]
    assert len(docs_after_big) == 0


def test_lease_fencing_blocks_stale_worker_commits(client, extra_fixtures_dir, monkeypatch):
    """If a slow worker loses its lease before committing extraction/indexing, its writes and
    failure handlers are fenced off so the new lease owner's state is never corrupted."""
    from app.extraction import router as ext_router
    from app.models import DocumentPage
    from app.worker.pipeline import process_job
    from app.worker.queue import fail_permanent, schedule_retry

    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    doc_id = upload_fixture(client, tok, juniper_id, f).json()["results"][0]["document_id"]

    jid = claim_next_job("worker-stale")
    assert jid is not None

    orig_extract = ext_router.extract_document

    def steal_lease_during_extract(**kwargs):
        res = orig_extract(**kwargs)
        # Simulate lease expiry + reclaim by worker-new while worker-stale was still extracting
        with SessionLocal() as db:
            j = db.get(ProcessingJob, jid)
            j.lease_owner = "worker-new"
            j.lease_until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=120)
            db.commit()
        return res

    monkeypatch.setattr(ext_router, "extract_document", steal_lease_during_extract)
    process_job(jid, "worker-stale")

    # Stale worker MUST NOT have written pages, chunks, or flipped status
    with SessionLocal() as db:
        j = db.get(ProcessingJob, jid)
        d = db.get(Document, doc_id)
        pg_cnt = db.scalar(select(func.count(DocumentPage.id)).where(DocumentPage.document_id == doc_id))
        ch_cnt = db.scalar(select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == doc_id))
        assert j.status == "running"
        assert j.lease_owner == "worker-new"
        assert d.status == "processing"
        assert pg_cnt == 0
        assert ch_cnt == 0

    # Stale worker also cannot mark the reclaimed job failed or requeued
    assert schedule_retry(jid, "extraction", "STALE", "stale err", worker_id="worker-stale") is False
    fail_permanent(jid, "extraction", "STALE", "stale err", worker_id="worker-stale")
    with SessionLocal() as db:
        j = db.get(ProcessingJob, jid)
        assert j.status == "running"
        assert j.lease_owner == "worker-new"


def test_deleted_document_mid_job_exits_cleanly(client, extra_fixtures_dir, monkeypatch):
    """Deleting a document while a worker is extracting it must abort cleanly without retrying."""
    from app.extraction import router as ext_router
    from app.worker.pipeline import process_job

    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    doc_id = upload_fixture(client, tok, juniper_id, f).json()["results"][0]["document_id"]

    jid = claim_next_job("worker-1")
    assert jid is not None
    orig_extract = ext_router.extract_document

    def delete_during_extract(**kwargs):
        res = orig_extract(**kwargs)
        r_del = client.delete(f"/api/clients/{juniper_id}/documents/{doc_id}", headers=auth_headers(tok))
        assert r_del.status_code == 200
        return res

    monkeypatch.setattr(ext_router, "extract_document", delete_during_extract)
    process_job(jid, "worker-1")  # Must not raise

    with SessionLocal() as db:
        assert db.get(Document, doc_id) is None
        assert db.get(ProcessingJob, jid) is None


def test_breaker_open_delays_retry_and_final_attempt_degrades_vision_to_ocr_fallback(client):
    """During a Gemini circuit-breaker outage:
    1. Early attempts schedule next_run_at past the breaker cooldown (not burning retries in 2s/6s).
    2. Final attempt degrades Vision OCR cleanly to ocr_fallback with a degraded_ocr_fallback warning."""
    import io
    from PIL import Image
    from app.llm import breaker
    from app.worker.__main__ import run_once

    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")

    buf = io.BytesIO()
    Image.new("RGB", (120, 60), color=(255, 255, 255)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    up = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(tok),
        files=[("files", ("scan_outage.png", png_bytes, "image/png"))],
    )
    assert up.status_code == 202
    doc_id = up.json()["results"][0]["document_id"]
    job_id = up.json()["results"][0]["job_id"]

    s = get_settings()
    orig_key = s.gemini_api_key
    orig_cool = s.breaker_cooldown_s
    try:
        s.gemini_api_key = "test-key-for-breaker-simulation"
        s.breaker_cooldown_s = 60
        breaker.reset()
        for _ in range(s.breaker_failure_threshold):
            breaker.record_failure("simulated 503 outage")
        assert breaker.state == "open"

        # Attempt 1: hits open breaker -> requeued with delay >= cooldown (~60s), NOT 2s!
        assert run_once("w1") is True
        with SessionLocal() as db:
            j = db.get(ProcessingJob, job_id)
            assert j.status == "queued"
            assert j.attempts == 1
            delta_s = (j.next_run_at - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
            assert delta_s >= 45, f"Expected retry delay >= 45s while breaker is open, got {delta_s:.1f}s"
            j.next_run_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
            db.commit()

        # Attempt 2: still open -> requeued again
        assert run_once("w2") is True
        with SessionLocal() as db:
            j = db.get(ProcessingJob, job_id)
            assert j.status == "queued"
            assert j.attempts == 2
            j.next_run_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
            db.commit()

        # Attempt 3 (final attempt): degrades Vision OCR to ocr_fallback + warning -> Ready!
        assert run_once("w3") is True
        detail = client.get(f"/api/clients/{juniper_id}/documents/{doc_id}", headers=auth_headers(tok)).json()
        assert detail["status"] == "ready"
        assert detail["pages"][0]["route"] == "ocr_fallback"
        assert any(w["type"] == "degraded_ocr_fallback" for w in detail["warnings"])
    finally:
        s.gemini_api_key = orig_key
        s.breaker_cooldown_s = orig_cool
        breaker.reset()
