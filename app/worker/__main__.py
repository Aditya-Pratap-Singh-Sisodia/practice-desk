"""Standalone background worker OS process (`python -m app.worker`).
Runs completely outside the Uvicorn API process so heavy PDF/OCR work never stalls queries."""
from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

from ..config import get_settings
from ..db import init_db
from .pipeline import process_job
from .queue import claim_next_job, recover_stale_leases

log = logging.getLogger("practice_desk.worker")


def run_once(worker_id: str = "test-worker") -> bool:
    """Claim and run at most one due job synchronously. Handy for tests and CLI tools."""
    job_id = claim_next_job(worker_id)
    if not job_id:
        return False
    process_job(job_id, worker_id)
    return True


def drain_all(worker_id: str = "test-worker", max_steps: int = 100) -> int:
    """Process all currently due jobs synchronously (for tests)."""
    count = 0
    for _ in range(max_steps):
        if not run_once(worker_id):
            break
        count += 1
    return count


def run_worker_loop(stop_event: threading.Event | None = None) -> None:
    s = get_settings()
    stop = stop_event or threading.Event()
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    slots = max(1, s.worker_slots)

    init_db()
    recovered = recover_stale_leases()
    log.info("worker_started worker_id=%s slots=%s per_firm_cap=%s recovered=%s", worker_id, slots, s.max_active_jobs_per_firm, recovered)

    last_recovery = time.monotonic()
    active: set[Future] = set()

    with ThreadPoolExecutor(max_workers=slots, thread_name_prefix="pd-worker") as pool:
        while not stop.is_set():
            # Prune completed futures.
            done = {f for f in active if f.done()}
            for f in done:
                active.discard(f)
                try:
                    f.result()
                except Exception:
                    log.exception("worker_future_unhandled_error")

            # Periodically recover crashed workers' expired leases.
            if time.monotonic() - last_recovery >= 30.0:
                try:
                    recover_stale_leases()
                except Exception:
                    log.exception("stale_lease_recovery_error")
                last_recovery = time.monotonic()

            claimed_any = False
            while len(active) < slots and not stop.is_set():
                try:
                    job_id = claim_next_job(worker_id)
                except Exception:
                    log.exception("claim_error")
                    break
                if not job_id:
                    break
                claimed_any = True
                active.add(pool.submit(process_job, job_id, worker_id))

            if not claimed_any:
                stop.wait(s.poll_interval_s)

    log.info("worker_stopped worker_id=%s", worker_id)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    )
    stop = threading.Event()

    def _handle(signum, _frame):  # noqa: ANN001
        log.info("worker_signal_received sig=%s", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)
    run_worker_loop(stop)


if __name__ == "__main__":
    main()
