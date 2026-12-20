# Deploying Buyera's Streamlit UI to Streamlit Community Cloud

Streamlit requires a persistent WebSocket server (`streamlit run`), so it cannot
run directly on Vercel serverless functions. Deploy the UI on **Streamlit
Community Cloud** and point it at the existing FastAPI backend on Vercel.

## Verified repo readiness

- Entrypoint: `ui/app.py` (imports `ui/assistant.py` via `try: from assistant import ... except ImportError: from ui.assistant import ...`).
- Dependencies: `ui/requirements.txt` (`streamlit`, `requests`, `pandas`). Streamlit Community Cloud gives the entrypoint directory's `requirements.txt` precedence over the repo-root `requirements.txt`.
- Backend URL lookup: `ui/app.py` and `ui/assistant.py` both read `st.secrets["BACKEND_URL"]` first, then the `BACKEND_URL` environment variable.
- Config & secrets: `.streamlit/config.toml` sets headless mode and the Buyera theme at the repo root; `.streamlit/secrets.toml` is already in `.gitignore`.

## Deploy steps

1. Go to <https://share.streamlit.io/> and sign in with GitHub (`omdy9`).
2. Click **Create app** and enter:
   - **Repository:** `omdy9/Buyera-ai-app`
   - **Branch:** `main`
   - **Main file path:** `ui/app.py`
3. Open **Advanced settings → Secrets** and add:
   ```toml
   BACKEND_URL = "https://buyera-ai-app.vercel.app"
   ```
4. Click **Deploy**.

## Local test

```bash
pip install -r ui/requirements.txt
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
streamlit run ui/app.py
```

## Notes

- All routes called by `ui/app.py` and `ui/assistant.py` are present on `https://buyera-ai-app.vercel.app`.
- See `VERCEL_DEPLOYMENT.md` for serverless caveats (in-memory job tracking and LLM provider env vars).
