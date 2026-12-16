"""Shared pytest fixtures: isolated per-test database (SQLite by default, or TEST_DATABASE_URL
for PostgreSQL CI matrix), clean caches & rate limits, and helper auth/upload functions."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.db import SessionLocal, init_db, rebind
from app.llm import breaker
from app.main import app
from app.retrieval.cache import query_embed_cache, retrieval_cache
from app.security import rate_limiter
from app.seed import ensure_demo_tenants
from scripts.generate_extra_fixtures import generate_all

FIXTURES_DIR = ROOT / "demo_fixtures"


@pytest.fixture(scope="session")
def extra_fixtures_dir(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("extra_fixtures")
    generate_all(str(d))
    return d


@pytest.fixture()
def client(tmp_path):
    """Fresh isolated DB + TestClient for every test (offline/deterministic LLM disabled)."""
    s = get_settings()
    orig_key = s.gemini_api_key
    orig_inproc = s.run_worker_in_process
    orig_seed = s.seed_demo_tenants
    orig_fault = s.allow_fault_injection
    orig_max_docs = s.max_docs_per_client

    test_db_url = os.getenv("TEST_DATABASE_URL")
    if test_db_url:
        # Clean schema for PostgreSQL CI runs
        rebind(test_db_url)
        from app.db import Base, engine

        Base.metadata.drop_all(engine)
    else:
        db_file = tmp_path / "test_pd.db"
        rebind(f"sqlite:///{db_file.as_posix()}")

    s.gemini_api_key = ""  # deterministic offline mode for CI unit/integration tests
    s.run_worker_in_process = False
    s.seed_demo_tenants = True
    s.allow_fault_injection = True
    rate_limiter.enabled = False
    rate_limiter.reset()
    retrieval_cache.clear()
    query_embed_cache.clear()
    breaker.reset()

    init_db()
    with SessionLocal() as db:
        ensure_demo_tenants(db)

    with TestClient(app) as tc:
        yield tc

    s.gemini_api_key = orig_key
    s.run_worker_in_process = orig_inproc
    s.seed_demo_tenants = orig_seed
    s.allow_fault_injection = orig_fault
    s.max_docs_per_client = orig_max_docs
    rate_limiter.enabled = True


def login_token(tc: TestClient, email: str, password: str | None = None) -> tuple[str, dict]:
    pwd = password or get_settings().demo_password
    r = tc.post("/api/auth/login", json={"email": email, "password": pwd})
    assert r.status_code == 200, r.text
    data = r.json()
    return data["access_token"], data


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def client_id_by_name(login_data: dict, name: str) -> str:
    for c in login_data["clients"]:
        if c["name"] == name:
            return c["id"]
    raise AssertionError(f"Client {name!r} not in {login_data['clients']}")


def upload_fixture(
    tc: TestClient,
    token: str,
    client_id: str,
    path: Path,
    *,
    filename: str | None = None,
    mime: str = "application/pdf",
    fault_inject: str | None = None,
):
    qs = f"?simulate_transient_failure={fault_inject}" if fault_inject else ""
    return tc.post(
        f"/api/clients/{client_id}/documents{qs}",
        headers=auth_headers(token),
        files=[("files", (filename or path.name, path.read_bytes(), mime))],
    )
