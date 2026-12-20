"""
cert_checker.py (v3) — Evidence-backed Indian regulatory & compliance checks
===========================================================================
Checks four public Indian portals in parallel:
1. BIS  – bis.gov.in
2. GST  – gst.gov.in
3. DGFT – dgft.gov.in (IEC)
4. MCA  – mca.gov.in

Key principles:
- NEVER treat portal timeout, HTTP error, CAPTCHA, or JS-shell HTML as proof
  of non-compliance.
- Separate *registration status* from *regulatory applicability*.
- Support canonical states:
  `Verified`, `Potential opportunity`, `Not found`, `Not checked`,
  `Not applicable`, `Inconclusive`.
- Record `source`, `evidence`, and `last_checked` for every check.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher

import requests

logger = logging.getLogger(__name__)

# Canonical states
STATUS_VERIFIED = "Verified"
STATUS_OPPORTUNITY = "Potential opportunity"
STATUS_NOT_FOUND = "Not found"
STATUS_NOT_CHECKED = "Not checked"
STATUS_NOT_APPLICABLE = "Not applicable"
STATUS_INCONCLUSIVE = "Inconclusive"

_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
})

_TIMEOUT = 12
_PARALLEL_WORKERS = 4

# Signals that a government portal returned a challenge/shell rather than real search results
_PORTAL_BLOCK_SIGNALS = (
    "captcha", "enter the code", "access denied", "cloudflare",
    "enable javascript", "service unavailable", "temporarily unavailable",
    "request blocked", "attention required", "just a moment",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Name normalisation & matching
# ---------------------------------------------------------------------------

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(PRIVATE LIMITED|PVT\.?\s*LTD\.?|LIMITED|LTD\.?|LLP|INC\.?|"
    r"CORPORATION|CORP\.?|&\s*CO\.?|CO\.?|INDIA|ENTERPRISES?|INDUSTRIES?)\b",
    re.IGNORECASE,
)


def _clean_name(name: str) -> str:
    text = (name or "").upper().strip()
    text = _LEGAL_SUFFIX_RE.sub(" ", text)
    text = re.sub(r"[^A-Z0-9 ]", " ", text)
    return " ".join(text.split())


def _name_match_score(candidate: str, target: str) -> float:
    """Return a 0.0–1.0 similarity score between candidate text and target company name."""
    t_clean = _clean_name(target)
    c_clean = _clean_name(candidate)
    if not t_clean or not c_clean:
        return 0.0

    if t_clean in c_clean:
        return 1.0

    t_tokens = [tok for tok in t_clean.split() if len(tok) > 1]
    c_tokens = set(c_clean.split())
    if not t_tokens:
        return 0.0

    overlap = sum(1 for tok in t_tokens if tok in c_tokens) / len(t_tokens)
    seq = SequenceMatcher(None, t_clean, c_clean[: max(len(t_clean) * 2, 120)]).ratio()
    return round(max(overlap, seq * 0.9), 3)


def _name_matches(candidate: str, target: str, threshold: int = 75) -> bool:
    return _name_match_score(candidate, target) >= (threshold / 100.0)


def _is_blocked_or_empty_html(text: str) -> bool:
    if not text or len(text.strip()) < 100:
        return True
    low = text.lower()
    return any(sig in low for sig in _PORTAL_BLOCK_SIGNALS)


def _base_check_result(source: str) -> dict:
    return {
        "checked": False,
        "status": STATUS_NOT_CHECKED,
        "source": source,
        "evidence": "",
        "last_checked": _now_iso(),
        "detail": "",
    }


# ---------------------------------------------------------------------------
# 1. BIS checker
# ---------------------------------------------------------------------------

def check_bis(company_name: str) -> dict:
    source = "https://www.bis.gov.in/index.php"
    result = _base_check_result(source)
    result.update({"certified": None, "licences": []})

    clean = _clean_name(company_name)
    if not clean:
        result["detail"] = "Empty company name"
        return result

    try:
        params = {
            "lang": "en", "c": "public_search",
            "type": "licensee", "search_string": clean[:60],
        }
        resp = _SESSION.get(source, params=params, timeout=_TIMEOUT)
        result["last_checked"] = _now_iso()
        if resp.status_code != 200 or _is_blocked_or_empty_html(resp.text):
            result["status"] = STATUS_INCONCLUSIVE
            result["detail"] = (
                f"BIS portal returned HTTP {resp.status_code} or non-searchable content; manual check recommended"
            )
            return result

        result["checked"] = True
        text = resp.text
        is_numbers = re.findall(r"\bIS[\s:]*\d{3,6}(?:[:\-/]\d+)?", text, re.IGNORECASE)
        r_numbers = re.findall(r"\bR[\-]\d{7,}\b", text)
        licences = sorted(set(is_numbers + r_numbers))[:10]

        if licences and _name_matches(text, company_name, threshold=75):
            result["certified"] = True
            result["status"] = STATUS_VERIFIED
            result["licences"] = licences
            result["evidence"] = f"Matched BIS licence numbers: {', '.join(licences[:5])}"
            result["detail"] = f"BIS licence record matched: {', '.join(licences[:5])}"
        else:
            result["certified"] = None
            result["status"] = STATUS_NOT_FOUND
            result["detail"] = (
                "No matching BIS licence found in automated public lookup (does not prove non-compliance; "
                "product may not be under mandatory QCO or may use a different legal name)."
            )
    except requests.RequestException as exc:
        result["status"] = STATUS_INCONCLUSIVE
        result["detail"] = f"BIS portal unreachable: {exc}"
        logger.warning("BIS check error for '%s': %s", company_name, exc)
    return result


# ---------------------------------------------------------------------------
# 2. GST checker
# ---------------------------------------------------------------------------

def check_gst(company_name: str) -> dict:
    api_url = "https://services.gst.gov.in/services/api/search/taxpayerByName"
    result = _base_check_result(api_url)
    result.update({"registered": None, "gstin": "", "gst_status": ""})

    clean = _clean_name(company_name)
    if not clean:
        result["detail"] = "Empty company name"
        return result

    try:
        resp = _SESSION.post(api_url, json={"tradeName": clean[:100]}, timeout=_TIMEOUT)
        result["last_checked"] = _now_iso()
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                result["status"] = STATUS_INCONCLUSIVE
                result["detail"] = "GST portal returned non-JSON response (CAPTCHA or session required)."
                return result

            taxpayers = data.get("data") or []
            if not isinstance(taxpayers, list):
                result["status"] = STATUS_INCONCLUSIVE
                result["detail"] = "Unexpected GST API response format."
                return result

            result["checked"] = True
            best_match = None
            best_score = 0.0
            for tp in taxpayers:
                trade = str(tp.get("tradeName") or tp.get("lgnm") or "")
                legal = str(tp.get("legalName") or tp.get("ctb") or "")
                sc = max(_name_match_score(trade, company_name), _name_match_score(legal, company_name))
                if sc > best_score:
                    best_score = sc
                    best_match = tp

            if best_match and best_score >= 0.75:
                gstin = str(best_match.get("gstin") or "")
                st = str(best_match.get("sts") or "Active")
                result.update({
                    "registered": True,
                    "gstin": gstin,
                    "gst_status": st,
                    "status": STATUS_VERIFIED,
                    "evidence": f"GSTIN {gstin} (status: {st}, match score: {best_score:.2f})",
                    "detail": f"GST registration matched (GSTIN: {gstin}, status: {st})",
                })
            else:
                result.update({
                    "registered": None,
                    "status": STATUS_NOT_FOUND,
                    "detail": (
                        "No exact GSTIN match returned by public lookup "
                        "(may be registered under a different legal/trade name)."
                    ),
                })
            return result

        result["status"] = STATUS_INCONCLUSIVE
        result["detail"] = f"GST API returned HTTP {resp.status_code}; manual portal verification required."
    except requests.RequestException as exc:
        result["status"] = STATUS_INCONCLUSIVE
        result["detail"] = f"GST portal unreachable: {exc}"
        logger.warning("GST check error for '%s': %s", company_name, exc)
    return result


# ---------------------------------------------------------------------------
# 3. DGFT / IEC checker
# ---------------------------------------------------------------------------

def check_dgft(company_name: str) -> dict:
    source = "https://www.dgft.gov.in/CP/?opt=IEC-Profile"
    result = _base_check_result(source)
    result.update({"iec_found": None, "iec_number": ""})

    clean = _clean_name(company_name)
    if not clean:
        result["detail"] = "Empty company name"
        return result

    try:
        resp = _SESSION.get(
            "https://www.dgft.gov.in/PT/IECPublicSearch",
            params={"name": clean[:80]},
            timeout=_TIMEOUT,
        )
        result["last_checked"] = _now_iso()
        if resp.status_code != 200 or _is_blocked_or_empty_html(resp.text):
            result["status"] = STATUS_INCONCLUSIVE
            result["detail"] = (
                f"DGFT portal returned HTTP {resp.status_code} or non-searchable content; manual check required."
            )
            return result

        result["checked"] = True
        text = resp.text
        iec_numbers = re.findall(r"\b[A-Z0-9]{10}\b", text)
        numeric_iec = [n for n in iec_numbers if n.isdigit()]
        if numeric_iec and _name_matches(text, company_name, threshold=75):
            result.update({
                "iec_found": True,
                "iec_number": numeric_iec[0],
                "status": STATUS_VERIFIED,
                "evidence": f"IEC {numeric_iec[0]} matched on DGFT public search",
                "detail": f"IEC record matched: {numeric_iec[0]}",
            })
        else:
            result.update({
                "iec_found": None,
                "status": STATUS_NOT_FOUND,
                "detail": (
                    "No IEC matched in automated public lookup (verify manually on dgft.gov.in; "
                    "does not confirm violation)."
                ),
            })
    except requests.RequestException as exc:
        result["status"] = STATUS_INCONCLUSIVE
        result["detail"] = f"DGFT portal unreachable: {exc}"
        logger.warning("DGFT check error for '%s': %s", company_name, exc)
    return result


# ---------------------------------------------------------------------------
# 4. MCA checker
# ---------------------------------------------------------------------------

_MCA_TYPE_MAP = {
    "Private Limited": ["private limited", "pvt ltd", "pvt. ltd"],
    "Public Limited": ["public limited"],
    "LLP": ["limited liability partnership", "llp"],
    "OPC": ["one person company", "opc"],
    "Section 8": ["section 8", "npo", "not for profit"],
    "Foreign": ["foreign company"],
}
_MCA_INCORP_RE = re.compile(
    r"(?:date\s+of\s+incorporation|incorporation\s+date|doi)[:\s]+(\d{2}[/-]\d{2}[/-]\d{4})",
    re.IGNORECASE,
)
_MCA_YEAR_RE = re.compile(r"[UL]\d{5}[A-Z]{2}(\d{4})[A-Z]{3}\d{6}")


def check_mca(company_name: str) -> dict:
    source = "https://www.mca.gov.in/mcafoportal/viewCompanyMasterData.do"
    result = _base_check_result(source)
    result.update({
        "active": None,
        "cin": "",
        "company_status": "",
        "incorporation_date": "",
        "company_type": "",
    })

    clean = _clean_name(company_name)
    if not clean:
        result["detail"] = "Empty company name"
        return result

    try:
        resp = _SESSION.get(source, params={"companyName": clean[:80]}, timeout=_TIMEOUT)
        result["last_checked"] = _now_iso()
        if resp.status_code != 200 or _is_blocked_or_empty_html(resp.text):
            result["status"] = STATUS_INCONCLUSIVE
            result["detail"] = (
                f"MCA portal returned HTTP {resp.status_code} or non-searchable content; manual check required."
            )
            return result

        result["checked"] = True
        text = resp.text
        text_lower = text.lower()
        cin_matches = re.findall(
            r"[UL]\d{5}[A-Z]{2}\d{4}(?:PTC|OPC|LLC|FLC|NPL|PLC)\d{6}", text
        )

        if cin_matches and _name_matches(text, company_name, threshold=75):
            cin = cin_matches[0]
            inactive_kw = (
                "struck off", "under liquidation", "dissolved",
                "under process of striking off", "dormant",
            )
            is_inactive = any(kw in text_lower for kw in inactive_kw)
            result["cin"] = cin
            result["active"] = not is_inactive
            result["status"] = STATUS_VERIFIED

            date_m = _MCA_INCORP_RE.search(text)
            if date_m:
                result["incorporation_date"] = date_m.group(1)
            else:
                year_m = _MCA_YEAR_RE.search(cin)
                if year_m:
                    result["incorporation_date"] = year_m.group(1)

            for ctype, signals in _MCA_TYPE_MAP.items():
                if any(s in text_lower for s in signals):
                    result["company_type"] = ctype
                    break

            if is_inactive:
                result["company_status"] = "Inactive / Struck off"
                result["evidence"] = f"CIN {cin} appears inactive/struck off in MCA response"
                result["detail"] = f"MCA record matched (CIN: {cin}, status: Inactive / Struck off)"
            else:
                result["company_status"] = "Active"
                result["evidence"] = f"CIN {cin} matched on MCA public lookup"
                result["detail"] = f"MCA record matched (CIN: {cin}, Active)"
        else:
            result["active"] = None
            result["status"] = STATUS_NOT_FOUND
            result["detail"] = (
                "No MCA record matched in automated lookup (could be proprietorship/partnership "
                "or listed under a different legal name)."
            )
    except requests.RequestException as exc:
        result["status"] = STATUS_INCONCLUSIVE
        result["detail"] = f"MCA portal unreachable: {exc}"
        logger.warning("MCA check error for '%s': %s", company_name, exc)
    return result


# ---------------------------------------------------------------------------
# Regulatory applicability vs. registration status (opportunity analysis)
# ---------------------------------------------------------------------------

def assess_regulatory_opportunities(
    company_name: str,
    *,
    industry: str = "",
    channel_type: str = "",
    products: list | None = None,
    country: str = "India",
    checks: dict | None = None,
) -> list[dict]:
    """Identify potential regulatory-service opportunities based on business profile.

    Separates *applicability* (why a service may be relevant) from *registration status*
    (what public portals returned). Never asserts a legal violation.
    """
    checks = checks or {}
    c_low = (country or "").strip().lower()
    if c_low and c_low not in ("india", "in", ""):
        return []

    ind_low = (industry or "").lower()
    ch_low = (channel_type or "").lower()
    prod_text = " ".join(str(p) for p in (products or [])).lower()
    combined = f"{company_name} {ind_low} {ch_low} {prod_text}".lower()

    opportunities: list[dict] = []

    def _add(service: str, reason: str, reg_status: str):
        opportunities.append({
            "service": service,
            "applicability": "Potentially applicable",
            "registration_status": reg_status,
            "reason": reason,
        })

    # BIS opportunity
    bis_ind = any(k in combined for k in (
        "electronics", "led", "solar", "battery", "appliance", "steel",
        "cement", "toy", "helmet", "footwear", "cable", "polymer", "chemical",
    ))
    bis_status = (checks.get("bis") or {}).get("status", STATUS_NOT_CHECKED)
    if bis_ind and bis_status != STATUS_VERIFIED:
        _add(
            "BIS Certification",
            "Business operates in a product category where BIS/QCO rules frequently apply.",
            bis_status,
        )

    # EPR opportunity
    epr_ind = any(k in combined for k in (
        "electronics", "battery", "plastic", "packaging", "tyre", "tire",
        "appliance", "e-waste", "consumer goods", "fmcg", "importer",
    ))
    if epr_ind:
        _add(
            "EPR Registration",
            "Importers and brand owners in electronics, batteries, plastic packaging, or tyres may have EPR obligations.",
            STATUS_NOT_CHECKED,
        )

    # LMPC opportunity
    if any(k in combined for k in ("importer", "import", "packaged", "fmcg", "retail", "consumer")):
        _add(
            "LMPC Registration",
            "Importers of pre-packaged commodities for retail sale in India generally require Legal Metrology registration.",
            STATUS_NOT_CHECKED,
        )

    # DGFT / IEC opportunity
    dgft_status = (checks.get("dgft") or {}).get("status", STATUS_NOT_CHECKED)
    if any(k in combined for k in ("importer", "exporter", "import", "export", "trading", "overseas")):
        if dgft_status != STATUS_VERIFIED:
            _add(
                "DGFT / IEC Consulting",
                "Company shows import/export signals; IEC registration or modification advisory may be relevant.",
                dgft_status,
            )

    # GST opportunity
    gst_status = (checks.get("gst") or {}).get("status", STATUS_NOT_CHECKED)
    if gst_status in (STATUS_NOT_FOUND, STATUS_INCONCLUSIVE):
        _add(
            "GST Advisory",
            "GST registration could not be confirmed via public lookup; verify legal entity name and GSTIN manually.",
            gst_status,
        )

    return opportunities


# ---------------------------------------------------------------------------
# Master checker
# ---------------------------------------------------------------------------

def check_company_compliance(
    company_name: str,
    website: str = "",
    *,
    industry: str = "",
    channel_type: str = "",
    products: list | None = None,
    country: str = "India",
) -> dict:
    if not company_name or not company_name.strip():
        return _empty_compliance("No company name provided")

    # Skip Indian government portals for clearly non-Indian companies
    c_low = (country or "").strip().lower()
    if c_low and c_low not in ("india", "in"):
        na = _base_check_result("N/A")
        na["status"] = STATUS_NOT_APPLICABLE
        na["detail"] = f"Indian registry checks not applicable for country '{country}'."
        return {
            "bis": {**na, "certified": None, "licences": []},
            "gst": {**na, "registered": None, "gstin": ""},
            "dgft": {**na, "iec_found": None, "iec_number": ""},
            "mca": {**na, "active": None, "cin": "", "incorporation_date": "", "company_type": ""},
            "compliance_gaps": [],
            "opportunities": [],
            "compliance_score": None,
            "checker_error": "",
            "last_checked": _now_iso(),
        }

    checkers = {
        "bis": check_bis,
        "gst": check_gst,
        "dgft": check_dgft,
        "mca": check_mca,
    }

    results: dict = {}
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=_PARALLEL_WORKERS) as executor:
        futures = {executor.submit(fn, company_name): key for key, fn in checkers.items()}
        try:
            for future in as_completed(futures, timeout=28):
                key = futures[future]
                try:
                    results[key] = future.result(timeout=18)
                except FuturesTimeout:
                    r = _base_check_result(key)
                    r["status"] = STATUS_INCONCLUSIVE
                    r["detail"] = f"{key.upper()} check timed out"
                    results[key] = r
                    errors.append(f"{key}: timeout")
                except Exception as exc:
                    r = _base_check_result(key)
                    r["status"] = STATUS_INCONCLUSIVE
                    r["detail"] = f"{key.upper()} check error: {exc}"
                    results[key] = r
                    errors.append(f"{key}: {exc}")
        except FuturesTimeout:
            errors.append("compliance check batch timed out")

    for key in checkers:
        if key not in results:
            r = _base_check_result(key)
            r["status"] = STATUS_INCONCLUSIVE
            r["detail"] = f"{key.upper()} check did not complete"
            results[key] = r

    # Only flag genuine "Potential opportunity" gaps — never assert violations on inconclusive checks
    opportunities = assess_regulatory_opportunities(
        company_name,
        industry=industry,
        channel_type=channel_type,
        products=products,
        country=country,
        checks=results,
    )

    gaps: list[str] = []
    if results["bis"].get("status") == STATUS_NOT_FOUND:
        gaps.append("bis_not_found")
    if results["gst"].get("status") == STATUS_NOT_FOUND:
        gaps.append("gst_not_found")
    if results["dgft"].get("status") == STATUS_NOT_FOUND:
        gaps.append("iec_not_found")
    if results["mca"].get("status") == STATUS_NOT_FOUND:
        gaps.append("mca_not_found")
    elif results["mca"].get("active") is False:
        gaps.append("mca_inactive")

    verified_count = sum(1 for r in results.values() if r.get("status") == STATUS_VERIFIED)
    conclusive_count = sum(
        1 for r in results.values() if r.get("status") in (STATUS_VERIFIED, STATUS_NOT_FOUND)
    )
    compliance_score = round(verified_count / conclusive_count, 2) if conclusive_count else None

    return {
        "bis": results["bis"],
        "gst": results["gst"],
        "dgft": results["dgft"],
        "mca": results["mca"],
        "compliance_gaps": gaps,
        "opportunities": opportunities,
        "compliance_score": compliance_score if compliance_score is not None else 0.0,
        "checker_error": "; ".join(errors),
        "last_checked": _now_iso(),
    }


def _empty_compliance(reason: str) -> dict:
    empty = _base_check_result("")
    empty["detail"] = reason
    return {
        "bis": {**empty, "certified": None, "licences": []},
        "gst": {**empty, "registered": None, "gstin": ""},
        "dgft": {**empty, "iec_found": None, "iec_number": ""},
        "mca": {**empty, "active": None, "cin": "", "incorporation_date": "", "company_type": ""},
        "compliance_gaps": [],
        "opportunities": [],
        "compliance_score": 0.0,
        "checker_error": reason,
        "last_checked": _now_iso(),
    }


GAP_LABELS = {
    "no_bis": "BIS not confirmed (potential opportunity)",
    "no_gst": "GST not confirmed (verify manually)",
    "no_iec": "IEC not confirmed (potential opportunity)",
    "bis_not_found": "BIS not found (potential opportunity)",
    "gst_not_found": "GST not found (verify manually)",
    "iec_not_found": "IEC not found (potential opportunity)",
    "mca_not_found": "MCA not found (verify legal name)",
    "mca_inactive": "MCA record appears inactive",
}


def gap_display(gaps: list) -> str:
    return ", ".join(GAP_LABELS.get(g, g) for g in gaps) if gaps else "None identified"
