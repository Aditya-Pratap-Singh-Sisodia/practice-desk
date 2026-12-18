"""Client-workspace-isolated chat sessions & evidence-backed Q&A endpoints.
Switching clients NEVER reuses a previous client's session or chat context."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import ChatMessage, ChatSession, QueryLog
from ..retrieval.qa import answer_question
from ..security import rate_limiter
from ..tenancy import ClientScope, require_client_access

router = APIRouter(prefix="/api/clients/{client_id}/chat", tags=["chat"])


class CreateSessionRequest(BaseModel):
    title: str = Field(default="New chat", max_length=160)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    session_id: str | None = None
    document_id: str | None = None  # optional single-document scope; None = all Ready docs
    nocache: bool = False


@router.get("/sessions")
def list_sessions(scope: ClientScope = Depends(require_client_access), db: Session = Depends(get_db)):
    sessions = list(
        db.scalars(
            select(ChatSession)
            .where(
                ChatSession.firm_id == scope.firm_id,
                ChatSession.client_id == scope.client_id,
                ChatSession.user_id == scope.user.id,
            )
            .order_by(ChatSession.created_at.desc())
            .limit(30)
        ).all()
    )
    return {
        "client_id": scope.client_id,
        "sessions": [
            {
                "id": s.id,
                "title": s.title,
                "client_id": s.client_id,
                "created_at": s.created_at.isoformat() + "Z",
            }
            for s in sessions
        ],
    }


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
def create_session(
    body: CreateSessionRequest,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    sess = ChatSession(
        firm_id=scope.firm_id,
        client_id=scope.client_id,
        user_id=scope.user.id,
        title=body.title.strip() or "New chat",
    )
    db.add(sess)
    db.commit()
    db.refresh(sess)
    return {
        "id": sess.id,
        "title": sess.title,
        "client_id": sess.client_id,
        "created_at": sess.created_at.isoformat() + "Z",
    }


@router.get("/sessions/{session_id}/messages")
def get_session_messages(
    session_id: str,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    sess = db.scalar(
        select(ChatSession).where(
            ChatSession.id == session_id,
            ChatSession.firm_id == scope.firm_id,
            ChatSession.client_id == scope.client_id,
            ChatSession.user_id == scope.user.id,
        )
    )
    if not sess:
        raise HTTPException(status_code=403, detail="Chat session does not belong to this workspace/user")

    msgs = list(
        db.scalars(
            select(ChatMessage)
            .where(
                ChatMessage.session_id == sess.id,
                ChatMessage.firm_id == scope.firm_id,
                ChatMessage.client_id == scope.client_id,
            )
            .order_by(ChatMessage.created_at.asc())
        ).all()
    )
    return {
        "session_id": sess.id,
        "client_id": scope.client_id,
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "payload": m.payload,
                "created_at": m.created_at.isoformat() + "Z",
            }
            for m in msgs
        ],
    }


@router.post("/ask")
def ask(
    body: AskRequest,
    scope: ClientScope = Depends(require_client_access),
    db: Session = Depends(get_db),
):
    rate_limiter.check(f"chat:{scope.firm_id}", limit=90, window_s=60)

    # Validate optional single-document scope strictly inside this client workspace!
    scope_doc_id: str | None = None
    if body.document_id:
        doc = scope.get_document(db, body.document_id)
        scope_doc_id = doc.id

    # Validate existing chat session strictly bound to (firm_id, client_id, user_id).
    # Do NOT create/flush a new ChatSession before answer_question() so no DB write lock
    # or open transaction is held across potentially slow embedding / LLM HTTP calls.
    existing_session_id: str | None = None
    if body.session_id:
        sess = db.scalar(
            select(ChatSession).where(
                ChatSession.id == body.session_id,
                ChatSession.firm_id == scope.firm_id,
                ChatSession.client_id == scope.client_id,
                ChatSession.user_id == scope.user.id,
            )
        )
        if not sess:
            raise HTTPException(
                status_code=403,
                detail="Cannot reuse a chat session from another client workspace or user",
            )
        existing_session_id = sess.id

    firm_id = scope.firm_id
    client_id = scope.client_id
    user_id = scope.user.id
    question = body.question.strip()

    result = answer_question(
        db,
        firm_id=firm_id,
        client_id=client_id,
        query=question,
        scope_doc_id=scope_doc_id,
        nocache=body.nocache,
    )

    # Persist session (if new), messages, and query telemetry in one short write transaction.
    if existing_session_id is None:
        sess = ChatSession(
            firm_id=firm_id,
            client_id=client_id,
            user_id=user_id,
            title=question[:80],
        )
        db.add(sess)
        db.flush()
        session_id = sess.id
    else:
        session_id = existing_session_id

    user_msg = ChatMessage(
        session_id=session_id,
        firm_id=firm_id,
        client_id=client_id,
        role="user",
        content=question,
        payload={"scope_document_id": scope_doc_id},
    )
    asst_msg = ChatMessage(
        session_id=session_id,
        firm_id=firm_id,
        client_id=client_id,
        role="assistant",
        content=result["answer"],
        payload=result,
    )
    db.add(user_msg)
    db.add(asst_msg)
    db.add(
        QueryLog(
            firm_id=firm_id,
            client_id=client_id,
            elapsed_ms=result["telemetry"]["total_ms"],
            cache_status=result["cache"]["status"],
            answer_status=result["status"],
        )
    )
    db.commit()

    return {
        "session_id": session_id,
        "client_id": client_id,
        "scope_document_id": scope_doc_id,
        **result,
    }
