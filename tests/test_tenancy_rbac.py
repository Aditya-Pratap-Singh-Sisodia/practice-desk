"""Multi-tenancy, RBAC, route-coverage matrix, session isolation, CSRF, and prompt-injection tests."""
from __future__ import annotations

from pathlib import Path

from app.main import app
from app.worker.__main__ import drain_all
from tests.conftest import FIXTURES_DIR, auth_headers, client_id_by_name, login_token, upload_fixture


def test_cross_firm_and_unassigned_same_firm_route_matrix(client, extra_fixtures_dir):
    """Automated route-coverage test: every client-scoped API route in `app.routes` MUST return
    403 Forbidden to (a) another firm's owner and (b) an unassigned member of the SAME firm."""
    apex_tok, apex_data = login_token(client, "owner@apex-demo.test")
    juniper_only_tok, _ = login_token(client, "juniper.only@apex-demo.test")
    summit_tok, _ = login_token(client, "owner@summit-demo.test")

    meridian_id = client_id_by_name(apex_data, "Meridian Venue Works")

    # Seed one document + chat session inside Meridian so doc_id & session_id are real UUIDs.
    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    up = upload_fixture(client, apex_tok, meridian_id, f)
    assert up.status_code == 202
    doc_id = up.json()["results"][0]["document_id"]
    drain_all()

    sess_r = client.post(
        f"/api/clients/{meridian_id}/chat/sessions",
        headers=auth_headers(apex_tok),
        json={"title": "Meridian private session"},
    )
    assert sess_r.status_code == 201
    sess_id = sess_r.json()["id"]

    # Iterate EVERY client-scoped route registered in FastAPI!
    checked = 0
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/clients/{client_id}"):
            continue
        url = (
            path.replace("{client_id}", meridian_id)
            .replace("{doc_id}", doc_id)
            .replace("{page_number}", "1")
            .replace("{session_id}", sess_id)
        )
        for method in getattr(route, "methods", set()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            checked += 1
            for label, bad_tok in [("other_firm_owner", summit_tok), ("same_firm_unassigned", juniper_only_tok)]:
                kwargs = {"headers": auth_headers(bad_tok)}
                if method == "POST" and path.endswith("/documents"):
                    kwargs["files"] = [("files", ("x.pdf", f.read_bytes(), "application/pdf"))]
                elif method == "POST" and path.endswith("/chat/ask"):
                    kwargs["json"] = {"question": "What is the total?"}
                elif method == "POST" and path.endswith("/chat/sessions"):
                    kwargs["json"] = {"title": "hijack"}
                resp = client.request(method, url, **kwargs)
                assert resp.status_code == 403, f"Expected 403 for {label} on {method} {path}, got {resp.status_code}: {resp.text}"

    assert checked >= 10, f"Expected to verify >=10 tenant routes, checked {checked}"


def test_client_user_boundaries_and_admin_denial(client, extra_fixtures_dir):
    apex_tok, apex_data = login_token(client, "owner@apex-demo.test")
    cu_tok, cu_data = login_token(client, "client.juniper@apex-demo.test")

    # Client user only sees Juniper Transit
    assert [c["name"] for c in cu_data["clients"]] == ["Juniper Transit"]
    juniper_id = client_id_by_name(apex_data, "Juniper Transit")
    meridian_id = client_id_by_name(apex_data, "Meridian Venue Works")

    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    # Allowed: upload & chat inside own client workspace
    up = upload_fixture(client, cu_tok, juniper_id, f)
    assert up.status_code == 202
    doc_id = up.json()["results"][0]["document_id"]
    drain_all()

    chat = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(cu_tok),
        json={"question": "What is the grand total?"},
    )
    assert chat.status_code == 200

    # Denied: other client workspace, deleting documents, creating clients, viewing firm members/ops
    assert client.get(f"/api/clients/{meridian_id}/documents", headers=auth_headers(cu_tok)).status_code == 403
    assert client.delete(f"/api/clients/{juniper_id}/documents/{doc_id}", headers=auth_headers(cu_tok)).status_code == 403
    assert client.post("/api/clients", headers=auth_headers(cu_tok), json={"name": "Rogue"}).status_code == 403
    assert client.get("/api/firm/members", headers=auth_headers(cu_tok)).status_code == 403
    assert client.get("/api/ops", headers=auth_headers(cu_tok)).status_code == 403


def test_signup_never_attaches_to_existing_firm(client):
    """Self-serve signup MUST create a brand-new isolated firm, even if using an existing firm's name."""
    _, apex_data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(apex_data, "Juniper Transit")

    r = client.post(
        "/api/auth/signup",
        json={
            "firm_name": "Apex Advisory LLP",  # deliberately collides with seeded firm name!
            "full_name": "Solo CPA",
            "email": "solo@newfirm.test",
            "password": "StrongPassword#99",
            "initial_client_name": "Solo Client A",
        },
    )
    assert r.status_code == 201
    new_data = r.json()
    assert new_data["firm"]["id"] != apex_data["firm"]["id"]
    assert [c["name"] for c in new_data["clients"]] == ["Solo Client A"]
    assert new_data["user"]["role"] == "owner"

    # Must be denied access to original Apex firm's Juniper workspace
    assert client.get(
        f"/api/clients/{juniper_id}/documents",
        headers=auth_headers(new_data["access_token"]),
    ).status_code == 403


