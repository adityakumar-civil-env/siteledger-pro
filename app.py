import base64
import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib import request as urlrequest
from xml.sax.saxutils import escape as xml_escape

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
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
CORS(app)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

USE_PG = bool(DATABASE_URL and HAS_PSYCOPG2)
DB_NAME = os.environ.get("SQLITE_PATH", "siteledger.db")

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
DEMO_MODE = os.environ.get("DEMO_MODE", "1").lower() in ("1", "true", "yes")
FREE_PROJECT_LIMIT = 2
ALLOWED_PLAN_EXTS = (".pdf", ".dxf", ".png", ".jpg", ".jpeg", ".webp")

CITY_MULT = {
    "Kolkata": 1.00,
    "Midnapore / Tier-2 WB": 0.93,
    "Patna / Ranchi": 0.95,
    "Delhi NCR": 1.10,
    "Mumbai / Pune": 1.18,
    "Bengaluru / Hyderabad": 1.12,
}
STAGE_ALLOC = {"Foundation": 0.20, "RCC Frame": 0.35, "Masonry": 0.22, "Finishes": 0.23}


@app.after_request
def add_security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


def get_db():
    if USE_PG:
        return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_conn():
    """Ensure every database connection is closed even when an exception occurs."""
    conn = get_db()
    try:
        yield conn
    finally:
        conn.close()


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
    with db_conn() as conn:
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
                guest_id TEXT,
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
        try:
            if USE_PG:
                cur.execute("ALTER TABLE projects ADD COLUMN IF NOT EXISTS guest_id TEXT")
            else:
                cols = [r["name"] for r in cur.execute("PRAGMA table_info(projects)").fetchall()]
                if "guest_id" not in cols:
                    cur.execute("ALTER TABLE projects ADD COLUMN guest_id TEXT")
        except Exception:
            conn.rollback()
        conn.commit()


init_db()


def get_guest_id(create=True):
    gid = session.get("guest_id")
    if not gid and create:
        gid = secrets.token_hex(8)
        session["guest_id"] = gid
    return gid


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with db_conn() as conn:
        return fetchone(conn, "SELECT id, name, company_name, email, plan, created_at FROM users WHERE id = ?", (uid,))


def claim_guest_projects(conn, user_id):
    """Attach any projects created during the anonymous session to the authenticated user."""
    gid = session.get("guest_id")
    if gid:
        execute_commit(
            conn,
            "UPDATE projects SET user_id = ?, guest_id = NULL WHERE user_id IS NULL AND guest_id = ?",
            (user_id, gid),
        )


def verify_project_ownership(conn, project_id, user):
    if user:
        return fetchone(conn, "SELECT * FROM projects WHERE id = ? AND user_id = ?", (project_id, user["id"]))
    gid = get_guest_id(create=False)
    if not gid:
        return None
    return fetchone(conn, "SELECT * FROM projects WHERE id = ? AND user_id IS NULL AND guest_id = ?", (project_id, gid))


def send_reset_email(to_email, token):
    """Send password reset code via SMTP if configured; returns True when sent."""
    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    if not (host and user and password):
        return False
    msg = EmailMessage()
    msg["Subject"] = "SiteLedger Password Reset Code"
    msg["From"] = os.environ.get("SMTP_FROM", user)
    msg["To"] = to_email
    msg.set_content(f"Your SiteLedger password reset code is: {token}\n\nThis code is valid for 30 minutes.")
    with smtplib.SMTP(host, port, timeout=10) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)
    return True



CUSTOM_RATE_BOUNDS = {
    "cement": (50.0, 5000.0),
    "steel": (10.0, 500.0),
    "sand": (5.0, 1000.0),
    "agg": (5.0, 1000.0),
    "labour": (50.0, 10000.0),
}


def validate_custom_rates(raw_rates):
    """Validate optional custom INR rates before persisting or using them."""
    if raw_rates is None:
        return {}, None
    if not isinstance(raw_rates, dict):
        return None, "custom_rates must be an object"
    validated = {}
    for key, value in raw_rates.items():
        if key not in CUSTOM_RATE_BOUNDS:
            return None, f"Unknown custom rate key: {key}"
        if isinstance(value, bool) or value is None:
            return None, f"Invalid rate for {key}: must be a finite number"
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None, f"Invalid rate for {key}: must be numeric"
        if not math.isfinite(number):
            return None, f"Invalid rate for {key}: must be finite"
        low, high = CUSTOM_RATE_BOUNDS[key]
        if not low <= number <= high:
            return None, f"Rate for {key} must be between {low:g} and {high:g}"
        validated[key] = number
    return validated, None


