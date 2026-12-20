"""
backend/main.py  –  v3  (per-user lead isolation)
==================================================
"""

from datetime import datetime, timezone
import os
import re
from urllib.parse import urlparse
import threading
import uuid
import logging

from fastapi import FastAPI, HTTPException, Depends, Header, Request
from pydantic import BaseModel

# Keep-alive + durable job persistence
try:
    from keep_alive import start_keep_alive
    from job_store  import (
        create_job, save_job, load_job, load_job_for_user,
        load_job_results, load_recent_jobs, update_job_fields,
    )
    from security   import (
        SlidingWindowRateLimiter, parse_cors_origins,
        sanitize_error, validate_public_url,
    )
except ImportError:
    from .keep_alive import start_keep_alive
    from .job_store  import (
        create_job, save_job, load_job, load_job_for_user,
        load_job_results, load_recent_jobs, update_job_fields,
    )
    from .security   import (
        SlidingWindowRateLimiter, parse_cors_origins,
        sanitize_error, validate_public_url,
    )

# AI Assistant module
try:
    from ai_assistant import generate_next_question, run_verified_research
except ImportError:
    from .ai_assistant import generate_next_question, run_verified_research

if __package__:
    from .database import leads_collection, search_state_collection, init_indexes
    from .nlp import extract_fields, score_match, semantic_similarity
    from .scraper_google import google_search, linkedin_discovery
    from .auth import (
        register_user, login_user, get_current_user, require_admin,
        get_optional_user, create_token,
    )
else:
    from database import leads_collection, search_state_collection, init_indexes
    from nlp import extract_fields, score_match, semantic_similarity
    from scraper_google import google_search, linkedin_discovery
    from auth import (
        register_user, login_user, get_current_user, require_admin,
        get_optional_user, create_token,
    )

app = FastAPI(title="Global B2B Lead Discovery API")

from fastapi.middleware.cors import CORSMiddleware

_ALLOWED_ORIGINS = parse_cors_origins(os.getenv("CORS_ORIGINS"))
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-User-Token", "Authorization"],
)
logger = logging.getLogger("uvicorn.error")

_LOGIN_LIMITER    = SlidingWindowRateLimiter(max_requests=10, window_seconds=60)
_REGISTER_LIMITER = SlidingWindowRateLimiter(max_requests=5, window_seconds=300)

DEFAULT_BATCH_RESULTS        = int(os.getenv("DEFAULT_BATCH_RESULTS", "10"))
MAX_SEARCH_PAGES_PER_REQUEST = int(os.getenv("MAX_SEARCH_PAGES_PER_REQUEST", "10"))
MAX_JOBS_IN_MEMORY           = 200
# "thread" runs jobs in-process (single Render service / local dev).
# "worker" only enqueues to MongoDB for `python -m backend.worker` (recommended for Render worker / Vercel).
JOB_EXECUTION_MODE = os.getenv(
    "JOB_EXECUTION_MODE",
    "worker" if os.getenv("VERCEL") == "1" else "thread",
).strip().lower()

SEARCH_JOBS: dict = {}
SEARCH_JOBS_LOCK  = threading.Lock()

ANONYMOUS = "anonymous"


# ---------------------------------------------------------------------------
# Pydantic request bodies
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    username: str
    password: str
    email:    str = ""

class LoginRequest(BaseModel):
    username: str
    password: str


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

