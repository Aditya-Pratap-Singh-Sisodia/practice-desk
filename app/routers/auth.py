"""Authentication & self-serve firm signup routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import ClientWorkspace, Document, Firm, User
from ..security import (
    clear_session_cookies,
    create_access_token,
    hash_password,
    rate_limiter,
    set_session_cookies,
    verify_password,
)
from ..seed import DEMO_SPEC
from ..tenancy import AuthContext, list_accessible_clients, require_auth

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SignupRequest(BaseModel):
    firm_name: str = Field(..., min_length=2, max_length=160)
    full_name: str = Field(..., min_length=2, max_length=160)
    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=8, max_length=128)
    initial_client_name: str | None = Field(default=None, max_length=160)


class LoginRequest(BaseModel):
    email: str
    password: str


def _serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "firm_id": user.firm_id,
    }


def _serialize_clients(db: Session, auth: AuthContext) -> list[dict]:
    clients = list_accessible_clients(db, auth)
    if not clients:
        return []
    ids = [c.id for c in clients]
    rows = db.execute(
        select(Document.client_id, Document.status, func.count(Document.id))
        .where(Document.firm_id == auth.firm.id, Document.client_id.in_(ids))
        .group_by(Document.client_id, Document.status)
    ).all()
    counts: dict[str, dict[str, int]] = {cid: {"total": 0, "ready": 0, "processing": 0, "failed": 0, "queued": 0} for cid in ids}
    for cid, st, cnt in rows:
        counts[cid]["total"] += cnt
        if st in counts[cid]:
            counts[cid][st] += cnt

    max_docs = get_settings().max_docs_per_client
    return [
        {
            "id": c.id,
            "name": c.name,
            "firm_id": c.firm_id,
            "index_version": c.index_version,
            "counts": counts[c.id],
            "max_documents": max_docs,
        }
        for c in clients
    ]


@router.post("/signup", status_code=status.HTTP_201_CREATED)
def signup(body: SignupRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Self-serve signup ALWAYS creates a brand-new isolated firm (including solo 1-person practices).
    It can never attach a registrant to someone else's firm."""
    ip = request.client.host if request.client else "local"
    rate_limiter.check(f"signup:{ip}", limit=15, window_s=60)

    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@", 1)[-1]:
        raise HTTPException(status_code=422, detail="Enter a valid email address")

    existing = db.scalar(select(User).where(User.email == email))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists")

    firm = Firm(name=body.firm_name.strip())
    db.add(firm)
    db.flush()

    user = User(
        firm_id=firm.id,
        email=email,
        full_name=body.full_name.strip(),
        password_hash=hash_password(body.password),
        role="owner",
    )
    db.add(user)

    if body.initial_client_name and body.initial_client_name.strip():
        db.add(ClientWorkspace(firm_id=firm.id, name=body.initial_client_name.strip()))

    db.commit()
    db.refresh(firm)
    db.refresh(user)

    token = create_access_token(user.id, firm.id, user.role)
    csrf = set_session_cookies(response, token)
    auth = AuthContext(user=user, firm=firm)
    return {
        "access_token": token,
        "csrf_token": csrf,
        "user": _serialize_user(user),
        "firm": {"id": firm.id, "name": firm.name},
        "clients": _serialize_clients(db, auth),
    }


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "local"
    rate_limiter.check(f"login:{ip}", limit=30, window_s=60)

    email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if not user or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    firm = db.get(Firm, user.firm_id)
    if not firm:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Firm not found")

    token = create_access_token(user.id, firm.id, user.role)
    csrf = set_session_cookies(response, token)
    auth = AuthContext(user=user, firm=firm)
    return {
        "access_token": token,
        "csrf_token": csrf,
        "user": _serialize_user(user),
        "firm": {"id": firm.id, "name": firm.name},
        "clients": _serialize_clients(db, auth),
    }


@router.post("/logout")
def logout(response: Response):
    clear_session_cookies(response)
    return {"ok": True}


@router.get("/me")
def me(auth: AuthContext = Depends(require_auth), db: Session = Depends(get_db)):
    return {
        "user": _serialize_user(auth.user),
        "firm": {"id": auth.firm.id, "name": auth.firm.name},
        "clients": _serialize_clients(db, auth),
    }


@router.get("/demo-accounts")
def demo_accounts():
    """Expose synthetic demo credentials when demo seeding is enabled so reviewers can test all roles easily."""
    s = get_settings()
    if not s.seed_demo_tenants:
        return {"enabled": False, "accounts": []}
    accounts = []
    for f in DEMO_SPEC:
        for u in f["users"]:
            accounts.append(
                {
                    "firm": f["firm_name"],
                    "email": u["email"],
                    "full_name": u["full_name"],
                    "role": u["role"],
                    "assigned_clients": f["clients"] if u["role"] in ("owner", "admin") else u["clients"],
                }
            )
    return {"enabled": True, "demo_password": s.demo_password, "accounts": accounts}
