"""
llm.py — v5 (Groq-primary multi-provider pipeline + real function calling)
==========================================================================

Verified Groq model IDs (checked against api.groq.com/openai/v1/models):
  - Routine / fast (default): openai/gpt-oss-20b
  - Complex reasoning:        openai/gpt-oss-120b
  - Alternative:              qwen/qwen3.8-27b

Provider priority is controlled by `LLM_PROVIDER` (default: `groq`), with
automatic fallback across configured providers:
  groq -> deepseek -> grok -> openrouter
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable

import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Verified Groq model catalog
# ---------------------------------------------------------------------------
GROQ_VERIFIED_MODELS = {
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
}

GROQ_DEFAULT_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"
GROQ_REASONING_MODEL = os.getenv("GROQ_REASONING_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"

# Approximate USD per 1M tokens for rough internal usage estimates (non-billing)
_MODEL_COST_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-20b":  (0.075, 0.30),
    "openai/gpt-oss-120b": (0.15,  0.60),
    "qwen/qwen3.8-27b":    (0.15,  0.50),
    "deepseek-chat":       (0.27,  1.10),
    "grok-3-mini":         (0.30,  0.50),
    "mistralai/mistral-7b-instruct:free": (0.0, 0.0),
}

_PROVIDERS: dict[str, dict[str, str]] = {
    "groq": {
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key_env": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "default_model": "openai/gpt-oss-20b",
        "reasoning_env": "GROQ_REASONING_MODEL",
        "default_reasoning": "openai/gpt-oss-120b",
        "model": GROQ_DEFAULT_MODEL,
        "reasoning_model": GROQ_REASONING_MODEL,
    },
    "deepseek": {
        "url": "https://api.deepseek.com/v1/chat/completions",
        "key_env": "DEEPSEEK_API_KEY",
        "model_env": "DEEPSEEK_MODEL",
        "default_model": "deepseek-chat",
        "reasoning_env": "DEEPSEEK_MODEL",
        "default_reasoning": "deepseek-chat",
        "model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "reasoning_model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
    },
    "grok": {
        "url": "https://api.x.ai/v1/chat/completions",
        "key_env": "GROK_API_KEY",
        "model_env": "GROK_MODEL",
        "default_model": "grok-3-mini",
        "reasoning_env": "GROK_MODEL",
        "default_reasoning": "grok-3-mini",
        "model": os.getenv("GROK_MODEL", "grok-3-mini"),
        "reasoning_model": os.getenv("GROK_MODEL", "grok-3-mini"),
    },
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "key_env": "OPENROUTER_API_KEY",
        "model_env": "OPENROUTER_MODEL",
        "fallback_model_env": "LLM_MODEL",
        "default_model": "mistralai/mistral-7b-instruct:free",
        "reasoning_env": "OPENROUTER_MODEL",
        "default_reasoning": "mistralai/mistral-7b-instruct:free",
        "model": os.getenv("OPENROUTER_MODEL") or os.getenv("LLM_MODEL", "mistralai/mistral-7b-instruct:free"),
        "reasoning_model": os.getenv("OPENROUTER_MODEL") or os.getenv("LLM_MODEL", "mistralai/mistral-7b-instruct:free"),
    },
}

# Session-level health cache: skip providers returning 401/402/403
_PROVIDER_DEAD: dict[str, bool] = {}
# Last sanitized diagnostic info per provider (never contains secrets)
_PROVIDER_HEALTH: dict[str, dict[str, Any]] = {}


def _sanitize_llm_error(message: str, api_key: str = "") -> str:
    text = str(message or "").strip()
    if api_key and api_key in text:
        text = text.replace(api_key, "[REDACTED]")
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", text, flags=re.I)
    return text[:240]


def _resolve_model(name: str, cfg: dict[str, str], *, complex_task: bool = False) -> str:
    if complex_task:
        r_env = cfg.get("reasoning_env", "")
        if r_env and os.getenv(r_env, "").strip():
            return os.getenv(r_env, "").strip()
        if cfg.get("fallback_model_env") and os.getenv(cfg["fallback_model_env"], "").strip():
            return os.getenv(cfg["fallback_model_env"], "").strip()
        return cfg.get("default_reasoning") or cfg.get("reasoning_model") or cfg["model"]

    m_env = cfg.get("model_env", "")
    if m_env and os.getenv(m_env, "").strip():
        return os.getenv(m_env, "").strip()
    fb_env = cfg.get("fallback_model_env", "")
    if fb_env and os.getenv(fb_env, "").strip():
        return os.getenv(fb_env, "").strip()
    return cfg.get("default_model") or cfg["model"]


def reset_provider_health() -> None:
    _PROVIDER_DEAD.clear()
    _PROVIDER_HEALTH.clear()

# Thread-safe token usage & estimated cost tracker
_USAGE_LOCK = threading.Lock()
_USAGE_STATS: dict[str, Any] = {
    "calls": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "estimated_cost_usd": 0.0,
    "by_provider": {},
}


def _record_usage(provider: str, model: str, usage: dict | None) -> None:
    if not usage or not isinstance(usage, dict):
        return
    p_tok = int(usage.get("prompt_tokens") or 0)
    c_tok = int(usage.get("completion_tokens") or 0)
    in_rate, out_rate = _MODEL_COST_PER_1M.get(model, (0.15, 0.50))
    est = ((p_tok * in_rate) + (c_tok * out_rate)) / 1_000_000.0
    with _USAGE_LOCK:
        _USAGE_STATS["calls"] += 1
        _USAGE_STATS["prompt_tokens"] += p_tok
        _USAGE_STATS["completion_tokens"] += c_tok
        _USAGE_STATS["estimated_cost_usd"] = round(_USAGE_STATS["estimated_cost_usd"] + est, 6)
        bucket = _USAGE_STATS["by_provider"].setdefault(
            f"{provider}:{model}",
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0.0},
        )
        bucket["calls"] += 1
        bucket["prompt_tokens"] += p_tok
        bucket["completion_tokens"] += c_tok
        bucket["estimated_cost_usd"] = round(bucket["estimated_cost_usd"] + est, 6)


def get_usage_stats() -> dict:
    with _USAGE_LOCK:
        return json.loads(json.dumps(_USAGE_STATS))


def reset_usage_stats() -> None:
    with _USAGE_LOCK:
        _USAGE_STATS.update({
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated_cost_usd": 0.0,
            "by_provider": {},
        })


def _provider_order() -> list[str]:
    preferred = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    base = ["groq", "deepseek", "grok", "openrouter"]
    if preferred in base:
        return [preferred] + [p for p in base if p != preferred]
    return base


def _has_key(name: str) -> bool:
    cfg = _PROVIDERS.get(name)
    if not cfg:
        return False
    return bool(os.getenv(cfg["key_env"], "").strip())


def _is_alive(name: str) -> bool:
    return _has_key(name) and not _PROVIDER_DEAD.get(name, False)


def _mark_dead(name: str, status_code: int, reason: str = "") -> None:
    if status_code in (401, 402, 403):
        _PROVIDER_DEAD[name] = True
        _PROVIDER_HEALTH[name] = {
            "last_status": status_code,
            "last_error": reason or f"HTTP {status_code}",
        }
        logger.warning("Provider '%s' marked dead (HTTP %d) for this session", name, status_code)


def _record_error(name: str, status_code: int | None, reason: str) -> None:
    _PROVIDER_HEALTH[name] = {
        "last_status": status_code,
        "last_error": reason,
    }


def _select_model(
    cfg: dict[str, str],
    *,
    provider_name: str = "",
    model_override: str | None = None,
    complex_task: bool = False,
) -> str:
    if model_override:
        return model_override.strip()
    return _resolve_model(provider_name, cfg, complex_task=complex_task)


def _get_provider(name: str | None = None) -> tuple[str, dict] | tuple[None, None]:
    """Return (name, config) for the requested or best available provider."""
    if name:
        cfg = _PROVIDERS.get(name)
        if cfg and _is_alive(name):
            return name, cfg
        return None, None

    for n in _provider_order():
        if _is_alive(n):
            return n, _PROVIDERS[n]
    return None, None


def _build_candidates(provider_name: str | None) -> list[str]:
    order = _provider_order()
    if provider_name:
        candidates = [provider_name] if _is_alive(provider_name) else []
        for n in order:
            if n != provider_name and _is_alive(n):
                candidates.append(n)
        return candidates
    return [n for n in order if _is_alive(n)]


def _headers_for(cfg: dict[str, str]) -> dict[str, str]:
    api_key = os.getenv(cfg["key_env"], "").strip()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if "openrouter" in cfg["url"]:
        headers["HTTP-Referer"] = "https://buyera.ai"
        headers["X-Title"] = "Buyera AI Lead Discovery"
    return headers


def _call_llm_raw(
    messages: list[dict],
    *,
    provider_name: str | None = None,
    model_override: str | None = None,
    complex_task: bool = False,
    max_tokens: int = 800,
    temperature: float = 0.1,
    retries: int = 2,
    timeout: int = 30,
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
) -> tuple[dict, str, str]:
    """Call an OpenAI-compatible chat completions endpoint.

    Returns (assistant_message_dict, provider_name, model_used).
    """
    candidates = _build_candidates(provider_name)
    if not candidates:
        any_key = any(_has_key(n) for n in _PROVIDERS)
        if not any_key:
            raise RuntimeError(
                "No LLM provider API key is configured. Set GROQ_API_KEY (recommended) or a fallback provider key."
            )
        raise RuntimeError(
            "All configured LLM providers are currently unavailable (auth, billing, or permission errors)."
        )

    last_exc: Exception | None = None
    max_attempts = max(1, retries)
    for pname in candidates:
        cfg = _PROVIDERS.get(pname)
        if not cfg or not _is_alive(pname):
            continue

        api_key = os.getenv(cfg["key_env"], "").strip()
        model = _select_model(
            cfg,
            provider_name=pname,
            model_override=model_override,
            complex_task=complex_task,
        )
        headers = _headers_for(cfg)
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"

        for attempt in range(max_attempts):
            try:
                resp = requests.post(cfg["url"], headers=headers, json=payload, timeout=timeout)
                status_code = resp.status_code

                if status_code in (401, 402, 403):
                    msg = f"HTTP {status_code}: authentication or billing error"
                    _mark_dead(pname, status_code, msg)
                    last_exc = RuntimeError(f"{pname}: {msg}")
                    break

                if status_code == 429:
                    retry_after_raw = (resp.headers or {}).get("Retry-After", "")
                    try:
                        wait_s = min(float(retry_after_raw), 5.0)
                    except (TypeError, ValueError):
                        wait_s = 1.0 * (attempt + 1)
                    msg = "HTTP 429: rate limit exceeded"
                    _record_error(pname, 429, msg)
                    last_exc = RuntimeError(f"{pname}: {msg}")
                    logger.warning("LLM %s (%s) rate limited (429), attempt %d/%d", pname, model, attempt + 1, max_attempts)
                    if attempt < max_attempts - 1:
                        time.sleep(max(0.1, wait_s))
                        continue
                    break

                if status_code == 404:
                    msg = f"HTTP 404: model '{model}' not found or unavailable"
                    _record_error(pname, 404, msg)
                    last_exc = RuntimeError(f"{pname}: {msg}")
                    logger.warning("LLM %s (%s) HTTP 404 — model unavailable", pname, model)
                    break

                if status_code >= 500:
                    msg = f"HTTP {status_code}: provider server error"
                    _record_error(pname, status_code, msg)
                    last_exc = RuntimeError(f"{pname}: {msg}")
                    logger.warning("LLM %s (%s) attempt %d/%d HTTP %d", pname, model, attempt + 1, max_attempts, status_code)
                    if attempt < max_attempts - 1:
                        time.sleep(1.0)
                        continue
                    break

                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    raise ValueError(f"Unexpected non-object JSON from {pname}")
                _record_usage(pname, model, body.get("usage"))
                choices = body.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    raise ValueError(f"Empty choices from {pname}")
                msg_obj = choices[0].get("message")
                if not isinstance(msg_obj, dict):
                    raise ValueError(f"Invalid message payload from {pname}")
                _PROVIDER_HEALTH[pname] = {"last_status": 200, "last_error": ""}
                return msg_obj, pname, model
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else 0
                clean = _sanitize_llm_error(str(exc), api_key)
                _mark_dead(pname, code, clean)
                if code not in (401, 402, 403):
                    _record_error(pname, code, clean)
                last_exc = RuntimeError(f"{pname}: {clean}")
                logger.warning("LLM %s (%s) attempt %d/%d HTTP %d", pname, model, attempt + 1, max_attempts, code)
                break
            except Exception as exc:
                clean = _sanitize_llm_error(str(exc), api_key)
                _record_error(pname, None, clean)
                last_exc = RuntimeError(f"{pname}: {clean}")
                logger.warning("LLM %s (%s) attempt %d/%d failed: %s", pname, model, attempt + 1, max_attempts, clean)
                if attempt < max_attempts - 1:
                    time.sleep(1.0)

    raise RuntimeError(f"All LLM providers exhausted. Last error: {last_exc}")


def _call_llm(
    messages: list,
    provider_name: str | None = None,
    max_tokens: int = 800,
    temperature: float = 0.1,
    retries: int = 2,
    *,
    complex_task: bool = False,
    model_override: str | None = None,
) -> str:
    """Call specified provider (or best available) and return assistant text content."""
    msg, _, _ = _call_llm_raw(
        messages,
        provider_name=provider_name,
        model_override=model_override,
        complex_task=complex_task,
        max_tokens=max_tokens,
        temperature=temperature,
        retries=retries,
    )
    return str(msg.get("content") or "")


def run_tool_loop(
    messages: list[dict],
    tools: list[dict],
    tool_executor: Callable[[str, dict], Any],
    *,
    provider_name: str | None = None,
    model_override: str | None = None,
    complex_task: bool = False,
    max_iterations: int = 4,
    max_tokens: int = 900,
    temperature: float = 0.1,
) -> dict:
    """Execute an OpenAI/Groq-compatible tool-calling loop with strict iteration limits.

    Returns {content, provider, model, tool_calls_made, iterations}.
    """
    convo = list(messages)
    tool_calls_made: list[dict] = []
    last_provider = ""
    last_model = ""
    max_iters = max(1, min(int(max_iterations), 8))

    for iteration in range(1, max_iters + 1):
        msg, pname, model = _call_llm_raw(
            convo,
            provider_name=provider_name,
            model_override=model_override,
            complex_task=complex_task,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            tool_choice="auto",
        )
        last_provider = pname
        last_model = model

        calls = msg.get("tool_calls") or []
        if not calls:
            return {
                "content": str(msg.get("content") or ""),
                "provider": pname,
                "model": model,
                "tool_calls_made": tool_calls_made,
                "iterations": iteration,
            }

        convo.append({
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": calls,
        })

        for tc in calls:
            tc_id = str(tc.get("id") or f"call_{iteration}")
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"

            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                if not isinstance(args, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                result = tool_executor(fn_name, args)
                status_ok = True
            except Exception as exc:
                logger.warning("Tool call '%s' failed: %s", fn_name, exc)
                result = {"error": str(exc)}
                status_ok = False

            tool_calls_made.append({"tool": fn_name, "ok": status_ok, "arguments": args if status_ok else {}})
            convo.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "name": fn_name,
                "content": json.dumps(result, default=str)[:8000],
            })

    return {
        "content": "Reached maximum tool-call iterations.",
        "provider": last_provider,
        "model": last_model,
        "tool_calls_made": tool_calls_made,
        "iterations": max_iters,
    }


def _extract_json(text: str) -> dict:
    clean = re.sub(r"```(?:json)?", "", text or "").replace("```", "").strip()
    match = re.search(r"\{.*\}", clean, re.DOTALL)
    if match:
        return json.loads(match.group())
    return json.loads(clean)


# ---------------------------------------------------------------------------
# JOB 1 — Contact Finder (Groq fast model preferred)
# ---------------------------------------------------------------------------

_CONTACT_PROMPT = """\
Extract a REAL decision-maker contact from this company website text ONLY.
Do NOT invent or guess names, emails, phones, or LinkedIn URLs.