def calculate_project_budgets(area_per_floor, floors, city, margin_pct, overhead_pct,
                              gst_enabled, masonry_spec, cement_spec, steel_spec,
                              plaster_spec, custom_rates=None):
    """Server-side equivalent of the estimator's calculate() budget formula."""
    total_area = int(area_per_floor) * int(floors)
    city_mult = CITY_MULT.get(city, 1.00)
    rates = custom_rates or {}
    r_c = float(rates.get("cement", 400))
    r_s = float(rates.get("steel", 69))
    r_sd = float(rates.get("sand", 78))
    r_a = float(rates.get("agg", 85))
    r_l = float(rates.get("labour", 750))

    is_aac = "aac" in (masonry_spec or "").lower()
    is_ppc = "ppc" in (cement_spec or "").lower()
    is_fe550d = "550" in (steel_spec or "").lower()
    is_opt_plaster = "12" in (plaster_spec or "").lower()
    steel_factor = 3.5 + (int(floors) - 1) * 0.25

    cement_bags = round(total_area * 0.42)
    steel_standard = total_area * steel_factor
    steel_selected = steel_standard * (0.94 if is_fe550d else 1.0)
    sand_standard = round(total_area * 1.8)
    sand_selected = round(sand_standard * (0.88 if is_opt_plaster else 1.0))
    aggregate = round(total_area * 1.35)

    standard_base = (
        cement_bags * r_c * 1.08 * city_mult
        + steel_standard * r_s * city_mult
        + total_area * 245 * city_mult
        + sand_standard * r_sd * city_mult
        + aggregate * r_a * city_mult
        + total_area * 410 * city_mult
        + total_area * r_l * 0.58 * city_mult
    )
    optimized_base = (
        cement_bags * r_c * (0.97 if is_ppc else 1.08) * city_mult
        + steel_selected * r_s * city_mult
        + total_area * (205 if is_aac else 245) * city_mult
        + sand_selected * r_sd * city_mult
        + aggregate * r_a * city_mult
        + total_area * 405 * city_mult
        + total_area * r_l * 0.55 * city_mult
    )
    multiplier = (1 + (float(margin_pct) + float(overhead_pct)) / 100) * (1.18 if gst_enabled else 1.0)
    return round(standard_base * multiplier), round(optimized_base * multiplier)


def compute_project_boq(project):
    """Compute IS 1200 / CPWD DSR 2023 BOQ line items for a saved project."""
    total_area = int(project["area_per_floor"]) * int(project["floors"])
    city_mult = CITY_MULT.get(project["city"], 1.00)
    try:
        rates = json.loads(project.get("custom_rates_json") or "{}")
    except (TypeError, ValueError):
        rates = {}
    r_c = float(rates.get("cement", 400))
    r_s = float(rates.get("steel", 69))
    r_sd = float(rates.get("sand", 78))
    r_a = float(rates.get("agg", 85))
    r_l = float(rates.get("labour", 750))

    is_aac = "aac" in (project.get("masonry_spec") or "").lower()
    is_ppc = "ppc" in (project.get("cement_spec") or "").lower()
    is_fe550d = "550" in (project.get("steel_spec") or "").lower()
    is_opt_plaster = "12" in (project.get("plaster_spec") or "").lower()
    floors = max(1, int(project.get("floors") or 1))
    steel_factor = 3.5 + (floors - 1) * 0.25

    c_bags = round(total_area * 0.42)
    s_kg_std = total_area * steel_factor
    s_kg_sel = s_kg_std * (0.94 if is_fe550d else 1.0)
    sd_sel = round(total_area * 1.8 * (0.88 if is_opt_plaster else 1.0))
    agg = round(total_area * 1.35)

    return [
        ("DSR 4.1 / IS 1200 P-2", "Cement Concrete (PPC)" if is_ppc else "Cement Concrete (OPC 53)", f"{c_bags} bags", c_bags * r_c * (0.97 if is_ppc else 1.08) * city_mult),
        ("DSR 5.22A / IS 1786" if is_fe550d else "DSR 5.22 / IS 1786", "TMT Steel (Fe550D)" if is_fe550d else "TMT Steel (Fe500)", f"{s_kg_sel/1000:.2f} t", s_kg_sel * r_s * city_mult),
        ("DSR 6.4 / IS 1200 P-3" if is_aac else "DSR 6.1 / IS 1200 P-3", "Masonry (AAC Blocks)" if is_aac else "Masonry (Red Bricks)", f"{round(total_area*0.14)} m3" if is_aac else f"{round(total_area*8.5)} nos", total_area * (205 if is_aac else 245) * city_mult),
        ("DSR 13.1 / IS 1200 P-12" if is_opt_plaster else "DSR 13.4 / IS 1200 P-12", "Sand & Plaster (12mm)" if is_opt_plaster else "Sand & Plaster (18mm)", f"{sd_sel} cft", sd_sel * r_sd * city_mult),
        ("DSR 4.2 / IS 383", "Coarse Aggregate (10/20mm)", f"{agg} cft", agg * r_a * city_mult),
        ("DSR 11.41 / IS 1200 P-11", "Finishing (Tiles, Paint, Doors)", f"{total_area} sq.ft", total_area * 405 * city_mult),
        ("CPWD MEP / LAB-01", "MEP Services & Labour", f"{total_area} sq.ft (INR/sq.ft basis)", total_area * r_l * 0.55 * city_mult),
    ]


@app.route("/")
def home():
    get_guest_id(create=True)
    return render_template("home.html", active_page="home")


@app.route("/estimator")
def estimator_page():
    get_guest_id(create=True)
    return render_template("estimator.html", active_page="estimator")


@app.route("/scanner")
def scanner_page():
    get_guest_id(create=True)
    return render_template("scanner.html", active_page="scanner")


