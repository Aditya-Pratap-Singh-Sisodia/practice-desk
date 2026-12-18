"""Hybrid retrieval, buried clause & cross-reference expansion, entity-role separation,
honest no-answer behavior, citation quote verification, and scoped cache invalidation tests."""
from __future__ import annotations

import pytest

from app.retrieval.qa import _verify_quote_in_text
from app.worker.__main__ import drain_all
from tests.conftest import FIXTURES_DIR, auth_headers, client_id_by_name, login_token, upload_fixture


def test_server_side_quote_verification():
    source = "The parties agree that for a delayed temperature-controlled shipment, a remedy request must be received within 14 calendar days."
    assert _verify_quote_in_text("within 14 calendar days", source) is True
    assert _verify_quote_in_text("within 99 business days guaranteed", source) is False


@pytest.mark.skipif(not FIXTURES_DIR.exists(), reason="Local demo_fixtures directory not present")
def test_buried_clause_override_and_honest_no_answer(client):
    """Cedar Fulfilment: find Page 13 Schedule C (14 calendar days) + Section 1 override + Notice CL-08,
    and honestly refuse an unanswerable question."""
    tok, data = login_token(client, "owner@apex-demo.test")
    cedar_id = client_id_by_name(data, "Cedar Fulfilment")

    assert upload_fixture(client, tok, cedar_id, FIXTURES_DIR / "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf").status_code == 202
    assert upload_fixture(client, tok, cedar_id, FIXTURES_DIR / "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf").status_code == 202
    drain_all()

    r = client.post(
        f"/api/clients/{cedar_id}/chat/ask",
        headers=auth_headers(tok),
        json={
            "question": "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] in ("answered", "conflict")
    assert "14" in body["answer"]
    cited_pages = {(c["filename"], c["page_number"]) for c in body["citations"]}
    assert ("02_vendor_agreement_24_pages.pdf", 13) in cited_pages
    assert all(c["deep_link"].startswith(f"#/c/{cedar_id}/d/") for c in body["citations"])

    # Honest no-answer on a topic absent from all indexed docs
    r_no = client.post(
        f"/api/clients/{cedar_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "What late-payment interest rate and arbitration venue apply under the agreement?"},
    )
    assert r_no.status_code == 200
    assert r_no.json()["status"] == "not_found"
    assert "not found" in r_no.json()["answer"].lower()


@pytest.mark.skipif(not FIXTURES_DIR.exists(), reason="Local demo_fixtures directory not present")
def test_juniper_vs_meridian_entity_separation_and_missing_mfr_gstin(client):
    """Verify separate answers for Juniper vs Meridian steel AND that Dockstep's GSTIN is NEVER
    attributed to manufacturer Lockstep Footwear Works."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    meridian_id = client_id_by_name(data, "Meridian Venue Works")

    upload_fixture(client, tok, juniper_id, FIXTURES_DIR / "01_Juniper_Transit/01_steel_tax_invoice.pdf")
    upload_fixture(client, tok, juniper_id, FIXTURES_DIR / "01_Juniper_Transit/03_safety_footwear_invoice.pdf")
    upload_fixture(client, tok, meridian_id, FIXTURES_DIR / "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf")
    drain_all()

    rj = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "Who supplied our steel stock?"},
    ).json()
    rm = client.post(
        f"/api/clients/{meridian_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "Who supplied our steel and who manufactured it?"},
    ).json()

    assert "Northforge Steelworks" in rj["answer"]
    assert "Rivetlane" not in rj["answer"]
    assert "Rivetlane Metals Distribution" in rm["answer"]
    assert "Arcbeam Rolling Works" in rm["answer"]
    assert "Northforge" not in rm["answer"]

    # Honest refusal: manufacturer GSTIN for safety shoes is absent (must NOT return Dockstep's 05DEMOX0119D1ZX!)
    r_shoe = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "What is the manufacturer GSTIN for the safety shoes?"},
    ).json()
    assert r_shoe["status"] == "not_found"
    assert "05DEMOX0119D1ZX" not in r_shoe["answer"]


def test_cache_hit_miss_bypass_and_index_version_invalidation(client, extra_fixtures_dir):
    """Prove repeat-query cache HIT, bypass, scope-change MISS, coverage banner during pending upload,
    and automatic invalidation when a new document finishes indexing or is deleted."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")

    doc1_id = upload_fixture(
        client, tok, juniper_id, extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    ).json()["results"][0]["document_id"]
    drain_all()

    q = "What is the grand total on bill US-9082?"

    # 1. Fresh query -> MISS at index_version v1
    r1 = client.post(f"/api/clients/{juniper_id}/chat/ask", headers=auth_headers(tok), json={"question": q}).json()
    assert r1["cache"]["status"] == "MISS"
    v1 = r1["cache"]["index_version"]
    assert v1 >= 1

    # 2. Exact repeat -> HIT at same index_version & key_prefix
    r2 = client.post(f"/api/clients/{juniper_id}/chat/ask", headers=auth_headers(tok), json={"question": q}).json()
    assert r2["cache"]["status"] == "HIT"
    assert r2["cache"]["key_prefix"] == r1["cache"]["key_prefix"]
    assert r2["cache"]["index_version"] == v1

    # 3. Explicit nocache -> BYPASS
    r_byp = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": q, "nocache": True},
    ).json()
    assert r_byp["cache"]["status"] == "BYPASS"

    # 4. Single-document scope change -> different cache key -> MISS
    r_sc = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": q, "document_id": doc1_id},
    ).json()
    assert r_sc["cache"]["status"] == "MISS"
    assert r_sc["cache"]["key_prefix"] != r1["cache"]["key_prefix"]

    # 5. Start a new upload WITHOUT draining yet: previously indexed doc MUST stay searchable
    # AND coverage banner MUST disclose the queued doc!
    doc2_id = upload_fixture(
        client, tok, juniper_id, extra_fixtures_dir / "extra_02_missing_qty_null.pdf"
    ).json()["results"][0]["document_id"]

    r_during = client.post(f"/api/clients/{juniper_id}/chat/ask", headers=auth_headers(tok), json={"question": q}).json()
    assert r_during["coverage"]["searched_ready_docs"] == 1
    assert r_during["coverage"]["excluded_queued_docs"] == 1

    # 6. Drain worker -> doc2 becomes Ready -> workspace index_version increments -> repeat query MUST be MISS (fresh)!
    drain_all()
    r_after = client.post(f"/api/clients/{juniper_id}/chat/ask", headers=auth_headers(tok), json={"question": q}).json()
    assert r_after["cache"]["index_version"] == v1 + 1
    assert r_after["cache"]["status"] == "MISS"
    assert r_after["coverage"]["searched_ready_docs"] == 2
    assert r_after["coverage"]["excluded_queued_docs"] == 0

    # 7. Deleting a Ready doc ALSO bumps index_version -> forces fresh MISS!
    del_r = client.delete(f"/api/clients/{juniper_id}/documents/{doc2_id}", headers=auth_headers(tok))
    assert del_r.status_code == 200
    r_after_del = client.post(f"/api/clients/{juniper_id}/chat/ask", headers=auth_headers(tok), json={"question": q}).json()
    assert r_after_del["cache"]["index_version"] == v1 + 2
    assert r_after_del["cache"]["status"] == "MISS"


