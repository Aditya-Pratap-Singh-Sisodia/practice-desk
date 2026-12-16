"""ORM data model. Every tenant-owned row carries firm_id (+ client_id where relevant)
so that every query can be filtered by the authorised scope - see app/tenancy.py."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def uid() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ----------------------------------------------------------------------------- tenancy
class Firm(Base):
    __tablename__ = "firms"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    full_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))  # owner | admin | accountant | client_user
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ClientWorkspace(Base):
    __tablename__ = "client_workspaces"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    # Bumped in the same transaction that makes a document Ready (or removes one).
    # Part of every retrieval-cache key -> stale evidence is structurally impossible.
    index_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (UniqueConstraint("firm_id", "name", name="uq_client_name_per_firm"),)


class ClientMembership(Base):
    __tablename__ = "client_memberships"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("client_workspaces.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (UniqueConstraint("client_id", "user_id", name="uq_membership"),)


# ----------------------------------------------------------------------------- documents
class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("client_workspaces.id", ondelete="CASCADE"), index=True)
    uploaded_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(50))
    byte_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    doc_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # status: queued | processing | ready | failed ; stage: queued | extracting | indexing | ready | failed
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(20), default="queued")
    failed_stage: Mapped[str | None] = mapped_column(String(20), nullable=True)  # extraction | indexing
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    extraction: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # structured doc-level output
    warnings: Mapped[list | None] = mapped_column(JSON, nullable=True)
    processing_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # routes, timings, models
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Exact-bytes dedupe is enforced by the database, so even two concurrent uploads cannot race.
    __table_args__ = (UniqueConstraint("firm_id", "client_id", "sha256", name="uq_doc_bytes_per_client"),)


class DocumentBlob(Base):
    """Original bytes. Prototype keeps them in Postgres (bytea); production -> S3 (see HLD)."""

    __tablename__ = "document_blobs"
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[str] = mapped_column(String(36), index=True)
    client_id: Mapped[str] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)  # queued|running|done|failed
    stage: Mapped[str] = mapped_column(String(20), default="extraction")  # next stage to run: extraction|indexing
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    lease_owner: Mapped[str | None] = mapped_column(String(80), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fault_inject: Mapped[str | None] = mapped_column(String(20), nullable=True)  # extraction|indexing (demo)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    history: Mapped[list | None] = mapped_column(JSON, nullable=True)  # audit trail of transitions
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_jobs_claim", "status", "next_run_at"),)


class DocumentPage(Base):
    __tablename__ = "document_pages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[str] = mapped_column(String(36))
    client_id: Mapped[str] = mapped_column(String(36))
    page_number: Mapped[int] = mapped_column(Integer)  # 1-based
    route: Mapped[str] = mapped_column(String(20))  # digital | vision | ocr_fallback
    rotation_applied: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[float] = mapped_column(Float)
    height: Mapped[float] = mapped_column(Float)
    text: Mapped[str] = mapped_column(Text)  # reading-order transcription
    lines: Mapped[list] = mapped_column(JSON)  # [{id,text,bbox,kind,source}]
    tables: Mapped[list] = mapped_column(JSON)  # [{id,header,rows:[{id,cells,bbox}],bbox}]
    flagged_regions: Mapped[list] = mapped_column(JSON)  # [{id,bbox,reason,partial_text}]
    __table_args__ = (UniqueConstraint("document_id", "page_number", name="uq_page"),)


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[str] = mapped_column(String(36))
    client_id: Mapped[str] = mapped_column(String(36), index=True)
    page_number: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # clause | paragraph | table_rows | summary | party | note
    section_title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    section_ref: Mapped[str | None] = mapped_column(String(20), nullable=True)  # e.g. "13" / "13.2"
    parent_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text)
    bbox: Mapped[list | None] = mapped_column(JSON, nullable=True)
    line_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    refs: Mapped[list | None] = mapped_column(JSON, nullable=True)  # cross-referenced section numbers
    boilerplate: Mapped[bool] = mapped_column(Boolean, default=False)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # float32[embed_dim]


class DocumentParty(Base):
    """Party graph: who appears on which document in which role, with the GSTIN printed
    in the same labelled block. GSTINs are never propagated across roles or documents."""

    __tablename__ = "document_parties"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[str] = mapped_column(String(36))
    client_id: Mapped[str] = mapped_column(String(36), index=True)
    role: Mapped[str] = mapped_column(String(30))
    legal_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    gstin: Mapped[str | None] = mapped_column(String(40), nullable=True)
    gstin_valid_format: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bbox: Mapped[list | None] = mapped_column(JSON, nullable=True)
    anchor: Mapped[str | None] = mapped_column(Text, nullable=True)


# ----------------------------------------------------------------------------- chat
class ChatSession(Base):
    __tablename__ = "chat_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    firm_id: Mapped[str] = mapped_column(String(36), index=True)
    client_id: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(200), default="New chat")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    session_id: Mapped[str] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[str] = mapped_column(String(36))
    client_id: Mapped[str] = mapped_column(String(36))
    role: Mapped[str] = mapped_column(String(20))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # citations, cache meta, coverage
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class QueryLog(Base):
    """Feeds the Ops panel (p50/p95 latency, cache hit rate). No question text is stored."""

    __tablename__ = "query_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    firm_id: Mapped[str] = mapped_column(String(36), index=True)
    client_id: Mapped[str] = mapped_column(String(36))
    elapsed_ms: Mapped[int] = mapped_column(Integer)
    cache_status: Mapped[str] = mapped_column(String(10))
    answer_status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
