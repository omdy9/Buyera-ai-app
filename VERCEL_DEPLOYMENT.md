# Deploying Buyera's FastAPI backend to Vercel

The Vercel entrypoint is `api/index.py`, which exports the existing FastAPI
application from `backend.main`. The root `requirements.txt` installs the
backend dependencies, and `vercel.json` routes incoming paths to the ASGI
application.

## Deploy

1. Import `omdy9/Buyera-ai-app` into Vercel with the repository root as the
   project root.
2. Let Vercel detect the Python function in `api/index.py`.
3. Add the environment variables below in the Vercel project settings.
4. Deploy, then verify the deployment at `/` and `/docs`.

Required environment variables:

- `APP_ENV` — set to `production` (enforces a strong `TOKEN_SECRET`).
- `MONGO_URI` — MongoDB connection string.
- `TOKEN_SECRET` — a unique, long random signing secret (>= 16 chars).
- `CORS_ORIGINS` — comma-separated allowed frontend origins (no wildcard `*`).
- `SERP_API_KEY` — SerpApi key used for Google lead discovery.

Optional variables:

- `JOB_EXECUTION_MODE` — defaults to `worker` on Vercel so jobs are persisted to MongoDB (`search_jobs`) instead of relying on serverless daemon threads. Run `python -m backend.worker` on Render (see `render.yaml`) to process queued jobs durably.
- `FIRECRAWL_API_KEY` — enables Firecrawl-first company website scraping.
- `GROQ_API_KEY`, `GROQ_MODEL` (`openai/gpt-oss-20b`), `GROQ_REASONING_MODEL` (`openai/gpt-oss-120b`), `LLM_PROVIDER=groq`.
- `DEEPSEEK_API_KEY`, `GROK_API_KEY`, `OPENROUTER_API_KEY` — fallback LLM providers.
- `NODE_CRAWLER_URL` — URL of the deployed `buyera-node-crawler` web service (optional).
- `EMAIL_VERIFY_PROVIDER` / `EMAIL_VERIFY_API_KEY`, `PHONE_VERIFY_PROVIDER` / `PHONE_VERIFY_API_KEY` — optional third-party contact verifiers.

## Important deployment boundary

- The `ui/` folder is a Streamlit application. This Vercel configuration
  deploys the FastAPI backend only; deploy Streamlit separately and set its
  `BACKEND_URL` secret/environment variable to the Vercel API URL.
- The `crawler/` folder is a long-running Express worker. Vercel Functions
  do not run it as a persistent sidecar. Firecrawl removes the Node-crawler
  requirement for website scraping when `FIRECRAWL_API_KEY` is configured;
  otherwise the existing fallback crawler needs its own running service.
- Search and assistant research currently launch daemon threads and keep job
  state partly in process memory. Serverless functions are not a durable
  background-worker platform, so these workflows may stop or lose in-memory
  status on Vercel. For reliable full-featured lead searches, keep the
  existing Render backend/worker deployment or move jobs to a durable queue
  and shared job store before relying on Vercel in production.

The existing `render.yaml` remains available for the current multi-service
Render deployment. Configure `FIRECRAWL_API_KEY` there as a secret when
using Firecrawl on Render.
