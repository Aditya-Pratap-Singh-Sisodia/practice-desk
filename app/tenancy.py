"""Server-side multi-tenant & client-workspace access control.
Every client-scoped endpoint depends on `require_client_access`, and every DB query
against tenant-owned tables goes through `ClientScope` so a missing filter is impossible."""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Path, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .models import ClientMembership, ClientWorkspace, Document, Firm, User
from .security import decode_access_token, extract_token_and_check_csrf

FIRM_ADMIN_ROLES = {"owner", "admin"}


@dataclass(frozen=True)
class AuthContext:
    user: User
    firm: Firm

    @property
    def is_firm_admin(self) -> bool:
        return self.user.role in FIRM_ADMIN_ROLES


@dataclass(frozen=True)
class ClientScope:
    auth: AuthContext
    client: ClientWorkspace

    @property
    def firm_id(self) -> str:
        return self.auth.firm.id

    @property
    def client_id(self) -> str:
        return self.client.id

    @property
    def user(self) -> User:
        return self.auth.user

    def get_document(self, db: Session, document_id: str) -> Document:
        """Fetch a document strictly inside this authorised (firm_id, client_id) boundary."""
        doc = db.scalar(
            select(Document).where(
                Document.id == document_id,
                Document.firm_id == self.firm_id,
                Document.client_id == self.client_id,
            )
        )
        if not doc:
            # Do not reveal whether the ID exists in another firm or client.
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found in workspace")
        return doc


def require_auth(request: Request, db: Session = Depends(get_db)) -> AuthContext:
    token = extract_token_and_check_csrf(request)
    claims = decode_access_token(token)
    user = db.get(User, claims.get("sub"))
    if not user or not user.is_active or user.firm_id != claims.get("firm_id"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session no longer valid")
    firm = db.get(Firm, user.firm_id)
    if not firm:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Firm not found")
    request.state.firm_id = firm.id
    request.state.user_id = user.id
    return AuthContext(user=user, firm=firm)


def require_firm_admin(auth: AuthContext = Depends(require_auth)) -> AuthContext:
    if not auth.is_firm_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Firm owner or admin role required")
    return auth


def require_client_access(
    client_id: str = Path(...),
    auth: AuthContext = Depends(require_auth),
    db: Session = Depends(get_db),
) -> ClientScope:
    """Enforce BOTH firm boundary AND client-workspace assignment on the server.
    Returns 403 Forbidden for cross-firm access or unassigned same-firm access."""
    client = db.get(ClientWorkspace, client_id)
    if not client or client.firm_id != auth.firm.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to this client workspace",
        )
    if not auth.is_firm_admin:
        membership = db.scalar(
            select(ClientMembership).where(
                ClientMembership.firm_id == auth.firm.id,
                ClientMembership.client_id == client.id,
                ClientMembership.user_id == auth.user.id,
            )
        )
        if not membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not assigned to this client workspace",
            )
    return ClientScope(auth=auth, client=client)


def list_accessible_clients(db: Session, auth: AuthContext) -> list[ClientWorkspace]:
    if auth.is_firm_admin:
        stmt = (
            select(ClientWorkspace)
            .where(ClientWorkspace.firm_id == auth.firm.id)
            .order_by(ClientWorkspace.created_at.asc())
        )
    else:
        stmt = (
            select(ClientWorkspace)
            .join(ClientMembership, ClientMembership.client_id == ClientWorkspace.id)
            .where(
                ClientWorkspace.firm_id == auth.firm.id,
                ClientMembership.firm_id == auth.firm.id,
                ClientMembership.user_id == auth.user.id,
            )
            .order_by(ClientWorkspace.created_at.asc())
        )
    return list(db.scalars(stmt).all())
