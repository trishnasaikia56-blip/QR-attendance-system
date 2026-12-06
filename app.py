"""Web routes for the college attendance app."""
import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache, wraps
from ipaddress import ip_address
from threading import Lock
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import click
from flask import (Flask, Response, abort, flash, g, jsonify, make_response,
                   redirect, render_template, request, session, url_for)
from waitress import serve
from werkzeug.exceptions import HTTPException, SecurityError
from werkzeug.routing import IntegerConverter
from werkzeug.security import check_password_hash, generate_password_hash

import qrcode

import attendance
import exports
import local_tls
from database import backup, connect, initialize, write

# ----------------------------------------------------------------- config
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "College Attendance"
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "attendance.db"))
SEED_FILE = os.environ.get("SEED_FILE", os.path.join(BASE_DIR, "seed_data.json"))
PRODUCTION = os.environ.get("TIMEPULSE_ENV") == "production"
PORT = int(os.environ.get("PORT", "5000"))
LAN_IP = os.environ.get("LAN_IP", "").strip() if not PRODUCTION else ""
LAN_HTTPS = os.environ.get("LAN_HTTPS") == "1" and not PRODUCTION
if LAN_IP:
    try:
        address = ip_address(LAN_IP)
        if address.version != 4 or not address.is_private or address.is_loopback or address.is_unspecified:
            raise ValueError
    except ValueError:
        raise RuntimeError("LAN_IP must be your computer's private Wi-Fi IPv4 address.") from None
_scheme = "https" if LAN_HTTPS else "http"
PUBLIC_URL = os.environ.get("PUBLIC_URL") or (f"{_scheme}://{LAN_IP}:{PORT}" if LAN_IP else "")
INSTITUTION_TZ = ZoneInfo(os.environ.get("INSTITUTION_TZ", "Asia/Kolkata"))
CLASSROOM_RADIUS_M = float(os.environ.get("CLASSROOM_RADIUS_M", "100"))
MAX_ACCURACY_M = float(os.environ.get("MAX_ACCURACY_M", "150"))  # blurrier readings are refused
TOKEN_REFRESH_SECONDS = 20     # a new QR is issued after this long
TOKEN_LIFETIME_SECONDS = 60    # a scanned token is valid this long (phone needs time to find GPS)
MAX_FAILED_LOGINS = 5          # admin password attempts before a short lock
MAX_FAILED_ID = 25             # wrong IDs allowed per network per LOCK_MINUTES
LOCK_MINUTES = 5
ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I to avoid mix-ups
ID_LENGTH = 12                 # shown as XXXX-XXXX-XXXX (about 60 bits of randomness)
SHEET_MINUTES = 30             # how long a freshly made ID sheet can be reopened
FMT = "%Y-%m-%d %H:%M:%S"
QR_TOKEN = re.compile(r"[A-Za-z0-9_-]{22}")

app = Flask(__name__)


class DatabaseID(IntegerConverter):
    regex = r"[1-9]\d{0,18}"

    def __init__(self, url_map):
        super().__init__(url_map, min=1, max=2**63 - 1)


app.url_map.converters["int"] = DatabaseID
secret = os.environ.get("SECRET_KEY", "")
public = urlsplit(PUBLIC_URL)
if PUBLIC_URL and (public.scheme not in {"http", "https"} or not public.hostname
                   or public.username or public.password or public.path not in {"", "/"}
                   or public.query or public.fragment):
    raise RuntimeError("PUBLIC_URL must be the full origin without credentials, a path or a query.")
if PRODUCTION and (len(secret) < 32 or public.scheme != "https"):
    raise RuntimeError("Production requires a random SECRET_KEY of at least 32 characters and an HTTPS PUBLIC_URL.")
if not all(math.isfinite(x) and x > 0 for x in (CLASSROOM_RADIUS_M, MAX_ACCURACY_M)):
    raise RuntimeError("Location distance and accuracy thresholds must be positive finite values.")
app.secret_key = secret or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=PRODUCTION or public.scheme == "https",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12), SESSION_REFRESH_EACH_REQUEST=False,
                  MAX_CONTENT_LENGTH=1024 * 1024, MAX_FORM_PARTS=20)
if PRODUCTION:
    app.config["TRUSTED_HOSTS"] = [public.hostname]
elif LAN_IP:
    app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1", LAN_IP]


# --------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = connect(DB_PATH)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    initialize(DB_PATH, seed)
    if PRODUCTION:
        db = connect(DB_PATH)
        try:
            with write(db):
                admins = db.execute("SELECT id, password_hash FROM users WHERE role='admin'").fetchall()
                for user in admins:
                    if check_password_hash(user["password_hash"], "admin123"):
                        password = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
                        if not 12 <= len(password) <= 256:
                            raise RuntimeError("Replace the legacy default admin password using INITIAL_ADMIN_PASSWORD.")
                        db.execute("UPDATE users SET password_hash=?, auth_version=auth_version+1 WHERE id=?",
                                   (generate_password_hash(password), user["id"]))
        finally:
            db.close()


def seed(db):
    """First run: one admin, plus the class in seed_data.json (teachers, subjects
    and students with their already-hashed login IDs) when that file exists."""
    password = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
    if PRODUCTION and (len(password) < 12 or len(password) > 256):
        raise RuntimeError("A fresh production database needs an INITIAL_ADMIN_PASSWORD of 12 to 256 characters.")
    db.execute("INSERT INTO users(name, username, password_hash, role) VALUES (?,?,?,?)",
               ("Administrator", "admin", generate_password_hash(password or "admin123"), "admin"))
    if not os.path.exists(SEED_FILE):
        return
    with open(SEED_FILE, encoding="utf-8") as f:
        data = json.load(f)
    course, semester = data["course"], data["semester"]
    for t in data["teachers"]:
        tid = insert_person(db, "teacher", t["name"], "tch_" + slugify(t["name"]), t["id_hash"])
        db.execute("INSERT INTO subjects(name, teacher_id, semester, course) VALUES (?,?,?,?)",
                   (t["subject"], tid, semester, course))
    for s in data["students"]:
        insert_person(db, "student", s["name"], "stu_" + slugify(s["roll_no"]), s["id_hash"],
                      s["roll_no"], course, semester)


# ---------------------------------------------------------------- helpers
def now():
    return datetime.now(INSTITUTION_TZ)


def utc_now():
    return datetime.now(timezone.utc)


def ts(dt):
    return dt.strftime(FMT)


def public_base():
    return PUBLIC_URL.rstrip("/") or request.host_url.rstrip("/")