@app.on_event("startup")
def ensure_indexes():
    try:
        res = init_indexes()
        logger.info("MongoDB index check: %s", res.get("status"))
    except Exception as exc:
        logger.warning("Index creation skipped: %s", exc)

    # Render free tier keep-alive only (never on Vercel serverless)
    if os.getenv("VERCEL") != "1" and os.getenv("ENABLE_KEEP_ALIVE", "false").lower() == "true":
        try:
            start_keep_alive()
        except Exception as e:
            logger.warning("Keep-alive failed to start: %s", e)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _domain_from_url(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def _state_key(query: str, country_filter: str = "",
               trusted_only: bool = False, user_id: str = "") -> str:
    return (
        f"{user_id}|{query.strip().lower()}"
        f"|country={country_filter.strip().lower()}"
        f"|trusted={bool(trusted_only)}"
    )


def _existing_domains_for_query(query: str, country_filter: str = "",
                                user_id: str = ANONYMOUS) -> set:
    domains: set = set()
    filters: dict = {
        "user_id":        user_id,
        "searched_query": query,
        "website":        {"$exists": True, "$ne": ""},
    }
    if country_filter:
        filters["country_filter"] = country_filter.strip().lower()
    for row in leads_collection.find(filters, {"_id": 0, "website": 1}):
        domain = _domain_from_url(row.get("website", ""))
        if domain:
            domains.add(domain)
    return domains


def _read_search_state(state_key: str) -> dict:
    state = search_state_collection.find_one({"state_key": state_key}, {"_id": 0})
    if not state:
        return {"next_start": 0, "has_more": True}
    return {"next_start": int(state.get("next_start", 0)),
            "has_more":   bool(state.get("has_more", True))}


def _write_search_state(state_key: str, next_start: int, has_more: bool) -> None:
    if not state_key:
        return
    search_state_collection.update_one(
        {"state_key": state_key},
        {"$set": {
            "state_key":  state_key,
            "next_start": int(next_start),
            "has_more":   bool(has_more),
            "updated_at": datetime.utcnow(),
        }},
        upsert=True,
    )


def _upsert_job(job_id: str, **fields) -> None:
    """Update job state in memory (if present) AND always persist to MongoDB.

    Always calls `update_job_fields` so separate `backend.worker` processes
    (which don't share the API server's in-memory `SEARCH_JOBS`) reliably
    persist queued -> running -> completed/failed transitions and heartbeats.
    """
    fields.setdefault("heartbeat_at", datetime.now(timezone.utc))
    mem_job = None
    with SEARCH_JOBS_LOCK:
        job = SEARCH_JOBS.get(job_id)
        if job:
            job.update(fields)
            mem_job = job

    try:
        update_job_fields(job_id, **fields)
    except Exception:
        pass
    if mem_job is not None:
        try:
            save_job(mem_job)
        except Exception:
            pass


def _append_job_result(job_id: str, lead_doc: dict) -> None:
    lead = dict(lead_doc)
    lead.pop("_id", None)
    with SEARCH_JOBS_LOCK:
        job = SEARCH_JOBS.get(job_id)
        if not job:
            return
        lead["result_index"] = len(job["results"])
        job["results"].append(lead)


def _evict_old_jobs() -> None:
    with SEARCH_JOBS_LOCK:
        if len(SEARCH_JOBS) < MAX_JOBS_IN_MEMORY:
            return
        done = [
            (jid, j["created_at"])
            for jid, j in SEARCH_JOBS.items()
            if j.get("status") in ("completed", "failed")
        ]
        done.sort(key=lambda x: x[1])
        for jid, _ in done[: len(done) // 2]:
            del SEARCH_JOBS[jid]


# ---------------------------------------------------------------------------
# Core discovery logic
# ---------------------------------------------------------------------------

def _build_lead_doc(c: dict, query: str, country_filter: str,
                    user_id: str = ANONYMOUS,
                    search_job_id: str | None = None) -> dict:
    country_match = 0
    if country_filter:
        combined = " ".join([
            str(c.get("company", "")),
            str(c.get("website", "")),
            str(c.get("summary", "")),
            str(c.get("snippet", "")),
            str(c.get("country_detected", "")),
        ]).lower()
        country_match = 1 if country_filter in combined else 0

    compliance      = c.get("compliance", {})
    compliance_gaps = compliance.get("compliance_gaps", [])
    mca             = compliance.get("mca", {})
    incorporation_date = (
        c.get("incorporation_date", "") or mca.get("incorporation_date", "")
    )
    company_type_mca = mca.get("company_type", "")

    doc = {
        "user_id":            user_id,
        "company":            c.get("company", ""),
        "website":            c.get("website", ""),
        "active_website":     c.get("active_website", c.get("website", "")),
        "city":               c.get("city", ""),
        "country_detected":   c.get("country_detected", ""),
        "country_filter":     country_filter,
        "country_match":      country_match,
        "email":              c.get("email", ""),
        "phone":              c.get("phone", ""),
        "contact_person":     c.get("contact_person", ""),
        "contact_email":      c.get("contact_email", c.get("email", "")),
        "linkedin_url":       c.get("linkedin_url", ""),
        "industry_detected":  c.get("industry_detected", ""),
        "product_type":       c.get("product_type", ""),
        "channel_type":       c.get("channel_type", ""),
        "company_size":       c.get("company_size", ""),
        "incorporation_date": incorporation_date,
        "mca_company_type":   company_type_mca,
        "ai_summary":         c.get("summary", ""),
        "products":           c.get("products", []),
        "llm_relevant":       c.get("llm_relevant"),
        "semantic_score":     c.get("semantic_score", 0.0),
        "keyword_score":      c.get("keyword_score", 0.0),
        "domain_authority":   c.get("domain_authority", 0.0),
        "source_reliability": c.get("source_reliability", 0.0),
        "contact_presence":   c.get("contact_presence", 0.0),
        "final_score":        c.get("final_score", 0.0),
        "lead_score_100":     c.get("lead_score_100", round(float(c.get("final_score", 0.0) or 0.0) * 100, 1)),
        "score_breakdown":    c.get("score_breakdown", {}),
        "score_reasons":      c.get("score_reasons", []),
        "missing_info":       c.get("missing_info", []),
        "score_evidence":     c.get("score_evidence", []),
        "scraped_urls":       c.get("scraped_urls", []),
        "crawl_provider":     c.get("crawl_provider", ""),
        "importance":         c.get("importance", "low"),
        "compliance_gaps":    compliance_gaps,
        "opportunities":      compliance.get("opportunities", c.get("opportunities", [])),
        "compliance_score":   compliance.get("compliance_score", 0.0),
        "bis_certified":      compliance.get("bis",  {}).get("certified",  None),
        "gst_registered":     compliance.get("gst",  {}).get("registered", None),
        "iec_found":          compliance.get("dgft", {}).get("iec_found",  None),
        "mca_active":         mca.get("active", None),
        "bis_status":         compliance.get("bis",  {}).get("status", "Not checked"),
        "gst_status":         compliance.get("gst",  {}).get("status", "Not checked"),
        "dgft_status":        compliance.get("dgft", {}).get("status", "Not checked"),
        "mca_status":         mca.get("status", "Not checked"),
        "bis_detail":         compliance.get("bis",  {}).get("detail", ""),
        "gst_detail":         compliance.get("gst",  {}).get("detail", ""),
        "dgft_detail":        compliance.get("dgft", {}).get("detail", ""),
        "mca_detail":         mca.get("detail", ""),
        "compliance_checked": any(
            v.get("checked") for v in [
                compliance.get("bis",  {}),
                compliance.get("gst",  {}),
                compliance.get("dgft", {}),
                compliance.get("mca",  {}),
            ]
        ),
        "searched_query": query,
        "source":         "google_semantic",
        "created_at":     datetime.now(timezone.utc),
    }
    if search_job_id:
        doc["search_job_id"] = search_job_id
    return doc


def _run_discovery(
    query: str,
    continue_search: bool = False,
    scan_all_remaining: bool = False,
    search_job_id: str | None = None,
    country_filter: str = "",
    trusted_only: bool = False,
    user_id: str = ANONYMOUS,
    quality_threshold: int = 0,
) -> dict:
    query          = query.strip()
    country_filter = (country_filter or "").strip().lower()
    sk             = _state_key(query, country_filter, trusted_only, user_id)

    if not query:
        return {"saved": 0, "linkedin_saved": 0, "saved_total": 0,
                "has_more": False, "next_start": 0, "pages_scanned": 0}

    if continue_search:
        state      = _read_search_state(sk)
        next_start = state["next_start"]
        has_more   = state["has_more"]
    else:
        next_start = 0
        has_more   = True
        _write_search_state(sk, next_start=0, has_more=True)

    if continue_search and not has_more:
        return {"saved": 0, "linkedin_saved": 0, "saved_total": 0,
                "has_more": False, "next_start": next_start, "pages_scanned": 0,
                "message": "No more pages left for this query."}

    known_domains    = _existing_domains_for_query(query, country_filter, user_id)
    saved            = 0
    pages_scanned    = 0
    queries_used     = 0
    candidates_found = 0
    linkedin_saved   = 0
    warnings: list[str] = []
    guard            = 0

    while has_more and (scan_all_remaining or saved < DEFAULT_BATCH_RESULTS):
        want   = DEFAULT_BATCH_RESULTS if scan_all_remaining else (DEFAULT_BATCH_RESULTS - saved)
        result = google_search(
            query, max_results=want, start=next_start,
            exclude_domains=known_domains, max_pages=1,
            country_filter=country_filter, trusted_only=trusted_only,
            quality_threshold=quality_threshold,
        )

        # Never silently convert search errors into a successful 0-result run
        if result.get("error"):
            err_msg = str(result["error"])
            if saved == 0:
                raise RuntimeError(err_msg)
            warnings.append(err_msg)
            has_more = False
            break
        if result.get("warning"):
            warnings.append(str(result["warning"]))

        companies         = result.get("companies", [])
        next_start        = int(result.get("next_start", next_start))
        has_more          = bool(result.get("has_more", False))
        pages_scanned    += int(result.get("pages_scanned", 0))
        queries_used     += int(result.get("queries_used", 0))
        candidates_found += int(result.get("candidates_found", len(companies)))

        effective_country = (result.get("effective_country", "") or country_filter).strip().lower()
        if not country_filter and effective_country:
            country_filter = effective_country

        lead_docs = []
        base_idx = saved + linkedin_saved
        for c in companies:
            lead_doc = _build_lead_doc(c, query, country_filter, user_id, search_job_id)
            lead_doc["result_index"] = base_idx + len(lead_docs)
            lead_docs.append(lead_doc)
            saved += 1
            domain = c.get("domain", "") or _domain_from_url(c.get("website", ""))
            if domain:
                known_domains.add(domain)

        if lead_docs:
            leads_collection.insert_many(lead_docs)
            if search_job_id:
                for ld in lead_docs:
                    _append_job_result(search_job_id, ld)
                _upsert_job(
                    search_job_id,
                    saved=saved,
                    linkedin_saved=linkedin_saved,
                    saved_total=saved + linkedin_saved,
                    pages_scanned=pages_scanned,
                    queries_used=queries_used,
                    candidates_found=candidates_found,
                )

        guard += 1
        if guard >= MAX_SEARCH_PAGES_PER_REQUEST:
            has_more = False
            break

    # LinkedIn
    if not continue_search:
        people = linkedin_discovery(query, country_filter=country_filter)
        linkedin_docs = []
        base_idx = saved + linkedin_saved
        for p in people:
            ld = {
                "user_id":        user_id,
                "name":           p.get("name", ""),
                "profile":        p.get("profile", ""),
                "snippet":        p.get("snippet", ""),
                "country_filter": country_filter,
                "searched_query": query,
                "source":         "linkedin_semantic",
                "result_index":   base_idx + len(linkedin_docs),
                "created_at":     datetime.now(timezone.utc),
            }
            if search_job_id:
                ld["search_job_id"] = search_job_id
            linkedin_docs.append(ld)
            linkedin_saved += 1

        if linkedin_docs:
            leads_collection.insert_many(linkedin_docs)
            if search_job_id:
                for ld in linkedin_docs:
                    _append_job_result(search_job_id, ld)

    _write_search_state(sk, next_start=next_start, has_more=has_more)

    out = {
        "saved": saved, "linkedin_saved": linkedin_saved,
        "saved_total": saved + linkedin_saved,
        "has_more": has_more, "next_start": next_start,
        "pages_scanned": pages_scanned,
        "queries_used": queries_used,
        "candidates_found": candidates_found,
        "continue_search": continue_search,
        "scan_all_remaining": scan_all_remaining,
        "country_filter": country_filter, "trusted_only": trusted_only,
    }
    if warnings:
        out["warning"] = "; ".join(warnings[:3])
    return out


def _run_discovery_job(job_id: str, query: str, continue_search: bool,
                       scan_all_remaining: bool, country_filter: str,
                       trusted_only: bool, user_id: str,
                       quality_threshold: int = 0) -> None:
    _upsert_job(job_id, status="running", started_at=datetime.utcnow())
    try:
        result = _run_discovery(
            query=query, continue_search=continue_search,
            scan_all_remaining=scan_all_remaining, search_job_id=job_id,
            country_filter=country_filter, trusted_only=trusted_only,
            user_id=user_id, quality_threshold=quality_threshold,
        )
        _upsert_job(job_id, status="completed", finished_at=datetime.utcnow(), **result)
        logger.info("Job %s (user=%s) completed: saved=%s", job_id, user_id, result.get("saved_total"))
    except Exception as exc:
        logger.exception("Job %s failed: %s", job_id, exc)
        _upsert_job(job_id, status="failed", finished_at=datetime.utcnow(), error=str(exc))


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.post("/auth/register")
def auth_register(body: RegisterRequest, request: Request):
    allowed, retry = _REGISTER_LIMITER.allow(f"reg:{_client_ip(request)}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many registration attempts. Retry in {retry}s.",
            headers={"Retry-After": str(retry)},
        )
    try:
        user = register_user(body.username, body.password, body.email)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    token = create_token(user["user_id"])
    return {**user, "token": token}


@app.post("/auth/login")
def auth_login(body: LoginRequest, request: Request):
    key = f"login:{_client_ip(request)}:{(body.username or '').strip().lower()}"
    allowed, retry = _LOGIN_LIMITER.allow(key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many login attempts. Retry in {retry}s.",
            headers={"Retry-After": str(retry)},
        )
    try:
        return login_user(body.username, body.password)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))


