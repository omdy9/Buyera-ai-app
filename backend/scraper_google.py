"""
scraper_google.py  — v9  (Robust imports + graceful LLM degradation)
=====================================================================
Key fixes from v8:
  - All internal imports use try/except for relative vs absolute
  - enrich_company never returns None for valid leads (only quality-gate rejects)
  - Scoring works even when ai_summary is empty
  - parallel_enrich always includes leads when LLM unavailable (quality_threshold=0)
"""

import os
import re
import time
import logging
import requests

from bs4 import BeautifulSoup
try:
    from serpapi import GoogleSearch
except ImportError:
    GoogleSearch = None  # type: ignore
from dotenv import load_dotenv

try:
    from .firecrawl_client import scrape_website as firecrawl_scrape
    from .security import safe_http_get, validate_public_url
except ImportError:
    from firecrawl_client import scrape_website as firecrawl_scrape
    from security import safe_http_get, validate_public_url
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

load_dotenv()

SERP_API_KEY     = os.getenv("SERP_API_KEY", "")
NODE_CRAWLER_URL = os.getenv("NODE_CRAWLER_URL", "").strip().rstrip("/")

# Configurable discovery & scraping limits (prevent runaway API spend / slow crawls)
MAX_SERP_QUERIES          = max(1, min(int(os.getenv("MAX_SERP_QUERIES", "4")), 10))
MAX_COMPANIES_PER_BATCH   = max(1, min(int(os.getenv("MAX_COMPANIES_PER_BATCH", "10")), 30))
MAX_CONCURRENT_SCRAPES    = max(1, min(int(os.getenv("MAX_CONCURRENT_SCRAPES", "3")), 8))
MAX_PAGES_PER_DOMAIN      = max(1, min(int(os.getenv("MAX_PAGES_PER_DOMAIN", "5")), 10))
SCRAPE_TIMEOUT            = max(3, min(int(os.getenv("SCRAPE_TIMEOUT", "8")), 30))
MAX_SERP_CALLS_PER_SEARCH = max(1, min(int(os.getenv("MAX_SERP_CALLS_PER_SEARCH", "6")), 16))

logger = logging.getLogger(__name__)

COUNTRY_GL = {
    "india":"in","usa":"us","uk":"gb","uae":"ae","dubai":"ae",
    "germany":"de","canada":"ca","australia":"au","singapore":"sg",
    "china":"cn","italy":"it","france":"fr","japan":"jp",
}

BAD_DOMAINS = {
    "justdial","yellowpages","sulekha","tradeindia","indiamart",
    "exportersindia","alibaba","made-in-china","globalsources",
    "thomasnet","kompass","europages","bizbuysell","clutch",
    "goodfirms","sortlist","upcity","bark","bark.com",
    "linkedin","facebook","instagram","twitter","x.com",
    "youtube","naukri","monster","indeed","glassdoor","apna",
    "amazon","flipkart","snapdeal","meesho","shopclues",
    "wikipedia","wikidata","quora","reddit","medium","blogspot",
    "wordpress.com","wixsite","weebly","squarespace",
    "economictimes","livemint","businessstandard","financialexpress",
    "timesofindia","ndtv","thehindu",
    "zaubacorp","tofler","mca.gov","registrar","roc.gov",
    "trustpilot","g2.com","capterra","getapp",
}

_FREE_HOST_RE = re.compile(r"\.(blogspot|wordpress\.com|wixsite|weebly|tumblr)\.", re.I)

EMAIL_RE  = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-z]{2,}")
PHONE_RE  = re.compile(r"(?:\+91[\-\s]?|0)?[6-9]\d{9}|\+\d{1,3}[\s\-]?\d{6,12}")

INDUSTRY_MAP = {
    "Electronics":     ["electronics","semiconductor","pcb","led","solar panel","display","circuit"],
    "Pharmaceuticals": ["pharma","pharmaceutical","medicine","drug","api","tablet","capsule","biotech"],
    "Textiles":        ["textile","fabric","garment","apparel","yarn","weaving","knitting","dyeing"],
    "Chemicals":       ["chemical","polymer","resin","adhesive","solvent","dye","pigment","coating"],
    "Machinery":       ["machinery","machine","equipment","cnc","lathe","pump","valve","motor","press"],
    "Food & Beverage": ["food","beverage","spice","grain","dairy","snack","packaged food","agri"],
    "Automotive":      ["automotive","automobile","vehicle","car","tyre","auto parts","spare parts"],
    "Construction":    ["construction","cement","steel","rebar","tile","pipe","sanitary","building material"],
    "IT & Software":   ["software","it services","saas","technology","cloud","erp","app development"],
    "Healthcare":      ["healthcare","hospital","medical device","diagnostics","surgical","health equipment"],
    "Logistics":       ["logistics","freight","shipping","warehouse","courier","supply chain","transport"],
    "Agriculture":     ["agriculture","agro","fertilizer","pesticide","seed","crop","farm","irrigation"],
    "Energy":          ["energy","solar","wind","power","battery","generator","inverter","renewable"],
    "Retail":          ["retail","ecommerce","e-commerce","marketplace","fmcg","consumer goods","trading"],
}