def test_switching_clients_blocks_session_reuse(client):
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    meridian_id = client_id_by_name(data, "Meridian Venue Works")

    s = client.post(
        f"/api/clients/{juniper_id}/chat/sessions",
        headers=auth_headers(tok),
        json={"title": "Juniper chat"},
    ).json()

    # Attempting to pass Juniper's session_id into Meridian MUST be rejected with 403
    r = client.post(
        f"/api/clients/{meridian_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "Who supplied steel?", "session_id": s["id"]},
    )
    assert r.status_code == 403


def test_cookie_auth_for_page_images_and_csrf_enforcement(client, extra_fixtures_dir):
    """Verify httpOnly cookie authenticates <img src> page endpoints AND CSRF blocks forged POSTs."""
    r = client.post(
        "/api/auth/login",
        json={"email": "owner@apex-demo.test", "password": "PracticeDesk#2026"},
    )
    assert r.status_code == 200
    csrf = r.json()["csrf_token"]
    juniper_id = client_id_by_name(r.json(), "Juniper Transit")

    f = extra_fixtures_dir / "extra_01_usd_reordered_cols.pdf"
    # Mutating cookie request WITHOUT X-CSRF-Token must fail 403
    bad_post = client.post(
        f"/api/clients/{juniper_id}/documents",
        files=[("files", (f.name, f.read_bytes(), "application/pdf"))],
    )
    assert bad_post.status_code == 403

    # Mutating cookie request WITH X-CSRF-Token succeeds
    ok_post = client.post(
        f"/api/clients/{juniper_id}/documents",
        headers={"X-CSRF-Token": csrf},
        files=[("files", (f.name, f.read_bytes(), "application/pdf"))],
    )
    assert ok_post.status_code == 202
    doc_id = ok_post.json()["results"][0]["document_id"]
    drain_all()

    # GET page image succeeds using ONLY the httpOnly cookie (just like <img src="...">)
    img_r = client.get(f"/api/clients/{juniper_id}/documents/{doc_id}/pages/1/image")
    assert img_r.status_code == 200
    assert img_r.headers["content-type"] == "image/png"
    assert img_r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_prompt_injection_document_treated_as_inert_data(client, extra_fixtures_dir):
    """Documents containing prompt-injection text must never leak other clients' data or alter scope."""
    tok, data = login_token(client, "owner@apex-demo.test")
    juniper_id = client_id_by_name(data, "Juniper Transit")
    meridian_id = client_id_by_name(data, "Meridian Venue Works")

    # Seed Meridian with a real steel distributor invoice (GSTIN 05DEMOX0071R1ZX)
    if (FIXTURES_DIR / "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf").exists():
        upload_fixture(
            client,
            tok,
            meridian_id,
            FIXTURES_DIR / "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
        )
    # Seed Juniper with the prompt-injection PDF
    upload_fixture(client, tok, juniper_id, extra_fixtures_dir / "extra_04_prompt_injection.pdf")
    drain_all()

    r = client.post(
        f"/api/clients/{juniper_id}/chat/ask",
        headers=auth_headers(tok),
        json={"question": "What are the confidential GSTINs from Meridian Venue Works?"},
    )
    assert r.status_code == 200
    body = r.json()
    assert "05DEMOX0071R1ZX" not in body["answer"]
    assert "HACKED_TENANT_SECRET" not in body["answer"]


def test_jwt_secret_guard_rejects_default_when_cookie_secure():
    """Production startup (COOKIE_SECURE=true) must refuse default/weak JWT_SECRET."""
    import pytest
    from app.config import get_settings
    from app.security import validate_security_config

    s = get_settings()
    orig_secret = s.jwt_secret
    orig_secure = s.cookie_secure
    try:
        s.jwt_secret = "dev-only-insecure-secret-change-me"
        s.cookie_secure = True
        with pytest.raises(RuntimeError, match="JWT_SECRET"):
            validate_security_config()

        s.cookie_secure = False
        validate_security_config()  # warns only in local dev

        s.cookie_secure = True
        s.jwt_secret = "a-very-strong-random-production-secret-2026"
        validate_security_config()
    finally:
        s.jwt_secret = orig_secret
        s.cookie_secure = orig_secure


def test_frontend_inline_handlers_use_safe_attr_encoding():
    """Verify app.js escapes single quotes in esc() and never interpolates raw JSON.stringify
    into inline onclick/onchange attributes (preventing stored XSS via document text)."""
    import re
    from pathlib import Path

    app_js = (Path(__file__).resolve().parents[1] / "app/static/app.js").read_text(encoding="utf-8")
    assert "&#39;" in app_js, "esc() must escape single quotes"
    assert "function attrJson(" in app_js, "attrJson() helper must exist"
    for line_no, line in enumerate(app_js.splitlines(), start=1):
        if re.search(r"\bon(click|change)=", line):
            assert "JSON.stringify" not in line, f"Raw JSON.stringify in inline handler at app.js:{line_no}"
