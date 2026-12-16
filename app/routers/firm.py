"""Firm administration: client workspaces, members, memberships, and live operational telemetry."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..llm import breaker
from ..models import ClientMembership, ClientWorkspace, Document, ProcessingJob, QueryLog, User
from ..security import hash_password
from ..tenancy import AuthContext, require_auth, require_firm_admin
from .auth import _serialize_clients

router = APIRouter(prefix="/api", tags=["firm"])

VALID_MEMBER_ROLES = {"admin", "accountant", "client_user"}


class CreateClientRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=160)


class CreateMemberRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=160)
    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(..., pattern="^(admin|accountant|client_user)$")
    client_ids: list[str] = Field(default_factory=list)


class UpdateMembershipsRequest(BaseModel):
    client_ids: list[str] = Field(default_factory=list)


@router.get("/clients")
def list_clients(auth: AuthContext = Depends(require_auth), db: Session = Depends(get_db)):
    return {"clients": _serialize_clients(db, auth)}


@router.post("/clients", status_code=status.HTTP_201_CREATED)
def create_client(
    body: CreateClientRequest,
    auth: AuthContext = Depends(require_firm_admin),
    db: Session = Depends(get_db),
):
    name = body.name.strip()
    dup = db.scalar(
        select(ClientWorkspace).where(
            ClientWorkspace.firm_id == auth.firm.id,
            ClientWorkspace.name == name,
        )
    )
    if dup:
        raise HTTPException(status_code=409, detail="A client workspace with that name already exists in your firm")
    client = ClientWorkspace(firm_id=auth.firm.id, name=name)
    db.add(client)
    db.commit()
    db.refresh(client)
    return {
        "id": client.id,
        "name": client.name,
        "firm_id": client.firm_id,
        "index_version": client.index_version,
        "counts": {"total": 0, "ready": 0, "processing": 0, "failed": 0, "queued": 0},
        "max_documents": get_settings().max_docs_per_client,
    }


@router.get("/firm/members")
def list_members(auth: AuthContext = Depends(require_firm_admin), db: Session = Depends(get_db)):
    users = list(
        db.scalars(select(User).where(User.firm_id == auth.firm.id).order_by(User.created_at.asc())).all()
    )
    memberships = list(
        db.scalars(select(ClientMembership).where(ClientMembership.firm_id == auth.firm.id)).all()
    )
    by_user: dict[str, list[str]] = {}
    for m in memberships:
        by_user.setdefault(m.user_id, []).append(m.client_id)

    return {
        "members": [
            {
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role": u.role,
                "client_ids": by_user.get(u.id, []),
            }
            for u in users
        ]
    }


@router.post("/firm/members", status_code=status.HTTP_201_CREATED)
def create_member(
    body: CreateMemberRequest,
    auth: AuthContext = Depends(require_firm_admin),
    db: Session = Depends(get_db),
):
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=422, detail="Enter a valid email address")
    if body.role not in VALID_MEMBER_ROLES:
        raise HTTPException(status_code=422, detail="Invalid role")
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status_code=409, detail="Email is already registered")

    valid_client_ids = _validate_firm_client_ids(db, auth.firm.id, body.client_ids)
    if body.role == "client_user" and len(valid_client_ids) > 1:
        raise HTTPException(
            status_code=422,
            detail="A client_user may only be assigned to a single client workspace",
        )

    user = User(
        firm_id=auth.firm.id,
        email=email,
        full_name=body.full_name.strip(),
        password_hash=hash_password(body.password),
        role=body.role,
    )
    db.add(user)
    db.flush()
    for cid in valid_client_ids:
        db.add(ClientMembership(firm_id=auth.firm.id, client_id=cid, user_id=user.id))
    db.commit()

    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "client_ids": valid_client_ids,
    }


@router.put("/firm/members/{user_id}/clients")
def update_member_clients(
    user_id: str,
    body: UpdateMembershipsRequest,
    auth: AuthContext = Depends(require_firm_admin),
    db: Session = Depends(get_db),
):
    target = db.get(User, user_id)
    if not target or target.firm_id != auth.firm.id:
        raise HTTPException(status_code=403, detail="User does not belong to your firm")
    if target.role in {"owner", "admin"}:
        raise HTTPException(status_code=400, detail="Owners and admins automatically have firm-wide client access")

    valid_client_ids = _validate_firm_client_ids(db, auth.firm.id, body.client_ids)
    if target.role == "client_user" and len(valid_client_ids) > 1:
        raise HTTPException(status_code=422, detail="A client_user may only be assigned to one client workspace")

    db.execute(
        delete(ClientMembership).where(
            ClientMembership.firm_id == auth.firm.id,
            ClientMembership.user_id == target.id,
        )
    )
    for cid in valid_client_ids:
        db.add(ClientMembership(firm_id=auth.firm.id, client_id=cid, user_id=target.id))
    db.commit()
    return {"user_id": target.id, "client_ids": valid_client_ids}


def _validate_firm_client_ids(db: Session, firm_id: str, client_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(client_ids))
    if not unique:
        return []
    found = set(
        db.scalars(
            select(ClientWorkspace.id).where(
                ClientWorkspace.firm_id == firm_id,
                ClientWorkspace.id.in_(unique),
            )
        ).all()
    )
    if len(found) != len(unique):
        raise HTTPException(status_code=403, detail="One or more client workspaces do not belong to your firm")
    return unique


@router.get("/ops")
def ops_telemetry(auth: AuthContext = Depends(require_firm_admin), db: Session = Depends(get_db)):
    """Live backlog, query-latency, cache, and LLM circuit-breaker signals for the active firm."""
    from ..retrieval.cache import retrieval_cache

    s = get_settings()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    firm_id = auth.firm.id

    job_rows = db.execute(
        select(ProcessingJob.status, func.count(ProcessingJob.id))
        .where(ProcessingJob.firm_id == firm_id)
        .group_by(ProcessingJob.status)
    ).all()
    job_counts = {st: cnt for st, cnt in job_rows}

    oldest_queued = db.scalar(
        select(func.min(ProcessingJob.created_at)).where(
            ProcessingJob.firm_id == firm_id,
            ProcessingJob.status == "queued",
        )
    )
    oldest_queued_age_s = int((now_utc - oldest_queued).total_seconds()) if oldest_queued else 0

    failed_by_stage = dict(
        db.execute(
            select(Document.failed_stage, func.count(Document.id))
            .where(Document.firm_id == firm_id, Document.status == "failed")
            .group_by(Document.failed_stage)
        ).all()
    )

    cutoff = now_utc - timedelta(hours=24)
    qlogs = list(
        db.scalars(
            select(QueryLog)
            .where(QueryLog.firm_id == firm_id, QueryLog.created_at >= cutoff)
            .order_by(QueryLog.created_at.desc())
            .limit(500)
        ).all()
    )
    latencies = sorted(q.elapsed_ms for q in qlogs)
    hits = sum(1 for q in qlogs if q.cache_status == "HIT")

    def pct(vals: list[int], p: float) -> int:
        if not vals:
            return 0
        idx = min(len(vals) - 1, int(round((len(vals) - 1) * p)))
        return vals[idx]

    return {
        "firm_id": firm_id,
        "firm_name": auth.firm.name,
        "queue": {
            "queued": job_counts.get("queued", 0),
            "running": job_counts.get("running", 0),
            "done": job_counts.get("done", 0),
            "failed": job_counts.get("failed", 0),
            "oldest_queued_age_s": oldest_queued_age_s,
            "failed_by_stage": {str(k or "unknown"): v for k, v in failed_by_stage.items()},
            "per_firm_concurrency_cap": s.max_active_jobs_per_firm,
            "global_worker_slots": s.worker_slots,
        },
        "queries_24h": {
            "count": len(qlogs),
            "p50_ms": pct(latencies, 0.50),
            "p95_ms": pct(latencies, 0.95),
            "cache_hit_rate": round(hits / len(qlogs), 3) if qlogs else 0.0,
        },
        "cache": retrieval_cache.stats(),
        "llm": {
            "enabled": s.llm_enabled,
            "vision_model": s.vision_model,
            "chat_model": s.chat_model,
            "embed_model": s.embed_model,
            "breaker": breaker.snapshot(),
        },
        "limits": {
            "max_file_mb": round(s.max_file_bytes / (1024 * 1024), 1),
            "max_pdf_pages": s.max_pdf_pages,
            "max_docs_per_client": s.max_docs_per_client,
        },
    }