_CHANNEL_KW = {
    "Manufacturer": ["manufacturer","manufacturing","we manufacture","production facility","fabricat","oem","odm","production capacity","in-house","our factory","our plant"],
    "Importer":     ["importer","import","we import","imported from","iec","cif","fob","incoterms","customs clearance","overseas"],
    "Wholesaler":   ["wholesaler","wholesale","bulk supply","moq","minimum order quantity","bulk order","bulk pricing"],
    "Distributor":  ["distributor","distribution","authorised distributor","authorized distributor","exclusive distributor","channel partner","sole distributor"],
    "Trader":       ["trader","trading company","trading house","buy and sell","commodity trading"],
    "Retailer":     ["retailer","retail","showroom","shop","add to cart","buy now","walk-in store"],
}

_SOCIAL_PATTERNS = {
    "linkedin":  re.compile(r'https?://(?:www\.)?linkedin\.com/company/[A-Za-z0-9\-_%]+/?', re.I),
    "twitter":   re.compile(r'https?://(?:www\.)?(?:twitter|x)\.com/(?!share|intent|home|hashtag)[A-Za-z0-9_]+/?', re.I),
    "facebook":  re.compile(r'https?://(?:www\.)?facebook\.com/(?!sharer|share)[A-Za-z0-9_.]+/?', re.I),
    "instagram": re.compile(r'https?://(?:www\.)?instagram\.com/[A-Za-z0-9_.]+/?', re.I),
    "youtube":   re.compile(r'https?://(?:www\.)?youtube\.com/(?:c/|channel/|user/|@)[A-Za-z0-9_\-]+/?', re.I),
    "whatsapp":  re.compile(r'https?://(?:wa\.me|api\.whatsapp\.com/send)[/?][^\s"\'<>]+', re.I),
}

_CITY_LIST = [
    "Mumbai","Delhi","Bangalore","Bengaluru","Hyderabad","Ahmedabad","Chennai","Kolkata",
    "Surat","Pune","Jaipur","Lucknow","Nagpur","Indore","Thane","Bhopal","Patna","Vadodara",
    "Ghaziabad","Ludhiana","Agra","Nashik","Faridabad","Meerut","Rajkot","Varanasi","Noida",
    "Gurgaon","Gurugram","Chandigarh","Mysuru","Kochi","Amritsar","Dubai","Abu Dhabi",
    "Singapore","Hong Kong","Shanghai","London","New York","Toronto","Sydney","Melbourne",
]
_CITY_RE = re.compile(r"\b(" + "|".join(re.escape(c) for c in _CITY_LIST) + r")\b", re.I)

_INCORP_RE = [
    re.compile(r"(?:incorporated|established|founded|since|est\.?)\s*(?:in\s*)?(\d{4})", re.I),
    re.compile(r"(?:year\s+of\s+(?:incorporation|establishment))[:\s]+(\d{4})", re.I),
    re.compile(r"\bsince\s+(\d{4})\b", re.I),
    re.compile(r"\best(?:ablished)?\.?\s*(\d{4})\b", re.I),
]

_TURNOVER_RE = [
    re.compile(r"(?:turnover|revenue|sales)[:\s]+(?:rs\.?|inr|usd|\$)?\s*([\d,]+(?:\.\d+)?)\s*(cr(?:ore)?|lakh|million|billion)?", re.I),
    re.compile(r"(?:rs\.?|inr)\s*([\d,]+(?:\.\d+)?)\s*(cr(?:ore)?|lakh)\s*(?:turnover|revenue)", re.I),
]

_CERT_RE = re.compile(
    r"\b(ISO\s*\d{4,5}(?::\d{4})?|BIS|CE\b|FDA|GMP|HACCP|FSSAI|OHSAS|"
    r"SA\s*8000|IATF|REACH|RoHS|IS\s*\d+|NABL|CRISIL|ZED|MSME)\b", re.I
)

# Prioritised sub-pages: Homepage -> About -> Contact -> Products/Services -> Certifications -> Export/Import -> Team
CRAWL_PATHS = [
    "",
    "/about-us",
    "/about",
    "/contact-us",
    "/contact",
    "/products",
    "/services",
    "/certifications",
    "/export",
    "/import-export",
    "/leadership",
    "/team",
]


def _is_valid_company_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
        netloc = parsed.netloc.lower().replace("www.", "")
        for bad in BAD_DOMAINS:
            if bad in netloc:
                return False
        if _FREE_HOST_RE.search(netloc):
            return False
        if "." not in netloc:
            return False
        if len(parsed.path) > 100:
            return False
        return True
    except Exception:
        return False


