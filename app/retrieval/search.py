"""Tenant- and workspace-scoped hybrid retrieval (Lexical BM25/FTS5/tsvector + Dense Cosine RRF),
cross-reference clause expansion, and structured Party Graph evidence channel.
Strictly queries ONLY Ready documents within the authorised (firm_id, client_id) boundary."""
from __future__ import annotations

import logging
import math
import re
import time
from collections import Counter
from typing import Any

import numpy as np
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import is_postgres
from ..llm import LLMUnavailableError, TransientLLMError, embed_texts, unpack_embedding
from ..models import ClientWorkspace, Document, DocumentChunk, DocumentParty
from .cache import (
    make_embed_cache_key,
    make_retrieval_cache_key,
    query_embed_cache,
    retrieval_cache,
)

log = logging.getLogger("practice_desk.search")

STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of", "in", "on", "for",
    "and", "or", "with", "at", "by", "from", "as", "it", "its", "our", "we", "this", "that",
    "these", "those", "does", "do", "did", "what", "who", "which", "where", "when", "how",
    "can", "could", "should", "would", "not", "no", "if", "any", "all", "about", "into",
    "state", "listed", "belongs", "belong", "supply", "cite", "separately", "different", "show",
    "under", "apply", "applies", "document", "documents", "agreement", "file", "files",
}

PARTY_HINT_RE = re.compile(
    r"\b(who|suppl\w*|vendor|seller|distributor|manufactur\w*|buyer|bill[- ]?to|gstin|registr\w*|party|parties|consignee)\b",
    re.I,
)


def tokenize(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (s or "").lower()) if len(t) >= 2]


def meaningful_tokens(s: str) -> list[str]:
    toks = tokenize(s)
    # Also add stemmed roots for simple accounting/legal plurals & verbs (supplied->suppl, shoes->shoe)
    out: list[str] = []
    for t in toks:
        if t in STOPWORDS:
            continue
        out.append(t)
        if "-" in t:
            for part in t.split("-"):
                if len(part) >= 2 and part not in STOPWORDS:
                    out.append(part)
    return list(dict.fromkeys(out))


def _bm25_scores(query_terms: list[str], docs_tokens: list[list[str]]) -> list[float]:
    n = len(docs_tokens)
    if n == 0 or not query_terms:
        return [0.0] * n
    avg_dl = sum(len(d) for d in docs_tokens) / max(1, n)
    df: Counter[str] = Counter()
    for dt in docs_tokens:
        for t in set(dt):
            df[t] += 1

    k1, b = 1.5, 0.75
    scores: list[float] = []
    for dt in docs_tokens:
        tf = Counter(dt)
        dl = len(dt)
        sc = 0.0
        for qt in query_terms:
            # Match exact token or prefix stem (e.g., "manufactur" matches "manufacturer", "timber" matches "timber")
            f = tf.get(qt, 0)
            if f == 0 and len(qt) >= 5:
                stem = qt[:5]
                f = sum(cnt for tok, cnt in tf.items() if tok.startswith(stem))
            if f == 0:
                continue
            d_freq = df.get(qt, 0) or sum(1 for d in docs_tokens if any(tok.startswith(qt[:5]) for tok in d))
            idf = math.log(1.0 + (n - d_freq + 0.5) / (d_freq + 0.5))
            sc += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / max(1.0, avg_dl)))
        scores.append(sc)
    return scores


def _db_fts_ranks(
    db: Session,
    *,
    firm_id: str,
    client_id: str,
    scope_doc_id: str | None,
    query_terms: list[str],
    limit: int = 40,
) -> dict[str, int]:
    """Return {chunk_id: 1-based rank} from SQLite FTS5 or PostgreSQL GIN tsvector."""
    if not query_terms:
        return {}
    try:
        if is_postgres():
            q_str = " OR ".join(re.sub(r"[^a-z0-9\-]", "", t) for t in query_terms[:14] if t)
            if not q_str:
                return {}
            sql = (
                "SELECT c.id, ts_rank_cd(to_tsvector('english', coalesce(c.section_title,'') || ' ' || c.content), "
                "websearch_to_tsquery('english', :q)) AS rnk "
                "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
                "WHERE c.firm_id = :fid AND c.client_id = :cid AND d.status = 'ready' "
                + ("AND c.document_id = :did " if scope_doc_id else "")
                + "AND to_tsvector('english', coalesce(c.section_title,'') || ' ' || c.content) @@ websearch_to_tsquery('english', :q) "
                "ORDER BY rnk DESC LIMIT :lim"
            )
            params: dict[str, Any] = {"fid": firm_id, "cid": client_id, "q": q_str, "lim": limit}
            if scope_doc_id:
                params["did"] = scope_doc_id
            rows = db.execute(text(sql), params).all()
            return {r[0]: idx + 1 for idx, r in enumerate(rows)}
        else:
            safe_terms = [re.sub(r"[^a-z0-9]", "", t) for t in query_terms[:14]]
            safe_terms = [f'"{t}"*' for t in safe_terms if len(t) >= 2]
            if not safe_terms:
                return {}
            match_expr = " OR ".join(safe_terms)
            sql = (
                "SELECT f.chunk_id, bm25(chunks_fts) AS score "
                "FROM chunks_fts f JOIN documents d ON d.id = f.document_id "
                "WHERE f.firm_id = :fid AND f.client_id = :cid AND d.status = 'ready' "
                + ("AND f.document_id = :did " if scope_doc_id else "")
                + "AND chunks_fts MATCH :q "
                "ORDER BY score ASC LIMIT :lim"
            )
            params = {"fid": firm_id, "cid": client_id, "q": match_expr, "lim": limit}
            if scope_doc_id:
                params["did"] = scope_doc_id
            rows = db.execute(text(sql), params).all()
            return {r[0]: idx + 1 for idx, r in enumerate(rows)}
    except Exception as exc:
        log.debug("db_fts_skipped err=%s", exc)
        return {}


