"""
verifier.py — Honest contact & website verification module
========================================================
Explicitly separates:
- Format validity vs. DNS/MX existence vs. provider-verified mailbox deliverability
- Phone format/region parsing (via `phonenumbers` when installed) vs. carrier/line verification
- SSRF-safe website reachability & SSL verification

Optional third-party providers (never required for basic functionality):
- Email: `EMAIL_VERIFY_API_KEY` + `EMAIL_VERIFY_PROVIDER=hunter|zerobounce`
- Phone: `PHONE_VERIFY_API_KEY` + `PHONE_VERIFY_PROVIDER=numverify`
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

try:
    import phonenumbers
    from phonenumbers import geocoder as pn_geocoder
    HAS_PHONENUMBERS = True
except ImportError:
    phonenumbers = None  # type: ignore
    pn_geocoder = None   # type: ignore
    HAS_PHONENUMBERS = False

try:
    from .security import safe_http_get, validate_public_url
except ImportError:
    from security import safe_http_get, validate_public_url

logger = logging.getLogger(__name__)

# Canonical status constants
EMAIL_NOT_CHECKED = "Not checked"
EMAIL_INVALID_FORMAT = "Invalid format"
EMAIL_DOMAIN_MX_VALID = "Domain/MX valid"
EMAIL_PROVIDER_VERIFIED = "Provider verified"
EMAIL_UNDELIVERABLE = "Undeliverable"
EMAIL_UNKNOWN = "Unknown"
EMAIL_RISKY = "Risky"

PHONE_NOT_CHECKED = "Not checked"
PHONE_FORMAT_VALID = "Format valid"
PHONE_INVALID_FORMAT = "Invalid format"
PHONE_CARRIER_VERIFIED = "Carrier/line verified"
PHONE_UNKNOWN = "Unknown"

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")

_FREE_PROVIDERS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "rediffmail.com", "ymail.com", "live.com", "icloud.com",
    "protonmail.com", "zoho.com",
}
_DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "tempmail.com",
    "throwaway.email", "fakeinbox.com", "sharklasers.com", "10minutemail.com",
}
_ROLE_PREFIXES = {
    "info", "sales", "support", "contact", "admin", "hello",
    "office", "hr", "careers", "billing", "enquiry", "inquiry",
    "noreply", "no-reply", "donotreply", "webmaster", "postmaster",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Email Verification
# ---------------------------------------------------------------------------

def _get_mx_record(domain: str) -> str:
    """Resolve primary MX record for a domain via DNS."""
    try:
        import dns.resolver
        answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
        mx = sorted(answers, key=lambda r: r.preference)[0]
        return str(mx.exchange).rstrip(".")
    except Exception:
        return ""


def _smtp_check(email: str, mx_host: str) -> dict:
    """Best-effort SMTP RCPT check (often blocked on cloud hosts)."""
    try:
        with smtplib.SMTP(timeout=8) as smtp:
            smtp.connect(mx_host, 25)
            smtp.helo("verify.buyera.ai")
            smtp.mail("verify@buyera.ai")
            code, _ = smtp.rcpt(email)
            if code in (250, 251):
                return {"deliverable": True, "smtp_code": code}
            if code in (550, 551, 553, 554):
                return {"deliverable": False, "smtp_code": code}
            return {"deliverable": None, "smtp_code": code}
    except smtplib.SMTPRecipientsRefused:
        return {"deliverable": False, "smtp_code": 550}
    except Exception as exc:
        return {"deliverable": None, "smtp_code": None, "error": str(exc)}


def _third_party_email_verify(email: str) -> dict | None:
    """Optional paid email verifier hook. Returns normalized dict or None."""
    api_key = os.getenv("EMAIL_VERIFY_API_KEY", "").strip()
    provider = os.getenv("EMAIL_VERIFY_PROVIDER", "").strip().lower()
    if not api_key or not provider:
        return None

    try:
        if provider == "hunter":
            resp = requests.get(
                "https://api.hunter.io/v2/email-verifier",
                params={"email": email, "api_key": api_key},
                timeout=10,
            )
            if resp.status_code == 200:
                data = (resp.json() or {}).get("data", {})
                h_status = str(data.get("status", "")).lower()
                if h_status == "valid":
                    return {"status": EMAIL_PROVIDER_VERIFIED, "deliverable": True, "provider": "hunter", "confidence": "high"}
                if h_status == "invalid":
                    return {"status": EMAIL_UNDELIVERABLE, "deliverable": False, "provider": "hunter", "confidence": "high"}
                if h_status in ("accept_all", "risky", "webmail"):
                    return {"status": EMAIL_RISKY, "deliverable": None, "provider": "hunter", "confidence": "medium"}
                return {"status": EMAIL_UNKNOWN, "deliverable": None, "provider": "hunter", "confidence": "low"}
        elif provider == "zerobounce":
            resp = requests.get(
                "https://api.zerobounce.net/v2/validate",
                params={"api_key": api_key, "email": email},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                zb_status = str(data.get("status", "")).lower()
                if zb_status == "valid":
                    return {"status": EMAIL_PROVIDER_VERIFIED, "deliverable": True, "provider": "zerobounce", "confidence": "high"}
                if zb_status in ("invalid", "abuse", "do_not_mail"):
                    return {"status": EMAIL_UNDELIVERABLE, "deliverable": False, "provider": "zerobounce", "confidence": "high"}
                if zb_status in ("catch-all", "spamtrap"):
                    return {"status": EMAIL_RISKY, "deliverable": None, "provider": "zerobounce", "confidence": "medium"}
                return {"status": EMAIL_UNKNOWN, "deliverable": None, "provider": "zerobounce", "confidence": "low"}
    except Exception as exc:
        logger.warning("Third-party email verifier (%s) failed: %s", provider, exc)
    return None


def verify_email(email: str, *, source_url: str = "", enable_smtp: bool = False) -> dict:
    """Verify an email address honestly without conflating MX records with mailbox validity."""
    raw = (email or "").strip()
    checked_at = _now_iso()
    result = {
        "email": raw,
        "original_value": raw,
        "valid_format": False,
        "mx_found": False,
        "mx_host": "",
        "deliverable": None,
        "is_free": False,
        "is_disposable": False,
        "is_role_based": False,
        "status": EMAIL_NOT_CHECKED,
        "provider": "local_dns",
        "checked_at": checked_at,
        "confidence": "low",
        "source_url": source_url,
        "note": "",
        "score": 0,
        "verdict": "not_checked",
    }

    if not raw:
        result["note"] = "No email address provided"
        return result

    if not _EMAIL_RE.match(raw):
        result.update({
            "status": EMAIL_INVALID_FORMAT,
            "verdict": "invalid_format",
            "confidence": "high",
            "note": "Email syntax is invalid",
        })
        return result

    result["valid_format"] = True
    local_part, domain = raw.rsplit("@", 1)
    domain = domain.lower()
    result["is_free"] = domain in _FREE_PROVIDERS
    result["is_disposable"] = domain in _DISPOSABLE_DOMAINS
    result["is_role_based"] = local_part.lower() in _ROLE_PREFIXES

    if result["is_disposable"]:
        result.update({
            "status": EMAIL_RISKY,
            "verdict": "risky",
            "score": 10,
            "confidence": "high",
            "note": "Disposable email domain detected",
        })
        return result

    # Optional third-party verification provider first
    tp = _third_party_email_verify(raw)
    if tp:
        result["status"] = tp["status"]
        result["deliverable"] = tp["deliverable"]
        result["provider"] = tp["provider"]
        result["confidence"] = tp["confidence"]
        result["mx_found"] = True if tp["deliverable"] is True else False
        score_map = {
            EMAIL_PROVIDER_VERIFIED: 95,
            EMAIL_RISKY: 55,
            EMAIL_UNDELIVERABLE: 0,
            EMAIL_UNKNOWN: 35,
        }
        result["score"] = score_map.get(tp["status"], 35)
        result["verdict"] = (
            "provider_verified" if tp["status"] == EMAIL_PROVIDER_VERIFIED
            else "undeliverable" if tp["status"] == EMAIL_UNDELIVERABLE
            else "risky" if tp["status"] == EMAIL_RISKY
            else "unknown"
        )
        result["note"] = f"Verified via {tp['provider']}"
        return result

    # Free DNS/MX check — explicitly NOT mailbox-level proof
    mx_host = _get_mx_record(domain)
    if mx_host:
        result["mx_found"] = True
        result["mx_host"] = mx_host
        result["status"] = EMAIL_DOMAIN_MX_VALID
        result["verdict"] = "mx_valid"
        result["confidence"] = "medium" if not result["is_free"] else "low"
        result["score"] = 55 if result["is_free"] else 65
        result["note"] = (
            "Domain has MX records, but individual mailbox existence is NOT confirmed. "
            "Configure EMAIL_VERIFY_API_KEY for provider-level verification."
        )

        # Optional SMTP probe only when explicitly enabled (disabled by default because
        # port 25 is blocked on most PaaS/serverless platforms and causes slow timeouts).
        if enable_smtp and not result["is_free"]:
            smtp_res = _smtp_check(raw, mx_host)
            result["deliverable"] = smtp_res.get("deliverable")
            if smtp_res.get("deliverable") is False:
                result["status"] = EMAIL_UNDELIVERABLE
                result["verdict"] = "undeliverable"
                result["confidence"] = "medium"
                result["score"] = 10
                result["note"] = f"SMTP rejected recipient (code {smtp_res.get('smtp_code')})"
            elif smtp_res.get("deliverable") is True:
                # Still not marked provider-verified because catch-all servers accept everything
                result["status"] = EMAIL_DOMAIN_MX_VALID
                result["note"] = "MX valid and SMTP returned 250 (server may still be catch-all)."
                result["score"] = 70
        if result["is_role_based"]:
            result["score"] = max(0, result["score"] - 5)
    else:
        result["status"] = EMAIL_UNKNOWN
        result["verdict"] = "unknown"
        result["confidence"] = "low"
        result["score"] = 25
        result["note"] = "Valid syntax, but MX records could not be resolved."

    return result


# ---------------------------------------------------------------------------
# Phone Verification
# ---------------------------------------------------------------------------

_PHONE_PATTERNS = {
    "India": re.compile(r"^\+91[6-9]\d{9}$"),
    "UAE": re.compile(r"^\+971\d{8,9}$"),
    "USA": re.compile(r"^\+1[2-9]\d{9}$"),
    "UK": re.compile(r"^\+44[1-9]\d{9,10}$"),
    "Singapore": re.compile(r"^\+65[689]\d{7}$"),
}
_COUNTRY_PREFIXES = {
    "+91": "India", "+971": "UAE", "+1": "USA/Canada",
    "+44": "UK", "+65": "Singapore", "+61": "Australia",
    "+49": "Germany", "+33": "France", "+39": "Italy",
    "+81": "Japan", "+86": "China",
}


def _third_party_phone_verify(e164: str) -> dict | None:
    """Optional paid phone line/carrier verifier hook."""
    api_key = os.getenv("PHONE_VERIFY_API_KEY", "").strip()
    provider = os.getenv("PHONE_VERIFY_PROVIDER", "").strip().lower()
    if not api_key or not provider:
        return None
    try:
        if provider == "numverify":
            resp = requests.get(
                "https://apilayer.net/api/validate",
                params={"access_key": api_key, "number": e164.lstrip("+")},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                if data.get("valid") is True:
                    return {
                        "status": PHONE_CARRIER_VERIFIED,
                        "country": data.get("country_name", ""),
                        "carrier": data.get("carrier", ""),
                        "line_type": data.get("line_type", ""),
                        "provider": "numverify",
                        "confidence": "high",
                    }
                if data.get("valid") is False:
                    return {
                        "status": PHONE_INVALID_FORMAT,
                        "provider": "numverify",
                        "confidence": "high",
                    }
    except Exception as exc:
        logger.warning("Third-party phone verifier (%s) failed: %s", provider, exc)
    return None


def verify_phone(phone: str, *, default_region: str = "IN", source_url: str = "") -> dict:
    """Validate phone number format and country without falsely claiming line activity."""
    raw = (phone or "").strip()
    checked_at = _now_iso()
    result = {
        "phone": raw,
        "original_value": raw,
        "cleaned": "",
        "e164": "",
        "valid_format": False,
        "country": "",
        "carrier": "",
        "line_type": "",
        "is_mobile": None,
        "status": PHONE_NOT_CHECKED,
        "provider": "phonenumbers" if HAS_PHONENUMBERS else "regex_fallback",
        "checked_at": checked_at,
        "confidence": "low",
        "source_url": source_url,
        "note": "",
        "score": 0,
        "verdict": "not_checked",
    }

    if not raw:
        result["note"] = "No phone number provided"
        return result

    if HAS_PHONENUMBERS:
        try:
            parsed = phonenumbers.parse(raw, None if raw.startswith("+") else default_region)
            is_valid = phonenumbers.is_valid_number(parsed)
            is_possible = phonenumbers.is_possible_number(parsed)
            e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
            region_name = pn_geocoder.description_for_number(parsed, "en") or ""
            num_type = phonenumbers.number_type(parsed)
            is_mobile = num_type in (
                phonenumbers.PhoneNumberType.MOBILE,
                phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
            )
            result["cleaned"] = e164
            result["e164"] = e164
            result["country"] = region_name
            result["is_mobile"] = is_mobile
            result["valid_format"] = is_valid

            if is_valid:
                tp = _third_party_phone_verify(e164)
                if tp:
                    result["status"] = tp["status"]
                    result["provider"] = tp["provider"]
                    result["confidence"] = tp["confidence"]
                    result["country"] = tp.get("country") or region_name
                    result["carrier"] = tp.get("carrier", "")
                    result["line_type"] = tp.get("line_type", "")
                    result["score"] = 95 if tp["status"] == PHONE_CARRIER_VERIFIED else 0
                    result["verdict"] = "carrier_verified" if tp["status"] == PHONE_CARRIER_VERIFIED else "invalid_format"
                    result["note"] = f"Line status checked via {tp['provider']}."
                    return result

                result["status"] = PHONE_FORMAT_VALID
                result["verdict"] = "format_valid"
                result["confidence"] = "medium"
                result["score"] = 60
                result["note"] = (
                    "Format and country code are valid, but active line/carrier status is NOT confirmed."
                )
            elif is_possible:
                result["status"] = PHONE_UNKNOWN
                result["verdict"] = "unknown"
                result["confidence"] = "low"
                result["score"] = 25
                result["note"] = "Length is plausible but failed strict regional numbering rules."
            else:
                result["status"] = PHONE_INVALID_FORMAT
                result["verdict"] = "invalid_format"
                result["confidence"] = "high"
                result["score"] = 0
                result["note"] = "Phone number failed numbering-plan validation."
            return result
        except Exception:
            result["status"] = PHONE_INVALID_FORMAT
            result["verdict"] = "invalid_format"
            result["confidence"] = "high"
            result["note"] = "Could not parse phone number."
            return result

    # Fallback when `phonenumbers` is not installed
    cleaned = re.sub(r"[\s\-\(\)\.]", "", raw)
    cleaned = re.sub(r"ext.*$", "", cleaned, flags=re.I)
    if not cleaned.startswith("+") and cleaned.startswith("91") and len(cleaned) == 12:
        cleaned = "+" + cleaned
    result["cleaned"] = cleaned

    for prefix, country in _COUNTRY_PREFIXES.items():
        if cleaned.startswith(prefix):
            result["country"] = country
            break

    digits_only = re.sub(r"\D", "", cleaned)
    if not (7 <= len(digits_only) <= 15):
        result.update({
            "status": PHONE_INVALID_FORMAT,
            "verdict": "invalid_format",
            "confidence": "medium",
            "note": "Digit count outside E.164 range (7-15 digits).",
        })
        return result

    matched_pattern = False
    for country, pattern in _PHONE_PATTERNS.items():
        if pattern.match(cleaned):
            result["country"] = country
            result["is_mobile"] = True
            matched_pattern = True
            break

    result["valid_format"] = matched_pattern or (10 <= len(digits_only) <= 15)
    if result["valid_format"]:
        result["status"] = PHONE_FORMAT_VALID
        result["verdict"] = "format_valid"
        result["confidence"] = "low"
        result["score"] = 50
        result["note"] = (
            "Basic format looks valid, but active line/carrier status is NOT confirmed."
        )
    else:
        result["status"] = PHONE_UNKNOWN
        result["verdict"] = "unknown"
        result["score"] = 20
        result["note"] = "Unable to confirm format with fallback rules."
    return result


# ---------------------------------------------------------------------------
# Website Verification (SSRF-safe)
# ---------------------------------------------------------------------------

def verify_website(url: str) -> dict:
    """Verify website reachability, SSL, and redirects safely (SSRF-protected)."""
    result = {
        "url": url,
        "original_value": url,
        "is_live": False,
        "status_code": None,
        "has_ssl": False,
        "redirects_to": "",
        "response_ms": None,
        "title": "",
        "checked_at": _now_iso(),
        "score": 0,
        "verdict": "unknown",
    }

    if not url:
        return result

    target = url.strip()
    if not target.startswith(("http://", "https://")):
        target = "https://" + target

    ok, reason = validate_public_url(target)
    if not ok:
        result["verdict"] = f"blocked: {reason}"
        return result

    try:
        start = datetime.now(timezone.utc)
        resp = safe_http_get(target, timeout=10, max_bytes=2 * 1024 * 1024)
        ms = int((datetime.now(timezone.utc) - start).total_seconds() * 1000)

        result["status_code"] = resp.status_code
        result["response_ms"] = ms
        result["is_live"] = resp.status_code < 400
        result["has_ssl"] = resp.url.startswith("https://")
        result["redirects_to"] = resp.url if resp.url != target else ""

        title_match = re.search(r"<title[^>]*>([^<]+)</title>", resp.text, re.I)
        if title_match:
            result["title"] = title_match.group(1).strip()[:100]
    except ValueError as exc:
        result["verdict"] = f"blocked: {exc}"
        return result
    except requests.exceptions.SSLError:
        result["has_ssl"] = False
        result["verdict"] = "ssl_error"
        return result
    except requests.exceptions.ConnectionError:
        result["verdict"] = "unreachable"
        return result
    except requests.exceptions.Timeout:
        result["verdict"] = "timeout"
        return result
    except Exception as exc:
        result["verdict"] = f"error: {exc}"
        return result

    score = 0
    if result["is_live"]:
        score += 55
    if result["has_ssl"]:
        score += 30
    if result["response_ms"] is not None and result["response_ms"] < 2500:
        score += 15

    result["score"] = score
    result["verdict"] = (
        "reachable_https" if result["is_live"] and result["has_ssl"]
        else "reachable_http" if result["is_live"]
        else "unreachable"
    )
    return result


# ---------------------------------------------------------------------------
# Batch verifier
# ---------------------------------------------------------------------------

def verify_lead(lead: dict) -> dict:
    """Run email, website, and phone checks for a lead in parallel."""
    results: dict = {}
    source_url = str(lead.get("website") or lead.get("active_website") or "")

    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = {}
        if lead.get("email"):
            futures["email"] = ex.submit(verify_email, lead["email"], source_url=source_url)
        if lead.get("website"):
            futures["website"] = ex.submit(verify_website, lead["website"])
        if lead.get("phone"):
            futures["phone"] = ex.submit(verify_phone, lead["phone"], source_url=source_url)

        for key, future in futures.items():
            try:
                results[key] = future.result(timeout=15)
            except Exception as exc:
                results[key] = {"error": str(exc), "status": "Unknown", "verdict": "error"}

    return results