def _domain_from_url(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def _source_reliability_score(company: dict) -> tuple[float, list[str]]:
    """Transparent 0.0-1.0 website/source reliability indicator (replaces TLD heuristics)."""
    url = str(company.get("active_website") or company.get("website") or "")
    score = 0.0
    reasons: list[str] = []
    if url.startswith("https://"):
        score += 0.30
        reasons.append("HTTPS website")
    elif url.startswith("http://"):
        score += 0.15
        reasons.append("HTTP website (no TLS)")

    scraped = company.get("scraped_urls") or []
    if len(scraped) >= 3:
        score += 0.30
        reasons.append(f"Verified across {len(scraped)} crawled pages")
    elif len(scraped) >= 1:
        score += 0.15
        reasons.append(f"Crawled {len(scraped)} page(s)")

    content_len = len(str(company.get("content") or ""))
    if content_len >= 1200:
        score += 0.25
        reasons.append("Rich website text extracted")
    elif content_len >= 250:
        score += 0.12
        reasons.append("Moderate website text extracted")

    if company.get("crawl_provider") == "firecrawl":
        score += 0.15
        reasons.append("Primary Firecrawl extraction succeeded")
    elif company.get("crawl_provider") in ("node", "requests"):
        score += 0.08
        reasons.append(f"Fallback crawler ({company.get('crawl_provider')}) extracted content")

    return round(min(score, 1.0), 3), reasons


def _da_heuristic(url: str) -> float:
    """Deprecated alias kept for backwards compatibility; prefers HTTPS check only."""
    return 0.6 if str(url or "").startswith("https://") else 0.3


def _detect_channel(text: str) -> str:
    tl = text.lower()
    scores = {ch: sum(1 for kw in kws if kw in tl) for ch, kws in _CHANNEL_KW.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else ""


def _detect_industry(text: str) -> str:
    tl = text.lower()
    for ind, kws in INDUSTRY_MAP.items():
        if any(kw in tl for kw in kws):
            return ind
    return ""


def _detect_city(text: str, html: str = "") -> str:
    m = re.search(r'"addressLocality"\s*:\s*"([^"]{2,40})"', html, re.I)
    if m:
        return m.group(1).strip()
    m = _CITY_RE.search(text)
    return m.group(1).title() if m else ""


def _detect_country(text: str) -> str:
    tl = text.lower()
    signals = [
        ("India",     ["india","indian",".in","bharat"]),
        ("UAE",       ["uae","dubai","abu dhabi","emirates"]),
        ("USA",       ["usa","united states","america"]),
        ("UK",        ["uk","united kingdom","britain"]),
        ("Singapore", ["singapore"]),
        ("Germany",   ["germany"]),
        ("Canada",    ["canada"]),
        ("Australia", ["australia"]),
    ]
    for country, sigs in signals:
        if any(s in tl for s in sigs):
            return country
    return ""


def _detect_incorporation(text: str) -> str:
    for pat in _INCORP_RE:
        m = pat.search(text)
        if m:
            return m.group(1)
    return ""


def _detect_size(text: str) -> str:
    patterns = [
        (re.compile(r"\b(\d{1,4})\s*[-–to]+\s*(\d{2,5})\s*(employees|staff)\b", re.I), "{a}–{b}"),
        (re.compile(r"\b(\d{2,5})\s*\+?\s*(employees|staff|people|workers)\b", re.I), "{n}+"),
        (re.compile(r"team\s+of\s+(\d+)", re.I), "team of {n}"),
    ]
    for pat, label in patterns:
        m = pat.search(text)
        if m:
            if "{a}" in label:
                return f"{m.group(1)}–{m.group(2)}"
            return label.replace("{n}", m.group(1))
    return ""


def _detect_turnover(text: str) -> str:
    for pat in _TURNOVER_RE:
        m = pat.search(text)
        if m:
            val  = m.group(1).replace(",", "")
            unit = (m.group(2) or "").lower() if m.lastindex and m.lastindex >= 2 else ""
            return f"₹{val} {unit}".strip() if unit else f"₹{val}"
    return ""


def _detect_certs(text: str) -> list:
    return list(set(m.group(0).strip() for m in _CERT_RE.finditer(text)))[:10]


def _detect_exports(text: str) -> list:
    markets = ["usa","uk","europe","middle east","uae","dubai","africa",
               "southeast asia","australia","canada","germany","france",
               "japan","china","bangladesh","sri lanka","nepal"]
    return [m.title() for m in markets if m in text.lower()]


def _detect_social(html: str) -> dict:
    social = {}
    for platform, pat in _SOCIAL_PATTERNS.items():
        m = pat.search(html)
        if m:
            url = m.group(0).rstrip("/")
            if platform == "twitter" and any(x in url for x in ["/share", "/intent"]):
                continue
            if platform == "facebook" and "/sharer" in url:
                continue
            social[platform] = url
    return social


def _fetch_page(url: str, timeout: int = SCRAPE_TIMEOUT) -> tuple:
    """Fetch a public HTTP(S) page safely (SSRF-protected, size-limited)."""
    try:
        resp = safe_http_get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; BuyeraBot/3.0)"},
            max_bytes=2 * 1024 * 1024,
        )
        if resp.status_code != 200:
            return "", "", ""
        html = resp.text
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
            tag.decompose()
        return soup.get_text(separator=" ", strip=True)[:6000], html[:30000], str(resp.url)
    except Exception as exc:
        logger.debug("Skipped/failed page fetch for %s: %s", url, exc)
        return "", "", ""