@app.get("/auth/me")
def auth_me(user: dict = Depends(get_current_user)):
    return user


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.get("/")
def home():
    return {"status": "running", "service": "Global Lead Discovery"}


@app.get("/llm/provider")
def llm_provider_info():
    try:
        from llm import get_active_provider
    except ImportError:
        from .llm import get_active_provider
    return get_active_provider()


@app.get("/admin/health")
def health_check(admin: dict = Depends(require_admin)):
    """System health check (admin only — never exposes secret values or previews)."""
    results = {}

    serp_key = os.getenv("SERP_API_KEY", "")
    results["serp_api"] = {"configured": bool(serp_key.strip())}

    try:
        try:
            from .llm import get_all_providers, get_usage_stats
        except ImportError:
            from llm import get_all_providers, get_usage_stats
        results["llm_providers"] = get_all_providers()
        results["llm_usage"] = get_usage_stats()
    except Exception as e:
        results["llm_providers"] = {"error": sanitize_error(e)}

    try:
        try:
            from .database import db
        except ImportError:
            from database import db
        if db is None:
            results["mongodb"] = {"status": "not_configured"}
        else:
            db.command("ping")
            results["mongodb"] = {"status": "connected"}
    except Exception as e:
        results["mongodb"] = {"status": "error", "detail": sanitize_error(e)}

    node_url = os.getenv("NODE_CRAWLER_URL", "").strip().rstrip("/")
    if node_url:
        try:
            import requests as _r
            r = _r.get(f"{node_url}/health", timeout=3)
            results["node_crawler"] = {"status": "ok" if r.status_code == 200 else f"HTTP {r.status_code}"}
        except Exception as e:
            results["node_crawler"] = {"status": "unreachable", "detail": sanitize_error(e)}
    else:
        results["node_crawler"] = {"status": "not_configured"}

    results["firecrawl"] = {"configured": bool(os.getenv("FIRECRAWL_API_KEY", "").strip())}
    results["job_execution_mode"] = JOB_EXECUTION_MODE
    return results


