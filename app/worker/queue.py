"""Durable DB-backed job queue with fair per-firm claiming, leases, heartbeats,
and crash recovery. Works on PostgreSQL (FOR UPDATE SKIP LOCKED) and SQLite."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import is_postgres, session_scope
from ..models import Document, ProcessingJob

log = logging.getLogger("practice_desk.queue")

# Serialises claim transactions on SQLite when multiple local worker threads run in one process.
_sqlite_claim_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _append_history(job: ProcessingJob, event: str, detail: str | None = None) -> None:
    hist = list(job.history or [])
    entry = {"at": _now().isoformat() + "Z", "event": event, "attempt": job.attempts, "stage": job.stage}
    if detail:
        entry["detail"] = detail[:240]
    hist.append(entry)
    job.history = hist[-30:]


def recover_stale_leases(db: Session | None = None) -> int:
    """Requeue jobs whose worker died and let the lease expire.
    If attempts already hit max_attempts, fail cleanly so crash loops cannot spin forever."""
    if db is None:
        with session_scope() as s:
            return recover_stale_leases(s)

    now = _now()
    stale = list(
        db.scalars(
            select(ProcessingJob).where(
                ProcessingJob.status == "running",
                ProcessingJob.lease_until < now,
            )
        ).all()
    )
    recovered = 0
    for job in stale:
        doc = db.get(Document, job.document_id)
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.lease_owner = None
            job.lease_until = None
            job.last_error = "Worker lease expired after max attempts"
            job.updated_at = now
            _append_history(job, "lease_expired_failed", job.last_error)
            if doc:
                doc.status = "failed"
                doc.stage = "failed"
                doc.failed_stage = job.stage
                doc.error_code = "LEASE_EXPIRED"
                doc.error_message = job.last_error
        else:
            job.status = "queued"
            job.lease_owner = None
            job.lease_until = None
            job.next_run_at = now
            job.updated_at = now
            _append_history(job, "lease_recovered", "Requeued after expired worker lease")
            if doc and doc.status != "ready":
                doc.status = "queued"
                doc.stage = "queued"
        recovered += 1
        log.warning("recovered_stale_job job_id=%s doc_id=%s attempts=%s", job.id, job.document_id, job.attempts)
    if recovered:
        db.flush()
    return recovered


def _pick_fair_firm_order(db: Session, now: datetime, per_firm_cap: int) -> list[str]:
    """Return firm_ids with due queued jobs, sorted by fewest currently running jobs first,
    then oldest queued job. Firms at or above `per_firm_cap` are skipped."""
    running_rows = db.execute(
        select(ProcessingJob.firm_id, func.count(ProcessingJob.id))
        .where(ProcessingJob.status == "running", ProcessingJob.lease_until >= now)
        .group_by(ProcessingJob.firm_id)
    ).all()
    running_by_firm = {fid: cnt for fid, cnt in running_rows}

    queued_rows = db.execute(
        select(ProcessingJob.firm_id, func.min(ProcessingJob.created_at))
        .where(ProcessingJob.status == "queued", ProcessingJob.next_run_at <= now)
        .group_by(ProcessingJob.firm_id)
    ).all()

    eligible: list[tuple[int, datetime, str]] = []
    for fid, oldest_at in queued_rows:
        active = running_by_firm.get(fid, 0)
        if active < per_firm_cap:
            eligible.append((active, oldest_at, fid))
    eligible.sort(key=lambda x: (x[0], x[1]))
    return [fid for _, _, fid in eligible]


def claim_next_job(worker_id: str) -> str | None:
    """Atomically claim one due job respecting per-firm fairness caps. Returns job_id or None."""
    s = get_settings()
    now = _now()
    lease_until = now + timedelta(seconds=s.lease_seconds)

    if is_postgres():
        with session_scope() as db:
            firm_order = _pick_fair_firm_order(db, now, s.max_active_jobs_per_firm)
            for fid in firm_order:
                row = db.execute(
                    text(
                        "SELECT id FROM processing_jobs "
                        "WHERE firm_id = :fid AND status = 'queued' AND next_run_at <= :now "
                        "ORDER BY created_at ASC "
                        "FOR UPDATE SKIP LOCKED LIMIT 1"
                    ),
                    {"fid": fid, "now": now},
                ).first()
                if not row:
                    continue
                job = db.get(ProcessingJob, row[0])
                if not job:
                    continue
                _mark_claimed(db, job, worker_id, now, lease_until)
                return job.id
        return None

    with _sqlite_claim_lock:
        with session_scope() as db:
            firm_order = _pick_fair_firm_order(db, now, s.max_active_jobs_per_firm)
            for fid in firm_order:
                candidate = db.scalar(
                    select(ProcessingJob)
                    .where(
                        ProcessingJob.firm_id == fid,
                        ProcessingJob.status == "queued",
                        ProcessingJob.next_run_at <= now,
                    )
                    .order_by(ProcessingJob.created_at.asc())
                    .limit(1)
                )
                if not candidate:
                    continue
                res = db.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == candidate.id, ProcessingJob.status == "queued")
                    .values(
                        status="running",
                        lease_owner=worker_id,
                        lease_until=lease_until,
                        attempts=candidate.attempts + 1,
                        updated_at=now,
                    )
                )
                if res.rowcount != 1:
                    continue
                db.refresh(candidate)
                _append_history(candidate, "claimed", f"worker={worker_id}")
                doc = db.get(Document, candidate.document_id)
                if doc:
                    doc.status = "processing"
                    doc.stage = "extracting" if candidate.stage == "extraction" else "indexing"
                    doc.error_code = None
                    doc.error_message = None
                return candidate.id
    return None


def _mark_claimed(db: Session, job: ProcessingJob, worker_id: str, now: datetime, lease_until: datetime) -> None:
    job.status = "running"
    job.lease_owner = worker_id
    job.lease_until = lease_until
    job.attempts += 1
    job.updated_at = now
    _append_history(job, "claimed", f"worker={worker_id}")
    doc = db.get(Document, job.document_id)
    if doc:
        doc.status = "processing"
        doc.stage = "extracting" if job.stage == "extraction" else "indexing"
        doc.error_code = None
        doc.error_message = None


def renew_lease(job_id: str, worker_id: str) -> None:
    s = get_settings()
    now = _now()
    lease_until = now + timedelta(seconds=s.lease_seconds)
    with session_scope() as db:
        db.execute(
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                ProcessingJob.status == "running",
                ProcessingJob.lease_owner == worker_id,
            )
            .values(lease_until=lease_until, updated_at=now)
        )


def schedule_retry(job_id: str, stage: str, error_code: str, error_message: str) -> bool:
    """Schedule a bounded retry if attempts remain; otherwise mark permanently failed.
    Returns True if requeued, False if exhausted and marked failed."""
    s = get_settings()
    now = _now()
    with session_scope() as db:
        job = db.get(ProcessingJob, job_id)
        if not job:
            return False
        doc = db.get(Document, job.document_id)
        job.stage = stage
        job.lease_owner = None
        job.lease_until = None
        job.last_error = f"{error_code}: {error_message}"[:500]
        job.updated_at = now

        if job.attempts < job.max_attempts:
            schedule = s.backoff_schedule
            delay = schedule[min(job.attempts - 1, len(schedule) - 1)] if schedule else 3
            job.status = "queued"
            job.next_run_at = now + timedelta(seconds=delay)
            _append_history(job, "retry_scheduled", f"in {delay}s ({error_code}: {error_message})")
            if doc:
                doc.status = "queued"
                doc.stage = "queued"
                doc.failed_stage = None
                doc.error_code = error_code
                doc.error_message = f"Transient error (retry {job.attempts}/{job.max_attempts} in {delay}s): {error_message}"[:400]
            log.warning(
                "job_retry_scheduled job_id=%s stage=%s attempt=%s/%s delay=%ss",
                job.id, stage, job.attempts, job.max_attempts, delay,
            )
            return True

        job.status = "failed"
        _append_history(job, "failed_exhausted", f"{error_code}: {error_message}")
        if doc:
            doc.status = "failed"
            doc.stage = "failed"
            doc.failed_stage = stage
            doc.error_code = error_code
            doc.error_message = error_message[:500]
        log.error("job_failed_exhausted job_id=%s stage=%s err=%s", job.id, stage, error_code)
        return False


def fail_permanent(job_id: str, stage: str, error_code: str, error_message: str) -> None:
    now = _now()
    with session_scope() as db:
        job = db.get(ProcessingJob, job_id)
        if not job:
            return
        doc = db.get(Document, job.document_id)
        job.status = "failed"
        job.stage = stage
        job.lease_owner = None
        job.lease_until = None
        job.last_error = f"{error_code}: {error_message}"[:500]
        job.updated_at = now
        _append_history(job, "failed_permanent", f"{error_code}: {error_message}")
        if doc:
            doc.status = "failed"
            doc.stage = "failed"
            doc.failed_stage = stage
            doc.error_code = error_code
            doc.error_message = error_message[:500]
        log.error("job_failed_permanent job_id=%s stage=%s err=%s", job.id, stage, error_code)
