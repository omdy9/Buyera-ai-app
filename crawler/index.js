import dns from "dns/promises";
import express from "express";
import axios from "axios";
import * as cheerio from "cheerio";
import net from "net";

const app = express();
app.use(express.json({ limit: "64kb" }));

const PORT = Number(process.env.PORT || 5050);
const REQUEST_TIMEOUT_MS = Number(process.env.CRAWL_TIMEOUT_MS || 12000);
const MAX_RESPONSE_BYTES = Number(process.env.MAX_RESPONSE_BYTES || 3 * 1024 * 1024);
const MAX_PAGES_PER_DOMAIN = Math.min(Number(process.env.MAX_PAGES_PER_DOMAIN || 6), 10);

const EMAIL_RE = /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-z]{2,}/g;
const PHONE_RE = /\+?\d[\d\s\-()\.]{8,}/g;
const LINKEDIN_RE = /https?:\/\/(?:www\.)?linkedin\.com\/company\/[A-Za-z0-9\-_%]+\/?/gi;

const BLOCKED_HOSTNAMES = new Set([
  "localhost",
  "localhost.localdomain",
  "metadata.google.internal",
  "metadata",
  "169.254.169.254",
  "100.100.100.200",
]);

function isBlockedIp(ip) {
  const version = net.isIP(ip);
  if (!version) return true;
  if (version === 4) {
    const parts = ip.split(".").map(Number);
    const [a, b] = parts;
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    if (a >= 224) return true;
    return false;
  }
  const low = ip.toLowerCase();
  if (low === "::1" || low === "::" || low.startsWith("fe80:") || low.startsWith("fc") || low.startsWith("fd")) {
    return true;
  }
  return false;
}

async function validatePublicUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return { ok: false, reason: "Invalid URL" };
  }
  if (!["http:", "https:"].includes(parsed.protocol)) {
    return { ok: false, reason: `Unsupported protocol: ${parsed.protocol}` };
  }
  const hostname = parsed.hostname.toLowerCase().replace(/\.$/, "");
  if (
    !hostname ||
    BLOCKED_HOSTNAMES.has(hostname) ||
    hostname.endsWith(".localhost") ||
    hostname.endsWith(".internal") ||
    !hostname.includes(".")
  ) {
    return { ok: false, reason: `Blocked hostname: ${hostname}` };
  }
  if (net.isIP(hostname)) {
    return isBlockedIp(hostname)
      ? { ok: false, reason: `Blocked IP: ${hostname}` }
      : { ok: true, url: parsed.toString() };
  }
  try {
    const records = await dns.lookup(hostname, { all: true });
    if (!records.length) return { ok: false, reason: "No DNS records" };
    for (const r of records) {
      if (isBlockedIp(r.address)) {
        return { ok: false, reason: `Resolves to blocked IP: ${r.address}` };
      }
    }
  } catch {
    return { ok: false, reason: "DNS lookup failed" };
  }
  return { ok: true, url: parsed.toString() };
}

// ---- Channel type keywords ----
const CHANNEL_KEYWORDS = {
  Manufacturer: [
    "manufacturer", "manufacturing", "we manufacture", "our factory",
    "production facility", "our plant", "fabricat", "oem", "odm",
  ],
  Importer: [
    "importer", "import", "we import", "imported from", "importing",
    "customs", "iec", "cif", "fob",
  ],
  Wholesaler: [
    "wholesaler", "wholesale", "bulk supply", "bulk order",
    "bulk pricing", "minimum order quantity", "moq",
  ],
  Distributor: [
    "distributor", "distribution", "authorised distributor",
    "authorized distributor", "exclusive distributor", "channel partner",
  ],
  Trader: ["trader", "trading company", "trading house", "commodity trading", "buy and sell"],
  Retailer: ["retailer", "retail", "walk-in", "showroom", "store", "shop online", "add to cart", "buy now"],
};