@app.get("/admin/test-llm")
def test_llm(admin: dict = Depends(require_admin)):
    """Admin-only diagnostic testing which configured LLM providers respond."""
    try:
        try:
            from .llm import _call_llm, _get_provider, get_all_providers
        except ImportError:
            from llm import _call_llm, _get_provider, get_all_providers

        providers_status = get_all_providers()
        working, failed = [], []

        for name in ["groq", "deepseek", "grok", "openrouter"]:
            pname, _ = _get_provider(name)
            if not pname:
                failed.append({"provider": name, "reason": "key missing or marked dead"})
                continue
            try:
                result = _call_llm(
                    [{"role": "user", "content": 'Reply with just: {"ok": true}'}],
                    provider_name=name, max_tokens=120, temperature=0.0, retries=1,
                )
                working.append({"provider": name, "response": result[:60]})
            except Exception as e:
                failed.append({"provider": name, "error": sanitize_error(e)})

        return {"working": working, "failed": failed, "providers": providers_status}
    except Exception as e:
        return {"error": sanitize_error(e)}


@app.post("/admin/fix-indexes")
def fix_indexes(admin: dict = Depends(require_admin)):
    """Admin-only maintenance endpoint to rebuild MongoDB indexes."""
    results = init_indexes()
    if search_state_collection is not None:
        deleted = search_state_collection.delete_many(
            {"$or": [
                {"user_id": None},
                {"query": None},
                {"state_key": {"$exists": False}},
            ]}
        )
        results["deleted_bad_docs"] = deleted.deleted_count
    return results


# ---------------------------------------------------------------------------
# Background search
# ---------------------------------------------------------------------------

@app.post("/search/start")
def start_search(
    query: str,
    continue_search: bool = False,
    scan_all_remaining: bool = False,
    country_filter: str = "",
    trusted_only: bool = False,
    quality_threshold: int = 0,
    user: dict = Depends(get_current_user),
):
    query = query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")

    # Fail fast with a clear configuration error instead of queueing a dead 0-result job
    try:
        from .scraper_google import _get_serp_api_key, GoogleSearch as _GS
    except ImportError:
        from scraper_google import _get_serp_api_key, GoogleSearch as _GS
    if not _get_serp_api_key():
        raise HTTPException(
            status_code=503,
            detail="Lead discovery is not configured: SERP_API_KEY is missing on the server.",
        )
    if _GS is None:
        raise HTTPException(
            status_code=503,
            detail="Lead discovery dependency missing: google-search-results is not installed on the server.",
        )

    country_filter = (country_filter or "").strip().lower()
    quality_threshold = max(0, min(int(quality_threshold), 3))
    user_id = user["user_id"]
    _evict_old_jobs()

    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id, "job_type": "search", "query": query, "status": "queued",
        "user_id": user_id,
        "continue_search": continue_search, "scan_all_remaining": scan_all_remaining,
        "country_filter": country_filter, "trusted_only": trusted_only,
        "quality_threshold": quality_threshold,
        "created_at": datetime.now(timezone.utc), "started_at": None, "finished_at": None,
        "saved": 0, "linkedin_saved": 0, "saved_total": 0,
        "has_more": True, "next_start": 0, "pages_scanned": 0,
        "queries_used": 0, "candidates_found": 0,
        "error": "", "results": [],
    }
    if JOB_EXECUTION_MODE == "worker":
        try:
            from .job_store import jobs_collection as _jcol
        except ImportError:
            from job_store import jobs_collection as _jcol
        if _jcol is None:
            raise HTTPException(
                status_code=503,
                detail="Background job storage (MongoDB) is not configured for worker mode.",
            )
        create_job(job)
        return {"job_id": job_id, "status": "queued", "execution_mode": "worker",
                "query": query, "continue_search": continue_search, "country_filter": country_filter}

    create_job(job)
    with SEARCH_JOBS_LOCK:
        SEARCH_JOBS[job_id] = job

    worker = threading.Thread(
        target=_run_discovery_job,
        args=(job_id, query, continue_search, scan_all_remaining,
              country_filter, trusted_only, user_id, quality_threshold),
        daemon=True,
    )
    worker.start()
    return {"job_id": job_id, "status": "started", "execution_mode": "thread",
            "query": query, "continue_search": continue_search, "country_filter": country_filter}


_QUEUED_STALE_SECONDS = max(30, int(os.getenv("JOB_QUEUED_STALE_SECONDS", "120")))
_RUNNING_STALE_SECONDS = max(120, int(os.getenv("JOB_STALE_MINUTES", "15")) * 60)


def _annotate_job_health(payload: dict) -> dict:
    """Add `elapsed_seconds` and `stale` flags so clients never spin forever."""
    status = payload.get("status", "")
    now = datetime.now(timezone.utc)
    ref = payload.get("heartbeat_at") or payload.get("started_at") or payload.get("created_at")
    if isinstance(ref, str):
        try:
            ref = datetime.fromisoformat(ref.replace("Z", "+00:00"))
        except Exception:
            ref = None
    if isinstance(ref, datetime):
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        elapsed = max(0, int((now - ref).total_seconds()))
        payload["elapsed_seconds"] = elapsed
        if status == "queued" and elapsed >= _QUEUED_STALE_SECONDS:
            payload["stale"] = True
            payload.setdefault(
                "warning",
                "Job has been queued for an extended time. Confirm the background worker is running.",
            )
        elif status == "running" and elapsed >= _RUNNING_STALE_SECONDS:
            payload["stale"] = True
            payload.setdefault(
                "warning",
                "Job heartbeat is stale. The worker may have restarted or timed out.",
            )
        else:
            payload["stale"] = False
    return payload