Company: {company}
Website: {website}
Content:
{content}

Return ONLY valid JSON:
{{
  "contact_person": "",
  "contact_title": "",
  "contact_email": "",
  "contact_phone": "",
  "contact_linkedin": "",
  "confidence": "low",
  "source": ""
}}
"""


def find_contact_person(company: str, website: str, content: str) -> dict:
    fallback = {
        "contact_person": "", "contact_title": "", "contact_email": "",
        "contact_phone": "", "contact_linkedin": "", "confidence": "low", "source": "",
    }
    if not content or len(content.strip()) < 50:
        return fallback

    pname, _ = _get_provider()
    if not pname:
        return fallback

    prompt = _CONTACT_PROMPT.format(
        company=company[:100], website=website[:100], content=content[:4000]
    )
    try:
        text = _call_llm(
            [{"role": "user", "content": prompt}],
            provider_name=pname, max_tokens=400, temperature=0.0, complex_task=False,
        )
        result = _extract_json(text)
        return {
            "contact_person":   str(result.get("contact_person", "") or ""),
            "contact_title":    str(result.get("contact_title", "") or ""),
            "contact_email":    str(result.get("contact_email", "") or ""),
            "contact_phone":    str(result.get("contact_phone", "") or ""),
            "contact_linkedin": str(result.get("contact_linkedin", "") or ""),
            "confidence":       str(result.get("confidence", "low") or "low"),
            "source":           str(result.get("source", "") or ""),
        }
    except Exception as exc:
        logger.warning("Contact find failed for %s: %s", company, exc)
        return fallback


# ---------------------------------------------------------------------------
# JOB 2 — Lead Validator (routine = fast 20B model, rule-based fallback)
# ---------------------------------------------------------------------------

_VALIDATE_PROMPT = """\
You are a B2B sales analyst. Validate this company as a prospect based ONLY on the provided content.
Do NOT invent facts not supported by the source text.

