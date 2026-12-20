"""
ai_tools.py — Controlled backend tool registry for Groq function calling.

Security guarantees:
- Only whitelisted tool names can execute (no arbitrary code or reflection).
- URLs passed to scraping/verification tools are validated via `security.validate_public_url`.
- Mutating operations (`save_lead`) require an authenticated server-side `user` dict.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

try:
    from .cert_checker import check_company_compliance as _check_compliance
    from .database import leads_collection
    from .llm import find_contact_person, validate_and_analyse
    from .scraper_google import deep_crawl, google_search
    from .security import validate_public_url
    from .verifier import verify_email, verify_phone
except ImportError:
    from cert_checker import check_company_compliance as _check_compliance
    from database import leads_collection
    from llm import find_contact_person, validate_and_analyse
    from scraper_google import deep_crawl, google_search
    from security import validate_public_url
    from verifier import verify_email, verify_phone

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# OpenAI / Groq JSON tool schemas
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_companies",
            "description": "Search for B2B companies matching a query and optional country filter.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query describing target companies."},
                    "country_filter": {"type": "string", "description": "Optional country name (e.g. india, uae)."},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scrape_company_website",
            "description": "Safely crawl a public company website (HTTP/HTTPS only) and return extracted text and metadata.",
            "parameters": {
                "type": "object",
                "properties": {
                    "website": {"type": "string", "description": "Public HTTP or HTTPS URL of the company website."},
                },
                "required": ["website"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_company_details",
            "description": "Extract structured company details (industry, channel, products, summary) from scraped text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "company": {"type": "string"},
                    "website": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["query", "company", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_decision_maker",
            "description": "Extract a decision-maker name, title, email, phone, or LinkedIn ONLY if present in source text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "website": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["company", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_contact",
            "description": "Run honest format/MX verification on an email and/or phone number.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "phone": {"type": "string"},
                    "source_url": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_company_compliance",
            "description": "Check Indian public registries (BIS, GST, DGFT, MCA) and identify potential service opportunities.",
            "parameters": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "website": {"type": "string"},
                    "industry": {"type": "string"},
                    "channel_type": {"type": "string"},
                    "country": {"type": "string", "default": "India"},
                },
                "required": ["company"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_lead",
            "description": "Save a discovered B2B lead to the authenticated user's workspace in MongoDB.",
            "parameters": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "website": {"type": "string"},
                    "email": {"type": "string"},
                    "phone": {"type": "string"},
                    "city": {"type": "string"},
                    "country_detected": {"type": "string"},
                    "industry_detected": {"type": "string"},
                    "channel_type": {"type": "string"},
                    "ai_summary": {"type": "string"},
                    "searched_query": {"type": "string"},
                },
                "required": ["company"],
                "additionalProperties": False,
            },
        },
    },
]

ALLOWED_TOOLS = {schema["function"]["name"] for schema in TOOL_SCHEMAS}


def execute_tool(name: str, args: dict[str, Any], *, user: dict | None = None) -> dict[str, Any]:
    """Execute a whitelisted tool with strict input validation and authorization."""
    if name not in ALLOWED_TOOLS:
        raise ValueError(f"Tool '{name}' is not permitted")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object")

    if name == "search_companies":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        max_results = max(1, min(int(args.get("max_results") or 5), 10))
        res = google_search(
            query=query,
            max_results=max_results,
            country_filter=str(args.get("country_filter") or ""),
            quality_threshold=0,
        )
        return {
            "count": len(res.get("companies", [])),
            "companies": [
                {
                    "company": c.get("company", ""),
                    "website": c.get("website", ""),
                    "email": c.get("email", ""),
                    "phone": c.get("phone", ""),
                    "channel_type": c.get("channel_type", ""),
                    "lead_score_100": c.get("lead_score_100", 0),
                }
                for c in (res.get("companies") or [])[:max_results]
            ],
        }

    if name == "scrape_company_website":
        website = str(args.get("website") or "").strip()
        ok, reason = validate_public_url(website)
        if not ok:
            raise ValueError(f"Blocked unsafe URL: {reason}")
        data = deep_crawl(website)
        return {
            "active_website": data.get("active_website", website),
            "scraped_urls": data.get("scraped_urls", []),
            "crawl_provider": data.get("crawl_provider", ""),
            "email": data.get("email", ""),
            "phone": data.get("phone", ""),
            "city": data.get("city", ""),
            "country_detected": data.get("country_detected", ""),
            "channel_type": data.get("channel_type", ""),
            "content_excerpt": str(data.get("content") or "")[:4000],
        }

    if name == "extract_company_details":
        return validate_and_analyse(
            query=str(args.get("query") or ""),
            company=str(args.get("company") or ""),
            website=str(args.get("website") or ""),
            content=str(args.get("content") or ""),
        )

    if name == "find_decision_maker":
        return find_contact_person(
            company=str(args.get("company") or ""),
            website=str(args.get("website") or ""),
            content=str(args.get("content") or ""),
        )

    if name == "verify_contact":
        source_url = str(args.get("source_url") or "")
        out: dict[str, Any] = {}
        if args.get("email"):
            out["email"] = verify_email(str(args["email"]), source_url=source_url)
        if args.get("phone"):
            out["phone"] = verify_phone(str(args["phone"]), source_url=source_url)
        if not out:
            raise ValueError("Provide at least one of 'email' or 'phone'")
        return out

    if name == "check_company_compliance":
        company = str(args.get("company") or "").strip()
        if not company:
            raise ValueError("company is required")
        return _check_compliance(
            company,
            website=str(args.get("website") or ""),
            industry=str(args.get("industry") or ""),
            channel_type=str(args.get("channel_type") or ""),
            country=str(args.get("country") or "India"),
        )

    if name == "save_lead":
        if not user or not user.get("user_id"):
            raise PermissionError("Authentication required to save leads")
        if leads_collection is None:
            raise RuntimeError("Database is not configured")
        company = str(args.get("company") or "").strip()
        if not company:
            raise ValueError("company is required")
        website = str(args.get("website") or "").strip()
        if website:
            ok, reason = validate_public_url(website, resolve_dns=False)
            if not ok:
                raise ValueError(f"Invalid website URL: {reason}")
        doc = {
            "user_id": user["user_id"],
            "company": company[:200],
            "website": website[:500],
            "active_website": website[:500],
            "email": str(args.get("email") or "")[:200],
            "phone": str(args.get("phone") or "")[:60],
            "city": str(args.get("city") or "")[:100],
            "country_detected": str(args.get("country_detected") or "")[:100],
            "industry_detected": str(args.get("industry_detected") or "")[:100],
            "channel_type": str(args.get("channel_type") or "")[:60],
            "ai_summary": str(args.get("ai_summary") or "")[:1000],
            "searched_query": str(args.get("searched_query") or "")[:200],
            "source": "ai_agent_tool",
            "created_at": datetime.now(timezone.utc),
        }
        res = leads_collection.insert_one(doc)
        return {"saved": True, "lead_id": str(res.inserted_id), "company": doc["company"]}

    raise ValueError(f"Unhandled tool: {name}")