function detectChannelType(text) {
  const lower = text.toLowerCase();
  let best = "";
  let bestScore = 0;
  for (const [channel, keywords] of Object.entries(CHANNEL_KEYWORDS)) {
    const score = keywords.filter((kw) => lower.includes(kw)).length;
    if (score > bestScore) {
      bestScore = score;
      best = channel;
    }
  }
  return best;
}

const SIZE_PATTERNS = [
  [/\b(\d{1,4})\s*[-–to]+\s*(\d{2,5})\s*(employees|staff)\b/i, (m) => `${m[1]}–${m[2]}`],
  [/\b(\d{2,5})\s*\+?\s*(employees|staff|people|professionals)\b/i, (m) => `${m[1]}+`],
  [/team\s+of\s+(\d+)/i, (m) => `team of ${m[1]}`],
];

function detectCompanySize(text) {
  for (const [pattern, formatter] of SIZE_PATTERNS) {
    const m = text.match(pattern);
    if (m) return formatter(m);
  }
  return "";
}

const INCORP_PATTERNS = [
  /(?:incorporated|established|founded|since|est\.?)\s*(?:in\s*)?(\d{4})/i,
  /(?:year\s+of\s+(?:incorporation|establishment|founding))[:\s]+(\d{4})/i,
  /(?:date\s+of\s+incorporation)[:\s]+(\d{1,2}[/-]\d{1,2}[/-]\d{4})/i,
];

function detectIncorporation(text) {
  for (const pat of INCORP_PATTERNS) {
    const m = text.match(pat);
    if (m) return m[1];
  }
  return "";
}

const MAJOR_CITIES = [
  "Mumbai", "Delhi", "Bangalore", "Bengaluru", "Hyderabad", "Ahmedabad", "Chennai",
  "Kolkata", "Surat", "Pune", "Jaipur", "Lucknow", "Nagpur", "Indore", "Thane",
  "Bhopal", "Visakhapatnam", "Patna", "Vadodara", "Ghaziabad", "Ludhiana", "Agra",
  "Nashik", "Faridabad", "Meerut", "Rajkot", "Varanasi", "Aurangabad", "Coimbatore",
  "Vijayawada", "Noida", "Gurgaon", "Gurugram", "Chandigarh", "Mysore", "Mysuru",
  "Amritsar", "Kochi", "Cochin", "Ernakulam", "Dubai", "Abu Dhabi", "Singapore",
  "Kuala Lumpur", "Hong Kong", "Shanghai", "Beijing", "London", "New York",
  "Los Angeles", "Toronto", "Sydney", "Melbourne", "Frankfurt", "Paris", "Amsterdam",
];
const CITY_RE = new RegExp(`\\b(${MAJOR_CITIES.join("|")})\\b`, "i");

