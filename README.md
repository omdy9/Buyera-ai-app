# Buyera AI — B2B Lead Discovery & Company Intelligence

Buyera AI discovers B2B companies, crawls public company websites safely, extracts structured business profiles with LLMs (Groq primary with multi-provider fallback), checks contact format/MX status honestly, assesses Indian regulatory-service opportunities (BIS, GST, DGFT/IEC, MCA), and scores leads transparently.

## Architecture

- **`backend/`** — FastAPI REST API (`backend/main.py`), MongoDB persistence (`backend/database.py`, `backend/job_store.py`), durable background worker (`backend/worker.py`), SSRF/rate-limit security helpers (`backend/security.py`), Groq-primary LLM & function-calling loop (`backend/llm.py`, `backend/ai_tools.py`), lead discovery/scoring (`backend/scraper_google.py`), Firecrawl v2 client (`backend/firecrawl_client.py`), contact verifier (`backend/verifier.py`), and compliance opportunity checker (`backend/cert_checker.py`).
- **`web/`** — Primary production dashboard (React + Vite + TypeScript).
- **`ui/`** — Optional Streamlit dashboard preserved for compatibility.
- **`crawler/`** — Optional Node.js fallback crawler web service (Express + Axios + Cheerio, SSRF-protected).
- **`api/index.py`** — Vercel Python serverless entrypoint (expects `JOB_EXECUTION_MODE=worker` backed by a persistent worker such as Render).

## Local Setup

### Backend
```bash
pip install -r requirements_backend.txt
cp .env.example .env
# Fill in MONGO_URI, TOKEN_SECRET, SERP_API_KEY, GROQ_API_KEY (and optional FIRECRAWL_API_KEY)
python -m uvicorn backend.main:app --reload --port 8000
```

For durable background jobs (`JOB_EXECUTION_MODE=worker`), run the worker in a second terminal:
```bash
python -m backend.worker
```

### Frontend (React / Vite)
```bash
cd web
npm install
npm run dev
```

### Optional Node Fallback Crawler
```bash
cd crawler
npm install
npm start
```

## Key Environment Variables

| Variable | Purpose |
| --- | --- |
| `APP_ENV` | Set to `production` in hosted environments (enforces `TOKEN_SECRET`) |
| `MONGO_URI` | MongoDB connection string |
| `TOKEN_SECRET` | Random secret (>= 16 chars) used to sign `X-User-Token` tokens |
| `CORS_ORIGINS` | Comma-separated allowed browser origins |
| `SERP_API_KEY` | SerpAPI key for company discovery |
| `LLM_PROVIDER` | Primary provider (`groq` recommended, fallback: `deepseek`, `grok`, `openrouter`) |
| `GROQ_API_KEY` | Groq API key |
| `GROQ_MODEL` | Routine model ID (`openai/gpt-oss-20b`) |
| `GROQ_REASONING_MODEL` | Complex reasoning model ID (`openai/gpt-oss-120b`) |
| `FIRECRAWL_API_KEY` | Optional Firecrawl v2 API key (preferred scraper) |
| `NODE_CRAWLER_URL` | Optional URL of deployed `buyera-node-crawler` web service |
| `JOB_EXECUTION_MODE` | `thread` (local single-process) or `worker` (MongoDB + `backend.worker`) |
| `EMAIL_VERIFY_PROVIDER` / `EMAIL_VERIFY_API_KEY` | Optional email verification provider (`hunter` or `zerobounce`) |
| `PHONE_VERIFY_PROVIDER` / `PHONE_VERIFY_API_KEY` | Optional phone carrier verifier (`numverify`) |

## Automated Tests

```bash
python -m unittest discover -s tests -v
cd web && npm run build
```

## Security Notes

- All `/admin/*` and `/llm/usage` routes require an authenticated administrator (`role: "admin"`).
- Public registration always creates standard `user` accounts.
- All user-supplied URLs sent to scrapers/verifiers are checked against private/loopback/link-local/metadata IP ranges (SSRF protection).
- Contact verification explicitly separates `Domain/MX valid` from `Provider verified`, and `Format valid` from `Carrier/line verified`.
- Registry lookups explicitly distinguish `Verified`, `Not found`, `Inconclusive`, `Not applicable`, and `Not checked` — portal errors or missing matches are never reported as confirmed legal violations.

