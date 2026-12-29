# SiteLedger v6 — Render Production Release

## Everything Fixed in v6
1. **Render Deployment Ready**: Includes `render.yaml`, `Procfile`, `/health` endpoint, and `gunicorn` config.
2. **PostgreSQL Production DB**: Automatically switches from SQLite (local) to PostgreSQL (Neon / Supabase / Render Postgres) whenever `DATABASE_URL` is set.
3. **IS 1200 / CPWD DSR 2023 Codes**: Every BOQ line item now displays its exact DSR / IS 1200 reference code.
4. **Forgot & Reset Password**: Built-in `/api/auth/forgot-password` and `/api/auth/reset-password` endpoints with UI modal.
5. **Razorpay Pro Billing**: Built-in `/api/billing/create-order` and HMAC-SHA256 `/api/billing/verify` (with instant demo upgrade when Razorpay keys aren't set).
6. **Gemini 2.0 Flash Vision + AI Copilot**: Ready via `GEMINI_API_KEY` env var with smart local fallback.

## Deploy to Render (5 Minutes)
1. Extract this ZIP and push the `siteledger/` folder to a GitHub repo.
2. Go to [render.com](https://render.com) → **New** → **Web Service** → select your GitHub repo (or use Blueprint with `render.yaml`).
3. Set Build Command: `pip install -r requirements.txt` and Start Command: `gunicorn app:app`.
4. Add Environment Variables:
   - `DATABASE_URL`: your free Neon / Supabase / Render PostgreSQL URL
   - `GEMINI_API_KEY`: your Google AI Studio key (optional, add anytime)
   - `RAZORPAY_KEY_ID` & `RAZORPAY_KEY_SECRET`: optional for live payments
5. Click **Deploy**! Check `/health` to verify `db: postgresql`.
