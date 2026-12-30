# SiteLedger v6 — Render Production Release

## Features
- **IS 1200 / CPWD DSR 2023 Cost Optimizer**: Live material swaps (AAC vs Red Bricks, PPC vs OPC, Fe550D vs Fe500, 12mm vs 18mm plaster), custom rates, margin/overhead/GST, and CO₂ / dead-load impact.
- **Interactive Timeline & Burn Analytics**: Auto-generated construction Gantt schedule + Chart.js stage-wise Budget vs Actual Burn chart.
- **Full Branded A4 PDF & CSV Export**: Includes project specs, IS 1200 / DSR BOQ breakdown, stage-wise budget vs spend, and itemized site expenses.
- **AI Floor Plan Scanner & Copilot**: Supports Gemini 2.0 Flash Vision (PNG/JPG/WEBP), PDF text extraction, and DXF room/polyline parsing.
- **Auth, Pro Billing & Security**: Session-isolated guest workspaces, SMTP/demo password reset with 30-min expiry, Razorpay Pro billing (2-project Free limit, unlimited Pro), and XSS-safe rendering.

## Deploy to Render (GitHub → Render)
1. Push the contents of `siteledger/` to a GitHub repository.
2. Go to [render.com](https://render.com) → **New** → **Blueprint** (or **Web Service**) → connect your GitHub repo.
3. Build Command: `pip install -r requirements.txt` | Start Command: `gunicorn app:app`
4. Set Environment Variables:
   - `SECRET_KEY`: random secret (auto-generated in `render.yaml`)
   - `DEMO_MODE`: `0` for production
   - `DATABASE_URL`: PostgreSQL URL (Neon / Supabase / Render Postgres)
   - `GEMINI_API_KEY`: optional, for live Gemini Vision & Copilot
   - `RAZORPAY_KEY_ID` & `RAZORPAY_KEY_SECRET`: optional, for live ₹499 Pro billing
   - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`: optional, for password reset emails
5. Run tests locally: `python -m unittest discover -s tests`