def _get_job_payload(job_id: str, user: dict) -> dict:
    """Read job metadata. In worker mode MongoDB is authoritative (no stale memory shadow)."""
    if JOB_EXECUTION_MODE != "worker":
        with SEARCH_JOBS_LOCK:
            mem = SEARCH_JOBS.get(job_id)
            if mem:
                if mem.get("user_id") != user["user_id"] and user.get("role") != "admin":
                    raise HTTPException(status_code=403, detail="access denied")
                payload = {k: v for k, v in mem.items() if k != "results"}
                payload["results_count"] = len(mem.get("results", []))
                return _annotate_job_health(payload)

    try:
        db_job = load_job_for_user(job_id, user)
    except PermissionError:
        raise HTTPException(status_code=403, detail="access denied")
    if not db_job:
        # Fallback to memory only if DB didn't have it (e.g. unit tests)
        with SEARCH_JOBS_LOCK:
            mem = SEARCH_JOBS.get(job_id)
            if mem:
                if mem.get("user_id") != user["user_id"] and user.get("role") != "admin":
                    raise HTTPException(status_code=403, detail="access denied")
                payload = {k: v for k, v in mem.items() if k != "results"}
                payload["results_count"] = len(mem.get("results", []))
                return _annotate_job_health(payload)
        raise HTTPException(status_code=404, detail="job not found")
    return _annotate_job_health(db_job)


@app.get("/search/status/{job_id}")
def search_status(job_id: str, user: dict = Depends(get_current_user)):
    payload = _get_job_payload(job_id, user)
    payload["ask_continue"] = bool(
        payload.get("status") == "completed" and payload.get("has_more")
    )
    return payload


@app.get("/search/results/{job_id}")
def search_results(job_id: str, since: int = 0, limit: int = 200,
                   user: dict = Depends(get_current_user)):
    # Enforce ownership (works for both in-memory and MongoDB jobs)
    _get_job_payload(job_id, user)
    with SEARCH_JOBS_LOCK:
        job = SEARCH_JOBS.get(job_id)
        if job and job.get("results"):
            total = len(job["results"])
            start_idx = max(0, min(int(since), total))
            cap = max(1, min(int(limit), 1000))
            items = job["results"][start_idx : start_idx + cap]
            return {"job_id": job_id, "results": items,
                    "next_since": start_idx + len(items), "total": total}

    items, total = load_job_results(job_id, since=since, limit=limit)
    start_idx = max(0, min(int(since), total))
    return {"job_id": job_id, "results": items,
            "next_since": start_idx + len(items), "total": total}


@app.get("/search/more-like-this/{job_id}")
def search_more_like_this(job_id: str, result_index: int, limit: int = 5,
                          user: dict = Depends(get_current_user)):
    # Enforce ownership for both in-memory and MongoDB jobs
    _get_job_payload(job_id, user)
    results = []
    with SEARCH_JOBS_LOCK:
        job = SEARCH_JOBS.get(job_id)
        if job and job.get("results"):
            results = list(job.get("results", []))
    if not results:
        results, _ = load_job_results(job_id, since=0, limit=500)

    seed = next(
        (r for r in results if int(r.get("result_index", -1)) == int(result_index)), None)
    if not seed:
        raise HTTPException(status_code=404, detail="seed result not found")

    seed_text = " ".join(filter(None, [
        seed.get("company", ""), seed.get("ai_summary", ""),
        " ".join(seed.get("products", []) if isinstance(seed.get("products"), list) else []),
    ]))

    scored = []
    for row in results:
        if row.get("source") == "linkedin_semantic":
            continue
        if int(row.get("result_index", -1)) == int(result_index):
            continue
        row_text = " ".join(filter(None, [
            row.get("company", ""), row.get("ai_summary", ""),
            " ".join(row.get("products", []) if isinstance(row.get("products"), list) else []),
        ]))
        sim     = max(0.0, float(semantic_similarity(seed_text, row_text)))
        blended = round((0.7 * sim) + (0.3 * float(row.get("final_score", 0) or 0)), 3)
        item    = dict(row)
        item["similarity_score"]     = round(sim, 3)
        item["more_like_this_score"] = blended
        scored.append(item)

    scored.sort(key=lambda x: x.get("more_like_this_score", 0), reverse=True)
    return {"job_id": job_id, "seed_result_index": int(result_index),
            "results": scored[: max(1, min(int(limit), 20))]}


# ---------------------------------------------------------------------------
# AI Assistant — adaptive question flow
# ---------------------------------------------------------------------------

class AssistantTurn(BaseModel):
    question: str = ""
    answer:   str = ""
    field:    str = ""

class AssistantAskRequest(BaseModel):
    history: list[AssistantTurn] = []


@app.post("/assistant/ask")
def assistant_ask(body: AssistantAskRequest,
                  user: dict = Depends(get_current_user)):
    """
    Stateless — frontend sends the full conversation history each time,
    backend returns either the next question or a "ready" signal with
    the completed brief.
    """
    history = [t.dict() for t in body.history]
    result  = generate_next_question(history)
    return result


# ---------------------------------------------------------------------------
# AI Assistant — verified-only research job
# ---------------------------------------------------------------------------

class AssistantResearchRequest(BaseModel):
    brief: dict


