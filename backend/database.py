"""
database.py — MongoDB collections with safe lazy initialization.
"""
import logging
import os

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()
logger = logging.getLogger(__name__)

MONGO_URI = os.getenv("MONGO_URI", "").strip()
DB_NAME = os.getenv("MONGO_DB_NAME", "buyera_ai").strip() or "buyera_ai"


def _create_client(uri: str):
    if not uri:
        return None
    return MongoClient(
        uri,
        serverSelectionTimeoutMS=int(os.getenv("MONGO_TIMEOUT_MS", "5000")),
        connectTimeoutMS=int(os.getenv("MONGO_TIMEOUT_MS", "5000")),
    )


client = _create_client(MONGO_URI)
db = client[DB_NAME] if client is not None else None

# Collections (None only when MONGO_URI is not configured, e.g. unit tests)
leads_collection = db["leads"] if db is not None else None
search_state_collection = db["search_state"] if db is not None else None
users_collection = db["users"] if db is not None else None


def init_indexes() -> dict:
    """Create required MongoDB indexes and remove legacy conflicting indexes.

    Safe to call from FastAPI startup or an authenticated admin endpoint.
    """
    if db is None:
        return {"status": "skipped", "reason": "MONGO_URI not configured"}

    results: dict = {}
    for _idx in ("query_1", "user_id_1_query_1"):
        try:
            search_state_collection.drop_index(_idx)
            results[f"dropped_{_idx}"] = True
        except Exception:
            results[f"dropped_{_idx}"] = False

    try:
        leads_collection.create_index("company")
        leads_collection.create_index("website")
        leads_collection.create_index("user_id")
        leads_collection.create_index([("user_id", 1), ("searched_query", 1), ("created_at", -1)])
        leads_collection.create_index([("user_id", 1), ("website", 1)])
        leads_collection.create_index([("user_id", 1), ("final_score", -1)])
        leads_collection.create_index([("search_job_id", 1), ("result_index", 1)])
        leads_collection.create_index([("user_id", 1), ("channel_type", 1)])
        leads_collection.create_index([("user_id", 1), ("industry_detected", 1)])
        leads_collection.create_index([("user_id", 1), ("city", 1)])
        users_collection.create_index("username", unique=True)
        users_collection.create_index("user_id", unique=True)
        search_state_collection.create_index("state_key", unique=True)
        results["status"] = "ok"
    except Exception as exc:
        logger.warning("Index creation skipped: %s", exc)
        results["status"] = "error"
        results["detail"] = str(exc)

    return results
