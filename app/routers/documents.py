"""Document batch upload (202 Accepted + exact-bytes dedupe), status tracking,
extraction inspector, JSON export, auth-gated page image rendering, retry, and delete."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db, is_postgres
from ..models import (
    ClientWorkspace,
    Document,
    DocumentBlob,
    DocumentPage,
    DocumentParty,
    ProcessingJob,
)
from ..security import rate_limiter
from ..storage import render_page_png
from ..tenancy import ClientScope, require_client_access

router = APIRouter(prefix="/api/clients/{client_id}/documents", tags=["documents"])


def _sniff_content_type(raw: bytes, filename: str) -> str | None:
    """Validate file type strictly by magic bytes (never trusting only the extension)."""
    if len(raw) >= 5 and raw[:5] == b"%PDF-":
        return "application/pdf"
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _latest_job(db: Session, doc_id: str) -> ProcessingJob | None:
    return db.scalar(
        select(ProcessingJob)
        .where(ProcessingJob.document_id == doc_id)
        .order_by(ProcessingJob.created_at.desc())
        .limit(1)
    )


def _serialize_doc_summary(doc: Document, job: ProcessingJob | None) -> dict:
    return {
        "id": doc.id,
        "client_id": doc.client_id,
        "firm_id": doc.firm_id,
        "filename": doc.filename,
        "content_type": doc.content_type,
        "byte_size": doc.byte_size,
        "sha256": doc.sha256,
        "page_count": doc.page_count,
        "doc_type": doc.doc_type,
        "status": doc.status,
        "stage": doc.stage,
        "failed_stage": doc.failed_stage,
        "error_code": doc.error_code,
        "error_message": doc.error_message,
        "warnings_count": len(doc.warnings or []),
        "processing_meta": doc.processing_meta or {},
        "created_at": doc.created_at.isoformat() + "Z" if doc.created_at else None,
        "ready_at": doc.ready_at.isoformat() + "Z" if doc.ready_at else None,
        "job": (
            {
                "id": job.id,
                "status": job.status,
                "stage": job.stage,
                "attempts": job.attempts,
                "max_attempts": job.max_attempts,
                "last_error": job.last_error,
                "history": job.history or [],
            }
            if job
            else None
        ),
    }


async def _read_bounded(upload: UploadFile, max_bytes: int, filename: str) -> bytes:
    """Read an uploaded file in chunks, rejecting oversized payloads before buffering the whole stream."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 1024 * 1024
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File '{filename}' exceeds the {max_bytes // (1024 * 1024)} MB limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _has_active_job(db: Session, doc_id: str) -> bool:
    return bool(
        db.scalar(
            select(func.count(ProcessingJob.id)).where(
                ProcessingJob.document_id == doc_id,
                ProcessingJob.status.in_(("queued", "running")),
            )
        )
    )


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(
    files: list[UploadFile] = File(...),
    simulate_transient_failure: str | None = Query(
        default=None,
        pattern="^(extraction|indexing)$",
        description="Optional demo/test fault injection: fails attempt 1 at the given stage so safe retry is verifiable.",
    ),
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    s = get_settings()
    rate_limiter.check(f"upload:{scope.firm_id}", limit=60, window_s=60)

    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one file")
    if len(files) > s.max_files_per_batch:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {s.max_files_per_batch} files per batch upload",
        )

    fault_val = simulate_transient_failure if s.allow_fault_injection else None

    # Pass 1: Validate every file in the batch before writing anything to the DB (atomic validation).
    validated: list[tuple[str, bytes, str, str]] = []
    for upload in files:
        filename = (upload.filename or "untitled").strip()[:260]
        raw = await _read_bounded(upload, s.max_file_bytes, filename)
        if not raw:
            raise HTTPException(status_code=400, detail=f"File '{filename}' is empty")
        sniffed = _sniff_content_type(raw, filename)
        if not sniffed:
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported file format for '{filename}'. Accepted magic bytes: PDF, PNG, JPEG.",
            )
        digest = hashlib.sha256(raw).hexdigest()
        validated.append((filename, raw, sniffed, digest))

    current_count = int(
        db.scalar(
            select(func.count(Document.id)).where(
                Document.firm_id == scope.firm_id,
                Document.client_id == scope.client_id,
            )
        )
        or 0
    )
    batch_digests = list({d for _, _, _, d in validated})
    existing_digests = set(
        db.scalars(
            select(Document.sha256).where(
                Document.firm_id == scope.firm_id,
                Document.client_id == scope.client_id,
                Document.sha256.in_(batch_digests),
            )
        ).all()
    )
    new_unique_count = len([d for d in batch_digests if d not in existing_digests])
    if current_count + new_unique_count > s.max_docs_per_client:
        raise HTTPException(
            status_code=400,
            detail=f"Workspace document limit reached ({s.max_docs_per_client} documents per client workspace)",
        )

    # Pass 2: Persist validated files and enqueue background jobs.
    results: list[dict] = []
    for filename, raw, sniffed, digest in validated:
        existing = db.scalar(
            select(Document).where(
                Document.firm_id == scope.firm_id,
                Document.client_id == scope.client_id,
                Document.sha256 == digest,
            )
        )

        if existing:
            if existing.status == "failed" and not _has_active_job(db, existing.id):
                # Re-uploading exact bytes of a previously failed document safely retries it without creating a duplicate row.
                existing.status = "queued"
                existing.stage = "queued"
                existing.failed_stage = None
                existing.error_code = None
                existing.error_message = None
                job = ProcessingJob(
                    document_id=existing.id,
                    firm_id=scope.firm_id,
                    client_id=scope.client_id,
                    status="queued",
                    stage="extraction",
                    max_attempts=s.job_max_attempts,
                    fault_inject=fault_val,
                    history=[{"at": _now().isoformat() + "Z", "event": "requeued_on_reupload", "attempt": 0, "stage": "extraction"}],
                )
                db.add(job)
                db.commit()
                results.append(
                    {
                        "document_id": existing.id,
                        "job_id": job.id,
                        "filename": existing.filename,
                        "status": existing.status,
                        "deduplicated": True,
                        "requeued_from_failed": True,
                    }
                )
                continue

            ljob = _latest_job(db, existing.id)
            results.append(
                {
                    "document_id": existing.id,
                    "job_id": ljob.id if ljob else None,
                    "filename": existing.filename,
                    "status": existing.status,
                    "deduplicated": True,
                    "requeued_from_failed": False,
                }
            )
            continue

        doc = Document(
            firm_id=scope.firm_id,
            client_id=scope.client_id,
            uploaded_by=scope.user.id,
            filename=filename,
            content_type=sniffed,
            byte_size=len(raw),
            sha256=digest,
            status="queued",
            stage="queued",
        )
        try:
            db.add(doc)
            db.flush()
            db.add(DocumentBlob(document_id=doc.id, data=raw))
            job = ProcessingJob(
                document_id=doc.id,
                firm_id=scope.firm_id,
                client_id=scope.client_id,
                status="queued",
                stage="extraction",
                max_attempts=s.job_max_attempts,
                fault_inject=fault_val,
                history=[{"at": _now().isoformat() + "Z", "event": "enqueued", "attempt": 0, "stage": "extraction"}],
            )
            db.add(job)
            db.commit()
            current_count += 1
            results.append(
                {
                    "document_id": doc.id,
                    "job_id": job.id,
                    "filename": doc.filename,
                    "status": "queued",
                    "deduplicated": False,
                    "requeued_from_failed": False,
                }
            )
        except IntegrityError:
            # Concurrent identical upload raced past the initial SELECT -> return the winning document cleanly.
            db.rollback()
            winner = db.scalar(
                select(Document).where(
                    Document.firm_id == scope.firm_id,
                    Document.client_id == scope.client_id,
                    Document.sha256 == digest,
                )
            )
            ljob = _latest_job(db, winner.id) if winner else None
            results.append(
                {
                    "document_id": winner.id if winner else None,
                    "job_id": ljob.id if ljob else None,
                    "filename": winner.filename if winner else filename,
                    "status": winner.status if winner else "queued",
                    "deduplicated": True,
                    "requeued_from_failed": False,
                }
            )

    return {
        "accepted": len(results),
        "results": results,
        "workspace_doc_count": current_count,
        "max_documents": s.max_docs_per_client,
    }