def _run_assistant_job(job_id: str, brief: dict, user_id: str) -> None:
    _upsert_job(job_id, status="running", started_at=datetime.utcnow())

    def _progress(stage: str, detail: dict):
        _upsert_job(job_id, stage=stage, stage_detail=detail)

    try:
        result = run_verified_research(brief, progress_cb=_progress, run_compliance=True)

        # Persist verified leads the same way normal search results are saved,
        # tagged so they're distinguishable in the UI/DB.
        docs = []
        for idx, c in enumerate(result["verified_leads"]):
            doc = _build_lead_doc(c, result["query_used"], brief.get("location", ""),
                                  user_id, search_job_id=job_id)
            doc["source"] = "ai_assistant_verified"
            doc["result_index"] = idx
            doc["email_verification"] = c.get("email_verification", {})
            doc["phone_verification"] = c.get("phone_verification", {})
            docs.append(doc)
        if docs:
            leads_collection.insert_many(docs)
            for d in docs:
                _append_job_result(job_id, d)

        _upsert_job(
            job_id, status="completed", finished_at=datetime.utcnow(),
            verified_count=result["verified_count"],
            rejected_count=result["rejected_count"],
            total_candidates=result["total_candidates"],
            saved_total=len(docs),
        )
        logger.info("Assistant job %s (user=%s) done: %d/%d verified",
                   job_id, user_id, result["verified_count"], result["total_candidates"])
    except Exception as exc:
        logger.exception("Assistant job %s failed: %s", job_id, exc)
        _upsert_job(job_id, status="failed", finished_at=datetime.utcnow(), error=str(exc))


@app.post("/assistant/research")
def assistant_research(body: AssistantResearchRequest,
                       user: dict = Depends(get_current_user)):
    missing = [f for f in ["industry_or_service", "location", "channel_type"]
               if not str(body.brief.get(f, "")).strip()]
    if missing:
        raise HTTPException(status_code=400,
                           detail=f"Brief is missing required fields: {missing}")

    user_id = user["user_id"]
    _evict_old_jobs()

    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id, "job_type": "assistant",
        "query": body.brief.get("industry_or_service", ""),
        "status": "queued", "user_id": user_id, "brief": body.brief,
        "created_at": datetime.now(timezone.utc), "started_at": None, "finished_at": None,
        "verified_count": 0, "rejected_count": 0, "total_candidates": 0,
        "saved_total": 0, "stage": "queued", "stage_detail": {},
        "error": "", "results": [],
    }
    if JOB_EXECUTION_MODE == "worker":
        try:
            from .job_store import jobs_collection as _jcol
        except ImportError:
            from job_store import jobs_collection as _jcol
        if _jcol is None:
            raise HTTPException(
                status_code=503,
                detail="Background job storage (MongoDB) is not configured for worker mode.",
            )
        create_job(job)
        return {"job_id": job_id, "status": "queued", "execution_mode": "worker", "brief": body.brief}

    create_job(job)
    with SEARCH_JOBS_LOCK:
        SEARCH_JOBS[job_id] = job

    worker = threading.Thread(
        target=_run_assistant_job, args=(job_id, body.brief, user_id), daemon=True)
    worker.start()
    return {"job_id": job_id, "status": "started", "execution_mode": "thread", "brief": body.brief}


@app.get("/assistant/status/{job_id}")
def assistant_status(job_id: str, user: dict = Depends(get_current_user)):
    return _get_job_payload(job_id, user)


class AssistantAgentRequest(BaseModel):
    message: str
    complex_task: bool = False
    max_iterations: int = 4


@app.post("/assistant/agent")
def assistant_agent(body: AssistantAgentRequest, user: dict = Depends(get_current_user)):
    """Execute a Groq function-calling agent turn using controlled backend tools."""
    prompt = (body.message or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="message is required")

    try:
        from .ai_tools import TOOL_SCHEMAS, execute_tool
        from .llm import run_tool_loop
    except ImportError:
        from ai_tools import TOOL_SCHEMAS, execute_tool
        from llm import run_tool_loop

    system_msg = (
        "You are Buyera AI, a B2B lead discovery and company intelligence assistant. "
        "Use the provided tools to search real companies, scrape public websites, verify contacts honestly, "
        "and check compliance signals. Never invent facts, emails, phone numbers, or claim MX-only checks "
        "prove mailbox deliverability. Never treat missing registry lookups as confirmed violations."
    )

    try:
        return run_tool_loop(
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": prompt},
            ],
            tools=TOOL_SCHEMAS,
            tool_executor=lambda name, args: execute_tool(name, args, user=user),
            complex_task=body.complex_task,
            max_iterations=max(1, min(int(body.max_iterations), 5)),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=sanitize_error(exc))


# ---------------------------------------------------------------------------
# Leads read — ALL filtered by user_id
# ---------------------------------------------------------------------------

def _user_base_filter(user: dict, country_filter: str = "") -> dict:
    f: dict = {}
    if user.get("role") != "admin":
        f["user_id"] = user["user_id"]
    if country_filter:
        f["country_filter"] = country_filter.strip().lower()
    return f


@app.get("/leads")
def get_leads(
    query: str = "", source: str = "", country_filter: str = "",
    min_score: float = 0.0, skip: int = 0, limit: int = 1000,
    user: dict = Depends(get_current_user),
):
    filters = _user_base_filter(user, country_filter)
    if query:
        filters["searched_query"] = query
    if source:
        filters["source"] = source
    if min_score > 0:
        filters["final_score"] = {"$gte": float(min_score)}

    cursor = (
        leads_collection.find(filters, {"_id": 0})
        .sort("final_score", -1)
        .skip(max(0, int(skip)))
        .limit(max(1, min(int(limit), 2000)))
    )
    return list(cursor)


@app.get("/leads/by-channel")
def leads_by_channel(
    channel: str, country_filter: str = "",
    min_score: float = 0.0, limit: int = 500,
    user: dict = Depends(get_current_user),
):
    valid = {"Manufacturer", "Importer", "Trader", "Wholesaler", "Distributor", "Retailer"}
    channel = channel.strip().title()
    if channel not in valid:
        raise HTTPException(status_code=400, detail=f"channel must be one of {sorted(valid)}")
    filters = _user_base_filter(user, country_filter)
    filters["channel_type"] = channel
    filters["source"]       = {"$ne": "linkedin_semantic"}
    if min_score > 0:
        filters["final_score"] = {"$gte": float(min_score)}
    cursor = (
        leads_collection.find(filters, {"_id": 0})
        .sort("final_score", -1)
        .limit(max(1, min(int(limit), 2000)))
    )
    return list(cursor)


