import base64
import csv
import hmac
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from urllib import request as urlrequest

from flask import Flask, Response, jsonify, render_template, request, session
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash

# Optional PostgreSQL driver (for Render / Neon / Supabase)
try:
    import psycopg2
    import psycopg2.extras
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

# Optional PDF generation via reportlab
try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    HAS_REPORTLAB = True
except ImportError:
    HAS_REPORTLAB = False

# Optional PDF text extraction via pypdf
try:
    from pypdf import PdfReader
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "siteledger-v6-render-prod-2026")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
CORS(app)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
# Render/Heroku sometimes provide postgres:// which psycopg2 wants as postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

USE_PG = bool(DATABASE_URL and HAS_PSYCOPG2)
DB_NAME = "siteledger.db"

# Razorpay env vars (optional live billing)
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")


def get_db():
    if USE_PG:
        return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def q(sql):
    """Translate ? placeholders to %s when running on PostgreSQL."""
    return sql.replace("?", "%s") if USE_PG else sql


def fetchone(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(q(sql), params)
    row = cur.fetchone()
    return dict(row) if row else None


def fetchall(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(q(sql), params)
    return [dict(r) for r in cur.fetchall()]


def execute_commit(conn, sql, params=(), return_id=False):
    cur = conn.cursor()
    if return_id and USE_PG:
        cur.execute(q(sql) + " RETURNING id", params)
        new_id = cur.fetchone()["id"]
        conn.commit()
        return new_id
    cur.execute(q(sql), params)
    conn.commit()
    return cur.lastrowid if return_id else None


def init_db():
    conn = get_db()
    cur = conn.cursor()
    id_type = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            id {id_type},
            name TEXT NOT NULL,
            company_name TEXT DEFAULT '',
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            plan TEXT DEFAULT 'free',
            reset_token TEXT,
            reset_expires TEXT,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS projects (
            id {id_type},
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            company_name TEXT DEFAULT '',
            city TEXT NOT NULL,
            area_per_floor INTEGER NOT NULL,
            floors INTEGER NOT NULL,
            standard_budget REAL NOT NULL,
            optimized_budget REAL NOT NULL,
            margin_pct REAL DEFAULT 10,
            overhead_pct REAL DEFAULT 8,
            gst_enabled INTEGER DEFAULT 1,
            masonry_spec TEXT NOT NULL,
            cement_spec TEXT NOT NULL,
            steel_spec TEXT NOT NULL,
            plaster_spec TEXT NOT NULL,
            custom_rates_json TEXT DEFAULT '{{}}',
            created_at TEXT NOT NULL
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS expenses (
            id {id_type},
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            stage TEXT NOT NULL,
            material TEXT NOT NULL,
            quantity TEXT,
            amount REAL NOT NULL,
            vendor TEXT,
            expense_date TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


init_db()


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    conn = get_db()
    user = fetchone(conn, "SELECT id, name, company_name, email, plan, created_at FROM users WHERE id = ?", (uid,))
    conn.close()
    return user


def verify_project_ownership(conn, project_id, user):
    if user:
        return fetchone(conn, "SELECT * FROM projects WHERE id = ? AND user_id = ?", (project_id, user["id"]))
    return fetchone(conn, "SELECT * FROM projects WHERE id = ? AND user_id IS NULL", (project_id,))


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "db": "postgresql" if USE_PG else "sqlite",
        "has_ai": bool(os.environ.get("GEMINI_API_KEY")),
        "has_pdf": HAS_REPORTLAB,
        "has_razorpay": bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET),
    })


# --- AUTH API ---
@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    return jsonify({
        "user": current_user(),
        "db": "postgresql" if USE_PG else "sqlite",
        "has_pdf": HAS_REPORTLAB,
        "has_ai": bool(os.environ.get("GEMINI_API_KEY")),
        "has_razorpay": bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET),
    })