def test_chat_ask_does_not_hold_write_txn_during_answering(client, extra_fixtures_dir, monkeypatch):
    """/chat/ask must NOT insert/flush a new ChatSession before answer_question() returns,
    so no DB write lock is held while external embedding/LLM calls run."""
    from sqlalchemy import func, select
    from app.db import SessionLocal
    from app.models import ChatSession
    from app.routers import chat as chat_router

    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    upload_fixture(client, tok, juniper_id, extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf")
    drain_all()

    orig_answer = chat_router.answer_question
    observed: dict[str, int] = {}

    def spy_answer(db, **kwargs):
        # Verify no ChatSession exists yet AND a concurrent DB writer is NOT blocked.
        with SessionLocal() as other_db:
            observed["sessions_during_qa"] = int(other_db.scalar(select(func.count(ChatSession.id))) or 0)
            probe = ChatSession(
                firm_id=kwargs["firm_id"],
                client_id=kwargs["client_id"],
                user_id="concurrent-writer-probe",
                title="probe",
            )
            other_db.add(probe)
            other_db.commit()
            other_db.delete(probe)
            other_db.commit()
            observed["concurrent_write_ok"] = 1
        return orig_answer(db, **kwargs)

    monkeypatch.setattr(chat_router, "answer_question", spy_answer)
    r = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "What is the grand total on bill US-9082?"},
    )
    assert r.status_code == 200
    assert observed["sessions_during_qa"] == 0
    assert observed["concurrent_write_ok"] == 1
    with SessionLocal() as db:
        assert int(db.scalar(select(func.count(ChatSession.id))) or 0) == 1