def deep_crawl(website: str, query: str = "") -> dict:
    ok, reason = validate_public_url(website)
    if not ok:
        logger.warning("Blocked unsafe crawl URL %r: %s", website, reason)
        return {
            "content": "", "all_html": "", "email": "", "phone": "",
            "active_website": website, "crawl_provider": "blocked",
            "scraped_urls": [], "social_links": {}, "blocked_reason": reason,
        }

    base         = website.rstrip("/")
    all_text     = ""
    all_html     = ""
    emails       = set()
    phones       = set()
    scraped_urls: list[str] = []

    # 1. Firecrawl first (JS-rendered pages, clean markdown/HTML)
    firecrawl_ok = False
    try:
        firecrawl_data = firecrawl_scrape(website, timeout=max(SCRAPE_TIMEOUT, 20))
        if firecrawl_data:
            firecrawl_text = firecrawl_data.get("content", "")
            firecrawl_html = firecrawl_data.get("html", "")
            page_url = firecrawl_data.get("page_url") or website
            all_text += " " + firecrawl_text
            all_html += firecrawl_html
            emails.update(EMAIL_RE.findall(firecrawl_text))
            phones.update(m.group().strip() for m in PHONE_RE.finditer(firecrawl_text))
            firecrawl_ok = bool(firecrawl_text or firecrawl_html)
            if firecrawl_ok:
                scraped_urls.append(page_url)
                logger.info("Firecrawl successfully scraped %s", page_url)
    except Exception as exc:
        logger.warning("Firecrawl failed for %s: %s — using fallback crawler", website, exc)

    # 2. Optional Node crawler fallback (only when NODE_CRAWLER_URL is explicitly configured)
    node_ok = False
    if not firecrawl_ok and NODE_CRAWLER_URL:
        try:
            resp = requests.post(
                f"{NODE_CRAWLER_URL}/crawl",
                json={"url": website},
                timeout=max(SCRAPE_TIMEOUT, 15),
            )
            if resp.status_code == 200:
                d = resp.json()
                all_text += " " + d.get("content", "")
                all_html += d.get("html", "")
                if d.get("email"):
                    emails.add(d["email"])
                if d.get("phone"):
                    phones.add(d["phone"])
                for u in (d.get("scraped_urls") or []):
                    if u and u not in scraped_urls:
                        scraped_urls.append(u)
                node_ok = bool(d.get("content") or d.get("html"))
        except Exception as exc:
            logger.debug("Node crawler fallback unavailable for %s: %s", website, exc)

    # 3. Prioritised BS4 sub-page enrichment within MAX_PAGES_PER_DOMAIN limit
    remaining_budget = max(0, MAX_PAGES_PER_DOMAIN - len(scraped_urls))
    if firecrawl_ok:
        paths = CRAWL_PATHS[1 : 1 + min(remaining_budget, 3)]
    elif node_ok:
        paths = CRAWL_PATHS[1 : 1 + min(remaining_budget, 2)]
    else:
        paths = CRAWL_PATHS[:MAX_PAGES_PER_DOMAIN]

    def _crawl(path):
        target = base + path if path else base
        return _fetch_page(target, timeout=SCRAPE_TIMEOUT)

    if paths:
        with ThreadPoolExecutor(max_workers=min(MAX_CONCURRENT_SCRAPES, len(paths))) as ex:
            futures = {ex.submit(_crawl, p): p for p in paths}
            try:
                for future in as_completed(futures, timeout=max(20, SCRAPE_TIMEOUT * 3)):
                    try:
                        text, html, final_url = future.result(timeout=SCRAPE_TIMEOUT + 2)
                        if text:
                            all_text += " " + text
                            all_html += html
                            if final_url and final_url not in scraped_urls:
                                scraped_urls.append(final_url)
                            for m in EMAIL_RE.finditer(text):
                                emails.add(m.group())
                            for m in PHONE_RE.finditer(text):
                                phones.add(m.group().strip())
                    except Exception:
                        pass
            except Exception:
                pass

    all_text = all_text[:12000].strip()
    all_html = all_html[:50000]

    clean_emails = [
        e for e in emails
        if not re.search(r"\.(png|jpg|gif|svg|ico|css|js|webp)$", e, re.I)
        and "@" in e and len(e) < 80
        and not re.search(r"@example|@test|@sample|@sentry|@wixpress", e, re.I)
    ]
    best_email = next(
        (e for e in clean_emails
         if not re.search(r"^(noreply|no-reply|donotreply|webmaster|postmaster)", e, re.I)),
        clean_emails[0] if clean_emails else "",
    )

    social = _detect_social(all_html)

    return {
        "content":            all_text,
        "all_html":           all_html,
        "email":              best_email,
        "phone":              sorted(phones, key=len, reverse=True)[0] if phones else "",
        "city":               _detect_city(all_text, all_html),
        "country_detected":   _detect_country(all_text),
        "incorporation_date": _detect_incorporation(all_text),
        "company_size":       _detect_size(all_text),
        "channel_type":       _detect_channel(all_text),
        "industry_detected":  _detect_industry(all_text),
        "annual_turnover":    _detect_turnover(all_text),
        "certifications":     _detect_certs(all_text),
        "export_markets":     _detect_exports(all_text),
        "active_website":     scraped_urls[0] if scraped_urls else website,
        "scraped_urls":       scraped_urls,
        "crawl_provider":     "firecrawl" if firecrawl_ok else ("node" if node_ok else "requests"),
        "linkedin_url":       social.get("linkedin", ""),
        "twitter_url":        social.get("twitter", ""),
        "facebook_url":       social.get("facebook", ""),
        "instagram_url":      social.get("instagram", ""),
        "youtube_url":        social.get("youtube", ""),
        "whatsapp_url":       social.get("whatsapp", ""),
        "social_links":       social,
    }