Search Query: {query}
Company: {company}
Website: {website}
Content:
{content}

Return ONLY valid JSON:
{{
  "is_valid_lead":      true,
  "rejection_reason":   "",
  "relevance_score":    7,
  "summary":            "2-3 sentence description grounded in source text",
  "usp":                "",
  "products":           [],
  "product_type":       "",
  "industry":           "",
  "channel_type":       "Manufacturer / Importer / Trader / Wholesaler / Distributor / Retailer",
  "company_size":       "",
  "annual_turnover":    "",
  "city":               "",
  "country":            "",
  "incorporation_date": "",
  "certifications":     [],
  "export_markets":     [],
  "key_customers":      [],
  "is_directory":       false
}}
"""


def validate_and_analyse(query: str, company: str, website: str, content: str, *, complex_task: bool = False) -> dict:
    fallback = _rule_based_analyse(query, company, website, content)
    if not content or len(content.strip()) < 50:
        return fallback

    pname, _ = _get_provider()
    if not pname:
        return fallback

    prompt = _VALIDATE_PROMPT.format(
        query=query[:200], company=company[:100],
        website=website[:100], content=content[:6000],
    )
    try:
        text = _call_llm(
            [{"role": "user", "content": prompt}],
            provider_name=pname, max_tokens=900, temperature=0.1, complex_task=complex_task,
        )
        result = _extract_json(text)

        valid_channels = {"Manufacturer", "Importer", "Trader", "Wholesaler", "Distributor", "Retailer", ""}
        channel = str(result.get("channel_type", "") or "").strip().title()
        if channel not in valid_channels:
            channel = ""

        return {
            "is_valid_lead":      bool(result.get("is_valid_lead", True)),
            "rejection_reason":   str(result.get("rejection_reason", "") or ""),
            "relevance_score":    max(0, min(int(result.get("relevance_score", 5) or 5), 10)),
            "summary":            str(result.get("summary", "") or ""),
            "usp":                str(result.get("usp", "") or ""),
            "products":           result.get("products", []) if isinstance(result.get("products"), list) else [],
            "product_type":       str(result.get("product_type", "") or ""),
            "industry":           str(result.get("industry", "") or ""),
            "channel_type":       channel,
            "company_size":       str(result.get("company_size", "") or ""),
            "annual_turnover":    str(result.get("annual_turnover", "") or ""),
            "city":               str(result.get("city", "") or ""),
            "country":            str(result.get("country", "") or ""),
            "incorporation_date": str(result.get("incorporation_date", "") or ""),
            "certifications":     result.get("certifications", []) if isinstance(result.get("certifications"), list) else [],
            "export_markets":     result.get("export_markets", []) if isinstance(result.get("export_markets"), list) else [],
            "key_customers":      result.get("key_customers", []) if isinstance(result.get("key_customers"), list) else [],
            "is_directory":       bool(result.get("is_directory", False)),
        }
    except Exception as exc:
        logger.warning("LLM validation failed for %s: %s — using rule-based fallback", company, exc)
        return fallback


def _rule_based_analyse(query: str, company: str, website: str, content: str) -> dict:
    """Pure rule-based analysis — always succeeds, no LLM required."""
    try:
        from .nlp import keyword_match_ratio
    except ImportError:
        from nlp import keyword_match_ratio

    text = (content or "").lower()
    q_lo = (query or "").lower()

    channel_kw = {
        "Manufacturer": ["manufacturer", "manufacturing", "we manufacture", "our factory", "oem", "odm", "fabricat"],
        "Importer":     ["importer", "import", "we import", "iec", "customs", "cif", "fob"],
        "Wholesaler":   ["wholesaler", "wholesale", "bulk", "moq", "minimum order"],
        "Distributor":  ["distributor", "distribution", "authorised distributor", "channel partner"],
        "Trader":       ["trader", "trading company", "buy and sell"],
        "Retailer":     ["retailer", "retail", "showroom", "add to cart"],
    }
    channel = ""
    best_ch = 0
    for ch, kws in channel_kw.items():
        score = sum(1 for kw in kws if kw in text)
        if score > best_ch:
            best_ch, channel = score, ch

    industry_map = {
        "Electronics":     ["electronics", "led", "solar", "circuit", "semiconductor"],
        "Pharmaceuticals": ["pharma", "medicine", "drug", "biotech", "api"],
        "Textiles":        ["textile", "fabric", "garment", "apparel", "yarn"],
        "Chemicals":       ["chemical", "polymer", "resin", "adhesive", "pigment"],
        "Machinery":       ["machinery", "machine", "equipment", "pump", "valve", "motor"],
        "Food & Beverage": ["food", "beverage", "spice", "dairy", "snack"],
        "Automotive":      ["automotive", "automobile", "tyre", "auto parts"],
        "Construction":    ["construction", "cement", "steel", "tile", "pipe"],
        "IT & Software":   ["software", "saas", "cloud", "erp", "technology"],
        "Healthcare":      ["healthcare", "medical", "diagnostics", "surgical"],
        "Logistics":       ["logistics", "freight", "shipping", "warehouse"],
        "Agriculture":     ["agriculture", "fertilizer", "seed", "crop", "farm"],
    }
    industry = ""
    for ind, kws in industry_map.items():
        if any(kw in text or kw in q_lo for kw in kws):
            industry = ind
            break

    city_list = [
        "Mumbai", "Delhi", "Bangalore", "Hyderabad", "Ahmedabad", "Chennai",
        "Kolkata", "Pune", "Surat", "Jaipur", "Lucknow", "Noida", "Gurgaon",
        "Dubai", "Singapore", "London", "New York", "Toronto",
    ]
    city = next((c for c in city_list if c.lower() in text), "")

    country = ""
    for sig, name in [
        ("india", "India"), ("uae", "UAE"), ("usa", "USA"),
        ("uk", "UK"), ("singapore", "Singapore"), ("dubai", "UAE"),
    ]:
        if sig in text:
            country = name
            break

    kw_score = keyword_match_ratio(query, content or "") if content else 0.0
    rel_score = min(10, max(1, int(kw_score * 10) + (2 if channel else 0) + (1 if industry else 0)))

    sentences = [s.strip() for s in re.split(r"[.!?]", content or "") if 20 < len(s.strip()) < 200]
    summary = ". ".join(sentences[:2]) if sentences else f"{company} — {industry or 'business'} company."

    return {
        "is_valid_lead":      True,
        "rejection_reason":   "",
        "relevance_score":    rel_score,
        "summary":            summary[:400],
        "usp":                "",
        "products":           [],
        "product_type":       industry,
        "industry":           industry,
        "channel_type":       channel,
        "company_size":       "",
        "annual_turnover":    "",
        "city":               city,
        "country":            country,
        "incorporation_date": "",
        "certifications":     [],
        "export_markets":     [],
        "key_customers":      [],
        "is_directory":       False,
    }


# ---------------------------------------------------------------------------
# Directory extractor
# ---------------------------------------------------------------------------

_DIRECTORY_PROMPT = """\
This webpage is a business directory. Extract ALL individual companies listed in the text ONLY.