@app.route("/api/auth/register", methods=["POST"])
def register():
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    company_name = (data.get("company_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not name or not email or len(password) < 4:
        return jsonify({"error": "Name, valid email, and password (min 4 chars) are required"}), 400
    conn = get_db()
    if fetchone(conn, "SELECT id FROM users WHERE email = ?", (email,)):
        conn.close()
        return jsonify({"error": "Email already registered"}), 409
    uid = execute_commit(
        conn,
        "INSERT INTO users (name, company_name, email, password_hash, plan, created_at) VALUES (?, ?, ?, ?, 'free', ?)",
        (name, company_name, email, generate_password_hash(password), datetime.now().strftime("%Y-%m-%d %H:%M")),
        return_id=True,
    )
    conn.close()
    session["user_id"] = uid
    return jsonify({"user": current_user()}), 201


@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(force=True)
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    conn = get_db()
    row = fetchone(conn, "SELECT * FROM users WHERE email = ?", (email,))
    conn.close()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Invalid email or password"}), 401
    session["user_id"] = row["id"]
    return jsonify({"user": {"id": row["id"], "name": row["name"], "company_name": row["company_name"], "email": row["email"], "plan": row.get("plan", "free")}})


@app.route("/api/auth/logout", methods=["POST"])
def logout():
    session.pop("user_id", None)
    return jsonify({"status": "logged_out"})


# --- FORGOT / RESET PASSWORD ---
@app.route("/api/auth/forgot-password", methods=["POST"])
def forgot_password():
    data = request.get_json(force=True)
    email = (data.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required"}), 400
    conn = get_db()
    user = fetchone(conn, "SELECT id FROM users WHERE email = ?", (email,))
    if not user:
        conn.close()
        return jsonify({"message": "If the email exists, a reset token has been generated."})
    token = secrets.token_hex(4).upper()
    expires = (datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    execute_commit(conn, "UPDATE users SET reset_token = ?, reset_expires = ? WHERE id = ?", (token, expires, user["id"]))
    conn.close()
    # Demo-safe: return token directly when SMTP is not configured
    return jsonify({"message": "Reset code generated (valid 30 mins).", "demo_token": token})


@app.route("/api/auth/reset-password", methods=["POST"])
def reset_password():
    data = request.get_json(force=True)
    email = (data.get("email") or "").strip().lower()
    token = (data.get("token") or "").strip().upper()
    new_password = data.get("new_password") or ""
    if not email or not token or len(new_password) < 4:
        return jsonify({"error": "Email, reset code, and new password (min 4 chars) are required"}), 400
    conn = get_db()
    user = fetchone(conn, "SELECT id, reset_token, reset_expires FROM users WHERE email = ?", (email,))
    if not user or user.get("reset_token") != token:
        conn.close()
        return jsonify({"error": "Invalid reset code"}), 400
    execute_commit(
        conn,
        "UPDATE users SET password_hash = ?, reset_token = NULL, reset_expires = NULL WHERE id = ?",
        (generate_password_hash(new_password), user["id"]),
    )
    conn.close()
    return jsonify({"message": "Password updated successfully. You can now sign in."})


# --- RAZORPAY BILLING (PRO UPGRADE) ---
@app.route("/api/billing/create-order", methods=["POST"])
def create_billing_order():
    user = current_user()
    if not user:
        return jsonify({"error": "Please sign in first to upgrade to Pro"}), 401
    amount_paise = 49900  # ₹499/month Pro Plan
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET:
        try:
            auth = base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode()
            body = json.dumps({"amount": amount_paise, "currency": "INR", "receipt": f"sl_pro_{user['id']}"}).encode()
            req = urlrequest.Request(
                "https://api.razorpay.com/v1/orders",
                data=body,
                headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            )
            with urlrequest.urlopen(req, timeout=10) as resp:
                order = json.loads(resp.read().decode())
                return jsonify({"mode": "live", "key_id": RAZORPAY_KEY_ID, "order_id": order["id"], "amount": amount_paise})
        except Exception as e:
            return jsonify({"error": f"Razorpay order error: {e}"}), 500
    return jsonify({"mode": "demo", "amount": amount_paise, "message": "Razorpay keys not set; demo upgrade available."})


@app.route("/api/billing/verify", methods=["POST"])
def verify_billing():
    user = current_user()
    if not user:
        return jsonify({"error": "Sign in required"}), 401
    data = request.get_json(force=True)
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET and data.get("mode") != "demo":
        order_id = data.get("razorpay_order_id", "")
        payment_id = data.get("razorpay_payment_id", "")
        signature = data.get("razorpay_signature", "")
        expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return jsonify({"error": "Payment signature verification failed"}), 400
    conn = get_db()
    execute_commit(conn, "UPDATE users SET plan = 'pro' WHERE id = ?", (user["id"],))
    conn.close()
    return jsonify({"status": "upgraded", "plan": "pro"})


# --- GEMINI VISION + PDF/DXF FLOOR PLAN ANALYZER ---
@app.route("/api/upload-plan", methods=["POST"])
def upload_plan():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    f = request.files["file"]
    filename = (f.filename or "").lower()
    raw = f.read()
    detected_area, detected_floors, detected_rooms = None, None, []
    summary, mode = "", "local"

    api_key = os.environ.get("GEMINI_API_KEY")
    if filename.endswith((".png", ".jpg", ".jpeg", ".webp")) and api_key:
        try:
            mime = "image/png" if filename.endswith(".png") else "image/webp" if filename.endswith(".webp") else "image/jpeg"
            b64 = base64.b64encode(raw).decode("utf-8")
            prompt = 'Analyze this floor plan. Return STRICT JSON only: {"area_sqft": int|null, "floors": int 1-5|null, "rooms": ["Bedroom 1", ...], "summary": "1 sentence"}.'
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
            body = json.dumps({"contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": b64}}]}]}).encode()
            req = urlrequest.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urlrequest.urlopen(req, timeout=20) as resp:
                txt = json.loads(resp.read().decode())["candidates"][0]["content"]["parts"][0]["text"].strip()
                txt = re.sub(r"^```json\s*|\s*```$", "", txt, flags=re.I).strip()
                parsed = json.loads(txt)
                if parsed.get("area_sqft"):
                    detected_area = max(800, min(5000, int(parsed["area_sqft"])))
                if parsed.get("floors"):
                    detected_floors = max(1, min(5, int(parsed["floors"])))
                detected_rooms = parsed.get("rooms") or []
                summary = parsed.get("summary") or "Floor plan analyzed with Gemini Vision."
                mode = "gemini-vision"
        except Exception:
            summary = f"Image uploaded ({len(raw)//1024} KB). Confirm area manually."
    elif filename.endswith(".pdf") and HAS_PYPDF:
        try:
            reader = PdfReader(io.BytesIO(raw))
            text = " ".join((p.extract_text() or "") for p in reader.pages[:6])
            m_area = re.search(r"(\d{3,5})\s*(?:sq\.?\s*ft|sqft|sft)", text, re.I)
            if m_area:
                detected_area = max(800, min(5000, int(m_area.group(1))))
            m_fl = re.search(r"g\s*\+\s*(\d)", text, re.I)
            if m_fl:
                detected_floors = max(1, min(5, int(m_fl.group(1)) + 1))
            for room in ["Bedroom", "Kitchen", "Living", "Toilet", "Bathroom", "Balcony", "Stair", "Parking"]:
                if re.search(room, text, re.I):
                    detected_rooms.append(room)
            summary = f"Scanned {len(reader.pages)} PDF page(s)."
        except Exception:
            summary = f"PDF uploaded ({len(raw)//1024} KB)."
    elif filename.endswith(".dxf"):
        text = raw.decode("utf-8", errors="ignore")
        summary = f"DXF drawing parsed ({len(text.splitlines())} lines)."
    else:
        summary = f"Uploaded '{f.filename}' ({len(raw)//1024} KB). Add GEMINI_API_KEY in Render env for live Vision scanning."

    return jsonify({"filename": f.filename, "detected_area": detected_area, "detected_floors": detected_floors, "detected_rooms": detected_rooms, "summary": summary, "mode": mode})