def enrich_company(company: dict, query: str = "", quality_threshold: int = 0) -> dict | None:
    website = company.get("website", "")
    name    = company.get("company", "")

    logger.info("Enriching: %s (%s)", name, website[:50])

    # Step 1: Deep crawl
    crawl = deep_crawl(website, query=query)
    company.update({k: v for k, v in crawl.items() if k not in ("content", "all_html")})
    company["content"] = crawl["content"]

    # Step 2: LLM pipeline (fixed import)
    try:
        try:
            from .llm import full_llm_pipeline, extract_directory_companies
        except ImportError:
            from llm import full_llm_pipeline, extract_directory_companies

        llm = full_llm_pipeline(
            query=query, company=name, website=website, content=crawl["content"])

        if llm.get("summary"):
            company["ai_summary"] = llm["summary"]
        if llm.get("products"):
            company["products"] = llm["products"]
        if llm.get("usp"):
            company["usp"] = llm["usp"]
        if llm.get("key_customers"):
            company["key_customers"] = llm["key_customers"]

        for comp_field, llm_field in [
            ("channel_type",      "channel_type"),
            ("industry_detected", "industry"),
            ("company_size",      "company_size"),
            ("city",              "city"),
            ("country_detected",  "country"),
            ("incorporation_date","incorporation_date"),
            ("annual_turnover",   "annual_turnover"),
            ("contact_person",    "contact_person"),
            ("contact_email",     "contact_email"),
            ("linkedin_url",      "linkedin_url"),
        ]:
            if llm.get(llm_field) and not company.get(comp_field):
                company[comp_field] = llm[llm_field]

        company["contact_title"]      = llm.get("contact_title", "")
        company["contact_linkedin"]   = llm.get("contact_linkedin", "")
        company["contact_confidence"] = llm.get("confidence", "low")
        company["is_directory"]       = llm.get("is_directory", False)
        company["is_valid_lead"]      = llm.get("is_valid_lead", True)
        company["rejection_reason"]   = llm.get("rejection_reason", "")
        company["grok_score"]         = llm.get("relevance_score", 5)

        company["certifications"] = list(set(
            crawl.get("certifications", []) + [str(c) for c in llm.get("certifications", [])]
        ))[:15]
        company["export_markets"] = list(set(
            crawl.get("export_markets", []) + [str(e) for e in llm.get("export_markets", [])]
        ))[:15]

    except Exception as exc:
        logger.warning("LLM pipeline error for %s: %s — using crawl data only", name, exc)
        # Ensure required fields exist even without LLM
        company.setdefault("ai_summary", company.get("snippet", ""))
        company.setdefault("products", [])
        company.setdefault("is_valid_lead", True)
        company.setdefault("rejection_reason", "")
        company.setdefault("grok_score", 5)
        company.setdefault("is_directory", False)
        company.setdefault("certifications", crawl.get("certifications", []))
        company.setdefault("export_markets", crawl.get("export_markets", []))

    # Quality gate — only reject if above threshold AND no contact
    if quality_threshold >= 2:
        has_contact = any([
            company.get("email"),
            company.get("phone"),
            company.get("linkedin_url"),
            company.get("contact_person"),
        ])
        if not has_contact and not company.get("is_directory"):
            logger.info("Filtered (no contact, threshold=%d): %s", quality_threshold, name)
            return None

    if quality_threshold >= 3:
        if not company.get("is_valid_lead") or int(company.get("grok_score", 0) or 0) < 6:
            logger.info("Filtered (Grok rejected): %s score=%s", name, company.get("grok_score"))
            return None

    # Directory extraction
    if company.get("is_directory") and crawl.get("content"):
        try:
            try:
                from .llm import extract_directory_companies
            except ImportError:
                from llm import extract_directory_companies
            dir_cos = extract_directory_companies(website, crawl["content"])
            company["directory_companies"] = dir_cos
            company["directory_count"]     = len(dir_cos)
        except Exception:
            pass

    return company


def parallel_enrich(companies: list, query: str = "",
                    quality_threshold: int = 0, max_workers: int = 3) -> list:
    enriched = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {
            ex.submit(enrich_company, c, query, quality_threshold): c
            for c in companies
        }
        for future in as_completed(futures, timeout=150):
            try:
                result = future.result(timeout=90)
                if result is not None:
                    enriched.append(result)
            except Exception as exc:
                logger.warning("Enrichment failed: %s", exc)
                # Always keep the lead with basic data rather than dropping it
                c = futures[future]
                c.setdefault("ai_summary",   c.get("snippet", ""))
                c.setdefault("products",     [])
                c.setdefault("is_valid_lead", True)
                c.setdefault("grok_score",   5)
                if quality_threshold < 2:
                    enriched.append(c)
    return enriched