Directory URL: {url}
Page Content:
{content}

Return ONLY a valid JSON array:
[
  {{
    "company":  "Company name",
    "website":  "Their website URL",
    "phone":    "Their phone",
    "email":    "Their email",
    "city":     "Their city",
    "products": "What they sell",
    "snippet":  "Brief description"
  }}
]

Return empty array [] if no companies found.
"""


def extract_directory_companies(url: str, content: str) -> list:
    if not content:
        return []
    pname, _ = _get_provider()
    if not pname:
        return []

    prompt = _DIRECTORY_PROMPT.format(url=url[:100], content=content[:7000])
    try:
        text = _call_llm(
            [{"role": "user", "content": prompt}],
            provider_name=pname, max_tokens=2000, temperature=0.1, complex_task=False,
        )
        clean = re.sub(r"```(?:json)?", "", text).replace("```", "").strip()
        arr_m = re.search(r"\[.*\]", clean, re.DOTALL)
        if not arr_m:
            return []
        companies = json.loads(arr_m.group())
        return companies if isinstance(companies, list) else []
    except Exception as exc:
        logger.warning("Directory extraction failed for %s: %s", url, exc)
        return []


# ---------------------------------------------------------------------------
# Combined pipeline
# ---------------------------------------------------------------------------

def full_llm_pipeline(query: str, company: str, website: str, content: str) -> dict:
    """Run contact finder + validator in parallel. Always returns a dict."""
    contact_result: dict = {}
    validate_result: dict = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_contact = ex.submit(find_contact_person, company, website, content)
        f_validate = ex.submit(validate_and_analyse, query, company, website, content)
        try:
            contact_result = f_contact.result(timeout=35)
        except Exception as exc:
            logger.warning("Contact pipeline timeout/error: %s", exc)
        try:
            validate_result = f_validate.result(timeout=40)
        except Exception as exc:
            logger.warning("Validate pipeline timeout/error: %s", exc)

    merged = dict(validate_result) if validate_result else _rule_based_analyse(query, company, website, content)
    for field in (
        "contact_person", "contact_email", "contact_phone",
        "contact_title", "contact_linkedin", "confidence",
    ):
        val = contact_result.get(field, "")
        if val and not merged.get(field):
            merged[field] = val

    if merged.get("contact_email") and not merged.get("email"):
        merged["email"] = merged["contact_email"]
    return merged


# ---------------------------------------------------------------------------
# Provider info
# ---------------------------------------------------------------------------

def get_active_provider() -> dict:
    preferred = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    pname, cfg = _get_provider()
    if not cfg or not pname:
        any_key = any(_has_key(n) for n in _PROVIDERS)
        return {
            "provider": "none",
            "preferred_provider": preferred,
            "model": "none",
            "status": "all configured providers unavailable" if any_key else "no API key configured",
        }
    return {
        "provider": pname,
        "preferred_provider": preferred,
        "model": _resolve_model(pname, cfg, complex_task=False),
        "reasoning_model": _resolve_model(pname, cfg, complex_task=True),
        "url": cfg["url"],
        "status": "active",
    }


def get_all_providers() -> dict:
    result = {}
    for name, cfg in _PROVIDERS.items():
        key = os.getenv(cfg["key_env"], "").strip()
        dead = _PROVIDER_DEAD.get(name, False)
        health = _PROVIDER_HEALTH.get(name, {})
        result[name] = {
            "available": bool(key) and not dead,
            "key_set": bool(key),
            "dead": dead,
            "model": _resolve_model(name, cfg, complex_task=False),
            "reasoning_model": _resolve_model(name, cfg, complex_task=True),
            "last_status": health.get("last_status"),
            "last_error": health.get("last_error", ""),
        }
    return result


# Aliases
analyze_company = lambda q, c: full_llm_pipeline(q, "", "", c)
analyse_company = analyze_company