@router.get("")
def list_documents(scope: ClientScope = Depends(require_client_access), db: Session = Depends(get_db)):
    docs = list(
        db.scalars(
            select(Document)
            .where(Document.firm_id == scope.firm_id, Document.client_id == scope.client_id)
            .order_by(Document.created_at.desc())
        ).all()
    )
    items = [_serialize_doc_summary(d, _latest_job(db, d.id)) for d in docs]
    return {
        "client_id": scope.client_id,
        "client_name": scope.client.name,
        "index_version": scope.client.index_version,
        "max_documents": get_settings().max_docs_per_client,
        "documents": items,
    }


@router.get("/{doc_id}")
def get_document_detail(
    doc_id: str,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    doc = scope.get_document(db, doc_id)
    job = _latest_job(db, doc.id)
    pages = list(
        db.scalars(
            select(DocumentPage)
            .where(
                DocumentPage.document_id == doc.id,
                DocumentPage.firm_id == scope.firm_id,
                DocumentPage.client_id == scope.client_id,
            )
            .order_by(DocumentPage.page_number.asc())
        ).all()
    )
    parties = list(
        db.scalars(
            select(DocumentParty)
            .where(
                DocumentParty.document_id == doc.id,
                DocumentParty.firm_id == scope.firm_id,
                DocumentParty.client_id == scope.client_id,
            )
        ).all()
    )

    base = _serialize_doc_summary(doc, job)
    base.update(
        {
            "extraction": doc.extraction,
            "warnings": doc.warnings or [],
            "parties": [
                {
                    "role": p.role,
                    "legal_name": p.legal_name,
                    "gstin": p.gstin,
                    "gstin_valid_format": p.gstin_valid_format,
                    "page_number": p.page_number,
                    "bbox": p.bbox,
                    "anchor": p.anchor,
                }
                for p in parties
            ],
            "pages": [
                {
                    "page_number": pg.page_number,
                    "route": pg.route,
                    "rotation_applied": pg.rotation_applied,
                    "width": pg.width,
                    "height": pg.height,
                    "text": pg.text,
                    "lines": pg.lines or [],
                    "tables": pg.tables or [],
                    "flagged_regions": pg.flagged_regions or [],
                    "image_url": f"/api/clients/{scope.client_id}/documents/{doc.id}/pages/{pg.page_number}/image",
                }
                for pg in pages
            ],
        }
    )
    return base


@router.get("/{doc_id}/export")
def export_document_json(
    doc_id: str,
    download: bool = Query(default=False),
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    payload = get_document_detail(doc_id=doc_id, scope=scope, db=db)
    if not download:
        return payload
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in payload["filename"])
    return Response(
        content=json.dumps(payload, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.extraction.json"'},
    )


@router.get("/{doc_id}/pages/{page_number}/image")
def get_page_image(
    doc_id: str,
    page_number: int,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    """Server-side RBAC-protected page image. Works directly in <img src> via httpOnly cookie."""
    doc = scope.get_document(db, doc_id)
    blob = db.get(DocumentBlob, doc.id)
    if not blob:
        raise HTTPException(status_code=404, detail="Original file bytes not found")

    pg = db.scalar(
        select(DocumentPage).where(
            DocumentPage.document_id == doc.id,
            DocumentPage.firm_id == scope.firm_id,
            DocumentPage.client_id == scope.client_id,
            DocumentPage.page_number == page_number,
        )
    )
    rotation = pg.rotation_applied if pg else 0
    try:
        png = render_page_png(
            cache_id=doc.id,
            raw_bytes=bytes(blob.data),
            content_type=doc.content_type,
            page_number=page_number,
            rotation_applied=rotation,
        )
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Cannot render page image: {exc}")

    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.post("/{doc_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_document(
    doc_id: str,
    stage: str | None = Query(default=None, pattern="^(extraction|indexing)$"),
    simulate_transient_failure: str | None = Query(default=None, pattern="^(extraction|indexing)$"),
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    """Manually retry a failed document idempotently.
    Returns 409 Conflict if the document is Ready (to keep indexed docs searchable and cache consistent)
    or already has an active queued/running job."""
    s = get_settings()
    doc = scope.get_document(db, doc_id)

    if _has_active_job(db, doc.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document already has an active queued or running processing job",
        )
    if doc.status == "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is already Ready and searchable; retry is only allowed for Failed documents",
        )
    if doc.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Document in status '{doc.status}' cannot be retried",
        )

    start_stage = stage or doc.failed_stage or "extraction"
    if start_stage == "indexing":
        # Verify pages exist before resuming at indexing; otherwise start from extraction.
        has_pages = db.scalar(
            select(func.count(DocumentPage.id)).where(
                DocumentPage.document_id == doc.id,
                DocumentPage.firm_id == scope.firm_id,
                DocumentPage.client_id == scope.client_id,
            )
        )
        if not has_pages:
            start_stage = "extraction"

    doc.status = "queued"
    doc.stage = "queued"
    doc.failed_stage = None
    doc.error_code = None
    doc.error_message = None

    fault_val = simulate_transient_failure if s.allow_fault_injection else None
    job = ProcessingJob(
        document_id=doc.id,
        firm_id=scope.firm_id,
        client_id=scope.client_id,
        status="queued",
        stage=start_stage,
        max_attempts=s.job_max_attempts,
        fault_inject=fault_val,
        history=[{"at": _now().isoformat() + "Z", "event": "manual_retry", "attempt": 0, "stage": start_stage}],
    )
    db.add(job)
    db.commit()
    return {"document_id": doc.id, "job_id": job.id, "status": "queued", "start_stage": start_stage}


@router.delete("/{doc_id}", status_code=status.HTTP_200_OK)
def delete_document(
    doc_id: str,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    if scope.user.role == "client_user":
        raise HTTPException(status_code=403, detail="Client users cannot delete workspace documents")
    doc = scope.get_document(db, doc_id)
    was_ready = doc.status == "ready"
    if not is_postgres():
        db.execute(text("DELETE FROM chunks_fts WHERE document_id = :did"), {"did": doc.id})
    db.delete(doc)
    if was_ready:
        db.execute(
            update(ClientWorkspace)
            .where(ClientWorkspace.id == scope.client_id, ClientWorkspace.firm_id == scope.firm_id)
            .values(index_version=ClientWorkspace.index_version + 1)
        )
    db.commit()
    return {"deleted": True, "document_id": doc_id}