def _score(query: str, company: dict) -> dict:
    """Compute an explainable 0-100 lead score with 5 transparent dimensions:

    - Industry & service relevance:  30%
    - Business opportunity signals:  25%
    - Contactability:                20%
    - Company profile completeness:  15%
    - Website & source reliability:  10%

    Also populates `final_score` (0.0-1.0) for backward compatibility.
    """
    try:
        try:
            from .nlp import semantic_similarity, keyword_match_ratio, ai_summary_for_query
        except ImportError:
            from nlp import semantic_similarity, keyword_match_ratio, ai_summary_for_query
    except Exception:
        company.setdefault("final_score", 0.3)
        company.setdefault("lead_score_100", 30.0)
        company.setdefault("importance", "low")
        company.setdefault("ai_summary", company.get("snippet", ""))
        company.setdefault("score_breakdown", {})
        return company

    content = company.get("content", "") or company.get("snippet", "")
    combined = " ".join(filter(None, [
        company.get("company", ""),
        company.get("snippet", ""),
        company.get("ai_summary", ""),
        company.get("industry_detected", ""),
        content[:3000],
    ]))

    reasons: list[str] = []
    missing: list[str] = []
    evidence: list[str] = []

    # 1. Industry & service relevance (30%)
    sem_score = semantic_similarity(query, combined) if combined.strip() else 0.0
    kw_score = keyword_match_ratio(query, combined)
    llm_rel_raw = company.get("grok_score")
    if llm_rel_raw is not None:
        llm_rel = max(0.0, min(float(llm_rel_raw) / 10.0, 1.0))
        relevance = round((0.40 * sem_score) + (0.30 * kw_score) + (0.30 * llm_rel), 3)
        evidence.append(f"AI relevance assessment: {llm_rel_raw}/10 (inference)")
    else:
        relevance = round((0.55 * sem_score) + (0.45 * kw_score), 3)
    if relevance >= 0.6:
        reasons.append("Strong keyword and topic alignment with search query")
    elif relevance < 0.25:
        missing.append("Limited textual alignment with target query")

    # 2. Business opportunity signals (25%)
    opp = 0.0
    if company.get("channel_type") in ("Manufacturer", "Importer", "Distributor", "Wholesaler"):
        opp += 0.30
        reasons.append(f"Target B2B channel detected ({company['channel_type']})")
    if company.get("export_markets"):
        opp += 0.25
        reasons.append("Export/international trade activity mentioned")
    if company.get("certifications"):
        opp += 0.15
        evidence.append(f"Certifications mentioned on site: {', '.join(str(x) for x in company['certifications'][:4])}")
    if company.get("compliance_gaps"):
        opp += 0.20
        reasons.append("Potential regulatory-service opportunity identified")
    if company.get("annual_turnover"):
        opp += 0.10
        evidence.append(f"Revenue mentioned: {company['annual_turnover']}")
    if company.get("is_valid_lead") is False:
        opp = max(0.0, opp - 0.50)
        missing.append(f"Flagged low relevance: {company.get('rejection_reason') or 'not a clear match'}")
    opp = round(min(opp, 1.0), 3)

    # 3. Contactability (20%) — presence does NOT imply verification
    contact = 0.0
    if company.get("email"):
        contact += 0.35
        evidence.append(f"Email found: {company['email']}")
    else:
        missing.append("No email address found")
    if company.get("phone"):
        contact += 0.20
        evidence.append(f"Phone listed: {company['phone']}")
    else:
        missing.append("No phone number found")
    if company.get("contact_person"):
        contact += 0.25
        reasons.append(f"Named contact found ({company['contact_person']})")
    else:
        missing.append("No decision-maker name identified")
    if company.get("linkedin_url") or company.get("contact_linkedin"):
        contact += 0.20
        evidence.append("LinkedIn profile link present")
    contact = round(min(contact, 1.0), 3)

    # 4. Company profile completeness (15%)
    profile_fields = [
        ("industry_detected", "Industry"),
        ("channel_type", "Channel type"),
        ("city", "City"),
        ("country_detected", "Country"),
        ("company_size", "Company size"),
        ("incorporation_date", "Incorporation year"),
        ("products", "Products/services"),
        ("ai_summary", "Company summary"),
    ]
    present_count = sum(1 for k, _ in profile_fields if company.get(k))
    completeness = round(present_count / len(profile_fields), 3)
    for k, label in profile_fields:
        if not company.get(k):
            missing.append(f"Missing {label.lower()}")

    # 5. Website & source reliability (10%)
    reliability, rel_reasons = _source_reliability_score(company)
    evidence.extend(rel_reasons)

    # Weighted 0-100 score
    score_100 = round(
        (30.0 * relevance)
        + (25.0 * opp)
        + (20.0 * contact)
        + (15.0 * completeness)
        + (10.0 * reliability),
        1,
    )
    score_100 = max(0.0, min(score_100, 100.0))
    final = round(score_100 / 100.0, 3)

    importance = "high" if score_100 >= 60 else "medium" if score_100 >= 38 else "low"

    if not company.get("ai_summary") and combined.strip():
        try:
            company["ai_summary"] = ai_summary_for_query(query, combined, max_sentences=3)
        except Exception:
            company["ai_summary"] = company.get("snippet", "")

    breakdown = {
        "industry_relevance":   {"weight": 30, "score": round(relevance * 30, 1), "normalized": relevance},
        "business_opportunity": {"weight": 25, "score": round(opp * 25, 1), "normalized": opp},
        "contactability":       {"weight": 20, "score": round(contact * 20, 1), "normalized": contact},
        "profile_completeness": {"weight": 15, "score": round(completeness * 15, 1), "normalized": completeness},
        "source_reliability":   {"weight": 10, "score": round(reliability * 10, 1), "normalized": reliability},
    }

    company.update({
        "semantic_score":   sem_score,
        "keyword_score":    kw_score,
        "domain_authority": reliability,  # replaced TLD heuristic with source reliability
        "source_reliability": reliability,
        "contact_presence": contact,
        "final_score":      final,
        "lead_score_100":   score_100,
        "score_breakdown":  breakdown,
        "score_reasons":    reasons[:6],
        "missing_info":     missing[:8],
        "score_evidence":   evidence[:8],
        "importance":       importance,
    })
    return company