function detectCity(text, html) {
  const jsonLdMatch = html.match(/"addressLocality"\s*:\s*"([^"]{2,40})"/i);
  if (jsonLdMatch) return jsonLdMatch[1].trim();
  const itemPropMatch = html.match(/itemprop=["']addressLocality["'][^>]*>([^<]{2,40})</i);
  if (itemPropMatch) return itemPropMatch[1].trim();
  const m = text.match(CITY_RE);
  return m ? m[1] : "";
}

const COUNTRY_SIGNALS = {
  India: ["india", "indian", ".in", "bharath", "bharat"],
  UAE: ["uae", "dubai", "abu dhabi", "emirates"],
  USA: ["usa", "united states", "america"],
  UK: ["uk", "united kingdom", "britain", "england", "london"],
  Germany: ["germany", "german", "deutschland"],
  Singapore: ["singapore"],
  Canada: ["canada", "canadian"],
  Australia: ["australia", "australian"],
  China: ["china", "chinese"],
  Italy: ["italy", "italian"],
};

function detectCountry(text) {
  const lower = text.toLowerCase();
  for (const [country, signals] of Object.entries(COUNTRY_SIGNALS)) {
    if (signals.some((s) => lower.includes(s))) return country;
  }
  return "";
}

async function fetchPageSafe(url, maxRedirects = 4) {
  let current = url;
  for (let hop = 0; hop <= maxRedirects; hop++) {
    const check = await validatePublicUrl(current);
    if (!check.ok) {
      return { html: "", status: 0, url: current, blocked: check.reason };
    }
    try {
      const res = await axios.get(check.url, {
        timeout: REQUEST_TIMEOUT_MS,
        maxContentLength: MAX_RESPONSE_BYTES,
        maxBodyLength: MAX_RESPONSE_BYTES,
        maxRedirects: 0,
        validateStatus: (s) => s >= 200 && s < 400,
        headers: { "User-Agent": "Mozilla/5.0 (compatible; BuyeraBot/3.0)" },
      });
      if ([301, 302, 303, 307, 308].includes(res.status) && res.headers.location) {
        current = new URL(res.headers.location, check.url).toString();
        continue;
      }
      return { html: typeof res.data === "string" ? res.data : "", status: res.status, url: check.url };
    } catch {
      return { html: "", status: 0, url: current };
    }
  }
  return { html: "", status: 0, url: current };
}

app.post("/crawl", async (req, res) => {
  const rawUrl = String(req.body?.url || "").trim();
  if (!rawUrl) return res.status(400).json({ error: "url is required" });

  const initialCheck = await validatePublicUrl(rawUrl);
  if (!initialCheck.ok) {
    return res.status(400).json({ error: `Blocked URL: ${initialCheck.reason}` });
  }

  const base = initialCheck.url.replace(/\/+$/, "");
  const candidatePaths = ["", "/about-us", "/contact-us", "/products", "/certifications", "/export"];
  const pages = candidatePaths.slice(0, MAX_PAGES_PER_DOMAIN).map((p) => (p ? `${base}${p}` : base));

  let combinedText = "";
  let combinedHtml = "";
  const emails = new Set();
  const phones = new Set();
  const persons = new Set();
  const scrapedUrls = [];
  let linkedinUrl = "";

  for (const p of pages) {
    const { html, url: finalUrl } = await fetchPageSafe(p);
    if (!html) continue;

    scrapedUrls.push(finalUrl);
    combinedHtml += html;

    const $ = cheerio.load(html);
    $("nav, footer, script, style, noscript").remove();
    const text = $("body").text().replace(/\s+/g, " ").trim();
    combinedText += " " + text;

    (text.match(EMAIL_RE) || []).forEach((e) => emails.add(e));
    (text.match(PHONE_RE) || []).forEach((ph) => phones.add(ph.trim()));

    const personRegex = /(?:contact\s*(?:person|us|name)[:\s]+|(?:Mr|Ms|Mrs|Dr)\.?\s+)([A-Z][a-z]+ [A-Z][a-z]+)/g;
    let pm;
    while ((pm = personRegex.exec(text)) !== null) {
      persons.add(pm[1].trim());
    }

    const liMatches = html.match(LINKEDIN_RE);
    if (liMatches && !linkedinUrl) {
      linkedinUrl = liMatches[0].replace(/\/$/, "");
    }
  }

  const text = combinedText.substring(0, 8000).trim();

  res.json({
    email: [...emails][0] || "",
    phone: [...phones][0] || "",
    contact_person: [...persons][0] || "",
    contact_email: [...emails][0] || "",
    linkedin_url: linkedinUrl,
    content: text,
    html: combinedHtml.substring(0, 25000),
    scraped_urls: scrapedUrls,
    city: detectCity(text, combinedHtml),
    country_detected: detectCountry(text),
    channel_type: detectChannelType(text),
    company_size: detectCompanySize(text),
    incorporation_date: detectIncorporation(text),
    active_website: scrapedUrls[0] || initialCheck.url,
  });
});

app.get("/health", (req, res) => res.json({ status: "ok" }));

app.listen(PORT, "0.0.0.0", () => {
  console.log(`Node crawler listening on port ${PORT}`);
});