@app.get("/leads/by-industry")
def leads_by_industry(
    industry: str, country_filter: str = "",
    min_score: float = 0.0, limit: int = 500,
    user: dict = Depends(get_current_user),
):
    filters = _user_base_filter(user, country_filter)
    filters["industry_detected"] = {"$regex": re.escape(industry.strip()), "$options": "i"}
    filters["source"]            = {"$ne": "linkedin_semantic"}
    if min_score > 0:
        filters["final_score"] = {"$gte": float(min_score)}
    cursor = (
        leads_collection.find(filters, {"_id": 0})
        .sort("final_score", -1)
        .limit(max(1, min(int(limit), 2000)))
    )
    return list(cursor)


@app.get("/leads/channel-summary")
def channel_summary(country_filter: str = "",
                    user: dict = Depends(get_current_user)):
    filters = _user_base_filter(user, country_filter)
    filters["source"]       = {"$ne": "linkedin_semantic"}
    filters["channel_type"] = {"$nin": ["", None]}
    pipeline = [
        {"$match": filters},
        {"$group": {"_id": "$channel_type", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    rows = list(leads_collection.aggregate(pipeline))
    return {r["_id"]: r["count"] for r in rows}


@app.post("/leads/enrich-compliance")
def enrich_compliance_background(
    limit: int = 50, country_filter: str = "",
    user: dict = Depends(get_current_user),
):
    try:
        from cert_checker import check_company_compliance
    except ImportError:
        from .cert_checker import check_company_compliance

    filters = _user_base_filter(user, country_filter)
    filters["source"]             = {"$ne": "linkedin_semantic"}
    filters["compliance_checked"] = {"$ne": True}
    filters["company"]            = {"$exists": True, "$ne": ""}

    leads = list(
        leads_collection.find(filters, {"_id": 1, "company": 1, "website": 1})
        .limit(max(1, min(int(limit), 200)))
    )

    def _run(lead):
        compliance      = check_company_compliance(
            lead.get("company", ""), lead.get("website", ""))
        compliance_gaps = compliance.get("compliance_gaps", [])
        mca             = compliance.get("mca", {})
        leads_collection.update_one(
            {"_id": lead["_id"]},
            {"$set": {
                "compliance_gaps":    compliance_gaps,
                "opportunities":      compliance.get("opportunities", []),
                "compliance_score":   compliance.get("compliance_score", 0.0),
                "bis_certified":      compliance.get("bis",  {}).get("certified",  None),
                "gst_registered":     compliance.get("gst",  {}).get("registered", None),
                "iec_found":          compliance.get("dgft", {}).get("iec_found",  None),
                "mca_active":         mca.get("active",     None),
                "bis_status":         compliance.get("bis",  {}).get("status", "Not checked"),
                "gst_status":         compliance.get("gst",  {}).get("status", "Not checked"),
                "dgft_status":        compliance.get("dgft", {}).get("status", "Not checked"),
                "mca_status":         mca.get("status", "Not checked"),
                "bis_detail":         compliance.get("bis",  {}).get("detail",     ""),
                "gst_detail":         compliance.get("gst",  {}).get("detail",     ""),
                "dgft_detail":        compliance.get("dgft", {}).get("detail",     ""),
                "mca_detail":         mca.get("detail",     ""),
                "mca_company_type":   mca.get("company_type", ""),
                "incorporation_date": mca.get("incorporation_date", ""),
                "compliance_checked": True,
            }}
        )

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(_run, leads))

    return {"status": "done", "checked": len(leads)}


@app.get("/leads/gaps")
def get_leads_with_gaps(
    gap: str = "", country_filter: str = "",
    min_score: float = 0.0, importance: str = "",
    skip: int = 0, limit: int = 1000,
    user: dict = Depends(get_current_user),
):
    filters = _user_base_filter(user, country_filter)
    filters["source"]             = {"$ne": "linkedin_semantic"}
    filters["compliance_checked"] = True
    filters["compliance_gaps"]    = {"$exists": True, "$not": {"$size": 0}}
    if gap:
        filters["compliance_gaps"] = gap.strip()
    if min_score > 0:
        filters["final_score"] = {"$gte": float(min_score)}
    if importance:
        filters["importance"] = importance.strip().lower()

    cursor = (
        leads_collection.find(filters, {"_id": 0})
        .sort([("compliance_score", 1), ("final_score", -1)])
        .skip(max(0, int(skip)))
        .limit(max(1, min(int(limit), 2000)))
    )
    return list(cursor)


@app.get("/leads/gap-summary")
def gap_summary(country_filter: str = "",
                user: dict = Depends(get_current_user)):
    filters = _user_base_filter(user, country_filter)
    filters["source"]             = {"$ne": "linkedin_semantic"}
    filters["compliance_checked"] = True
    pipeline = [
        {"$match": filters},
        {"$unwind": {"path": "$compliance_gaps", "preserveNullAndEmptyArrays": False}},
        {"$group": {"_id": "$compliance_gaps", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    rows = list(leads_collection.aggregate(pipeline))
    return {r["_id"]: r["count"] for r in rows}


@app.post("/leads/recheck/{lead_id}")
def recheck_lead(lead_id: str, user: dict = Depends(get_current_user)):
    from bson import ObjectId
    try:
        oid = ObjectId(lead_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid lead_id")
    lead = leads_collection.find_one({"_id": oid})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if lead.get("user_id") != user["user_id"] and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="access denied")

    try:
        from cert_checker import check_company_compliance
    except ImportError:
        from .cert_checker import check_company_compliance

    compliance      = check_company_compliance(
        lead.get("company", ""), lead.get("website", ""))
    compliance_gaps = compliance.get("compliance_gaps", [])
    mca             = compliance.get("mca", {})
    update = {
        "compliance_gaps":    compliance_gaps,
        "opportunities":      compliance.get("opportunities", []),
        "compliance_score":   compliance.get("compliance_score", 0.0),
        "bis_certified":      compliance.get("bis",  {}).get("certified",  None),
        "gst_registered":     compliance.get("gst",  {}).get("registered", None),
        "iec_found":          compliance.get("dgft", {}).get("iec_found",  None),
        "mca_active":         mca.get("active",     None),
        "bis_status":         compliance.get("bis",  {}).get("status", "Not checked"),
        "gst_status":         compliance.get("gst",  {}).get("status", "Not checked"),
        "dgft_status":        compliance.get("dgft", {}).get("status", "Not checked"),
        "mca_status":         mca.get("status", "Not checked"),
        "bis_detail":         compliance.get("bis",  {}).get("detail",     ""),
        "gst_detail":         compliance.get("gst",  {}).get("detail",     ""),
        "dgft_detail":        compliance.get("dgft", {}).get("detail",     ""),
        "mca_detail":         mca.get("detail",     ""),
        "mca_company_type":   mca.get("company_type", ""),
        "incorporation_date": mca.get("incorporation_date", ""),
        "compliance_checked": True,
    }
    leads_collection.update_one({"_id": oid}, {"$set": update})
    return {"status": "rechecked", "compliance_gaps": compliance_gaps}


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

@app.delete("/clear")
def clear(user: dict = Depends(get_current_user)):
    if user.get("role") == "admin":
        leads_collection.delete_many({})
        search_state_collection.delete_many({})
        with SEARCH_JOBS_LOCK:
            SEARCH_JOBS.clear()
        return {"status": "cleared", "scope": "all"}
    else:
        leads_collection.delete_many({"user_id": user["user_id"]})
        search_state_collection.delete_many(
            {"state_key": {"$regex": f"^{re.escape(user['user_id'])}\\|"}}
        )
        with SEARCH_JOBS_LOCK:
            to_del = [jid for jid, j in SEARCH_JOBS.items()
                      if j.get("user_id") == user["user_id"]]
            for jid in to_del:
                del SEARCH_JOBS[jid]
        return {"status": "cleared", "scope": user["user_id"]}


# ---------------------------------------------------------------------------
# Debug endpoint — test SERP API directly
# ---------------------------------------------------------------------------

@app.get("/admin/test-search")
def test_search(
    query: str = "electronics importers india",
    admin: dict = Depends(require_admin),
):
    """Admin-only SERP API diagnostic (never exposes key previews)."""
    try:
        from scraper_google import google_search, SERP_API_KEY
    except ImportError:
        from .scraper_google import google_search, SERP_API_KEY

    return {
        "serp_api_configured": bool(SERP_API_KEY and SERP_API_KEY.strip()),
        "query": query,
        "result": google_search(query, max_results=3),
    }


@app.get("/llm/usage")
def llm_usage(admin: dict = Depends(require_admin)):
    """Admin-only LLM token usage and estimated cost telemetry."""
    try:
        from llm import get_usage_stats
    except ImportError:
        from .llm import get_usage_stats
    return get_usage_stats()


# ---------------------------------------------------------------------------
# Deep Research endpoint
# ---------------------------------------------------------------------------

class ResearchRequest(BaseModel):
    company: str
    website: str = ""
    country: str = "india"
    query:   str = ""

@app.post("/research/deep")
def deep_research_endpoint(body: ResearchRequest,
                           user: dict = Depends(get_current_user)):
    try:
        from deep_research import deep_research
    except ImportError:
        from .deep_research import deep_research
    result = deep_research(
        company=body.company,
        website=body.website,
        country=body.country,
        query=body.query,
    )
    return result


# ---------------------------------------------------------------------------
# Verification endpoint
# ---------------------------------------------------------------------------

class VerifyRequest(BaseModel):
    email:   str = ""
    phone:   str = ""
    website: str = ""

@app.post("/verify/lead")
def verify_lead_endpoint(body: VerifyRequest,
                         user: dict = Depends(get_current_user)):
    try:
        from verifier import verify_lead
    except ImportError:
        from .verifier import verify_lead
    result = verify_lead({
        "email":   body.email,
        "phone":   body.phone,
        "website": body.website,
    })
    return result


# ---------------------------------------------------------------------------
# Directory extraction endpoint
# ---------------------------------------------------------------------------

class DirectoryExtractRequest(BaseModel):
    website:  str
    content:  str = ""
    job_id:   str = ""
    query:    str = ""

@app.post("/leads/extract-directory")
def extract_directory(body: DirectoryExtractRequest,
                      user: dict = Depends(get_current_user)):
    """Extract individual company leads from a directory page."""
    try:
        from llm import extract_directory_companies
    except ImportError:
        from .llm import extract_directory_companies

    # If no content passed, crawl the page safely (SSRF-protected)
    content = body.content
    if not content and body.website:
        ok, reason = validate_public_url(body.website)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Blocked unsafe URL: {reason}")
        try:
            from scraper_google import deep_crawl
        except ImportError:
            from .scraper_google import deep_crawl
        crawl   = deep_crawl(body.website, query=body.query)
        content = crawl.get("content", "")

    companies = extract_directory_companies(body.website, content)

    # Save extracted companies as leads
    saved = 0
    if companies:
        from datetime import datetime
        docs = []
        for c in companies:
            if not c.get("company"):
                continue
            docs.append({
                "user_id":        user["user_id"],
                "company":        str(c.get("company","")),
                "website":        str(c.get("website","")),
                "phone":          str(c.get("phone","")),
                "email":          str(c.get("email","")),
                "city":           str(c.get("city","")),
                "products":       [c.get("products","")] if c.get("products") else [],
                "ai_summary":     str(c.get("snippet","")),
                "source":         "directory_extracted",
                "directory_source": body.website,
                "searched_query": body.query,
                "final_score":    0.3,
                "importance":     "low",
                "compliance_gaps": [],
                "created_at":     datetime.utcnow(),
            })
        if docs:
            leads_collection.insert_many(docs)
            saved = len(docs)

    return {
        "status":    "done",
        "extracted": len(companies),
        "saved":     saved,
        "companies": companies[:50],
    }


# ---------------------------------------------------------------------------
# LLM providers status endpoint
# ---------------------------------------------------------------------------

@app.get("/llm/providers")
def llm_providers_status():
    try:
        from llm import get_all_providers
    except ImportError:
        from .llm import get_all_providers
    return get_all_providers()


@app.get("/jobs/recent")
def recent_jobs(user: dict = Depends(get_current_user)):
    """Return the user's recent search jobs (survives restarts)."""
    jobs = load_recent_jobs(user["user_id"], limit=20)
    # Also include in-memory jobs not yet persisted
    with SEARCH_JOBS_LOCK:
        mem_ids = {j["job_id"] for j in jobs}
        for jid, j in SEARCH_JOBS.items():
            if j.get("user_id") == user["user_id"] and jid not in mem_ids:
                jobs.append({k: v for k, v in j.items() if k != "results"})
    return sorted(jobs, key=lambda x: str(x.get("created_at","")), reverse=True)[:20]
