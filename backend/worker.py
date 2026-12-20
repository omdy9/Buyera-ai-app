"""
worker.py — Persistent MongoDB job worker for Buyera AI.

Run as a separate Render background worker (or process):
    python -m backend.worker

Features:
- Claims queued `search` and `assistant` jobs atomically from MongoDB
- Recovers stale jobs left running after worker restarts
- Updates heartbeats and persists completion/failure state idempotently
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("buyera.worker")

try:
    from .job_store import claim_next_job, recover_stale_jobs, update_job_fields
    from .main import _run_assistant_job, _run_discovery_job
except ImportError:
    from job_store import claim_next_job, recover_stale_jobs, update_job_fields
    from main import _run_assistant_job, _run_discovery_job


POLL_INTERVAL = float(os.getenv("WORKER_POLL_SECONDS", "2.0"))
RECOVERY_INTERVAL = float(os.getenv("WORKER_RECOVERY_SECONDS", "60.0"))


def process_one_job(job: dict) -> None:
    job_id = job["job_id"]
    job_type = job.get("job_type", "search")
    user_id = job.get("user_id", "")

    logger.info("Processing %s job %s (user=%s, attempt=%s)", job_type, job_id, user_id, job.get("attempts", 1))
    if job_type == "assistant":
        _run_assistant_job(job_id, job.get("brief") or {}, user_id)
    else:
        _run_discovery_job(
            job_id=job_id,
            query=job.get("query", ""),
            continue_search=bool(job.get("continue_search", False)),
            scan_all_remaining=bool(job.get("scan_all_remaining", False)),
            country_filter=job.get("country_filter", ""),
            trusted_only=bool(job.get("trusted_only", False)),
            user_id=user_id,
            quality_threshold=int(job.get("quality_threshold", 0)),
        )


def run_forever() -> None:
    worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    logger.info("Buyera worker started (worker_id=%s)", worker_id)
    last_recovery = 0.0

    while True:
        now = time.monotonic()
        if now - last_recovery >= RECOVERY_INTERVAL:
            recovered = recover_stale_jobs()
            if recovered:
                logger.info("Recovered %d stale job(s)", recovered)
            last_recovery = now

        job = claim_next_job(worker_id, job_types=["search", "assistant"])
        if not job:
            time.sleep(POLL_INTERVAL)
            continue

        try:
            process_one_job(job)
        except Exception as exc:
            logger.exception("Unhandled error in worker for job %s: %s", job.get("job_id"), exc)
            update_job_fields(job["job_id"], status="failed", error=str(exc))


if __name__ == "__main__":
    run_forever()