def is_loopback_address(raw):
    try:
        return ip_address((raw or "").split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def parse_trusted_proxy(raw):
    value = (raw or "127.0.0.1").strip()
    return "*" if value == "*" else str(ip_address(value))


def safe_next(target):
    decoded = unquote(target)
    if (not target.startswith("/") or decoded.startswith("//") or "\\" in decoded
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
        return ""
    return target


def roll_key(roll):
    """Sort roll numbers 1, 2, 10 (not 1, 10, 2)."""
    roll = str(roll)
    return (0, int(roll), roll) if roll.isdigit() else (1, 0, roll.lower())


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "user"


def haversine_m(lat1, lon1, lat2, lon2):
    """Distance in metres between two GPS points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371000.0 * math.asin(math.sqrt(min(1.0, a)))


def parse_coords(form):
    """(lat, lon, accuracy_m) from a submitted form, or None if missing or not real numbers."""
    try:
        lat, lon, acc = (float(form.get(k, "")) for k in ("lat", "lon", "accuracy"))
    except ValueError:
        return None
    if not all(math.isfinite(v) for v in (lat, lon, acc)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and acc >= 0):
        return None
    return lat, lon, acc


# ------------------------------------------------------ login IDs and people
def new_access_id():
    chars = "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))
    return "-".join(chars[i:i + 4] for i in range(0, ID_LENGTH, 4))


def normalize_id(raw):
    """Capitals only, hyphens and spaces ignored, so phone keyboards cannot break it."""
    return "".join(ch for ch in str(raw).upper() if ch in ID_ALPHABET)


def hash_id(normalized):
    """Only this hash is stored, never the readable ID."""
    return hashlib.sha256(("qr-attendance-id:" + normalized).encode()).hexdigest()


def unique_id_and_hash(db):
    while True:
        access_id = new_access_id()
        digest = hash_id(normalize_id(access_id))
        if not db.execute("SELECT 1 FROM users WHERE access_hash=?", (digest,)).fetchone():
            return access_id, digest


def insert_person(db, role, name, username, digest, roll_no=None, course=None, semester=None):
    # People who log in with an ID get a random password nobody knows.
    cur = db.execute(
        "INSERT INTO users(name, username, password_hash, role, access_hash) VALUES (?,?,?,?,?)",
        (name, username, "!" + secrets.token_hex(16), role, digest))
    if role == "student":
        db.execute("INSERT INTO students(user_id, roll_no, course, semester) VALUES (?,?,?,?)",
                   (cur.lastrowid, roll_no, course, semester))
    return cur.lastrowid


def create_person(db, role, name, roll_no=None, course="BCA", semester=1):
    """Add a student or teacher with a fresh random login ID.
    Returns (user_id, access_id). Raises ValueError if the roll number is taken."""
    if role == "student":
        username = "stu_" + slugify(roll_no)
        if (db.execute("SELECT 1 FROM students WHERE roll_no=?", (roll_no,)).fetchone()
                or db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone()):
            raise ValueError("roll number already exists")
    else:
        base = "tch_" + slugify(name)
        username, n = base, 1
        while db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            n += 1
            username = f"{base}_{n}"
    access_id, digest = unique_id_and_hash(db)
    uid = insert_person(db, role, name, username, digest, roll_no, course, semester)
    return uid, access_id


def set_new_id(db, user_id):
    access_id, digest = unique_id_and_hash(db)
    db.execute("UPDATE users SET access_hash=?, auth_version=auth_version+1 WHERE id=?",
               (digest, user_id))
    return access_id


def card_for(row, access_id):
    if row["role"] == "student":
        label = f"Roll no {row['roll_no']} - {row['course']} Semester {row['semester']}"
    else:
        label = "Teacher"
    return {"name": row["name"], "label": label, "access_id": access_id}


# A freshly made batch of IDs is kept in memory for a short time so the admin can
# print or download it. After that only the hashes remain in the database.
_sheets = {}
_sheet_lock = Lock()


def store_sheet(cards, title):
    with _sheet_lock:
        n = now()
        for key in [k for k, v in _sheets.items() if v["expires"] < n]:
            _sheets.pop(key)
        if len(_sheets) >= 128:
            _sheets.pop(next(iter(_sheets)))
        token = secrets.token_urlsafe(16)
        _sheets[token] = {"expires": n + timedelta(minutes=SHEET_MINUTES), "cards": cards,
                          "title": title, "owner": session["sid"]}
    return token


def get_sheet_or_abort(token):
    with _sheet_lock:
        sheet = _sheets.get(token)
        if sheet is not None and sheet["expires"] < now():
            _sheets.pop(token)
            sheet = None
    if sheet is None or sheet["owner"] != session.get("sid"):
        abort(410, "This ID sheet has expired. Use 'New ID' next to a person to make a new one.")
    return sheet


def send_export(fmt, base_name, title, headers, rows, subtitle=None):
    if fmt not in exports.FORMATS:
        abort(400, "Unknown file format.")
    data, mime = exports.make_file(fmt, title, headers, rows, subtitle)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", base_name).strip("_") or "export"
    return Response(data, content_type=mime, headers={
        "Content-Disposition": f'attachment; filename="{safe}.{fmt}"',
        "Cache-Control": "no-store"})


@app.context_processor
def inject_csrf():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf_token": session["csrf"], "app_name": APP_NAME}


@app.before_request
def csrf_protect():
    if isinstance(request.routing_exception, SecurityError):
        raise request.routing_exception
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not sent or not hmac.compare_digest(sent.encode(), session.get("csrf", "").encode()):
            abort(400, "Form expired or invalid. Go back, refresh the page and try again.")


def session_hash(sid):
    return hashlib.sha256(sid.encode()).hexdigest()


def authenticated_user(db):
    uid, sid = session.get("uid"), session.get("sid")
    if not uid or not sid:
        return None
    user = db.execute("""
        SELECT u.role, u.auth_version FROM users u JOIN auth_sessions a ON a.user_id=u.id
        WHERE u.id=? AND u.archived=0 AND a.token_hash=? AND a.expires_at>?
    """, (uid, session_hash(sid), ts(utc_now()))).fetchone()
    return user if user and user["auth_version"] == session.get("auth_version") else None


@app.after_request
def protect_response(response):
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; media-src 'self' blob:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    if PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def login_required(roles=None):
    if isinstance(roles, str):
        roles = (roles,)

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = authenticated_user(get_db()) if session.get("uid") else None
            if user is None:
                if "uid" in session:
                    session.clear()
                target = request.full_path if request.method == "GET" else url_for("home")
                return redirect(url_for("login", next=target))
            if roles and user["role"] not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return deco


@app.errorhandler(HTTPException)
def http_error(e):
    response = e.get_response()
    response.set_data(render_template("error.html", code=e.code, name=e.name, description=e.description))
    response.content_type = "text/html; charset=utf-8"
    return response


@app.errorhandler(SecurityError)
def invalid_host(_error):
    return Response("Invalid request host.", status=400, mimetype="text/plain")


@app.errorhandler(sqlite3.OperationalError)
def database_unavailable(error):
    if getattr(error, "sqlite_errorcode", 0) & 255 not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        app.logger.exception("Database operation failed")
        return render_template("error.html", code=500, name="Something went wrong",
                               description="The request could not be completed."), 500
    return render_template("error.html", code=503, name="Workspace busy",
                           description="Wait a few seconds, then try again."), 503, {"Retry-After": "3"}


# ------------------------------------------------------------------ login
def is_locked(db, key, limit):
    return db.execute("SELECT 1 FROM login_limits WHERE scope=? AND failures>=? AND expires_at>?",
                      (key, limit, ts(utc_now()))).fetchone() is not None


def register_failure(db, key):
    with write(db):
        count_attempt(db, key)


def count_attempt(db, key):
    n = utc_now()
    db.execute("DELETE FROM login_limits WHERE expires_at<=?", (ts(n),))
    db.execute("""
        INSERT INTO login_limits(scope, failures, expires_at) VALUES (?,1,?)
        ON CONFLICT(scope) DO UPDATE SET failures=failures+1
    """, (key, ts(n + timedelta(minutes=LOCK_MINUTES))))


@app.route("/")
def home():
    role = session.get("role")
    if role == "admin":
        return redirect(url_for("admin_page"))
    if role == "teacher":
        return redirect(url_for("teacher_page"))
    if role == "student":
        return redirect(url_for("student_page"))
    return redirect(url_for("login"))


def begin_session(user):
    sid = secrets.token_urlsafe(24)
    old_sid = session.get("sid")
    db = get_db()
    tick = utc_now()
    with write(db):
        db.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (ts(tick),))
        if old_sid:
            db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (session_hash(old_sid),))
        db.execute("INSERT INTO auth_sessions(token_hash, user_id, expires_at) VALUES (?,?,?)",
                   (session_hash(sid), user["id"], ts(tick + app.permanent_session_lifetime)))
    session.clear()
    session.permanent = True
    session.update(uid=user["id"], role=user["role"], name=user["name"],
                   auth_version=user["auth_version"], sid=sid)
    target = safe_next(request.args.get("next", "")) or url_for("home")
    resp = make_response(redirect(target))
    if user["role"] == "student" and not re.fullmatch(r"[a-f0-9]{32}", request.cookies.get("did", "")):
        resp.set_cookie("did", secrets.token_hex(16), max_age=60 * 60 * 24 * 365,
                        httponly=True, samesite="Lax",
                        secure=app.config["SESSION_COOKIE_SECURE"] or request.is_secure)
    return resp


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        db = get_db()
        if request.form.get("mode") == "id":
            # Students and teachers: just their personal ID, no password.
            key = "ip:" + (request.remote_addr or "?")
            if is_locked(db, key, MAX_FAILED_ID):
                flash(f"Too many wrong IDs from this network. Try again in {LOCK_MINUTES} minutes.",
                      "error")
                return render_template("login.html")
            normalized = normalize_id(request.form.get("access_id", "")[:128])
            user = None
            if len(normalized) == ID_LENGTH:
                user = db.execute(
                    "SELECT * FROM users WHERE role IN ('student','teacher') AND archived=0 AND access_hash=?",
                    (hash_id(normalized),)).fetchone()
            if user:
                return begin_session(user)
            register_failure(db, key)
            flash("That ID was not recognised. Check it against your ID slip.", "error")
            return render_template("login.html")
        # Admin: username and password.
        username = request.form.get("username", "").strip().lower()[:80]
        password = request.form.get("password", "")
        key = "admin:" + (request.remote_addr or "?")
        with write(db):
            if is_locked(db, key, MAX_FAILED_LOGINS):
                flash(f"Too many failed attempts. Try again after {LOCK_MINUTES} minutes.", "error")
                return render_template("login.html")
            count_attempt(db, key)
        user = db.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE AND role='admin' AND archived=0",
                          (username,)).fetchone()
        if user and len(password) <= 256 and check_password_hash(user["password_hash"], password):
            with write(db):
                db.execute("DELETE FROM login_limits WHERE scope=?", (key,))
            if LAN_IP and password == "admin123" and not is_loopback_address(request.remote_addr):
                flash("Change the default administrator password on localhost before signing in here.", "error")
                return render_template("login.html"), 403
            return begin_session(user)
        flash("Invalid admin username or password.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    if sid := session.get("sid"):
        db = get_db()
        with write(db):
            db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (session_hash(sid),))
    with _sheet_lock:
        for token in [token for token, sheet in _sheets.items() if sheet["owner"] == session.get("sid")]:
            del _sheets[token]
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ admin
@app.route("/admin")
@login_required("admin")
def admin_page():
    db = get_db()
    roles = {r["role"]: r["count"] for r in db.execute("""
        SELECT role, COUNT(*) AS count FROM users WHERE archived=0 GROUP BY role
    """)}
    subjects = db.execute("SELECT COUNT(*) FROM subjects WHERE archived=0").fetchone()[0]
    live = db.execute("SELECT COUNT(*) FROM sessions WHERE active=1").fetchone()[0]
    series, overall = attendance.trend(db, now().date())
    return render_template("admin.html", roles=roles, subject_count=subjects, live=live,
                           series=series, overall=overall, recent=recent_classes(db))


@app.get("/admin/people")
@login_required("admin")
def admin_people():
    q = request.args.get("q", "").strip()[:80]
    archived = request.args.get("archived") == "1"
    page = max(1, min(request.args.get("page", 1, type=int), 1_000_000))
    users = get_db().execute("""
        SELECT u.id, u.name, u.role, u.archived, st.roll_no, st.course, st.semester, st.device_id
        FROM users u LEFT JOIN students st ON st.user_id=u.id
        WHERE u.archived=? AND (instr(lower(u.name), lower(?)) OR instr(lower(st.roll_no), lower(?)))
        ORDER BY u.role, u.name, u.id LIMIT 51 OFFSET ?
    """, (archived, q, q, (page - 1) * 50)).fetchall()
    return render_template("people.html", users=users[:50], more=len(users) > 50,
                           q=q, archived=archived, page=page)


@app.get("/admin/subjects")
@login_required("admin")
def admin_subjects():
    db = get_db()
    archived = request.args.get("archived") == "1"
    subjects = db.execute("""
        SELECT sub.*, u.name AS teacher_name, u.archived AS teacher_archived
        FROM subjects sub JOIN users u ON u.id=sub.teacher_id
        WHERE sub.archived=? ORDER BY sub.semester, sub.name
    """, (archived,)).fetchall()
    teachers = db.execute("SELECT id, name FROM users WHERE role='teacher' AND archived=0 ORDER BY name").fetchall()
    return render_template("subjects.html", subjects=subjects, teachers=teachers, archived=archived)


@app.get("/admin/audit")
@login_required("admin")
def admin_audit():
    before = min(max(request.args.get("before", 2**63 - 1, type=int), 1), 2**63 - 1)
    rows = get_db().execute("""
        SELECT a.*, actor.name AS actor_name, member.name AS student_name, sub.name AS subject_name
        FROM audit_log a LEFT JOIN users actor ON actor.id=a.teacher_id
        LEFT JOIN session_roster member ON member.session_id=a.session_id AND member.student_id=a.student_id
        LEFT JOIN sessions s ON s.id=a.session_id LEFT JOIN subjects sub ON sub.id=s.subject_id
        WHERE a.id<? ORDER BY a.id DESC LIMIT 51
    """, (before,)).fetchall()
    return render_template("audit.html", rows=rows[:50], more=len(rows) > 50)


def parse_class(form):
    course = form.get("course", "").strip() or "BCA"
    semester = int(form.get("semester", ""))
    if not 1 <= semester <= 8 or len(course) > 30:
        raise ValueError("semester")
    return course, semester


@app.post("/admin/add_teacher")
@login_required("admin")
def admin_add_teacher():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Enter the teacher's full name.", "error")
        return redirect(url_for("admin_people"))
    db = get_db()
    with write(db):
        _, access_id = create_person(db, "teacher", name)
    token = store_sheet([{"name": name, "label": "Teacher", "access_id": access_id}],
                        "Teacher login ID")
    return redirect(url_for("admin_id_sheet", token=token))


@app.post("/admin/add_student")
@login_required("admin")
def admin_add_student():
    f = request.form
    try:
        name, roll = f["name"].strip(), f["roll_no"].strip()
        course, semester = parse_class(f)
        if not name or not roll or len(name) > 80 or len(roll) > 20:
            raise ValueError("fields")
    except (KeyError, ValueError):
        flash("Name, roll number and a semester from 1 to 8 are required.", "error")
        return redirect(url_for("admin_people"))
    db = get_db()
    try:
        with write(db):
            _, access_id = create_person(db, "student", name, roll, course, semester)
    except ValueError:
        flash("That roll number already exists.", "error")
        return redirect(url_for("admin_people"))
    card = {"name": name, "label": f"Roll no {roll} - {course} Semester {semester}",
            "access_id": access_id}
    return redirect(url_for("admin_id_sheet", token=store_sheet([card], "Student login ID")))


@app.post("/admin/import_students")
@login_required("admin")
def admin_import_students():
    upload = request.files.get("file")
    try:
        course, semester = parse_class(request.form)
    except ValueError:
        flash("Choose a semester from 1 to 8.", "error")
        return redirect(url_for("admin_people"))
    if upload is None or not upload.filename:
        flash("Choose a CSV file first.", "error")
        return redirect(url_for("admin_people"))
    try:
        text = upload.stream.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        headers = [h.strip().lower() for h in (reader.fieldnames or [])]
        if "name" not in headers or "roll_no" not in headers or len(set(headers)) != len(headers):
            flash("The CSV needs unique columns named name and roll_no. Other columns are ignored.", "error")
            return redirect(url_for("admin_people"))
        reader.fieldnames = headers
        entries = []
        for row in reader:
            if len(entries) == 5000:
                flash("Import at most 5,000 rows at a time.", "error")
                return redirect(url_for("admin_people"))
            entries.append(((row.get("name") or "").strip(), (row.get("roll_no") or "").strip()))
    except (UnicodeDecodeError, csv.Error):
        flash("Upload a valid UTF-8 CSV. In Excel, select CSV UTF-8 when saving.", "error")
        return redirect(url_for("admin_people"))
    db = get_db()
    cards, skipped = [], []
    with write(db):
        for name, roll in entries:
            if not name and not roll:
                continue
            if not name or not roll or len(name) > 80 or len(roll) > 20:
                skipped.append((roll or name)[:20])
                continue
            try:
                _, access_id = create_person(db, "student", name, roll, course, semester)
            except ValueError:
                skipped.append(roll)
                continue
            cards.append({"name": name, "label": f"Roll no {roll} - {course} Semester {semester}",
                          "access_id": access_id})
    if not cards:
        flash("No new students were added. "
              + (f"Skipped (already exist or incomplete): {', '.join(skipped[:10])}" if skipped
                 else "The file had no student rows."), "error")
        return redirect(url_for("admin_people"))
    if skipped:
        flash(f"Skipped {len(skipped)} row(s) that already exist or were incomplete: "
              f"{', '.join(skipped[:10])}{'...' if len(skipped) > 10 else ''}", "error")
    flash(f"{len(cards)} students added. Save the ID sheet now: it cannot be shown again later.",
          "ok")
    token = store_sheet(cards, f"{course} Semester {semester} student IDs")
    return redirect(url_for("admin_id_sheet", token=token))


@app.post("/admin/regen_id/<int:user_id>")
@login_required("admin")
def admin_regen_id(user_id):
    db = get_db()
    with write(db):
        row = db.execute(
            """SELECT u.id, u.name, u.role, st.roll_no, st.course, st.semester
               FROM users u LEFT JOIN students st ON st.user_id = u.id
               WHERE u.id=? AND u.archived=0 AND u.role IN ('student','teacher')""", (user_id,)).fetchone()
        if row is None:
            abort(404)
        access_id = set_new_id(db, user_id)
    token = store_sheet([card_for(row, access_id)], "New login ID")
    return redirect(url_for("admin_id_sheet", token=token))


@app.post("/admin/regen_all")
@login_required("admin")
def admin_regen_all():
    db = get_db()
    with write(db):
        rows = db.execute(
            """SELECT u.id, u.name, u.role, st.roll_no, st.course, st.semester
               FROM users u JOIN students st ON st.user_id=u.id WHERE u.archived=0""").fetchall()
        cards = [card_for(r, set_new_id(db, r["id"])) for r in sorted(rows, key=lambda r: roll_key(r["roll_no"]))]
    if not cards:
        flash("There are no students yet.", "error")
        return redirect(url_for("admin_people"))
    token = store_sheet(cards, "New student login IDs")
    return redirect(url_for("admin_id_sheet", token=token))


@app.get("/admin/id_sheet/<token>")
@login_required("admin")
def admin_id_sheet(token):
    sheet = get_sheet_or_abort(token)
    resp = make_response(render_template(
        "id_sheet.html", cards=sheet["cards"], title=sheet["title"], token=token,
        login_url=public_base() + url_for("login")))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/admin/id_sheet/<token>/download")
@login_required("admin")
def admin_id_sheet_download(token):
    sheet = get_sheet_or_abort(token)
    fmt = request.args.get("format", "pdf")
    if fmt not in exports.FORMATS:
        abort(400, "Unknown file format.")
    cards = sheet["cards"]
    if fmt == "pdf":
        data = exports.slips_pdf(cards, APP_NAME + " - " + sheet["title"],
                                 public_base() + url_for("login"))
        mime = exports.FORMATS["pdf"]
    else:
        data, mime = exports.make_file(
            fmt, sheet["title"], ["Name", "Details", "Login ID"],
            [[c["name"], c["label"], c["access_id"]] for c in cards],
            "Confidential: every ID is a personal login. Give each person only their own.")
    return Response(data, content_type=mime, headers={
        "Content-Disposition": f'attachment; filename="login_ids.{fmt}"',
        "Cache-Control": "no-store"})


@app.route("/account/password", methods=["GET", "POST"])
@login_required("admin")
def change_password():
    if request.method == "POST":
        db = get_db()
        current = request.form.get("current", "")
        new, again = request.form.get("new", ""), request.form.get("again", "")
        min_length = 12 if PRODUCTION else 8
        user = db.execute("SELECT password_hash FROM users WHERE id=?", (session["uid"],)).fetchone()
        if len(current) > 256 or not check_password_hash(user["password_hash"], current):
            flash("Your current password is wrong.", "error")
        elif not min_length <= len(new) <= 256:
            flash(f"The new password must be {min_length} to 256 characters.", "error")
        elif new != again:
            flash("The two new passwords do not match.", "error")
        else:
            hashed = generate_password_hash(new)
            with write(db):
                changed = db.execute("""UPDATE users SET password_hash=?, auth_version=auth_version+1
                                     WHERE id=? AND password_hash=?""",
                                     (hashed, session["uid"], user["password_hash"])).rowcount
                if not changed:
                    abort(409, "The password has changed. Sign in again.")
            session["auth_version"] += 1
            with _sheet_lock:
                for token in [token for token, slip in _sheets.items() if slip["owner"] == session["sid"]]:
                    del _sheets[token]
            flash("Password changed.", "ok")
            return redirect(url_for("admin_page"))
    return render_template("password.html", min_length=12 if PRODUCTION else 8)


@app.post("/admin/add_subject")
@login_required("admin")
def admin_add_subject():
    f = request.form
    try:
        name, teacher_id, semester = f["name"].strip(), int(f["teacher_id"]), int(f["semester"])
        target = int(f.get("target", 75))
        course = f.get("course", "").strip() or None
        if (not 1 <= len(name) <= 80 or not 1 <= semester <= 8 or not 1 <= target <= 100
                or not 1 <= teacher_id < 2**63 or (course and len(course) > 30)):
            raise ValueError
    except (KeyError, ValueError):
        flash("Enter a valid subject name, teacher, semester and attendance target.", "error")
        return redirect(url_for("admin_subjects"))
    db = get_db()
    with write(db):
        if not db.execute("SELECT 1 FROM users WHERE id=? AND role='teacher' AND archived=0",
                          (teacher_id,)).fetchone():
            flash("Choose an active teacher.", "error")
        else:
            db.execute("INSERT INTO subjects(name, teacher_id, semester, course, target) VALUES (?,?,?,?,?)",
                       (name, teacher_id, semester, course, target))
            flash("Subject added.", "ok")
    return redirect(url_for("admin_subjects"))


@app.post("/admin/subjects/<int:subject_id>/target")
@login_required("admin")
def admin_subject_target(subject_id):
    target = request.form.get("target", type=int)
    if target is None or not 1 <= target <= 100:
        abort(400, "Attendance target must be an integer from 1 to 100.")
    db = get_db()
    with write(db):
        if not db.execute("UPDATE subjects SET target=? WHERE id=? AND archived=0",
                          (target, subject_id)).rowcount:
            abort(404)
    flash("Attendance target updated.", "ok")
    return redirect(url_for("admin_subjects"))


@app.post("/admin/students/<int:user_id>/enrollment")
@login_required("admin")
def admin_enrollment(user_id):
    try:
        course, semester = parse_class(request.form)
    except ValueError:
        abort(400, "Enter a course of up to 30 characters and a semester from 1 to 8.")
    db = get_db()
    with write(db):
        if not db.execute("""UPDATE students SET course=?, semester=? WHERE user_id=?
                          AND EXISTS (SELECT 1 FROM users WHERE id=? AND archived=0)""",
                          (course, semester, user_id, user_id)).rowcount:
            abort(404)
    flash("Enrollment updated for future sessions.", "ok")
    return redirect(url_for("admin_people"))


@app.post("/admin/delete_user/<int:user_id>")
@login_required("admin")
def admin_delete_user(user_id):
    db = get_db()
    action = request.form.get("action", "archive")
    if action not in {"archive", "restore"}:
        abort(400, "Choose whether to archive or restore this account.")
    restore = action == "restore"
    with write(db):
        user = db.execute("SELECT role FROM users WHERE id=? AND role!='admin'", (user_id,)).fetchone()
        if user is None:
            abort(404)
        if not restore and db.execute("SELECT 1 FROM subjects WHERE teacher_id=? AND archived=0",
                                      (user_id,)).fetchone():
            flash("Archive this teacher's subjects first.", "error")
        else:
            db.execute("UPDATE users SET archived=?, auth_version=auth_version+1 WHERE id=? AND archived!=?",
                       (not restore, user_id, not restore))
            flash("Account restored." if restore else "Account archived.", "ok")
    return redirect(url_for("admin_people", archived=1 if restore else None))


@app.post("/admin/delete_subject/<int:subject_id>")
@login_required("admin")
def admin_delete_subject(subject_id):
    db = get_db()
    action = request.form.get("action", "archive")
    if action not in {"archive", "restore"}:
        abort(400, "Choose whether to archive or restore this subject.")
    restore = action == "restore"
    with write(db):
        row = db.execute("""SELECT u.archived FROM subjects sub JOIN users u ON u.id=sub.teacher_id
                          WHERE sub.id=?""", (subject_id,)).fetchone()
        if row is None:
            abort(404)
        if restore and row["archived"]:
            flash("Restore this subject's teacher first.", "error")
        elif not restore and db.execute("SELECT 1 FROM sessions WHERE subject_id=? AND active=1",
                                        (subject_id,)).fetchone():
            flash("End or cancel the live session before archiving its subject.", "error")
        else:
            db.execute("UPDATE subjects SET archived=? WHERE id=?", (not restore, subject_id))
            flash("Subject restored." if restore else "Subject archived.", "ok")
    return redirect(url_for("admin_subjects", archived=1 if restore else None))


@app.post("/admin/reset_device/<int:user_id>")
@login_required("admin")
def admin_reset_device(user_id):
    db = get_db()
    with write(db):
        if not db.execute("UPDATE students SET device_id=NULL WHERE user_id=?", (user_id,)).rowcount:
            abort(404)
        db.execute("UPDATE users SET auth_version=auth_version+1 WHERE id=?", (user_id,))
    flash("Device binding cleared. The student's next scan binds the new device.", "ok")
    return redirect(url_for("admin_people"))


# ---------------------------------------------------------------- teacher
def own_class_or_abort(session_id):
    """Return the class session row if it belongs to the logged-in teacher."""
    row = get_db().execute(
        """SELECT s.*, sub.name AS subject_name, sub.teacher_id, sub.semester
           FROM sessions s JOIN subjects sub ON sub.id = s.subject_id WHERE s.id=?""",
        (session_id,)).fetchone()
    if row is None:
        abort(404)
    if row["teacher_id"] != session["uid"]:
        abort(403)
    return row


def current_token(db, session_id):
    """Return the live token, issuing a fresh one when the old one is stale."""
    query = """SELECT token FROM qr_tokens WHERE session_id=? AND created_at>?
               AND expires_at>? ORDER BY id DESC LIMIT 1"""
    tick = utc_now()
    latest = db.execute(query, (session_id, ts(tick - timedelta(seconds=TOKEN_REFRESH_SECONDS)),
                                ts(tick))).fetchone()
    if latest:
        return latest[0]
    with write(db):
        tick = utc_now()
        if not db.execute("SELECT 1 FROM sessions WHERE id=? AND active=1", (session_id,)).fetchone():
            return None
        latest = db.execute(query, (session_id, ts(tick - timedelta(seconds=TOKEN_REFRESH_SECONDS)),
                                    ts(tick))).fetchone()
        if latest:
            return latest[0]
        token = secrets.token_urlsafe(16)
        db.execute("DELETE FROM qr_tokens WHERE expires_at<?", (ts(tick - timedelta(days=1)),))
        db.execute("INSERT INTO qr_tokens(session_id, token, created_at, expires_at) VALUES (?,?,?,?)",
                   (session_id, token, ts(tick), ts(tick + timedelta(seconds=TOKEN_LIFETIME_SECONDS))))
        return token


@lru_cache(maxsize=128)
def make_qr_png(url):
    buf = io.BytesIO()
    qrcode.make(url, box_size=6, border=4).save(buf, format="PNG")
    return buf.getvalue()


def recent_classes(db, teacher_id=None):
    return db.execute("""
        SELECT s.id, s.subject_id, s.date, s.start_time, s.active, s.cancel_reason,
               sub.name AS subject_name, u.name AS teacher_name,
               (SELECT COUNT(*) FROM attendance a WHERE a.session_id=s.id
                AND a.status IN ('present','manual','late')) AS present
        FROM sessions s JOIN subjects sub ON sub.id=s.subject_id JOIN users u ON u.id=sub.teacher_id
        WHERE (? IS NULL OR sub.teacher_id=?) ORDER BY s.id DESC LIMIT 8
    """, (teacher_id, teacher_id)).fetchall()


@app.route("/teacher")
@login_required("teacher")
def teacher_page():
    db = get_db()
    uid = session["uid"]
    subjects = db.execute(
        """SELECT sub.*, (SELECT id FROM sessions WHERE subject_id = sub.id AND active = 1
                          ORDER BY id DESC LIMIT 1) AS active_id,
                  (SELECT COUNT(*) FROM students st JOIN users u ON u.id=st.user_id
                   WHERE u.archived=0 AND st.semester=sub.semester
                   AND (sub.course IS NULL OR st.course=sub.course COLLATE NOCASE)) AS enrolled
           FROM subjects sub WHERE sub.teacher_id=? AND sub.archived=0 ORDER BY sub.name""",
        (uid,)).fetchall()
    series, overall = attendance.trend(db, now().date(), uid)
    return render_template("teacher.html", subjects=subjects, recent=recent_classes(db, uid),
                           series=series, overall=overall, request_id=secrets.token_hex(16))


@app.post("/teacher/start/<int:subject_id>")
@login_required("teacher")
def start_session(subject_id):
    db = get_db()
    key = request.form.get("request_id", "")
    if key and not re.fullmatch(r"[a-f0-9]{32}", key):
        abort(400, "Reload the teaching workspace and try again.")
    with write(db):
        if not authenticated_user(db):
            abort(403)
        subject = db.execute("SELECT * FROM subjects WHERE id=? AND teacher_id=? AND archived=0",
                             (subject_id, session["uid"])).fetchone()
        if subject is None:
            abort(403)
        previous = db.execute("SELECT session_id FROM session_requests WHERE subject_id=? AND request_id=?",
                              (subject_id, key)).fetchone() if key else None
        if previous:
            sid = previous[0]
        else:
            running = db.execute("SELECT id FROM sessions WHERE subject_id=? AND active=1 ORDER BY id DESC",
                                 (subject_id,)).fetchone()
            if running:
                sid = running[0]
            else:
                n = now()
                sid = db.execute("INSERT INTO sessions(subject_id, date, start_time) VALUES (?,?,?)",
                                 (subject_id, n.date().isoformat(), n.strftime("%H:%M:%S"))).lastrowid
                attendance.snapshot_roster(db, sid, subject)
            if key:
                db.execute("INSERT INTO session_requests(subject_id, request_id, session_id) VALUES (?,?,?)",
                           (subject_id, key, sid))
    return redirect(url_for("session_page", session_id=sid))


def class_roster(db, session_id, *, marked_only=False):
    rows = db.execute("""
        SELECT r.roll_no, r.name, a.scan_time, a.status
        FROM session_roster r LEFT JOIN attendance a
        ON a.session_id=r.session_id AND a.student_id=r.student_id
        WHERE r.session_id=? AND (?=0 OR a.status IS NOT NULL)
    """, (session_id, marked_only)).fetchall()
    return sorted(rows, key=lambda row: roll_key(row["roll_no"]))


@app.route("/teacher/session/<int:session_id>")
@login_required("teacher")
def session_page(session_id):
    cls = own_class_or_abort(session_id)
    if cls["active"] and cls["lat"] is None and request.args.get("mode") != "manual":
        return redirect(url_for("session_location", session_id=session_id))
    roster = class_roster(get_db(), session_id)
    closed_date = (datetime.strptime(cls["closed_at"], FMT).replace(tzinfo=timezone.utc)
                   .astimezone(INSTITUTION_TZ).date().isoformat()) if cls["closed_at"] else None
    return render_template("session.html", cls=cls, refresh=TOKEN_REFRESH_SECONDS, roster=roster,
                           count=sum(row["status"] in attendance.PRESENT for row in roster),
                           status_labels=attendance.STATUS_LABELS, closed_date=closed_date)


@app.route("/teacher/session/<int:session_id>/location", methods=["GET", "POST"])
@login_required("teacher")
def session_location(session_id):
    """Save the teacher's current position as the centre of the classroom."""
    cls = own_class_or_abort(session_id)
    if not cls["active"]:
        abort(410, "This session has ended.")
    if cls["lat"] is not None:
        return redirect(url_for("session_page", session_id=session_id))
    if request.method == "POST":
        coords = parse_coords(request.form)
        if coords is None:
            flash("Your location was not received. Allow location access and try again.", "error")
        elif coords[2] > MAX_ACCURACY_M:
            flash(f"This device's location is too imprecise (about {coords[2]:.0f} m). "
                  "Switch on GPS, move near a window, or open this page on your phone.", "error")
        else:
            db = get_db()
            with write(db):
                updated = db.execute("""UPDATE sessions SET lat=?, lon=?, loc_accuracy=?
                                       WHERE id=? AND active=1 AND lat IS NULL""",
                                     (*coords, session_id)).rowcount
            if updated:
                flash("Classroom location saved.", "ok")
            return redirect(url_for("session_page", session_id=session_id))
    return render_template("set_location.html", cls=cls, radius=CLASSROOM_RADIUS_M,
                           max_accuracy=MAX_ACCURACY_M)


@app.get("/teacher/session/<int:session_id>/qr.png")
@login_required("teacher")
def session_qr(session_id):
    cls = own_class_or_abort(session_id)
    if not cls["active"] or cls["lat"] is None:
        abort(410, "There is no live classroom QR code.")
    db = get_db()
    token = request.args.get("token") or current_token(db, session_id)
    if not token or not db.execute("SELECT 1 FROM qr_tokens WHERE session_id=? AND token=? AND expires_at>?",
                                   (session_id, token, ts(utc_now()))).fetchone():
        abort(410, "This code has expired.")
    url = public_base() + url_for("mark", token=token)
    return Response(make_qr_png(url), mimetype="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/teacher/session/<int:session_id>/live")
@login_required("teacher")
def session_live(session_id):
    cls = own_class_or_abort(session_id)
    db = get_db()
    token = current_token(db, session_id) if cls["active"] and cls["lat"] is not None else None
    rows = [dict(row) for row in class_roster(db, session_id, marked_only=True)]
    return jsonify(active=bool(cls["active"]), url=public_base() + url_for("mark", token=token) if token else None,
                   qr=url_for("session_qr", session_id=session_id, token=token) if token else None,
                   count=sum(row["status"] in attendance.PRESENT for row in rows),
                   students=[dict(row, label=attendance.STATUS_LABELS.get(row["status"], row["status"]))
                             for row in rows])


@app.post("/teacher/session/<int:session_id>/end")
@login_required("teacher")
def end_session(session_id):
    db = get_db()
    action = request.form.get("action", "finish")
    if action not in {"finish", "cancel"}:
        abort(400, "Choose whether to finish or cancel the session.")
    cancel = action == "cancel"
    reason = request.form.get("reason", "").strip() if cancel else None
    if cancel and not 1 <= len(reason) <= 240:
        abort(400, "Enter a cancellation reason of up to 240 characters.")
    with write(db):
        if not authenticated_user(db):
            abort(403)
        own_class_or_abort(session_id)
        changed = db.execute("""UPDATE sessions SET active=0, end_time=?, closed_at=?, cancel_reason=?
                               WHERE id=? AND active=1""",
                             (now().strftime("%H:%M:%S"), ts(utc_now()), reason, session_id)).rowcount
        if changed and cancel:
            db.execute("""INSERT INTO audit_log(session_id, teacher_id, student_id, action, at, reason)
                          VALUES (?,?,0,'cancel_session',?,?)""",
                       (session_id, session["uid"], ts(now()), reason))
    if changed:
        flash("Session cancelled and excluded from reports." if cancel else
              "Session completed. Attendance is now reflected in reports.", "ok")
    return redirect(url_for("session_page", session_id=session_id))


@app.post("/teacher/session/<int:session_id>/manual")
@login_required("teacher")
def manual(session_id):
    db = get_db()
    roll, action = request.form.get("roll_no", "").strip(), request.form.get("action", "")
    reason = request.form.get("reason", "").strip()
    actions = {"add": "manual", "late": "late", "excused": "excused", "absent": "absent", "remove": None}
    if action not in actions or not 1 <= len(reason) <= 240:
        abort(400, "Choose a valid attendance status and enter a reason of up to 240 characters.")
    with write(db):
        if not authenticated_user(db):
            abort(403)
        cls = own_class_or_abort(session_id)
        if cls["cancel_reason"] is not None:
            abort(409, "A cancelled class cannot be edited.")
        stu = db.execute("""
            SELECT r.student_id, a.status FROM session_roster r LEFT JOIN attendance a
                ON a.session_id=r.session_id AND a.student_id=r.student_id
            WHERE r.session_id=? AND r.roll_no=?
        """, (session_id, roll)).fetchone()
        if stu is None:
            flash("That roll number is outside this session roster.", "error")
        else:
            before, after = stu["status"], actions[action]
            if before != after and not (action == "add" and before == "present"):
                stamp = ts(now())
                if after is None:
                    db.execute("DELETE FROM attendance WHERE session_id=? AND student_id=?",
                               (session_id, stu["student_id"]))
                else:
                    db.execute("""INSERT INTO attendance(session_id, student_id, scan_time, status)
                                  VALUES (?,?,?,?) ON CONFLICT(session_id, student_id) DO UPDATE SET
                                  scan_time=excluded.scan_time, status=excluded.status, distance_m=NULL""",
                               (session_id, stu["student_id"], stamp, after))
                db.execute("""INSERT INTO audit_log(session_id, teacher_id, student_id, action, at,
                              before_status, after_status, reason) VALUES (?,?,?,?,?,?,?,?)""",
                           (session_id, session["uid"], stu["student_id"], f"manual_{action}", stamp,
                            before, after, reason or None))
                flash(f"{roll}: attendance updated.", "ok")
            else:
                flash(f"{roll}: the requested mark is already in place.", "ok")
    return redirect(url_for("session_page", session_id=session_id,
                            mode="manual" if cls["active"] and cls["lat"] is None else None,
                            _anchor="correct"))


# ---------------------------------------------------------------- reports
def find_subject(db, subject_id):
    subject = db.execute(
        """SELECT sub.*, u.name AS teacher_name FROM subjects sub
           JOIN users u ON u.id = sub.teacher_id WHERE sub.id=?""", (subject_id,)).fetchone()
    if subject is None:
        abort(404)
    return subject


def report_dates():
    start, end = (request.args.get(field, "") for field in ("start", "end"))
    try:
        first = date.fromisoformat(start) if start else date.min
        last = date.fromisoformat(end) if end else date.max
        if first > last:
            raise ValueError
    except ValueError:
        abort(400, "Choose a valid date range, with the start date before or equal to the end date.")
    return first.isoformat(), last.isoformat()


def report_status(row):
    if row["percent"] is None:
        return "No eligible sessions"
    return f"Shortage (below {row['target']}%)" if row["shortage"] else "On target"


@app.route("/report/<int:subject_id>")
@login_required(("admin", "teacher"))
def report(subject_id):
    db = get_db()
    db.execute("BEGIN")
    subject = find_subject(db, subject_id)
    if session["role"] == "teacher" and subject["teacher_id"] != session["uid"]:
        abort(403)
    first, last = report_dates()
    total, rows = attendance.subject_report(db, subject, first, last)
    q = request.args.get("q", "").strip()[:80]
    risk = request.args.get("risk") == "1"
    rows = sorted((r for r in rows if (q.casefold() in r["name"].casefold() or
                   q.casefold() in r["roll_no"].casefold()) and (not risk or r["shortage"])),
                  key=lambda row: roll_key(row["roll_no"]))
    filters = {field: request.args[field] for field in ("start", "end", "risk")
               if request.args.get(field)}
    if q:
        filters["q"] = q
    fmt = request.args.get("format")
    if fmt:
        subtitle = (f"Semester {subject['semester']} | Teacher: {subject['teacher_name']} | "
                    f"Classes held: {total} | Target: {subject['target']}%")
        if request.args.get("view") == "log":
            log = db.execute(
                """SELECT s.id AS session_id, s.date, a.scan_time, r.roll_no, r.name, a.status
                   FROM sessions s JOIN session_roster r ON r.session_id=s.id
                   LEFT JOIN attendance a ON a.session_id=r.session_id AND a.student_id=r.student_id
                   WHERE s.subject_id=? AND s.active=0 AND s.cancel_reason IS NULL
                     AND s.date BETWEEN ? AND ?""", (subject_id, first, last)).fetchall()
            visible_rolls = {r["roll_no"] for r in rows}
            log = sorted((r for r in log if r["roll_no"] in visible_rolls),
                         key=lambda r: (r["session_id"], roll_key(r["roll_no"])))
            data = [[r["session_id"], r["date"], r["scan_time"][11:] if r["scan_time"] else "",
                     r["roll_no"], r["name"], attendance.STATUS_LABELS.get(r["status"], r["status"] or "Absent")]
                    for r in log]
            return send_export(fmt, f"{subject['name']}_attendance_log",
                               f"{subject['name']} - attendance log",
                               ["Session", "Date", "Time", "Roll no", "Name", "Status"], data, subtitle)
        data = [[r["roll_no"], r["name"], r["attended"], r["total"], r["percent"], report_status(r)]
                for r in rows]
        return send_export(fmt, f"{subject['name']}_attendance_report",
                           f"{subject['name']} - attendance report",
                           ["Roll no", "Name", "Attended", "Eligible classes", "Percent", "Status"],
                           data, subtitle)
    return render_template("report.html", subject=subject, total=total, rows=rows, filters=filters,
                           flagged=sum(r["shortage"] for r in rows))


@app.route("/export/students")
@login_required(("admin", "teacher"))
def export_students():
    teacher = session["uid"] if session["role"] == "teacher" else None
    rows = get_db().execute(
        """SELECT st.roll_no, u.name, st.course, st.semester
           FROM students st JOIN users u ON u.id=st.user_id
           WHERE u.archived=0 AND (? IS NULL OR EXISTS (
               SELECT 1 FROM subjects sub WHERE sub.teacher_id=? AND sub.archived=0
                   AND sub.semester=st.semester AND (sub.course IS NULL OR sub.course=st.course COLLATE NOCASE)
           ))""", (teacher, teacher)).fetchall()
    rows = sorted(rows, key=lambda r: roll_key(r["roll_no"]))
    data = [[r["roll_no"], r["name"], r["course"], r["semester"]] for r in rows]
    return send_export(request.args.get("format", "pdf"), "student_list", "Student list",
                       ["Roll no", "Name", "Course", "Semester"], data,
                       f"{len(data)} students")


# ---------------------------------------------------------------- student
def student_summary(db, user_id):
    stu = db.execute("SELECT * FROM students WHERE user_id=?", (user_id,)).fetchone()
    if stu is None:
        abort(404, "Student profile not found.")
    return stu, attendance.student_report(db, stu)


@app.route("/student")
@login_required("student")
def student_page():
    db = get_db()
    db.execute("BEGIN")
    stu, data = student_summary(db, session["uid"])
    history = db.execute("""
        SELECT sub.name, s.date, s.start_time, s.active, a.status
        FROM session_roster r JOIN sessions s ON s.id=r.session_id
        JOIN subjects sub ON sub.id=s.subject_id LEFT JOIN attendance a
            ON a.session_id=r.session_id AND a.student_id=r.student_id
        WHERE r.student_id=? AND s.cancel_reason IS NULL ORDER BY s.id DESC LIMIT 10
    """, (session["uid"],)).fetchall()
    counts = attendance.metrics(sum(d["attended"] for d in data), sum(d["total"] for d in data), 75)
    return render_template("student.html", stu=stu, data=data, history=history,
                           flagged=sum(d["shortage"] for d in data), counts=counts,
                           status_labels=attendance.STATUS_LABELS)


@app.route("/student/export")
@login_required("student")
def student_export():
    stu, data = student_summary(get_db(), session["uid"])
    rows = [[d["name"], d["attended"], d["total"], d["percent"], report_status(d)] for d in data]
    subtitle = f"Roll no {stu['roll_no']} | {stu['course']} | Semester {stu['semester']}"
    return send_export(request.args.get("format", "pdf"), f"{session['name']}_attendance",
                       f"{session['name']} - attendance record",
                       ["Subject", "Attended", "Eligible classes", "Percent", "Status"], rows, subtitle)


@app.route("/scan", methods=["GET", "POST"])
@login_required("student")
def scan():
    if request.method == "POST":
        value = request.form.get("link", "").strip()
        token = value
        if not QR_TOKEN.fullmatch(token) and 0 < len(value) <= 512:
            try:
                link = urlsplit(value)
                allowed_origins = {
                    (origin.scheme, origin.netloc)
                    for origin in (urlsplit(public_base()), urlsplit(request.host_url.rstrip("/")))
                    if origin.scheme and origin.netloc
                }
                if (link.scheme, link.netloc) in allowed_origins and link.path == url_for("mark"):
                    tokens = parse_qs(link.query, max_num_fields=8).get("token", [])
                    token = tokens[0] if len(tokens) == 1 else ""
            except ValueError:
                token = ""
        if QR_TOKEN.fullmatch(token):
            return redirect(url_for("mark", token=token))
        return render_template("scan.html", invalid_link=True), 400
    return render_template("scan.html")


def mark_attendance(db, user_id, token, device_id, coords):
    """Keep eligibility, phase, first-device binding and the mark in one transaction."""
    if not QR_TOKEN.fullmatch(token):
        return False, "Invalid QR code."
    with write(db):
        return check_in(db, user_id, token, device_id, coords)


def check_in(db, user_id, token, device_id, coords):
    row = db.execute(
        """SELECT t.expires_at, s.id AS session_id, s.active, s.lat, s.lon,
                  s.cancel_reason, sub.name AS subject_name
           FROM qr_tokens t JOIN sessions s ON s.id = t.session_id
                            JOIN subjects sub ON sub.id = s.subject_id
           WHERE t.token=?""", (token,)).fetchone()
    if row is None:
        return False, "Invalid QR code."
    student = db.execute("SELECT device_id FROM students WHERE user_id=?", (user_id,)).fetchone()
    if student is None or not authenticated_user(db):
        return False, "Sign in again before checking in."
    previous = db.execute("SELECT status FROM attendance WHERE session_id=? AND student_id=?",
                          (row["session_id"], user_id)).fetchone()
    if (previous and previous["status"] in attendance.PRESENT and row["cancel_reason"] is None
            and device_id and student["device_id"] == device_id):
        return True, f"Your attendance for {row['subject_name']} is already marked."
    if ts(utc_now()) >= row["expires_at"]:
        return False, "This QR code has expired. Scan the one currently on the screen."
    if not row["active"]:
        return False, "This class session has ended."
    if not db.execute("SELECT 1 FROM session_roster WHERE session_id=? AND student_id=?",
                      (row["session_id"], user_id)).fetchone():
        return False, f"You are not enrolled in {row['subject_name']}."
    if row["lat"] is None:
        return False, "The teacher has not set the classroom location yet. Try again in a moment."
    if coords is None:
        return False, ("Your location was not received. Allow location access for this site, "
                       "switch on your phone's location (GPS) and scan again.")
    lat, lon, accuracy = coords
    if accuracy > MAX_ACCURACY_M:
        return False, (f"Your phone's location is too imprecise (about {accuracy:.0f} m). Switch on "
                       "GPS / high-accuracy location, stand near a window or the door, and scan again.")
    distance = haversine_m(row["lat"], row["lon"], lat, lon)
    if distance > CLASSROOM_RADIUS_M:
        return False, (f"You are not in the classroom (about {distance:.0f} m from the teacher; "
                       f"the limit is {CLASSROOM_RADIUS_M:.0f} m).")
    if not device_id or not re.fullmatch(r"[a-f0-9]{32}", device_id):
        return False, "Please log out and log in again, then scan once more."
    if student["device_id"] and student["device_id"] != device_id:
        return False, ("This account is registered to a different device. "
                       "Ask the admin to reset your device.")
    if previous:
        if previous["status"] in attendance.PRESENT:
            return True, f"Your attendance for {row['subject_name']} is already marked."
        return False, "Your teacher has already recorded a status for this session."
    if not student["device_id"]:
        db.execute("UPDATE students SET device_id=? WHERE user_id=?", (device_id, user_id))
    db.execute("INSERT INTO attendance(session_id, student_id, scan_time, distance_m) VALUES (?,?,?,?)",
               (row["session_id"], user_id, ts(now()), round(distance, 1)))
    return True, f"Attendance marked for {row['subject_name']}."


@app.route("/mark", methods=["GET", "POST"])
@login_required("student")
def mark():
    if request.method == "GET":
        # The QR opens this page. It asks the phone for its location, then POSTs it back.
        return render_template("locate.html", token=request.args.get("token", ""),
                               max_accuracy=MAX_ACCURACY_M)
    ok, message = mark_attendance(get_db(), session["uid"], request.form.get("token", ""),
                                  request.cookies.get("did"), parse_coords(request.form))
    return render_template("mark.html", ok=ok, message=message), (200 if ok else 400)


@app.cli.command("backup")
@click.argument("destination", type=click.Path(dir_okay=False))
def backup_command(destination):
    """Create a consistent SQLite copy at a new path."""
    backup(DB_PATH, destination)
    click.echo("Backup complete. SQLite integrity check passed.")


@app.get("/healthz")
def health():
    get_db().execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return {"status": "ok"}


init_db()

def serve_local_https(hosts):
    from threading import Thread
    from werkzeug.serving import make_server

    cert_path, key_path = local_tls.ensure_local_cert(os.path.join(BASE_DIR, ".local_tls"), LAN_IP)
    servers = [make_server(host, PORT, app, threaded=True, ssl_context=(cert_path, key_path))
               for host in hosts]
    for host in hosts:
        print(f" * Running on https://{host}:{PORT}")
    threads = [Thread(target=server.serve_forever, daemon=True) for server in servers[1:]]
    for thread in threads:
        thread.start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    if PRODUCTION:
        proxy = parse_trusted_proxy(os.environ.get("TRUSTED_PROXY", "127.0.0.1"))
        serve(app, host=os.environ.get("BIND_HOST", "127.0.0.1"),
              port=PORT, trusted_proxy=proxy,
              trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"}, threads=8)
    elif LAN_HTTPS:
        hosts = ["127.0.0.1", LAN_IP] if LAN_IP else [os.environ.get("BIND_HOST", "127.0.0.1")]
        serve_local_https(hosts)
    elif LAN_IP:
        serve(app, listen=f"127.0.0.1:{PORT} {LAN_IP}:{PORT}", threads=8)
    else:
        app.run(host=os.environ.get("BIND_HOST", "127.0.0.1"),
                port=PORT, debug=os.environ.get("FLASK_DEBUG") == "1")