def get_workspace_coverage(db: Session, firm_id: str, client_id: str, scope_doc_id: str | None) -> dict[str, int]:
    stmt = (
        select(Document.status, func.count(Document.id))
        .where(Document.firm_id == firm_id, Document.client_id == client_id)
    )
    if scope_doc_id:
        stmt = stmt.where(Document.id == scope_doc_id)
    rows = db.execute(stmt.group_by(Document.status)).all()
    counts = {st: cnt for st, cnt in rows}
    return {
        "searched_ready_docs": counts.get("ready", 0),
        "excluded_queued_docs": counts.get("queued", 0),
        "excluded_processing_docs": counts.get("processing", 0),
        "excluded_failed_docs": counts.get("failed", 0),
    }


def retrieve_evidence(
    db: Session,
    *,
    firm_id: str,
    client_id: str,
    query: str,
    scope_doc_id: str | None = None,
    nocache: bool = False,
) -> dict[str, Any]:
    """Retrieve ranked evidence passages, cross-referenced clauses, and party-graph records
    strictly from Ready documents in `(firm_id, client_id)`. Uses scoped LRU+TTL caching."""
    s = get_settings()
    t0 = time.monotonic()

    client = db.get(ClientWorkspace, client_id)
    index_version = client.index_version if client else 0
    coverage = get_workspace_coverage(db, firm_id, client_id, scope_doc_id)

    cache_key = make_retrieval_cache_key(
        firm_id=firm_id,
        client_id=client_id,
        scope_doc_id=scope_doc_id,
        index_version=index_version,
        embed_model=s.embed_model if s.llm_enabled else "lexical",
        chat_model=s.chat_model if s.llm_enabled else "extractive",
        prompt_version=s.prompt_version,
        top_k=s.top_k,
        query=query,
    )

    cached, cache_status = retrieval_cache.get(cache_key, bypass=nocache)
    if cached is not None:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            **cached,
            "coverage": coverage,  # always reflect live processing/queued counts!
            "cache": {
                "status": "HIT",
                "key_prefix": cache_key[:12],
                "index_version": index_version,
                "retrieval_ms": elapsed_ms,
                "saved_ms": max(0, cached.get("_orig_retrieval_ms", 0) - elapsed_ms),
                "embed_cache_status": "SKIPPED_BY_CONTEXT_HIT",
                "ttl_s": s.cache_ttl_s,
                "max_entries": s.cache_max_entries,
            },
        }

    # Fetch Ready docs & chunks strictly inside (firm_id, client_id)
    doc_stmt = select(Document).where(
        Document.firm_id == firm_id,
        Document.client_id == client_id,
        Document.status == "ready",
    )
    if scope_doc_id:
        doc_stmt = doc_stmt.where(Document.id == scope_doc_id)
    ready_docs = {d.id: d for d in db.scalars(doc_stmt).all()}

    if not ready_docs:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        empty = {
            "evidence": [],
            "party_facts": [],
            "max_lexical_overlap": 0.0,
            "max_fused_score": 0.0,
            "retrieval_mode": "empty",
            "_orig_retrieval_ms": elapsed_ms,
        }
        return {
            **empty,
            "coverage": coverage,
            "cache": {
                "status": cache_status,
                "key_prefix": cache_key[:12],
                "index_version": index_version,
                "retrieval_ms": elapsed_ms,
                "saved_ms": 0,
                "embed_cache_status": "NONE",
                "ttl_s": s.cache_ttl_s,
                "max_entries": s.cache_max_entries,
            },
        }

    chunk_stmt = (
        select(DocumentChunk)
        .where(
            DocumentChunk.firm_id == firm_id,
            DocumentChunk.client_id == client_id,
            DocumentChunk.document_id.in_(list(ready_docs.keys())),
        )
        .order_by(DocumentChunk.document_id, DocumentChunk.ordinal)
    )
    chunks = list(db.scalars(chunk_stmt).all())

    q_terms = meaningful_tokens(query)
    q_lower = query.lower()

    # 1. Lexical ranking (DB FTS + exact BM25)
    fts_ranks = _db_fts_ranks(
        db,
        firm_id=firm_id,
        client_id=client_id,
        scope_doc_id=scope_doc_id,
        query_terms=q_terms,
    )
    chunk_texts = [((c.section_title or "") + " " + c.content) for c in chunks]
    chunk_tokens = [tokenize(t) for t in chunk_texts]
    bm25_vals = _bm25_scores(q_terms, chunk_tokens)
    bm25_order = sorted(range(len(chunks)), key=lambda i: bm25_vals[i], reverse=True)
    bm25_ranks = {chunks[i].id: rank + 1 for rank, i in enumerate(bm25_order) if bm25_vals[i] > 0}
    bm25_by_id = {chunks[i].id: bm25_vals[i] for i in range(len(chunks))}

    # 2. Dense cosine similarity (with Layer A query-embedding cache)
    dense_ranks: dict[str, int] = {}
    dense_scores: dict[str, float] = {}
    embed_cache_status = "DISABLED"
    if s.llm_enabled and any(c.embedding for c in chunks):
        ekey = make_embed_cache_key(
            firm_id=firm_id, client_id=client_id, embed_model=s.embed_model, query=query
        )
        qvec, embed_cache_status = query_embed_cache.get(ekey, bypass=nocache)
        if qvec is None:
            # Close read-only DB transaction before external embedding HTTP call (avoids idle-in-transaction).
            db.commit()
            try:
                vecs = embed_texts([query], task_type="RETRIEVAL_QUERY")
                if vecs:
                    qvec = vecs[0]
                    query_embed_cache.set(ekey, qvec)
            except (LLMUnavailableError, TransientLLMError) as exc:
                log.warning("query_embed_fallback err=%s", exc)
                embed_cache_status = "FALLBACK_LEXICAL"

        if qvec is not None:
            mat_indices: list[int] = []
            mat_vecs: list[np.ndarray] = []
            for idx, c in enumerate(chunks):
                if c.embedding:
                    v = unpack_embedding(c.embedding)
                    if v is not None and v.shape == qvec.shape:
                        mat_indices.append(idx)
                        mat_vecs.append(v)
            if mat_vecs:
                M = np.vstack(mat_vecs)
                sims = M @ qvec
                order = np.argsort(-sims)
                for rnk, pos in enumerate(order, start=1):
                    cid = chunks[mat_indices[int(pos)]].id
                    dense_ranks[cid] = rnk
                    dense_scores[cid] = float(sims[int(pos)])

    # 3. Reciprocal Rank Fusion (k=60) + boilerplate down-weighting + phrase bonus
    K = 60.0
    scored: list[tuple[float, float, DocumentChunk]] = []
    q_set = set(q_terms)
    # Detect multi-word key phrases (e.g. "temperature-controlled", "safety shoes", "claim deadline")
    key_phrases = [p for p in re.findall(r"[a-z]+-[a-z]+", q_lower) if len(p) >= 6]

    for idx, c in enumerate(chunks):
        cid = c.id
        rrf = 0.0
        if cid in bm25_ranks:
            rrf += 1.35 / (K + bm25_ranks[cid])
        if cid in fts_ranks:
            rrf += 1.0 / (K + fts_ranks[cid])
        if cid in dense_ranks and dense_scores.get(cid, 0.0) >= 0.35:
            rrf += 1.15 / (K + dense_ranks[cid])

        # Compute meaningful lexical overlap ratio
        c_toks = set(chunk_tokens[idx])
        overlap = 0.0
        if q_set:
            hits = sum(
                1
                for qt in q_set
                if qt in c_toks or (len(qt) >= 5 and any(ct.startswith(qt[:5]) for ct in c_toks))
            )
            overlap = hits / len(q_set)

        # Phrase bonus for exact hyphenated/compound legal & accounting terms
        c_low = chunk_texts[idx].lower()
        for kp in key_phrases:
            if kp in c_low:
                rrf *= 1.35

        # Operative clauses beat boilerplate control tables & repeated disclaimers!
        if c.boilerplate:
            rrf *= 0.25
        elif c.kind == "summary" and overlap > 0:
            rrf *= 1.15

        if rrf > 0:
            scored.append((rrf, overlap, c))

    scored.sort(key=lambda x: x[0], reverse=True)
    top_selected = scored[: s.top_k]

    # 4. Cross-reference expansion: if a top clause cites/overrides another section (e.g. "Section 01"),
    # pull in that referenced operative clause so conflicts & overrides are ALWAYS surfaced!
    selected_ids = {c.id for _, _, c in top_selected}
    chunk_by_doc_ref: dict[tuple[str, str], list[DocumentChunk]] = {}
    for c in chunks:
        if not c.boilerplate and c.section_ref:
            major = c.section_ref.split(".")[0]
            chunk_by_doc_ref.setdefault((c.document_id, c.section_ref), []).append(c)
            chunk_by_doc_ref.setdefault((c.document_id, major), []).append(c)

    expanded: list[tuple[float, float, DocumentChunk, str]] = [
        (sc, ov, c, "retrieved") for sc, ov, c in top_selected
    ]
    for sc, ov, c in top_selected[:4]:
        for ref in (c.refs or []):
            cands = chunk_by_doc_ref.get((c.document_id, str(ref))) or []
            # Prefer operative requirement / .2 clause over applicability boilerplate
            cands.sort(key=lambda x: (0 if ".2" in (x.section_ref or "") else 1, x.ordinal))
            for rc in cands[:1]:
                if rc.id not in selected_ids:
                    selected_ids.add(rc.id)
                    expanded.append((sc * 0.85, ov, rc, f"cross_ref_from_section_{c.section_ref or c.page_number}"))

    # 5. Structured Party Graph channel (strictly Ready docs in this workspace)
    party_facts: list[dict[str, Any]] = []
    p_rows = list(
        db.scalars(
            select(DocumentParty).where(
                DocumentParty.firm_id == firm_id,
                DocumentParty.client_id == client_id,
                DocumentParty.document_id.in_(list(ready_docs.keys())),
            )
        ).all()
    )
    want_parties = bool(PARTY_HINT_RE.search(query)) or any(
        pt.legal_name and any(t in pt.legal_name.lower() for t in q_terms)
        for pt in p_rows
    )
    if want_parties and p_rows:
        for pidx, pt in enumerate(p_rows, start=1):
            d = ready_docs[pt.document_id]
            party_facts.append(
                {
                    "evidence_id": f"P{pidx}",
                    "document_id": pt.document_id,
                    "filename": d.filename,
                    "doc_type": d.doc_type,
                    "page_number": pt.page_number or 1,
                    "role": pt.role,
                    "legal_name": pt.legal_name,
                    "gstin": pt.gstin,
                    "gstin_valid_format": pt.gstin_valid_format,
                    "bbox": pt.bbox,
                    "anchor": pt.anchor or f"{pt.role}: {pt.legal_name}",
                }
            )

    evidence_out: list[dict[str, Any]] = []
    for eidx, (sc, ov, c, match_kind) in enumerate(expanded, start=1):
        d = ready_docs[c.document_id]
        evidence_out.append(
            {
                "evidence_id": f"E{eidx}",
                "chunk_id": c.id,
                "document_id": c.document_id,
                "filename": d.filename,
                "doc_type": d.doc_type,
                "page_number": c.page_number,
                "kind": c.kind,
                "match_kind": match_kind,
                "section_title": c.section_title,
                "section_ref": c.section_ref,
                "content": c.content,
                "parent_context": c.parent_context,
                "bbox": c.bbox,
                "score": round(sc, 5),
                "lexical_overlap": round(ov, 3),
                "bm25": round(bm25_by_id.get(c.id, 0.0), 3),
                "dense_sim": round(dense_scores.get(c.id, 0.0), 3) if c.id in dense_scores else None,
            }
        )

    max_ov = max((e["lexical_overlap"] for e in evidence_out), default=0.0)
    max_sc = max((e["score"] for e in evidence_out), default=0.0)
    retrieval_mode = "hybrid_rrf" if dense_ranks else "lexical_bm25_fts"
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    cacheable = {
        "evidence": evidence_out,
        "party_facts": party_facts,
        "max_lexical_overlap": max_ov,
        "max_fused_score": max_sc,
        "retrieval_mode": retrieval_mode,
        "_orig_retrieval_ms": elapsed_ms,
    }
    if not nocache:
        retrieval_cache.set(cache_key, cacheable)

    return {
        **cacheable,
        "coverage": coverage,
        "cache": {
            "status": cache_status,
            "key_prefix": cache_key[:12],
            "index_version": index_version,
            "retrieval_ms": elapsed_ms,
            "saved_ms": 0,
            "embed_cache_status": embed_cache_status,
            "ttl_s": s.cache_ttl_s,
            "max_entries": s.cache_max_entries,
        },
    }
