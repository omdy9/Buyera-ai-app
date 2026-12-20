# Buyera Web UI (React + Vite)

Native web frontend for **Buyera — B2B Lead Discovery**, built to deploy directly on **Vercel** and talk to the FastAPI backend (`https://buyera-ai-app.vercel.app`).

## Deploy to Vercel

1. Go to <https://vercel.com/new> and import **`omdy9/Buyera-ai-app`**.
2. Set **Root Directory** to `web`.
3. Vercel detects Vite automatically (`npm run build` → `dist`).
4. Optional environment variable:
   - `VITE_API_URL` — defaults to `https://buyera-ai-app.vercel.app` if omitted.
5. Click **Deploy**.

## Local development

```bash
cd web
npm install
npm run dev
```
