"""
job_store.py — Durable MongoDB-backed job queue & persistence
=============================================================
Supports:
- `queued`, `running`, `completed`, `failed` states
- Atomic job claiming (`claim_next_job`) for persistent workers
- Retry tracking & stale-job recovery after worker restarts
- Paginated result retrieval directly from `leads_collection`
- User ownership enforcement
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

try:
    from .database import db, leads_collection
except ImportError:
    from database import db, leads_collection

logger = logging.getLogger(__name__)

jobs_collection = db["search_jobs"] if db is not None else None
DEFAULT_MAX_RETRIES = int(os.getenv("JOB_MAX_RETRIES", "2"))
DEFAULT_STALE_MINUTES = int(os.getenv("JOB_STALE_MINUTES", "15"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def init_job_indexes() -> None:
    if jobs_collection is None:
        return
    try:
        jobs_collection.create_index("job_id", unique=True)
        jobs_collection.create_index([("status", 1), ("created_at", 1)])
        jobs_collection.create_index([("user_id", 1), ("created_at", -1)])
        jobs_collection.create_index(
            "created_at",
            expireAfterSeconds=7 * 24 * 3600,
            name="ttl_7days",
        )
    except Exception as exc:
        logger.warning("Job index creation skipped: %s", exc)


init_job_indexes()


def create_job(job: dict) -> dict:
    """Persist a new queued job to MongoDB (idempotent on job_id)."""
    now = _now()
    doc = {k: v for k, v in job.items() if k != "results"}
    doc.setdefault("status", "queued")
    doc.setdefault("job_type", "search")
    doc.setdefault("attempts", 0)
    doc.setdefault("max_retries", DEFAULT_MAX_RETRIES)
    doc.setdefault("created_at", now)
    doc["updated_at"] = now
    doc.setdefault("results_count", 0)

    if jobs_collection is not None:
        try:
            jobs_collection.update_one(
                {"job_id": doc["job_id"]},
                {"$setOnInsert": doc},
                upsert=True,
            )
        except Exception as exc:
            logger.warning("create_job failed for %s: %s", doc.get("job_id"), exc)
    return doc


def save_job(job: dict) -> None:
    """Upsert job metadata to MongoDB (without full embedded results list)."""
    if jobs_collection is None or not job.get("job_id"):
        return
    doc = {k: v for k, v in job.items() if k not in ("results", "_id")}
    if "results" in job and isinstance(job["results"], list):
        doc["results_count"] = len(job["results"])
    doc["updated_at"] = _now()
    try:
        jobs_collection.update_one(
            {"job_id": job["job_id"]},
            {"$set": doc},
            upsert=True,
        )
    except Exception as exc:
        logger.warning("save_job failed for %s: %s", job.get("job_id"), exc)


def update_job_fields(job_id: str, **fields) -> None:
    """Atomically update specific metadata fields on a job."""
    if jobs_collection is None or not job_id:
        return
    fields["updated_at"] = _now()
    try:
        jobs_collection.update_one({"job_id": job_id}, {"$set": fields})
    except Exception as exc:
        logger.warning("update_job_fields failed for %s: %s", job_id, exc)


def load_job(job_id: str) -> dict | None:
    """Load job metadata from MongoDB."""
    if jobs_collection is None or not job_id:
        return None
    try:
        return jobs_collection.find_one({"job_id": job_id}, {"_id": 0})
    except Exception as exc:
        logger.warning("load_job failed for %s: %s", job_id, exc)
        return None


def load_job_for_user(job_id: str, user: dict) -> dict | None:
    """Load a job only if owned by user or user is admin.

    Raises PermissionError if job exists but belongs to another user.
    """
    job = load_job(job_id)
    if not job:
        return None
    if job.get("user_id") != user.get("user_id") and user.get("role") != "admin":
        raise PermissionError("access denied")
    return job


def load_job_results(
    job_id: str,
    *,
    since: int = 0,
    limit: int = 200,
) -> tuple[list[dict], int]:
    """Retrieve persisted results for a job with offset pagination."""
    if leads_collection is None or not job_id:
        return [], 0
    try:
        filt = {"search_job_id": job_id}
        total = leads_collection.count_documents(filt)
        start = max(0, min(int(since), total))
        cap = max(1, min(int(limit), 1000))
        items = list(
            leads_collection.find(filt, {"_id": 0})
            .sort([("result_index", 1), ("created_at", 1)])
            .skip(start)
            .limit(cap)
        )
        return items, total
    except Exception as exc:
        logger.warning("load_job_results failed for %s: %s", job_id, exc)
        return [], 0


def load_recent_jobs(user_id: str, limit: int = 20) -> list:
    """Load recent jobs for a user."""
    if jobs_collection is None:
        return []
    try:
        return list(
            jobs_collection.find({"user_id": user_id}, {"_id": 0})
            .sort("created_at", -1)
            .limit(max(1, min(int(limit), 100)))
        )
    except Exception as exc:
        logger.warning("load_recent_jobs failed for %s: %s", user_id, exc)
        return []


def claim_next_job(worker_id: str, job_types: list[str] | None = None) -> dict | None:
    """Atomically claim the oldest queued job (or return None if queue is empty)."""
    if jobs_collection is None:
        return None
    query: dict = {"status": "queued"}
    if job_types:
        query["job_type"] = {"$in": job_types}
    now = _now()
    try:
        return jobs_collection.find_one_and_update(
            query,
            {
                "$set": {
                    "status": "running",
                    "worker_id": worker_id,
                    "started_at": now,
                    "heartbeat_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
        )
    except Exception as exc:
        logger.warning("claim_next_job failed: %s", exc)
        return None


def recover_stale_jobs(stale_minutes: int = DEFAULT_STALE_MINUTES) -> int:
    """Re-queue or fail jobs stuck in 'running' state after a worker crash/restart."""
    if jobs_collection is None:
        return 0
    cutoff = _now() - timedelta(minutes=max(1, stale_minutes))
    recovered = 0
    try:
        stale = list(
            jobs_collection.find(
                {
                    "status": "running",
                    "$or": [
                        {"heartbeat_at": {"$lt": cutoff}},
                        {"heartbeat_at": {"$exists": False}, "updated_at": {"$lt": cutoff}},
                    ],
                },
                {"_id": 0, "job_id": 1, "attempts": 1, "max_retries": 1},
            )
        )
        for j in stale:
            attempts = int(j.get("attempts", 0))
            max_retries = int(j.get("max_retries", DEFAULT_MAX_RETRIES))
            if attempts < max_retries:
                update_job_fields(j["job_id"], status="queued", worker_id="", error="Recovered after worker timeout")
            else:
                update_job_fields(
                    j["job_id"],
                    status="failed",
                    worker_id="",
                    finished_at=_now(),
                    error="Job exceeded max retries after worker timeout",
                )
            recovered += 1
    except Exception as exc:
        logger.warning("recover_stale_jobs failed: %s", exc)
    return recovered


def cleanup_old_jobs(days: int = 7) -> int:
    """Remove jobs older than N days."""
    if jobs_collection is None:
        return 0
    try:
        cutoff = _now() - timedelta(days=days)
        result = jobs_collection.delete_many({"created_at": {"$lt": cutoff}})
        return result.deleted_count
    except Exception:
        return 0