class SerpApiError(RuntimeError):
    """Raised when a SerpApi request fails or is misconfigured."""


def _get_serp_api_key() -> str:
    """Return configured SERP_API_KEY without caching stale empty values."""
    if SERP_API_KEY and SERP_API_KEY.strip():
        return SERP_API_KEY.strip()
    return os.getenv("SERP_API_KEY", "").strip()


def _sanitize_serp_message(message: str, api_key: str = "") -> str:
    """Remove any accidental API key leakage from error messages."""
    text = str(message or "").strip()
    if api_key and api_key in text:
        text = text.replace(api_key, "[REDACTED]")
    text = re.sub(r"(api_key=)[^&\s]+", r"\1[REDACTED]", text, flags=re.I)
    return text[:300]


def _serp_search(search_query: str, country_filter: str = "",
                 start: int = 0, num: int = 10) -> list:
    api_key = _get_serp_api_key()
    if not api_key:
        raise SerpApiError("SERP_API_KEY is not configured on the backend server.")
    if GoogleSearch is None:
        raise SerpApiError("SerpApi client (google-search-results) is not installed on the server.")

    params = {
        "engine":  "google",
        "q":       search_query,
        "api_key": api_key,
        "num":     num,
        "start":   start,
    }
    gl = COUNTRY_GL.get(country_filter.lower(), "")
    if gl:
        params["gl"] = gl
    try:
        result = GoogleSearch(params).get_dict()
    except Exception as exc:
        clean_err = _sanitize_serp_message(str(exc), api_key)
        logger.error("SERP request exception for '%s': %s", search_query[:50], clean_err)
        raise SerpApiError(f"SerpApi request failed: {clean_err}") from exc

    if not isinstance(result, dict):
        raise SerpApiError("SerpApi returned an unexpected non-object response.")

    if result.get("error"):
        clean_err = _sanitize_serp_message(str(result.get("error")), api_key)
        logger.error("SERP API error for '%s': %s", search_query[:50], clean_err)
        raise SerpApiError(f"SerpApi error: {clean_err}")

    organic = result.get("organic_results", [])
    return organic if isinstance(organic, list) else []


