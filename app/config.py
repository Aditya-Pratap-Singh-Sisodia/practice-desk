"""Central configuration. Every limit the README documents lives here."""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- infrastructure -------------------------------------------------
    database_url: str = "sqlite:///./data/practice_desk.db"
    jwt_secret: str = "dev-only-insecure-secret-change-me"
    session_hours: int = 12
    cookie_secure: bool = False  # set true behind HTTPS (HF Spaces / Render)

    # --- Gemini ----------------------------------------------------------
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    vision_model: str = "gemini-3-flash-preview"
    structure_model: str = "gemini-3.5-flash-lite"
    chat_model: str = "gemini-3.5-flash-lite"
    fallback_models: str = "gemini-3.1-flash-lite,gemini-3-flash-preview,gemini-flash-lite-latest"
    embed_model: str = "gemini-embedding-001"
    embed_dim: int = 768
    gemini_timeout_s: float = 90.0
    breaker_failure_threshold: int = 5
    breaker_cooldown_s: int = 60
    prompt_version: str = "v3"

    # --- input limits ----------------------------------------------------
    max_file_bytes: int = 25 * 1024 * 1024
    max_pdf_pages: int = 60
    max_docs_per_client: int = 50
    max_files_per_batch: int = 20
    max_image_pixels: int = 40_000_000

    # --- worker / queue ---------------------------------------------------
    worker_slots: int = 3
    max_active_jobs_per_firm: int = 2
    job_max_attempts: int = 3
    retry_backoff_s: str = "2,6"  # backoff after attempt 1, 2 ...
    lease_seconds: int = 120
    heartbeat_seconds: int = 20
    poll_interval_s: float = 1.0
    run_worker_in_process: bool = False  # convenience for single-process local dev
    allow_fault_injection: bool = True

    # --- retrieval / cache -------------------------------------------------
    top_k: int = 8
    cache_max_entries: int = 500
    cache_ttl_s: int = 900
    min_lexical_overlap: float = 0.2

    # --- demo -------------------------------------------------------------
    seed_demo_tenants: bool = True
    demo_password: str = "PracticeDesk#2026"

    @property
    def fallback_model_list(self) -> list[str]:
        return [m.strip() for m in self.fallback_models.split(",") if m.strip()]

    @property
    def backoff_schedule(self) -> list[int]:
        return [int(x) for x in self.retry_backoff_s.split(",") if x.strip()]

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.gemini_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