@app.route("/tracker")
def tracker_page():
    get_guest_id(create=True)
    return render_template("tracker.html", active_page="tracker")


@app.route("/pricing")
def pricing_page():
    get_guest_id(create=True)
    return render_template("pricing.html", active_page="pricing")


@app.route("/dsr-guide")
def dsr_guide_page():
    get_guest_id(create=True)
    return render_template("dsr_guide.html", active_page="dsr-guide")


@app.route("/<any(faq, about, contact, terms, privacy):page>")
def info_page(page):
    get_guest_id(create=True)
    return render_template("info.html", active_page=page, info_type=page)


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
        "free_limit": FREE_PROJECT_LIMIT,
    })


@app.route("/api/auth/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    company_name = (data.get("company_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not name or not email or "@" not in email or len(password) < 6:
        return jsonify({"error": "Name, valid email, and password (min 6 chars) are required"}), 400
    with db_conn() as conn:
        if fetchone(conn, "SELECT id FROM users WHERE email = ?", (email,)):
            return jsonify({"error": "Email already registered"}), 409
        uid = execute_commit(
            conn,
            "INSERT INTO users (name, company_name, email, password_hash, plan, created_at) VALUES (?, ?, ?, ?, 'free', ?)",
            (name, company_name, email, generate_password_hash(password), datetime.now().strftime("%Y-%m-%d %H:%M")),
            return_id=True,
        )
        claim_guest_projects(conn, uid)
    session["user_id"] = uid
    return jsonify({"user": current_user()}), 201


@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    with db_conn() as conn:
        row = fetchone(conn, "SELECT * FROM users WHERE email = ?", (email,))
        if not row or not check_password_hash(row["password_hash"], password):
            return jsonify({"error": "Invalid email or password"}), 401
        claim_guest_projects(conn, row["id"])
    session["user_id"] = row["id"]
    return jsonify({
        "user": {
            "id": row["id"],
            "name": row["name"],
            "company_name": row["company_name"],
            "email": row["email"],
            "plan": row.get("plan", "free"),
        }
    })


@app.route("/api/auth/logout", methods=["POST"])
def logout():
    session.pop("user_id", None)
    return jsonify({"status": "logged_out"})


# --- FORGOT / RESET PASSWORD ---
@app.route("/api/auth/forgot-password", methods=["POST"])
def forgot_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required"}), 400
    with db_conn() as conn:
        user = fetchone(conn, "SELECT id FROM users WHERE email = ?", (email,))
        if not user:
            return jsonify({"message": "If the email exists, a reset code has been sent."})
        token = secrets.token_hex(4).upper()
        expires = (datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        execute_commit(conn, "UPDATE users SET reset_token = ?, reset_expires = ? WHERE id = ?", (token, expires, user["id"]))
    sent = False
    try:
        sent = send_reset_email(email, token)
    except Exception:
        sent = False
    resp = {"message": "Reset code sent to your email (valid 30 mins)." if sent else "Reset code generated (valid 30 mins)."}
    if not sent and DEMO_MODE:
        resp["demo_token"] = token
    return jsonify(resp)


@app.route("/api/auth/reset-password", methods=["POST"])
def reset_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    token = (data.get("token") or "").strip().upper()
    new_password = data.get("new_password") or ""
    if not email or not token or len(new_password) < 6:
        return jsonify({"error": "Email, reset code, and new password (min 6 chars) are required"}), 400
    with db_conn() as conn:
        user = fetchone(conn, "SELECT id, reset_token, reset_expires FROM users WHERE email = ?", (email,))
        stored_token = (user or {}).get("reset_token") or ""
        if not user or not stored_token or not hmac.compare_digest(stored_token, token):
            return jsonify({"error": "Invalid reset code"}), 400
        try:
            exp_dt = datetime.strptime(user.get("reset_expires") or "", "%Y-%m-%d %H:%M:%S")
            if datetime.now() > exp_dt:
                return jsonify({"error": "Reset code has expired. Please request a new one."}), 400
        except ValueError:
            return jsonify({"error": "Invalid reset code state"}), 400
        execute_commit(
            conn,
            "UPDATE users SET password_hash = ?, reset_token = NULL, reset_expires = NULL WHERE id = ?",
            (generate_password_hash(new_password), user["id"]),
        )
    return jsonify({"message": "Password updated successfully. You can now sign in."})


# --- RAZORPAY BILLING (PRO UPGRADE) ---
@app.route("/api/billing/create-order", methods=["POST"])
def create_billing_order():
    user = current_user()
    if not user:
        return jsonify({"error": "Please sign in first to upgrade to Pro"}), 401
    amount_paise = 49900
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
    if not DEMO_MODE:
        return jsonify({"error": "Billing is not configured on this server"}), 503
    return jsonify({"mode": "demo", "amount": amount_paise, "message": "Razorpay keys not set; demo upgrade available."})


@app.route("/api/billing/verify", methods=["POST"])
def verify_billing():
    user = current_user()
    if not user:
        return jsonify({"error": "Sign in required"}), 401
    data = request.get_json(silent=True) or {}
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET:
        order_id = data.get("razorpay_order_id", "")
        payment_id = data.get("razorpay_payment_id", "")
        signature = data.get("razorpay_signature", "")
        if not order_id or not payment_id or not signature:
            return jsonify({"error": "Missing payment verification fields"}), 400
        expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return jsonify({"error": "Payment signature verification failed"}), 400
    elif not DEMO_MODE or data.get("mode") != "demo":
        return jsonify({"error": "Demo billing disabled"}), 403
    with db_conn() as conn:
        execute_commit(conn, "UPDATE users SET plan = 'pro' WHERE id = ?", (user["id"],))
    return jsonify({"status": "upgraded", "plan": "pro"})


# --- GEMINI VISION + PDF/DXF FLOOR PLAN ANALYZER ---
@app.route("/api/upload-plan", methods=["POST"])
def upload_plan():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    f = request.files["file"]
    filename = (f.filename or "").lower()
    if not any(filename.endswith(ext) for ext in ALLOWED_PLAN_EXTS):
        return jsonify({"error": "Unsupported file type. Upload PDF, DXF, PNG, JPG, or WEBP."}), 400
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
                detected_rooms = [str(r) for r in (parsed.get("rooms") or [])][:12]
                summary = str(parsed.get("summary") or "Floor plan analyzed with Gemini Vision.")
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
        m_area = re.search(r"(\d{3,5})\s*(?:sq\.?\s*ft|sqft|sft)", text, re.I)
        if m_area:
            detected_area = max(800, min(5000, int(m_area.group(1))))
        polylines = len(re.findall(r"\bLWPOLYLINE\b", text))
        for room in ["Bedroom", "Kitchen", "Living", "Toilet", "Bathroom", "Balcony", "Stair", "Parking"]:
            if re.search(room, text, re.I):
                detected_rooms.append(room)
        summary = f"DXF parsed ({len(text.splitlines())} lines, {polylines} polylines)."
    else:
        summary = f"Uploaded '{f.filename}' ({len(raw)//1024} KB). Add GEMINI_API_KEY in Render env for live Vision scanning."

    return jsonify({
        "filename": f.filename,
        "detected_area": detected_area,
        "detected_floors": detected_floors,
        "detected_rooms": detected_rooms,
        "summary": summary,
        "mode": mode,
    })


# --- PROJECTS & EXPENSES API ---
@app.route("/api/projects", methods=["GET"])
def list_projects():
    user = current_user()
    with db_conn() as conn:
        if user:
            rows = fetchall(conn, "SELECT * FROM projects WHERE user_id = ? ORDER BY id DESC", (user["id"],))
        else:
            gid = get_guest_id(create=True)
            rows = fetchall(conn, "SELECT * FROM projects WHERE user_id IS NULL AND guest_id = ? ORDER BY id DESC", (gid,))
        for p in rows:
            sp = fetchone(conn, "SELECT COALESCE(SUM(amount), 0) AS total_spent FROM expenses WHERE project_id = ?", (p["id"],))
            p["total_spent"] = float(sp["total_spent"] if sp else 0)
    return jsonify(rows)


@app.route("/api/projects", methods=["POST"])
def create_project():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Project name required"}), 400
    user = current_user()
    gid = None if user else get_guest_id(create=True)
    try:
        area_per_floor = max(100, int(data.get("area_per_floor", 1500)))
        floors = max(1, min(10, int(data.get("floors", 2))))
        margin_pct = float(data.get("margin_pct", 10))
        overhead_pct = float(data.get("overhead_pct", 8))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "Invalid numeric project fields"}), 400
    if not math.isfinite(margin_pct) or not math.isfinite(overhead_pct):
        return jsonify({"error": "Margin and overhead percentages must be finite numbers"}), 400
    if not (0 <= margin_pct <= 100) or not (0 <= overhead_pct <= 100):
        return jsonify({"error": "Margin and overhead percentages must be between 0 and 100"}), 400
    city = data.get("city", "Kolkata")
    if city not in CITY_MULT:
        return jsonify({"error": "Unsupported city profile"}), 400
    custom_rates, rate_error = validate_custom_rates(data.get("custom_rates", {}))
    if rate_error:
        return jsonify({"error": rate_error}), 400
    gst_enabled = data.get("gst_enabled", True)
    if not isinstance(gst_enabled, bool):
        return jsonify({"error": "gst_enabled must be a boolean"}), 400
    masonry_spec = data.get("masonry_spec", "AAC Blocks")
    cement_spec = data.get("cement_spec", "PPC Grade")
    steel_spec = data.get("steel_spec", "Fe550D")
    plaster_spec = data.get("plaster_spec", "12mm Optimized")
    std_budget, opt_budget = calculate_project_budgets(
        area_per_floor, floors, city, margin_pct, overhead_pct, gst_enabled,
        masonry_spec, cement_spec, steel_spec, plaster_spec, custom_rates,
    )
    with db_conn() as conn:
        is_pro = bool(user and user.get("plan") == "pro")
        if not is_pro:
            if user:
                cnt = fetchone(conn, "SELECT COUNT(*) AS c FROM projects WHERE user_id = ?", (user["id"],))["c"]
            else:
                cnt = fetchone(conn, "SELECT COUNT(*) AS c FROM projects WHERE user_id IS NULL AND guest_id = ?", (gid,))["c"]
            if cnt >= FREE_PROJECT_LIMIT:
                return jsonify({
                    "error": f"Free plan limit ({FREE_PROJECT_LIMIT} projects) reached. Upgrade to Pro for unlimited projects!",
                    "upgrade_required": True,
                }), 403
        pid = execute_commit(
            conn,
            """INSERT INTO projects (user_id, guest_id, name, company_name, city, area_per_floor, floors, standard_budget, optimized_budget,
               margin_pct, overhead_pct, gst_enabled, masonry_spec, cement_spec, steel_spec, plaster_spec, custom_rates_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user["id"] if user else None,
                gid,
                name,
                (data.get("company_name") or (user["company_name"] if user else "")).strip(),
                city,
                area_per_floor,
                floors,
                std_budget,
                opt_budget,
                margin_pct,
                overhead_pct,
                1 if gst_enabled else 0,
                masonry_spec,
                cement_spec,
                steel_spec,
                plaster_spec,
                json.dumps(custom_rates),
                datetime.now().strftime("%Y-%m-%d %H:%M"),
            ),
            return_id=True,
        )
    return jsonify({"id": pid, "status": "created", "standard_budget": std_budget, "optimized_budget": opt_budget}), 201


@app.route("/api/projects/<int:project_id>", methods=["PUT"])
def update_project(project_id):
    user = current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Project name required"}), 400
    with db_conn() as conn:
        if not verify_project_ownership(conn, project_id, user):
            return jsonify({"error": "Access denied"}), 403
        execute_commit(
            conn,
            "UPDATE projects SET name = ?, company_name = ? WHERE id = ?",
            (name, (data.get("company_name") or "").strip(), project_id),
        )
    return jsonify({"status": "updated"})


@app.route("/api/projects/<int:project_id>", methods=["DELETE"])
def delete_project(project_id):
    user = current_user()
    with db_conn() as conn:
        if not verify_project_ownership(conn, project_id, user):
            return jsonify({"error": "Access denied"}), 403
        execute_commit(conn, "DELETE FROM projects WHERE id = ?", (project_id,))
    return jsonify({"status": "deleted"})


@app.route("/api/projects/<int:project_id>/expenses", methods=["GET"])
def list_expenses(project_id):
    user = current_user()
    with db_conn() as conn:
        if not verify_project_ownership(conn, project_id, user):
            return jsonify({"error": "Access denied"}), 403
        rows = fetchall(conn, "SELECT * FROM expenses WHERE project_id = ? ORDER BY expense_date DESC, id DESC", (project_id,))
    return jsonify(rows)


@app.route("/api/projects/<int:project_id>/expenses", methods=["POST"])
def add_expense(project_id):
    user = current_user()
    data = request.get_json(silent=True) or {}
    material = (data.get("material") or "").strip()
    try:
        amount = float(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400
    if not material or amount <= 0:
        return jsonify({"error": "Material and valid amount required"}), 400
    with db_conn() as conn:
        if not verify_project_ownership(conn, project_id, user):
            return jsonify({"error": "Access denied"}), 403
        eid = execute_commit(
            conn,
            "INSERT INTO expenses (project_id, stage, material, quantity, amount, vendor, expense_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                data.get("stage", "Foundation"),
                material,
                (data.get("quantity") or "").strip(),
                amount,
                (data.get("vendor") or "").strip(),
                data.get("expense_date", datetime.now().strftime("%Y-%m-%d")),
            ),
            return_id=True,
        )
    return jsonify({"id": eid, "status": "added"}), 201


@app.route("/api/expenses/<int:expense_id>", methods=["PUT"])
def update_expense(expense_id):
    user = current_user()
    data = request.get_json(silent=True) or {}
    material = (data.get("material") or "").strip()
    try:
        amount = float(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400
    if not material or amount <= 0:
        return jsonify({"error": "Material and valid amount required"}), 400
    with db_conn() as conn:
        exp = fetchone(conn, "SELECT project_id FROM expenses WHERE id = ?", (expense_id,))
        if not exp or not verify_project_ownership(conn, exp["project_id"], user):
            return jsonify({"error": "Access denied"}), 403
        execute_commit(
            conn,
            "UPDATE expenses SET stage = ?, material = ?, quantity = ?, amount = ?, vendor = ? WHERE id = ?",
            (data.get("stage", "Foundation"), material, (data.get("quantity") or "").strip(), amount, (data.get("vendor") or "").strip(), expense_id),
        )
    return jsonify({"status": "updated"})


@app.route("/api/expenses/<int:expense_id>", methods=["DELETE"])
def delete_expense(expense_id):
    user = current_user()
    with db_conn() as conn:
        exp = fetchone(conn, "SELECT project_id FROM expenses WHERE id = ?", (expense_id,))
        if not exp or not verify_project_ownership(conn, exp["project_id"], user):
            return jsonify({"error": "Access denied"}), 403
        execute_commit(conn, "DELETE FROM expenses WHERE id = ?", (expense_id,))
    return jsonify({"status": "deleted"})


# --- AI/ML TRENDS & BURN-RATE FORECASTING ---
def _linear_regression(ys):
    n = len(ys)
    xs = list(range(n))
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs) or 1.0
    slope = num / den
    intercept = my - slope * mx
    return slope, intercept


@app.route("/api/ml/price-trends", methods=["GET"])
def ml_price_trends():
    """Time-series linear regression + seasonal adjustment for 6-month material price forecasting."""
    city = request.args.get("city", "Kolkata")
    material = request.args.get("material", "steel").lower()
    mult = CITY_MULT.get(city, 1.00)

    # 6-month historical baseline (calibrated to Indian market seasonality)
    baselines = {
        "steel": {"unit": "₹/kg", "hist": [64.0, 65.5, 66.2, 67.0, 68.1, 69.0], "season": [1.01, 1.02, 1.03, 0.99, 0.98, 1.01]},
        "cement": {"unit": "₹/bag", "hist": [380, 385, 390, 394, 398, 400], "season": [1.01, 1.02, 1.02, 0.98, 0.97, 1.00]},
        "sand": {"unit": "₹/cft", "hist": [72.0, 73.0, 74.5, 76.0, 77.0, 78.0], "season": [1.02, 1.04, 1.05, 1.01, 0.99, 1.00]},
    }
    cfg = baselines.get(material, baselines["steel"])
    hist = [round(v * mult, 1) for v in cfg["hist"]]
    slope, intercept = _linear_regression(hist)

    now = datetime.now()
    hist_labels = [(now - timedelta(days=30 * (5 - i))).strftime("%b %y") for i in range(6)]
    fut_labels = [(now + timedelta(days=30 * (i + 1))).strftime("%b %y") for i in range(6)]

    forecast = []
    for i in range(6):
        raw_pred = (intercept + slope * (6 + i)) * cfg["season"][i]
        forecast.append(round(raw_pred, 1))

    pct_change = round(((forecast[-1] - hist[-1]) / (hist[-1] or 1)) * 100, 1)
    advice = (
        f"Lock {material.title()} rates now — +{pct_change}% rise forecast over 6 months."
        if pct_change > 2.0
        else f"{material.title()} prices look stable ({pct_change:+.1f}% over 6 months); staggered buying is safe."
    )
    return jsonify({
        "city": city,
        "material": material,
        "unit": cfg["unit"],
        "labels": hist_labels + fut_labels,
        "historical": hist + [None] * 6,
        "forecast": [None] * 5 + [hist[-1]] + forecast,
        "pct_change_6m": pct_change,
        "advice": advice,
        "model": "Least-Squares Regression + Seasonal Index",
    })


@app.route("/api/projects/<int:project_id>/ml-forecast", methods=["GET"])
def project_ml_forecast(project_id):
    """Estimate at Completion (EAC) & Z-score bill anomaly detection for a project."""
    user = current_user()
    with db_conn() as conn:
        project = verify_project_ownership(conn, project_id, user)
        if not project:
            return jsonify({"error": "Access denied"}), 403
        expenses = fetchall(conn, "SELECT id, stage, material, amount, expense_date FROM expenses WHERE project_id = ? ORDER BY expense_date ASC, id ASC", (project_id,))

    budget = float(project["optimized_budget"] or 0)
    spent = sum(float(e["amount"]) for e in expenses)
    if not expenses:
        return jsonify({
            "eac": round(budget),
            "variance": 0,
            "risk_level": "low",
            "anomalies": [],
            "summary": "Log at least 2 bills to activate ML burn-rate & anomaly forecasting.",
        })

    # Stage-weighted completion proxy + burn velocity
    stage_spent = {s: 0.0 for s in STAGE_ALLOC}
    for e in expenses:
        stage_spent[e["stage"]] = stage_spent.get(e["stage"], 0.0) + float(e["amount"])

    weighted_progress = 0.0
    for st, pct in STAGE_ALLOC.items():
        alloc = max(1.0, budget * pct)
        weighted_progress += pct * min(1.0, stage_spent.get(st, 0.0) / alloc)

    # Estimate at Completion (EAC) using CPI = Earned Value / Actual Cost
    cpi = (budget * weighted_progress) / spent if spent > 0 and weighted_progress > 0.02 else 1.0
    cpi = max(0.55, min(1.35, cpi))
    eac = round(budget / cpi)
    variance = round(eac - budget)

    # Z-score anomaly detection on bill amounts
    anomalies = []
    if len(expenses) >= 3:
        amts = [float(e["amount"]) for e in expenses]
        mean_a = sum(amts) / len(amts)
        std_a = (sum((a - mean_a) ** 2 for a in amts) / len(amts)) ** 0.5
        if std_a > 0:
            for e in expenses:
                z = (float(e["amount"]) - mean_a) / std_a
                if z > 1.65:
                    anomalies.append({"id": e["id"], "material": e["material"], "amount": e["amount"], "z_score": round(z, 2)})

    risk_level = "high" if variance > budget * 0.08 or anomalies else "medium" if variance > 0 else "low"
    summary = (
        f"Projected Final Cost (EAC): ₹{eac:,} (CPI {cpi:.2f}). "
        + (f"⚠ Projected overrun of ₹{variance:,}." if variance > 0 else f"✓ On track to save ₹{abs(variance):,}.")
    )
    return jsonify({
        "eac": eac,
        "cpi": round(cpi, 2),
        "variance": variance,
        "risk_level": risk_level,
        "anomalies": anomalies,
        "summary": summary,
    })


@app.route("/api/copilot", methods=["POST"])
def copilot():
    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip()
    calc = data.get("calc") or {}
    project = data.get("project")
    expenses = data.get("expenses") or []
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key and question:
        try:
            prompt = (
                "You are SiteLedger AI Copilot for Indian civil contractors. Answer concisely in INR with actionable engineering tips.\n"
                f"Estimate: {json.dumps(calc)}\n"
                f"Project: {json.dumps(project) if project else 'None'}\n"
                f"Expenses count: {len(expenses)}, total: {sum(float(e.get('amount', 0)) for e in expenses)}\n"
                f"Q: {question}"
            )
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
        return jsonify({
            "answer": f"**{project['name']}**: Spent **{inr(spent)}** of **{inr(project['optimized_budget'])}**. {'Overrun' if rem < 0 else 'Remaining'}: **{inr(abs(rem))}**.",
            "source": "local",
        })
    if any(k in qtext for k in ["aac", "brick", "masonry", "carbon", "eco"]):
        return jsonify({
            "answer": "**AAC Blocks (DSR 6.4)** reduce dead wall load by ~60% vs Red Bricks, cutting structural steel & mortar consumption and saving ~16% on masonry.",
            "source": "local",
        })
    if any(k in qtext for k in ["dsr", "cpwd", "is 1200", "code"]):
        return jsonify({
            "answer": "BOQ items map to **IS 1200 & CPWD DSR 2023** codes (`4.1` PCC/Cement, `5.22/5.22A` TMT Steel, `6.1/6.4` Masonry, `13.1/13.4` Plaster).",
            "source": "local",
        })
    if any(k in qtext for k in ["timeline", "week", "month", "time", "schedule"]):
        fl = int(calc.get("floors", 2))
        weeks = 8 + fl * 7
        return jsonify({
            "answer": f"Estimated build duration for **G+{fl-1}** ({calc.get('totalArea', 3000):,} sq.ft) is **~{weeks} weeks** ({round(weeks/4.3, 1)} months) across Foundation, RCC, Masonry & Finishes.",
            "source": "local",
        })
    return jsonify({
        "answer": f"Estimate (**{calc.get('totalArea', 3000):,} sq.ft**) totals **{inr(calc.get('grand_total', 0))}**, saving **{inr(calc.get('saving', 0))}** ({calc.get('savingPct', '0.0')}%). Set `GEMINI_API_KEY` for live Gemini 2.0 Flash responses.",
        "source": "local",
    })


@app.route("/api/projects/<int:project_id>/export/csv", methods=["GET"])
def export_csv(project_id):
    user = current_user()
    with db_conn() as conn:
        project = verify_project_ownership(conn, project_id, user)
        if not project:
            return jsonify({"error": "Access denied"}), 403
        expenses = fetchall(conn, "SELECT stage, material, quantity, amount, vendor, expense_date FROM expenses WHERE project_id = ? ORDER BY expense_date DESC", (project_id,))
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
    with db_conn() as conn:
        project = verify_project_ownership(conn, project_id, user)
        if not project:
            return jsonify({"error": "Access denied"}), 403
        expenses = fetchall(conn, "SELECT stage, material, quantity, amount, expense_date FROM expenses WHERE project_id = ? ORDER BY expense_date DESC", (project_id,))
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
    styles = getSampleStyleSheet()
    company_safe = xml_escape(project["company_name"] or "SiteLedger Construction Partner")
    story = [
        Paragraph(f"<b>{company_safe}</b>", styles["Title"]),
        Paragraph(f"IS 1200 / CPWD DSR Quotation &amp; Expense Report • REF: SL-{project['id']:04d}", styles["Normal"]),
        Spacer(1, 14),
    ]
    total_area = project["area_per_floor"] * project["floors"]
    t = Table([
        ["Project", project["name"], "City", project["city"]],
        ["Built-up Area", f"{total_area:,} sq.ft (G+{project['floors']-1})", "Specs", f"{project['masonry_spec']}, {project['cement_spec']}, {project['steel_spec']}"],
        ["Standard Budget", f"INR {round(project['standard_budget']):,}", "Optimized Budget", f"INR {round(project['optimized_budget']):,}"],
        ["Margin / Overhead", f"{project['margin_pct']}% / {project['overhead_pct']}%", "GST (18%)", "Included" if project["gst_enabled"] else "Excluded"],
    ], colWidths=[1.3*inch, 1.9*inch, 1.3*inch, 1.9*inch])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F1F5F9")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F1F5F9")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story += [t, Spacer(1, 14), Paragraph("<b>IS 1200 / CPWD DSR 2023 BOQ Breakdown (Base Cost)</b>", styles["Heading3"])]

    boq_rows = [["DSR / IS Code", "Item Description", "Qty", "Base Amount (INR)"]]
    for code, desc, qty, amt in compute_project_boq(project):
        boq_rows.append([code, desc, qty, f"{round(amt):,}"])
    bt = Table(boq_rows, colWidths=[1.5*inch, 2.5*inch, 1.0*inch, 1.4*inch])
    bt.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [bt, Spacer(1, 14), Paragraph("<b>Stage-wise Budget vs Actual Spend</b>", styles["Heading3"])]

    stage_spent = {s: 0.0 for s in STAGE_ALLOC}
    for e in expenses:
        stage_spent[e["stage"]] = stage_spent.get(e["stage"], 0.0) + float(e["amount"])
    st_rows = [["Stage", "Allocation %", "Allocated (INR)", "Spent (INR)"]]
    for st, pct in STAGE_ALLOC.items():
        st_rows.append([st, f"{round(pct*100)}%", f"{round(project['optimized_budget']*pct):,}", f"{round(stage_spent.get(st, 0)):,}"])
    stt = Table(st_rows, colWidths=[1.8*inch, 1.2*inch, 1.7*inch, 1.7*inch])
    stt.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [stt, Spacer(1, 14), Paragraph("<b>Logged Site Expenses</b>", styles["Heading3"])]

    exp_rows = [["Date", "Stage", "Material / Work", "Qty", "Amount (INR)"]]
    spent = 0.0
    for e in expenses:
        spent += float(e["amount"])
        exp_rows.append([e["expense_date"], e["stage"], e["material"], e["quantity"] or "-", f"{round(float(e['amount'])):,}"])
    if len(exp_rows) == 1:
        exp_rows.append(["-", "-", "No expenses logged yet", "-", "0"])
    exp_rows.append(["", "", "", "Total Spent", f"INR {round(spent):,}"])
    et = Table(exp_rows, colWidths=[0.9*inch, 1.0*inch, 2.3*inch, 0.9*inch, 1.3*inch])
    et.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("PADDING", (0, 0), (-1, -1), 5),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    disclaimer_text = "<b>Engineering Disclaimer:</b> This BOQ and cost estimate are for preliminary planning only and do not constitute structural, geotechnical, or contractual advice. Verify all soil bearing capacities, IS 1893 seismic detailing, quantities, and local DSR rates with a licensed civil/structural engineer before execution."
    story += [et, Spacer(1, 14), Paragraph(disclaimer_text, styles["BodyText"]), Spacer(1, 20), Paragraph("Authorized Signatory: ______________________        Client Signature: ______________________", styles["Normal"])]
    doc.build(story)
    buf.seek(0)
    safe = "".join(c if c.isalnum() else "_" for c in project["name"]).strip("_") or "siteledger"
    return Response(buf.getvalue(), mimetype="application/pdf", headers={"Content-Disposition": f"attachment; filename={safe}_quote.pdf"})




# --- SiteLedger Roadmap Upgrades (Modular, non-destructive) ---
try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    limiter = Limiter(get_remote_address, app=app, default_limits=["300 per day", "80 per hour"], storage_uri="memory://")
except Exception:
    limiter = None

from data.dsr_catalog import DSR_SUBHEADS, SOIL_FACTORS, SEISMIC_ZONES, get_adjusted_factors, total_subhead_count
from services.rates_feed import get_live_commodity_rates
from services.vision_measure import analyze_blueprint_bytes

CITY_SEO_DATA = {
    "kolkata": {"city_name": "Kolkata", "rate_min": 1650, "rate_max": 2350, "zone": "III"},
    "patna": {"city_name": "Patna", "rate_min": 1500, "rate_max": 2150, "zone": "III"},
    "delhi": {"city_name": "Delhi", "rate_min": 1850, "rate_max": 2750, "zone": "IV"},
    "mumbai": {"city_name": "Mumbai", "rate_min": 2150, "rate_max": 3250, "zone": "III"},
    "bengaluru": {"city_name": "Bengaluru", "rate_min": 1900, "rate_max": 2800, "zone": "II"},
    "hyderabad": {"city_name": "Hyderabad", "rate_min": 1750, "rate_max": 2500, "zone": "II"},
}

@app.route("/api/dsr-catalog")
def api_dsr_catalog():
    soil = request.args.get("soil", "normal")
    zone = request.args.get("zone", "III")
    return jsonify({
        "total_items": total_subhead_count(),
        "factors": get_adjusted_factors(soil, zone),
        "soil_options": SOIL_FACTORS,
        "seismic_zones": SEISMIC_ZONES,
        "subheads": DSR_SUBHEADS,
    })

@app.route("/api/live-rates")
def api_live_rates():
    return jsonify(get_live_commodity_rates())

@app.route("/api/vision-measure", methods=["POST"])
def api_vision_measure():
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    return jsonify(analyze_blueprint_bytes(f.read()))

@app.route("/webhook/whatsapp", methods=["POST"])
def whatsapp_bill_webhook():
    body = request.form.get("Body", "") or (request.get_json(silent=True) or {}).get("Body", "")
    import re
    amounts = re.findall(r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)", body, flags=re.I)
    parsed_amount = float(amounts[0].replace(",", "")) if amounts else None
    return jsonify({"ok": True, "parsed_amount_inr": parsed_amount, "raw_message": body[:200]})

@app.route("/house-cost-<city>")
def city_seo_page(city):
    data = CITY_SEO_DATA.get(city.lower())
    if not data:
        data = {"city_name": city.replace("-", " ").title(), "rate_min": 1600, "rate_max": 2400, "zone": "III"}
    return render_template("city_seo.html", **data)

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "0") == "1", port=int(os.environ.get("PORT", 5000)))