def google_search(
    query: str,
    max_results: int = 10,
    start: int = 0,
    exclude_domains: set | None = None,
    max_pages: int = 1,
    country_filter: str | None = None,
    trusted_only: bool = False,
    quality_threshold: int = 0,
) -> dict:
    api_key = _get_serp_api_key()
    if not api_key:
        return {
            "companies": [], "next_start": start, "has_more": False,
            "pages_scanned": 0, "queries_used": 0, "candidates_found": 0,
            "serp_errors": 1, "effective_country": country_filter or "",
            "error": "SERP_API_KEY is not configured on the backend server.",
        }
    if GoogleSearch is None:
        return {
            "companies": [], "next_start": start, "has_more": False,
            "pages_scanned": 0, "queries_used": 0, "candidates_found": 0,
            "serp_errors": 1, "effective_country": country_filter or "",
            "error": "SerpApi client (google-search-results) is not installed on the server.",
        }

    country_filter = (country_filter or "").strip().lower()

    # Fixed import — works both as package and standalone
    try:
        try:
            from .search_strategy import generate_search_queries
        except ImportError:
            from search_strategy import generate_search_queries
    except Exception as exc:
        logger.error("Cannot import search_strategy: %s — using single query", exc)
        generate_search_queries = lambda q, **kw: [q]

    search_queries = generate_search_queries(query, country=country_filter, city="", industry="")
    search_queries = search_queries[:MAX_SERP_QUERIES] or [query]
    logger.info("Using %d search queries (start=%d) for: %s", len(search_queries), start, query[:60])

    seen_domains = set(exclude_domains or [])
    candidates   = []
    pages_scanned = 0
    serp_errors: list[str] = []
    base_start   = max(0, int(start))

    def _run_query(sq_start):
        sq, s = sq_start
        return _serp_search(sq, country_filter, start=s, num=10)

    # Honour pagination offset (`start`) and cap total SERP API calls strictly
    query_jobs: list[tuple[str, int]] = []
    for p in range(max(1, int(max_pages))):
        offset = base_start + (p * 10)
        for sq in search_queries:
            if len(query_jobs) >= MAX_SERP_CALLS_PER_SEARCH:
                break
            query_jobs.append((sq, offset))

    all_raw = []
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(query_jobs)))) as ex:
        futures = [ex.submit(_run_query, job) for job in query_jobs]
        try:
            for future in as_completed(futures, timeout=30):
                try:
                    results = future.result(timeout=15)
                    all_raw.extend(results)
                    pages_scanned += 1
                except Exception as exc:
                    clean_err = _sanitize_serp_message(str(exc), api_key)
                    serp_errors.append(clean_err)
                    logger.warning("SERP query failed: %s", clean_err)
        except Exception as exc:
            clean_err = _sanitize_serp_message(str(exc), api_key)
            serp_errors.append(f"Search timed out: {clean_err}")
            logger.warning("SERP batch timeout: %s", clean_err)

    logger.info(
        "Total raw SERP results: %d across %d successful call(s), %d failed call(s)",
        len(all_raw), pages_scanned, len(serp_errors),
    )

    if pages_scanned == 0 and serp_errors:
        return {
            "companies": [],
            "next_start": base_start,
            "has_more": False,
            "pages_scanned": 0,
            "queries_used": len(query_jobs),
            "candidates_found": 0,
            "serp_errors": len(serp_errors),
            "effective_country": country_filter,
            "error": serp_errors[0],
        }

    for r in all_raw:
        if not isinstance(r, dict):
            continue
        link  = r.get("link", "")
        title = r.get("title", "")
        if not link or not _is_valid_company_url(link):
            continue
        domain = _domain_from_url(link)
        if not domain or domain in seen_domains:
            continue
        seen_domains.add(domain)
        candidates.append({
            "company": _clean_title(title),
            "website": link,
            "snippet": r.get("snippet", ""),
            "domain":  domain,
        })

    candidates_found = len(candidates)
    logger.info("Unique candidates after filter: %d", candidates_found)
    batch_limit = max(1, min(int(max_results), MAX_COMPANIES_PER_BATCH))
    candidates = candidates[:batch_limit]

    if candidates:
        candidates = parallel_enrich(
            candidates, query=query,
            quality_threshold=quality_threshold,
            max_workers=MAX_CONCURRENT_SCRAPES,
        )

    scored = []
    for c in candidates:
        try:
            scored.append(_score(query, c))
        except Exception as exc:
            logger.warning("Scoring failed: %s", exc)
            c.setdefault("final_score", 0.0)
            c.setdefault("lead_score_100", 0.0)
            c.setdefault("importance", "low")
            c.setdefault("ai_summary", c.get("snippet", ""))
            c.setdefault("products", [])
            scored.append(c)

    scored.sort(key=lambda x: x.get("final_score", 0), reverse=True)

    next_start = base_start + (max(1, int(max_pages)) * 10)
    has_more = len(all_raw) >= 10 and next_start < 100

    out = {
        "companies":         scored,
        "next_start":        next_start,
        "has_more":          has_more,
        "pages_scanned":     pages_scanned,
        "queries_used":      len(query_jobs),
        "candidates_found":  candidates_found,
        "serp_errors":       len(serp_errors),
        "effective_country": country_filter,
        "error":             "",
    }
    if serp_errors:
        out["warning"] = f"{len(serp_errors)} of {len(query_jobs)} search call(s) failed: {serp_errors[0]}"
    return out


def _clean_title(title: str) -> str:
    return re.sub(
        r"\s*[\|\-–—:]+\s*(home|welcome|official\s+website|about|contact|homepage)\s*$",
        "", title, flags=re.I,
    ).strip()


def linkedin_discovery(query: str, country_filter: str | None = None,
                       trusted_only: bool = False, max_results: int = 5,
                       exclude_domains: set | None = None) -> list:
    api_key = _get_serp_api_key()
    if not api_key or GoogleSearch is None:
        return []
    country_filter = (country_filter or "").strip().lower()
    params = {
        "engine":  "google",
        "q":       f"{query} site:linkedin.com/in",
        "api_key": api_key,
        "num":     max_results,
    }
    gl = COUNTRY_GL.get(country_filter, "")
    if gl:
        params["gl"] = gl
    try:
        results = GoogleSearch(params).get_dict()
        if isinstance(results, dict) and results.get("error"):
            logger.warning(
                "LinkedIn SERP error: %s",
                _sanitize_serp_message(str(results.get("error")), api_key),
            )
            return []
        return [
            {"name": r.get("title", ""), "profile": r.get("link", ""), "snippet": r.get("snippet", "")}
            for r in (results.get("organic_results", []) if isinstance(results, dict) else [])
            if isinstance(r, dict)
        ]
    except Exception as exc:
        logger.error("LinkedIn search failed: %s", _sanitize_serp_message(str(exc), api_key))
        return []


def smart_google_search(queries: list) -> tuple:
    all_companies, all_people = [], []
    for q in queries:
        result = google_search(q)
        all_companies.extend(result.get("companies", []))
        all_people.extend(linkedin_discovery(q))
    return all_companies[:10], all_people[:10]
