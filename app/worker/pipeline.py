"""Idempotent two-stage document processing pipeline:
Stage 1 (extraction): Parse PDF/image -> pages, tables, structured invoice/doc data, reconciliation warnings.
Stage 2 (indexing): Build chunks + party graph + embeddings -> atomic replace + status=ready + index_version += 1.

Heavy compute and Gemini API calls always run OUTSIDE any DB transaction."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select, text, update

from ..config import get_settings
from ..db import is_postgres, session_scope
from ..llm import LLMUnavailableError, TransientLLMError, breaker, embed_texts, pack_embedding
from ..models import (
    ClientWorkspace,
    Document,
    DocumentBlob,
    DocumentChunk,
    DocumentPage,
    DocumentParty,
    ProcessingJob,
)
from .queue import _append_history, fail_permanent, renew_lease, schedule_retry

log = logging.getLogger("practice_desk.pipeline")


class PermanentExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TransientPipelineError(RuntimeError):
    def __init__(self, code: str, message: str, retry_after_s: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


class LeaseLostError(RuntimeError):
    """Raised when a worker discovers at commit time that its lease was lost or the document was deleted."""


def _assert_lease_and_doc(db, job_id: str, doc_id: str, worker_id: str) -> tuple[ProcessingJob, Document]:
    """Fence stage commits: lock job row (FOR UPDATE on Postgres) and verify this worker still
    owns the active running lease AND the document still exists."""
    stmt = select(ProcessingJob).where(ProcessingJob.id == job_id)
    if is_postgres():
        stmt = stmt.with_for_update()
    job = db.scalar(stmt)
    if not job or job.status != "running" or job.lease_owner != worker_id:
        raise LeaseLostError(
            f"Worker {worker_id} lost lease on job {job_id} "
            f"(status={job.status if job else None}, owner={job.lease_owner if job else None})"
        )
    doc = db.get(Document, doc_id)
    if not doc:
        raise LeaseLostError(f"Document {doc_id} was deleted while job {job_id} was running")
    return job, doc


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def process_job(job_id: str, worker_id: str) -> None:
    """Execute one claimed job with background lease heartbeats."""
    stop_hb = threading.Event()
    hb_interval = max(5, get_settings().heartbeat_seconds)

    def _heartbeat() -> None:
        while not stop_hb.wait(hb_interval):
            try:
                if not renew_lease(job_id, worker_id):
                    log.warning("heartbeat_lease_lost job_id=%s worker=%s", job_id, worker_id)
                    break
            except Exception as exc:
                log.warning("heartbeat_failed job_id=%s err=%s", job_id, exc)

    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
    hb_thread.start()

    current_stage = "extraction"
    try:
        with session_scope() as db:
            job = db.get(ProcessingJob, job_id)
            if not job or job.status != "running" or job.lease_owner != worker_id:
                return
            doc = db.get(Document, job.document_id)
            blob = db.get(DocumentBlob, job.document_id)
            if not doc:
                log.info("job_aborted_doc_deleted job_id=%s doc_id=%s", job_id, job.document_id)
                return
            if not blob:
                fail_permanent(
                    job_id, job.stage, "MISSING_BLOB", "Document record or raw bytes missing", worker_id=worker_id
                )
                return
            current_stage = job.stage
            job_meta = {
                "job_id": job.id,
                "worker_id": worker_id,
                "document_id": doc.id,
                "firm_id": doc.firm_id,
                "client_id": doc.client_id,
                "filename": doc.filename,
                "content_type": doc.content_type,
                "attempts": job.attempts,
                "max_attempts": job.max_attempts,
                "fault_inject": job.fault_inject,
                "raw_bytes": bytes(blob.data),
            }

        if current_stage == "extraction":
            _run_extraction_stage(job_meta)
            current_stage = "indexing"

        if current_stage == "indexing":
            _run_indexing_stage(job_meta)

    except LeaseLostError as exc:
        log.warning("worker_fenced_abort job_id=%s worker=%s stage=%s reason=%s", job_id, worker_id, current_stage, exc)
    except PermanentExtractionError as exc:
        fail_permanent(job_id, current_stage, exc.code, exc.message, worker_id=worker_id)
    except TransientPipelineError as exc:
        schedule_retry(
            job_id,
            current_stage,
            exc.code,
            exc.message,
            worker_id=worker_id,
            min_delay_s=exc.retry_after_s,
        )
    except TransientLLMError as exc:
        delay_floor = max(exc.retry_after_s or 0, breaker.cooldown_remaining_s())
        schedule_retry(
            job_id,
            current_stage,
            "LLM_TRANSIENT",
            str(exc),
            worker_id=worker_id,
            min_delay_s=delay_floor,
        )
    except Exception as exc:
        log.exception("unexpected_pipeline_error job_id=%s stage=%s", job_id, current_stage)
        schedule_retry(job_id, current_stage, "UNEXPECTED_ERROR", str(exc), worker_id=worker_id)
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2)


def _run_extraction_stage(meta: dict) -> None:
    from ..extraction.router import extract_document

    s = get_settings()
    t0 = time.monotonic()

    if s.allow_fault_injection and meta["fault_inject"] == "extraction" and meta["attempts"] == 1:
        raise TransientPipelineError(
            "SIMULATED_TRANSIENT",
            "Simulated transient failure during extraction (attempt 1); safe retry scheduled",
        )

    result = extract_document(
        raw_bytes=meta["raw_bytes"],
        filename=meta["filename"],
        content_type=meta["content_type"],
        document_id=meta["document_id"],
        allow_ocr_fallback=(meta["attempts"] >= meta["max_attempts"]),
    )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    proc_meta = dict(result.get("processing_meta") or {})
    proc_meta["extraction_ms"] = elapsed_ms

    # Idempotent fenced write transaction: verify lease & doc existence before mutating anything.
    with session_scope() as db:
        job, doc = _assert_lease_and_doc(db, meta["job_id"], meta["document_id"], meta["worker_id"])
        db.execute(delete(DocumentPage).where(DocumentPage.document_id == meta["document_id"]))
        for p in result["pages"]:
            db.add(
                DocumentPage(
                    document_id=meta["document_id"],
                    firm_id=meta["firm_id"],
                    client_id=meta["client_id"],
                    page_number=p["page_number"],
                    route=p["route"],
                    rotation_applied=p.get("rotation_applied", 0),
                    width=float(p.get("width", 1000.0)),
                    height=float(p.get("height", 1414.0)),
                    text=p.get("text", ""),
                    lines=p.get("lines", []),
                    tables=p.get("tables", []),
                    flagged_regions=p.get("flagged_regions", []),
                )
            )
        doc.page_count = len(result["pages"])
        doc.doc_type = result.get("doc_type", "other")
        doc.extraction = result.get("extraction")
        doc.warnings = result.get("warnings", [])
        doc.processing_meta = proc_meta
        doc.stage = "indexing"
        job.stage = "indexing"
        job.updated_at = _now()
        _append_history(job, "extraction_complete", f"{len(result['pages'])} pages in {elapsed_ms}ms")


def _run_indexing_stage(meta: dict) -> None:
    from ..retrieval.chunker import build_chunks_and_parties

    s = get_settings()
    t0 = time.monotonic()

    if s.allow_fault_injection and meta["fault_inject"] == "indexing" and meta["attempts"] == 1:
        raise TransientPipelineError(
            "SIMULATED_TRANSIENT",
            "Simulated transient failure during indexing (attempt 1); safe retry scheduled",
        )

    # Read extracted pages outside the write transaction.
    with session_scope() as db:
        doc = db.get(Document, meta["document_id"])
        pages = list(
            db.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == meta["document_id"])
                .order_by(DocumentPage.page_number.asc())
            ).all()
        )
        if not doc:
            raise LeaseLostError(f"Document {meta['document_id']} was deleted before indexing")
        if not pages:
            raise PermanentExtractionError("NO_PAGES", "No extracted pages available to index")
        doc_snapshot = {
            "id": doc.id,
            "filename": doc.filename,
            "doc_type": doc.doc_type,
            "extraction": doc.extraction or {},
            "warnings": doc.warnings or [],
            "processing_meta": dict(doc.processing_meta or {}),
        }
        page_dicts = [
            {
                "page_number": p.page_number,
                "route": p.route,
                "text": p.text,
                "lines": p.lines or [],
                "tables": p.tables or [],
                "flagged_regions": p.flagged_regions or [],
            }
            for p in pages
        ]

    chunks_data, parties_data = build_chunks_and_parties(doc_snapshot, page_dicts)

    # Compute dense embeddings outside DB transaction; degrade to lexical-only if API unavailable.
    embed_mode = "lexical_only"
    vectors: list = [None] * len(chunks_data)
    if s.llm_enabled and chunks_data:
        try:
            texts_to_embed = [
                ((c.get("section_title") or "") + "\n" + c["content"]).strip()
                for c in chunks_data
            ]
            vectors = embed_texts(texts_to_embed, task_type="RETRIEVAL_DOCUMENT")
            embed_mode = f"hybrid:{s.embed_model}"
        except LLMUnavailableError:
            embed_mode = "lexical_only"
        except TransientLLMError as exc:
            if meta["attempts"] < meta["max_attempts"]:
                raise
            log.warning("embed_degraded_on_final_attempt doc_id=%s err=%s", meta["document_id"], exc)
            embed_mode = "lexical_only_fallback"

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    proc_meta = doc_snapshot["processing_meta"]
    proc_meta["indexing_ms"] = elapsed_ms
    proc_meta["chunk_count"] = len(chunks_data)
    proc_meta["party_count"] = len(parties_data)
    proc_meta["embed_mode"] = embed_mode

    # Single atomic fenced transaction: verify lease & doc -> replace chunks + FTS5 + parties + status=ready + index_version += 1.
    with session_scope() as db:
        job, doc = _assert_lease_and_doc(db, meta["job_id"], meta["document_id"], meta["worker_id"])
        db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == meta["document_id"]))
        db.execute(delete(DocumentParty).where(DocumentParty.document_id == meta["document_id"]))
        if not is_postgres():
            db.execute(text("DELETE FROM chunks_fts WHERE document_id = :did"), {"did": meta["document_id"]})

        chunk_objs: list[DocumentChunk] = []
        for idx, c in enumerate(chunks_data):
            vec = vectors[idx] if idx < len(vectors) else None
            obj = DocumentChunk(
                document_id=meta["document_id"],
                firm_id=meta["firm_id"],
                client_id=meta["client_id"],
                page_number=c["page_number"],
                ordinal=idx,
                kind=c["kind"],
                section_title=c.get("section_title"),
                section_ref=c.get("section_ref"),
                parent_context=c.get("parent_context"),
                content=c["content"],
                bbox=c.get("bbox"),
                line_ids=c.get("line_ids"),
                refs=c.get("refs"),
                boilerplate=bool(c.get("boilerplate", False)),
                embedding=pack_embedding(vec),
            )
            db.add(obj)
            chunk_objs.append(obj)
        db.flush()

        if not is_postgres():
            for obj in chunk_objs:
                db.execute(
                    text(
                        "INSERT INTO chunks_fts (chunk_id, firm_id, client_id, document_id, section_title, content) "
                        "VALUES (:cid, :fid, :clid, :did, :st, :content)"
                    ),
                    {
                        "cid": obj.id,
                        "fid": obj.firm_id,
                        "clid": obj.client_id,
                        "did": obj.document_id,
                        "st": obj.section_title or "",
                        "content": obj.content,
                    },
                )

        for pt in parties_data:
            db.add(
                DocumentParty(
                    document_id=meta["document_id"],
                    firm_id=meta["firm_id"],
                    client_id=meta["client_id"],
                    role=pt["role"],
                    legal_name=pt.get("legal_name"),
                    gstin=pt.get("gstin"),
                    gstin_valid_format=pt.get("gstin_valid_format"),
                    page_number=pt.get("page_number"),
                    bbox=pt.get("bbox"),
                    anchor=pt.get("anchor"),
                )
            )

        now = _now()
        doc.status = "ready"
        doc.stage = "ready"
        doc.failed_stage = None
        doc.error_code = None
        doc.error_message = None
        doc.processing_meta = proc_meta
        doc.ready_at = now

        # Atomic workspace index_version increment -> invalidates any stale retrieval cache keys.
        db.execute(
            update(ClientWorkspace)
            .where(ClientWorkspace.id == meta["client_id"], ClientWorkspace.firm_id == meta["firm_id"])
            .values(index_version=ClientWorkspace.index_version + 1)
        )

        job.status = "done"
        job.lease_owner = None
        job.lease_until = None
        job.last_error = None
        job.updated_at = now
        _append_history(job, "ready", f"{len(chunk_objs)} chunks, {len(parties_data)} parties ({embed_mode})")

    log.info(
        "document_ready doc_id=%s chunks=%s parties=%s mode=%s ms=%s",
        meta["document_id"], len(chunks_data), len(parties_data), embed_mode, elapsed_ms,
    )