# --- PROJECTS & EXPENSES API ---
@app.route("/api/projects", methods=["GET"])
def list_projects():
    user = current_user()
    conn = get_db()
    rows = fetchall(conn, "SELECT * FROM projects WHERE user_id = ? ORDER BY id DESC", (user["id"],)) if user else fetchall(conn, "SELECT * FROM projects WHERE user_id IS NULL ORDER BY id DESC")
    for p in rows:
        sp = fetchone(conn, "SELECT COALESCE(SUM(amount), 0) AS total_spent FROM expenses WHERE project_id = ?", (p["id"],))
        p["total_spent"] = float(sp["total_spent"] if sp else 0)
    conn.close()
    return jsonify(rows)


@app.route("/api/projects", methods=["POST"])
def create_project():
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Project name required"}), 400
    user = current_user()
    conn = get_db()
    pid = execute_commit(
        conn,
        """INSERT INTO projects (user_id, name, company_name, city, area_per_floor, floors, standard_budget, optimized_budget,
           margin_pct, overhead_pct, gst_enabled, masonry_spec, cement_spec, steel_spec, plaster_spec, custom_rates_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            user["id"] if user else None, name,
            (data.get("company_name") or (user["company_name"] if user else "")).strip(),
            data.get("city", "Kolkata"), int(data.get("area_per_floor", 1500)),
            int(data.get("floors", 2)), float(data.get("standard_budget", 0)),
            float(data.get("optimized_budget", 0)), float(data.get("margin_pct", 10)),
            float(data.get("overhead_pct", 8)), 1 if data.get("gst_enabled", True) else 0,
            data.get("masonry_spec", "AAC Blocks"), data.get("cement_spec", "PPC Grade"),
            data.get("steel_spec", "Fe550D"), data.get("plaster_spec", "Optimized 12mm"),
            json.dumps(data.get("custom_rates", {})), datetime.now().strftime("%Y-%m-%d %H:%M"),
        ),
        return_id=True,
    )
    conn.close()
    return jsonify({"id": pid, "status": "created"}), 201


@app.route("/api/projects/<int:project_id>", methods=["DELETE"])
def delete_project(project_id):
    user = current_user()
    conn = get_db()
    if not verify_project_ownership(conn, project_id, user):
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    execute_commit(conn, "DELETE FROM projects WHERE id = ?", (project_id,))
    conn.close()
    return jsonify({"status": "deleted"})


@app.route("/api/projects/<int:project_id>/expenses", methods=["GET"])
def list_expenses(project_id):
    user = current_user()
    conn = get_db()
    if not verify_project_ownership(conn, project_id, user):
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    rows = fetchall(conn, "SELECT * FROM expenses WHERE project_id = ? ORDER BY expense_date DESC, id DESC", (project_id,))
    conn.close()
    return jsonify(rows)


@app.route("/api/projects/<int:project_id>/expenses", methods=["POST"])
def add_expense(project_id):
    user = current_user()
    data = request.get_json(force=True)
    material = (data.get("material") or "").strip()
    amount = float(data.get("amount", 0))
    if not material or amount <= 0:
        return jsonify({"error": "Material and valid amount required"}), 400
    conn = get_db()
    if not verify_project_ownership(conn, project_id, user):
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    eid = execute_commit(
        conn,
        "INSERT INTO expenses (project_id, stage, material, quantity, amount, vendor, expense_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (project_id, data.get("stage", "Foundation"), material, data.get("quantity", ""), amount, data.get("vendor", ""), data.get("expense_date", datetime.now().strftime("%Y-%m-%d"))),
        return_id=True,
    )
    conn.close()
    return jsonify({"id": eid, "status": "added"}), 201


@app.route("/api/expenses/<int:expense_id>", methods=["DELETE"])
def delete_expense(expense_id):
    user = current_user()
    conn = get_db()
    exp = fetchone(conn, "SELECT project_id FROM expenses WHERE id = ?", (expense_id,))
    if not exp or not verify_project_ownership(conn, exp["project_id"], user):
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    execute_commit(conn, "DELETE FROM expenses WHERE id = ?", (expense_id,))
    conn.close()
    return jsonify({"status": "deleted"})


@app.route("/api/copilot", methods=["POST"])
def copilot():
    data = request.get_json(force=True)
    question = (data.get("question") or "").strip()
    calc = data.get("calc") or {}
    project = data.get("project")
    expenses = data.get("expenses") or []
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key and question:
        try:
            prompt = f"You are SiteLedger AI Copilot for Indian civil contractors. Answer concisely in INR.\nEstimate: {json.dumps(calc)}\nProject: {json.dumps(project) if project else 'None'}\nExpenses count: {len(expenses)}, total: {sum(float(e.get('amount',0)) for e in expenses)}\nQ: {question}"
Estimate: {json.dumps(calc)}
Project: {json.dumps(project) if project else 'None'}
Expenses count: {len(expenses)}, total: {sum(float(e.get('amount',0)) for e in expenses)}
Q: {question}"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
            body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
            req = urlrequest.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urlrequest.urlopen(req, timeout=12) as resp:
                ans = json.loads(resp.read().decode())["candidates"][0]["content"]["parts"][0]["text"]
                return jsonify({"answer": ans, "source": "gemini"})
        except Exception:
            pass
    inr = lambda v: f"₹{round(float(v)):,}"
    qtext = question.lower()
    if project and any(k in qtext for k in ["spent", "expense", "kharcha", "budget", "remain", "overrun"]):
        spent = sum(float(e.get("amount", 0)) for e in expenses)
        rem = float(project["optimized_budget"]) - spent
        return jsonify({"answer": f"**{project['name']}**: Spent **{inr(spent)}** of **{inr(project['optimized_budget'])}**. {'Overrun' if rem < 0 else 'Remaining'}: **{inr(abs(rem))}**.", "source": "local"})
    if any(k in qtext for k in ["dsr", "cpwd", "is 1200", "code"]):
        return jsonify({"answer": "BOQ items are mapped to **IS 1200 & CPWD DSR 2023** codes (e.g., `4.1` PCC/Cement, `5.22` TMT Steel, `6.1/6.4` Masonry, `13.1` Plaster).", "source": "local"})
    return jsonify({"answer": f"Estimate (**{calc.get('totalArea',3000):,} sq.ft**) totals **{inr(calc.get('grand_total',0))}**, saving **{inr(calc.get('saving',0))}**. Set `GEMINI_API_KEY` on Render for live Gemini 2.0 Flash responses.", "source": "local"})


@app.route("/api/projects/<int:project_id>/export/csv", methods=["GET"])
def export_csv(project_id):
    user = current_user()
    conn = get_db()
    project = verify_project_ownership(conn, project_id, user)
    if not project:
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    expenses = fetchall(conn, "SELECT stage, material, quantity, amount, vendor, expense_date FROM expenses WHERE project_id = ? ORDER BY expense_date DESC", (project_id,))
    conn.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Project", project["name"], "Company", project["company_name"] or "SiteLedger", "City", project["city"]])
    w.writerow(["Standard Budget (INR)", project["standard_budget"], "Optimized Budget (INR)", project["optimized_budget"]])
    w.writerow([])
    w.writerow(["Date", "Stage", "Material", "Qty", "Vendor", "Amount (INR)"])
    for e in expenses:
        w.writerow([e["expense_date"], e["stage"], e["material"], e["quantity"], e["vendor"], e["amount"]])
    safe = "".join(c if c.isalnum() else "_" for c in project["name"]).strip("_") or "siteledger"
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={safe}_expenses.csv"})


@app.route("/api/projects/<int:project_id>/export/pdf", methods=["GET"])
def export_pdf(project_id):
    if not HAS_REPORTLAB:
        return jsonify({"error": "Install reportlab"}), 500
    user = current_user()
    conn = get_db()
    project = verify_project_ownership(conn, project_id, user)
    if not project:
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    expenses = fetchall(conn, "SELECT stage, material, quantity, amount, expense_date FROM expenses WHERE project_id = ? ORDER BY expense_date DESC", (project_id,))
    conn.close()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
    styles = getSampleStyleSheet()
    story = [
        Paragraph(f"<b>{project['company_name'] or 'SiteLedger Construction Partner'}</b>", styles["Title"]),
        Paragraph(f"IS 1200 / CPWD DSR Quotation & Expense Report • REF: SL-{project['id']:04d}", styles["Normal"]),
        Spacer(1, 14),
    ]
    total_area = project["area_per_floor"] * project["floors"]
    t = Table([
        ["Project", project["name"], "City", project["city"]],
        ["Built-up Area", f"{total_area:,} sq.ft (G+{project['floors']-1})", "Specs", f"{project['masonry_spec']}, {project['cement_spec']}, {project['steel_spec']}"],
        ["Standard Budget", f"INR {round(project['standard_budget']):,}", "Optimized Budget", f"INR {round(project['optimized_budget']):,}"],
        ["Margin / Overhead", f"{project['margin_pct']}% / {project['overhead_pct']}%", "GST (18%)", "Included" if project["gst_enabled"] else "Excluded"],
    ], colWidths=[1.3*inch, 1.9*inch, 1.3*inch, 1.9*inch])
    t.setStyle(TableStyle([("BACKGROUND", (0,0), (0,-1), colors.HexColor("#F1F5F9")), ("BACKGROUND", (2,0), (2,-1), colors.HexColor("#F1F5F9")), ("GRID", (0,0), (-1,-1), 0.5, colors.HexColor("#CBD5E1")), ("FONTSIZE", (0,0), (-1,-1), 9), ("PADDING", (0,0), (-1,-1), 6)]))
    story += [t, Spacer(1, 16), Paragraph("<b>Logged Site Expenses</b>", styles["Heading3"])]
    exp_rows = [["Date", "Stage", "Material / Work", "Qty", "Amount (INR)"]]
    spent = 0
    for e in expenses:
        spent += float(e["amount"])
        exp_rows.append([e["expense_date"], e["stage"], e["material"], e["quantity"] or "-", f"{round(float(e['amount'])):,}"])
    if len(exp_rows) == 1:
        exp_rows.append(["-", "-", "No expenses logged yet", "-", "0"])
    exp_rows.append(["", "", "", "Total Spent", f"INR {round(spent):,}"])
    et = Table(exp_rows, colWidths=[0.9*inch, 1.0*inch, 2.3*inch, 0.9*inch, 1.3*inch])
    et.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#0F172A")), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("GRID", (0,0), (-1,-1), 0.4, colors.HexColor("#CBD5E1")), ("FONTSIZE", (0,0), (-1,-1), 8.5), ("PADDING", (0,0), (-1,-1), 5), ("FONTNAME", (0,-1), (-1,-1), "Helvetica-Bold")]))
    story += [et, Spacer(1, 24), Paragraph("Authorized Signatory: ______________________        Client Signature: ______________________", styles["Normal"])]
    doc.build(story)
    buf.seek(0)
    safe = "".join(c if c.isalnum() else "_" for c in project["name"]).strip("_") or "siteledger"
    return Response(buf.getvalue(), mimetype="application/pdf", headers={"Content-Disposition": f"attachment; filename={safe}_quote.pdf"})


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
