"""Gemini REST client (via httpx) with model fallback chain, structured JSON output,
batch embeddings, and a thread-safe circuit breaker exposed to /api/ops."""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from typing import Any

import httpx
import numpy as np

from .config import get_settings

log = logging.getLogger("practice_desk.llm")


class LLMError(RuntimeError):
    pass


class LLMUnavailableError(LLMError):
    """API key not configured."""


class TransientLLMError(LLMError):
    """Timeout, 429, 5xx, network error, or open circuit breaker -> safe to retry later."""

    def __init__(self, message: str, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class CircuitBreaker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self.total_calls = 0
        self.total_errors = 0
        self.last_error: str | None = None

    def _s(self):
        return get_settings()

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if time.monotonic() - self._opened_at >= self._s().breaker_cooldown_s:
                return "half_open"
            return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def cooldown_remaining_s(self) -> int:
        with self._lock:
            if self._opened_at is None:
                return 0
            rem = self._s().breaker_cooldown_s - (time.monotonic() - self._opened_at)
            return max(0, int(rem + 0.999))

    def record_success(self) -> None:
        with self._lock:
            self.total_calls += 1
            self._failures = 0
            self._opened_at = None

    def record_failure(self, err: str) -> None:
        with self._lock:
            self.total_calls += 1
            self.total_errors += 1
            self._failures += 1
            self.last_error = err[:240]
            if self._failures >= self._s().breaker_failure_threshold:
                self._opened_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self.last_error = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            st = "closed"
            cooldown_left = 0
            if self._opened_at is not None:
                elapsed = time.monotonic() - self._opened_at
                if elapsed >= self._s().breaker_cooldown_s:
                    st = "half_open"
                else:
                    st = "open"
                    cooldown_left = int(self._s().breaker_cooldown_s - elapsed)
            return {
                "state": st,
                "consecutive_failures": self._failures,
                "cooldown_remaining_s": cooldown_left,
                "total_calls": self.total_calls,
                "total_errors": self.total_errors,
                "last_error": self.last_error,
            }


breaker = CircuitBreaker()


def _parse_json_lenient(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Attempt to salvage outermost JSON object/array if model added preamble.
        for open_c, close_c in [("{", "}"), ("[", "]")]:
            i = raw.find(open_c)
            j = raw.rfind(close_c)
            if i != -1 and j > i:
                try:
                    return json.loads(raw[i : j + 1])
                except json.JSONDecodeError:
                    pass
        raise


def _extract_response_text(data: dict) -> str:
    cands = data.get("candidates") or []
    if not cands:
        raise TransientLLMError(f"Empty candidates from Gemini: {str(data)[:200]}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    # Skip thought parts if any; return the final non-thought text part.
    texts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    if not texts:
        texts = [p.get("text", "") for p in parts if p.get("text")]
    return "\n".join(texts).strip()


def generate_json(
    *,
    prompt: str,
    model: str | None = None,
    system_instruction: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/png",
    response_schema: dict | None = None,
    temperature: float = 0.0,
    max_output_tokens: int = 8192,
) -> tuple[Any, dict[str, Any]]:
    """Call Gemini generateContent expecting JSON output. Tries fallback models on transient 429/503."""
    s = get_settings()
    if not s.gemini_api_key:
        raise LLMUnavailableError("GEMINI_API_KEY is not configured")
    if not breaker.allow():
        raise TransientLLMError(
            "Gemini circuit breaker is open",
            retry_after_s=max(1, breaker.cooldown_remaining_s()),
        )

    primary = model or s.chat_model
    models_to_try = [primary] + [m for m in s.fallback_model_list if m != primary]

    parts: list[dict[str, Any]] = [{"text": prompt}]
    if image_bytes is not None:
        parts.append(
            {
                "inline_data": {
                    "mime_type": image_mime,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        )

    gen_cfg: dict[str, Any] = {
        "temperature": temperature,
        "responseMimeType": "application/json",
        "maxOutputTokens": max_output_tokens,
    }
    if response_schema is not None:
        gen_cfg["responseSchema"] = response_schema

    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_cfg,
    }
    if system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    headers = {"x-goog-api-key": s.gemini_api_key, "content-type": "application/json"}
    last_err = "unknown error"
    hinted_retry_after: int | None = None

    for m in models_to_try:
        url = f"{s.gemini_base_url}/models/{m}:generateContent"
        # Retry primary once after brief backoff if overloaded (503/429)
        attempts_for_model = 2 if m == primary else 1
        for attempt_i in range(attempts_for_model):
            t0 = time.monotonic()
            try:
                with httpx.Client(timeout=s.gemini_timeout_s) as client:
                    resp = client.post(url, headers=headers, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = f"{m}: {exc}"
                log.warning("gemini_transport_error model=%s err=%s", m, exc)
                break

            ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    raw_text = _extract_response_text(data)
                    parsed = _parse_json_lenient(raw_text)
                except Exception as exc:
                    last_err = f"{m}: invalid JSON ({exc})"
                    log.warning("gemini_json_parse_error model=%s err=%s", m, exc)
                    break
                breaker.record_success()
                usage = data.get("usageMetadata") or {}
                meta = {
                    "model": m,
                    "elapsed_ms": ms,
                    "prompt_tokens": usage.get("promptTokenCount"),
                    "output_tokens": usage.get("candidatesTokenCount"),
                }
                return parsed, meta

            last_err = f"{m}: HTTP {resp.status_code} {resp.text[:180]}"
            if resp.status_code == 429:
                ra_hdr = resp.headers.get("retry-after")
                if ra_hdr and ra_hdr.strip().isdigit():
                    hinted_retry_after = max(hinted_retry_after or 0, int(ra_hdr.strip()))
                else:
                    hinted_retry_after = max(hinted_retry_after or 0, 15)
            if resp.status_code in {429, 503, 504} and attempt_i + 1 < attempts_for_model:
                time.sleep(4.0 if resp.status_code == 429 else 1.5)
                continue
            if resp.status_code in {404, 429, 500, 502, 503, 504}:
                log.warning("gemini_retryable_status model=%s status=%s", m, resp.status_code)
                break
            # 400 (e.g. schema quirk): retry once without responseSchema if present
            if resp.status_code == 400 and "responseSchema" in gen_cfg:
                gen_cfg_fallback = dict(gen_cfg)
                gen_cfg_fallback.pop("responseSchema", None)
                body_fb = dict(body, generationConfig=gen_cfg_fallback)
                try:
                    with httpx.Client(timeout=s.gemini_timeout_s) as client:
                        resp2 = client.post(url, headers=headers, json=body_fb)
                    if resp2.status_code == 200:
                        data = resp2.json()
                        parsed = _parse_json_lenient(_extract_response_text(data))
                        breaker.record_success()
                        usage = data.get("usageMetadata") or {}
                        return parsed, {
                            "model": m,
                            "elapsed_ms": int((time.monotonic() - t0) * 1000),
                            "prompt_tokens": usage.get("promptTokenCount"),
                            "output_tokens": usage.get("candidatesTokenCount"),
                        }
                except Exception:
                    pass
            breaker.record_failure(last_err)
            retry_s = max(hinted_retry_after or 0, breaker.cooldown_remaining_s()) or None
            raise TransientLLMError(last_err, retry_after_s=retry_s)

    breaker.record_failure(last_err)
    retry_s = max(hinted_retry_after or 0, breaker.cooldown_remaining_s()) or None
    raise TransientLLMError(last_err, retry_after_s=retry_s)


def embed_texts(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[np.ndarray]:
    """Batch-embed texts into normalized float32 vectors of length settings.embed_dim."""
    s = get_settings()
    if not texts:
        return []
    if not s.gemini_api_key:
        raise LLMUnavailableError("GEMINI_API_KEY is not configured")
    if not breaker.allow():
        raise TransientLLMError(
            "Gemini circuit breaker is open",
            retry_after_s=max(1, breaker.cooldown_remaining_s()),
        )

    headers = {"x-goog-api-key": s.gemini_api_key, "content-type": "application/json"}
    url = f"{s.gemini_base_url}/models/{s.embed_model}:batchEmbedContents"
    out: list[np.ndarray] = []

    batch_size = 40
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        reqs = [
            {
                "model": f"models/{s.embed_model}",
                "content": {"parts": [{"text": (t or " ")[:6000]}]},
                "taskType": task_type,
                "outputDimensionality": s.embed_dim,
            }
            for t in batch
        ]
        try:
            with httpx.Client(timeout=s.gemini_timeout_s) as client:
                resp = client.post(url, headers=headers, json={"requests": reqs})
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            breaker.record_failure(f"embed: {exc}")
            retry_s = breaker.cooldown_remaining_s() or None
            raise TransientLLMError(f"Embedding transport error: {exc}", retry_after_s=retry_s) from exc

        if resp.status_code != 200:
            err = f"embed HTTP {resp.status_code}: {resp.text[:180]}"
            breaker.record_failure(err)
            ra_hdr = resp.headers.get("retry-after")
            hdr_s = int(ra_hdr.strip()) if (ra_hdr and ra_hdr.strip().isdigit()) else (15 if resp.status_code == 429 else 0)
            retry_s = max(hdr_s, breaker.cooldown_remaining_s()) or None
            raise TransientLLMError(err, retry_after_s=retry_s)

        breaker.record_success()
        embeddings = resp.json().get("embeddings") or []
        for emb in embeddings:
            vec = np.asarray(emb["values"], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec = vec / norm
            out.append(vec)
    return out


def pack_embedding(vec: np.ndarray | None) -> bytes | None:
    if vec is None:
        return None
    return np.asarray(vec, dtype=np.float32).tobytes()


def unpack_embedding(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    return np.frombuffer(blob, dtype=np.float32)
