"""FastAPI entrypoint for Practice Desk.
- Structured JSON request logging (request_id, method, path, status, ms, firm_id; NEVER logs document contents).
- Initializes DB schema (Postgres GIN tsvector or SQLite WAL + FTS5) and idempotent demo tenants on boot.
- Serves REST APIs + single-page Web UI."""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .db import SessionLocal, init_db, is_postgres
from .routers import auth as auth_router
from .routers import chat as chat_router
from .routers import documents as docs_router
from .routers import firm as firm_router
from .security import validate_security_config
from .seed import ensure_demo_tenants
from .worker.__main__ import run_worker_loop

logging.basicConfig(
    level=logging.INFO,
    format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
)
log = logging.getLogger("practice_desk.api")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    s = get_settings()
    validate_security_config()
    init_db()
    if s.seed_demo_tenants:
        db = SessionLocal()
        try:
            ensure_demo_tenants(db)
        finally:
            db.close()

    stop_worker: threading.Event | None = None
    worker_thread: threading.Thread | None = None
    if s.run_worker_in_process:
        stop_worker = threading.Event()
        worker_thread = threading.Thread(
            target=run_worker_loop, args=(stop_worker,), daemon=True, name="inproc-worker"
        )
        worker_thread.start()

    log.info(
        "app_started db=%s llm_enabled=%s in_process_worker=%s",
        "postgres" if is_postgres() else "sqlite",
        s.llm_enabled,
        s.run_worker_in_process,
    )
    yield

    if stop_worker and worker_thread:
        stop_worker.set()
        worker_thread.join(timeout=3)


app = FastAPI(
    title="Practice Desk — Document Intelligence for Accountants",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    t0 = time.monotonic()
    response = await call_next(request)
    ms = int((time.monotonic() - t0) * 1000)
    response.headers["X-Request-ID"] = req_id
    firm_id = getattr(request.state, "firm_id", "-")
    if not request.url.path.startswith("/static"):
        log.info(
            "http_req req_id=%s method=%s path=%s status=%s ms=%s firm=%s",
            req_id,
            request.method,
            request.url.path,
            response.status_code,
            ms,
            firm_id,
        )
    return response


@app.get("/api/health")
def health():
    s = get_settings()
    return {
        "status": "ok",
        "db": "postgres" if is_postgres() else "sqlite",
        "llm_enabled": s.llm_enabled,
        "models": {
            "vision": s.vision_model,
            "chat": s.chat_model,
            "embed": s.embed_model,
        },
    }


app.include_router(auth_router.router)
app.include_router(firm_router.router)
app.include_router(docs_router.router)
app.include_router(chat_router.router)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.exception_handler(Exception)
async def unhandled_exc_handler(request: Request, exc: Exception):
    log.exception("unhandled_error path=%s err=%s", request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
