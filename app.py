"""QR Code Based Attendance System (Flask + SQLite).

Teacher starts a class -> screen shows a QR that changes every ~20 s ->
students scan it with their phone -> attendance is recorded after checks.
"""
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
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, make_response,
                   redirect, render_template, request, session, url_for)
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

import exports

try:
    import qrcode
except ImportError:  # app still runs; only the QR image endpoint needs it
    qrcode = None

# ----------------------------------------------------------------- config
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "attendance.db"))
SEED_FILE = os.environ.get("SEED_FILE", os.path.join(BASE_DIR, "seed_data.json"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", "")           # e.g. http://192.168.1.5:5000
# Classroom check: the student's phone must report a position close to the teacher's.
# A hall for about 70 students is roughly 12 m x 10 m (100-120 square metres), so the far
# corner is about 15-20 m from the teacher. 30 m leaves room for indoor GPS error.
CLASSROOM_RADIUS_M = float(os.environ.get("CLASSROOM_RADIUS_M", "100"))
MAX_ACCURACY_M = float(os.environ.get("MAX_ACCURACY_M", "150"))  # blurrier readings are refused
TOKEN_REFRESH_SECONDS = 20     # a new QR is issued after this long
TOKEN_LIFETIME_SECONDS = 60    # a scanned token is valid this long (phone needs time to find GPS)
SHORTAGE_PERCENT = 75
MAX_FAILED_LOGINS = 5          # admin password attempts before a short lock
MAX_FAILED_ID = 25             # wrong IDs allowed per network per LOCK_MINUTES
LOCK_MINUTES = 5
ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I to avoid mix-ups
ID_LENGTH = 12                 # shown as XXXX-XXXX-XXXX (about 60 bits of randomness)
SHEET_MINUTES = 30             # how long a freshly made ID sheet can be reopened
FMT = "%Y-%m-%d %H:%M:%S"

from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-before-deploying")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=1024 * 1024)


# --------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    with open(os.path.join(BASE_DIR, "schema.sql"), encoding="utf-8") as f:
        db.executescript(f.read())
    # upgrade databases created before ID login existed
    columns = [r[1] for r in db.execute("PRAGMA table_info(users)")]
    if "access_hash" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN access_hash TEXT")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_access_hash ON users(access_hash)")
    # upgrade databases created before the classroom-location check existed
    for table, column in (("sessions", "lat"), ("sessions", "lon"), ("sessions", "loc_accuracy"),
                          ("attendance", "distance_m")):
        if column not in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        seed(db)
    db.commit()
    db.close()


def seed(db):
    """First run: one admin, plus the class in seed_data.json (teachers, subjects
    and students with their already-hashed login IDs) when that file exists."""
    db.execute("INSERT INTO users(name, username, password_hash, role) VALUES (?,?,?,?)",
               ("Administrator", "admin", generate_password_hash("admin123"), "admin"))
    if not os.path.exists(SEED_FILE):
        return
    with open(SEED_FILE, encoding="utf-8") as f:
        data = json.load(f)
    course, semester = data["course"], data["semester"]
    for t in data["teachers"]:
        tid = insert_person(db, "teacher", t["name"], "tch_" + slugify(t["name"]), t["id_hash"])
        db.execute("INSERT INTO subjects(name, teacher_id, semester) VALUES (?,?,?)",
                   (t["subject"], tid, semester))
    for s in data["students"]:
        insert_person(db, "student", s["name"], "stu_" + slugify(s["roll_no"]), s["id_hash"],
                      s["roll_no"], course, semester)


# ---------------------------------------------------------------- helpers
def now():
    return datetime.now()


def ts(dt):
    return dt.strftime(FMT)


def public_base():
    return PUBLIC_URL.rstrip("/") or request.host_url.rstrip("/")


def safe_next(target):
    return target if target.startswith("/") and not target.startswith("//") else ""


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
    return 2 * 6371000.0 * math.asin(math.sqrt(a))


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
    db.execute("UPDATE users SET access_hash=? WHERE id=?", (digest, user_id))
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


def store_sheet(cards, title):
    n = now()
    for key in [k for k, v in _sheets.items() if v["expires"] < n]:
        _sheets.pop(key)
    token = secrets.token_urlsafe(16)
    _sheets[token] = {"expires": n + timedelta(minutes=SHEET_MINUTES), "cards": cards,
                      "title": title}
    return token


def get_sheet_or_abort(token):
    sheet = _sheets.get(token)
    if sheet is None or sheet["expires"] < now():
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
    return {"csrf_token": session["csrf"]}


@app.before_request
def csrf_protect():
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Form expired or invalid. Go back, refresh the page and try again.")


def login_required(roles=None):
    if isinstance(roles, str):
        roles = (roles,)

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if "uid" not in session:
                return redirect(url_for("login", next=request.full_path))
            if roles and session.get("role") not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return deco


@app.errorhandler(HTTPException)
def http_error(e):
    return render_template("error.html", code=e.code, name=e.name,
                           description=e.description), e.code


# ------------------------------------------------------------------ login
_failed = {}  # username -> {"count": int, "until": datetime | None}


def is_locked(username):
    rec = _failed.get(username)
    if not rec or not rec["until"]:
        return False
    if rec["until"] > now():
        return True
    _failed.pop(username, None)
    return False


def register_failure(key, limit=MAX_FAILED_LOGINS):
    n = now()
    rec = _failed.get(key)
    if rec is None or (rec["until"] is None and n - rec["first"] > timedelta(minutes=LOCK_MINUTES)):
        rec = _failed[key] = {"count": 0, "until": None, "first": n}
    rec["count"] += 1
    if rec["count"] >= limit:
        rec["until"] = n + timedelta(minutes=LOCK_MINUTES)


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
    session.clear()
    session.update(uid=user["id"], role=user["role"], name=user["name"])
    target = safe_next(request.args.get("next", "")) or url_for("home")
    resp = make_response(redirect(target))
    if not request.cookies.get("did"):  # device id used for anti-proxy binding
        resp.set_cookie("did", secrets.token_hex(16), max_age=60 * 60 * 24 * 365,
                        httponly=True, samesite="Lax")
    return resp


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        db = get_db()
        if request.form.get("mode") == "id":
            # Students and teachers: just their personal ID, no password.
            key = "ip:" + (request.remote_addr or "?")
            if is_locked(key):
                flash(f"Too many wrong IDs from this network. Try again in {LOCK_MINUTES} minutes.",
                      "error")
                return render_template("login.html")
            normalized = normalize_id(request.form.get("access_id", ""))
            user = None
            if len(normalized) == ID_LENGTH:
                user = db.execute(
                    "SELECT * FROM users WHERE role IN ('student','teacher') AND access_hash=?",
                    (hash_id(normalized),)).fetchone()
            if user:
                return begin_session(user)
            register_failure(key, MAX_FAILED_ID)
            flash("That ID was not recognised. Check it against your ID slip.", "error")
            return render_template("login.html")
        # Admin: username and password.
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        if is_locked(username):
            flash(f"Too many failed attempts. Try again after {LOCK_MINUTES} minutes.", "error")
            return render_template("login.html")
        user = db.execute("SELECT * FROM users WHERE lower(username)=? AND role='admin'",
                          (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            _failed.pop(username, None)
            return begin_session(user)
        register_failure(username)
        flash("Invalid admin username or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ admin
@app.route("/admin")
@login_required("admin")
def admin_page():
    db = get_db()
    users = db.execute("""SELECT u.id, u.name, u.username, u.role,
                                 st.roll_no, st.semester, st.device_id
                          FROM users u LEFT JOIN students st ON st.user_id = u.id
                          ORDER BY u.role, u.name""").fetchall()
    subjects = db.execute("""SELECT sub.id, sub.name, sub.semester, u.name AS teacher_name
                             FROM subjects sub JOIN users u ON u.id = sub.teacher_id
                             ORDER BY sub.semester, sub.name""").fetchall()
    teachers = [u for u in users if u["role"] == "teacher"]
    return render_template("admin.html", users=users, subjects=subjects, teachers=teachers)


def parse_class(form):
    course = form.get("course", "").strip() or "BCA"
    semester = int(form.get("semester", ""))
    if not 1 <= semester <= 8:
        raise ValueError("semester")
    return course[:30], semester


@app.post("/admin/add_teacher")
@login_required("admin")
def admin_add_teacher():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Enter the teacher's full name.", "error")
        return redirect(url_for("admin_page"))
    db = get_db()
    _, access_id = create_person(db, "teacher", name)
    db.commit()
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
        return redirect(url_for("admin_page"))
    db = get_db()
    try:
        _, access_id = create_person(db, "student", name, roll, course, semester)
    except ValueError:
        flash("That roll number already exists.", "error")
        return redirect(url_for("admin_page"))
    db.commit()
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
        return redirect(url_for("admin_page"))
    if upload is None or not upload.filename:
        flash("Choose a CSV file first.", "error")
        return redirect(url_for("admin_page"))
    try:
        text = upload.stream.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("The file must be a UTF-8 CSV (in Excel: Save As, CSV UTF-8).", "error")
        return redirect(url_for("admin_page"))
    reader = csv.DictReader(io.StringIO(text))
    fields = {(h or "").strip().lower(): h for h in (reader.fieldnames or [])}
    if "name" not in fields or "roll_no" not in fields:
        flash("The CSV needs two columns named: name, roll_no. Other columns are ignored.", "error")
        return redirect(url_for("admin_page"))
    db = get_db()
    cards, skipped = [], []
    for row in reader:
        name = (row.get(fields["name"]) or "").strip()
        roll = (row.get(fields["roll_no"]) or "").strip()
        if not name and not roll:
            continue                      # blank line
        if not name or not roll or len(name) > 80 or len(roll) > 20:
            skipped.append(roll or name)
            continue
        try:
            _, access_id = create_person(db, "student", name, roll, course, semester)
        except ValueError:
            skipped.append(roll)
            continue
        cards.append({"name": name, "label": f"Roll no {roll} - {course} Semester {semester}",
                      "access_id": access_id})
    db.commit()
    if not cards:
        flash("No new students were added. "
              + (f"Skipped (already exist or incomplete): {', '.join(skipped[:10])}" if skipped
                 else "The file had no student rows."), "error")
        return redirect(url_for("admin_page"))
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
    row = db.execute(
        """SELECT u.id, u.name, u.role, st.roll_no, st.course, st.semester
           FROM users u LEFT JOIN students st ON st.user_id = u.id
           WHERE u.id=? AND u.role IN ('student','teacher')""", (user_id,)).fetchone()
    if row is None:
        flash("That user cannot have an ID.", "error")
        return redirect(url_for("admin_page"))
    access_id = set_new_id(db, user_id)
    db.commit()
    token = store_sheet([card_for(row, access_id)], "New login ID")
    return redirect(url_for("admin_id_sheet", token=token))


@app.post("/admin/regen_all")
@login_required("admin")
def admin_regen_all():
    db = get_db()
    rows = db.execute(
        """SELECT u.id, u.name, u.role, st.roll_no, st.course, st.semester
           FROM users u JOIN students st ON st.user_id = u.id WHERE u.role='student'""").fetchall()
    rows = sorted(rows, key=lambda r: roll_key(r["roll_no"]))
    cards = [card_for(r, set_new_id(db, r["id"])) for r in rows]
    db.commit()
    if not cards:
        flash("There are no students yet.", "error")
        return redirect(url_for("admin_page"))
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
        data = exports.slips_pdf(cards, "QR Attendance - " + sheet["title"],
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
        user = db.execute("SELECT * FROM users WHERE id=?", (session["uid"],)).fetchone()
        current = request.form.get("current", "")
        new, again = request.form.get("new", ""), request.form.get("again", "")
        if not check_password_hash(user["password_hash"], current):
            flash("Your current password is wrong.", "error")
        elif len(new) < 8:
            flash("The new password must be at least 8 characters.", "error")
        elif new != again:
            flash("The two new passwords do not match.", "error")
        else:
            db.execute("UPDATE users SET password_hash=? WHERE id=?",
                       (generate_password_hash(new), user["id"]))
            db.commit()
            flash("Password changed.", "ok")
            return redirect(url_for("admin_page"))
    return render_template("password.html")


@app.post("/admin/add_subject")
@login_required("admin")
def admin_add_subject():
    f = request.form
    try:
        name, teacher_id, semester = f["name"].strip(), int(f["teacher_id"]), int(f["semester"])
        if not name:
            raise ValueError
    except (KeyError, ValueError):
        flash("Subject name, teacher and semester are required.", "error")
        return redirect(url_for("admin_page"))
    db = get_db()
    if not db.execute("SELECT 1 FROM users WHERE id=? AND role='teacher'", (teacher_id,)).fetchone():
        flash("Choose a valid teacher.", "error")
    else:
        db.execute("INSERT INTO subjects(name, teacher_id, semester) VALUES (?,?,?)",
                   (name, teacher_id, semester))
        db.commit()
        flash("Subject added.", "ok")
    return redirect(url_for("admin_page"))


@app.post("/admin/delete_user/<int:user_id>")
@login_required("admin")
def admin_delete_user(user_id):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if user is None or user["role"] == "admin":
        flash("That user cannot be deleted.", "error")
    elif db.execute("SELECT 1 FROM subjects WHERE teacher_id=?", (user_id,)).fetchone():
        flash("Reassign or delete this teacher's subjects first.", "error")
    else:
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        db.commit()
        flash("User deleted.", "ok")
    return redirect(url_for("admin_page"))


@app.post("/admin/delete_subject/<int:subject_id>")
@login_required("admin")
def admin_delete_subject(subject_id):
    db = get_db()
    db.execute("DELETE FROM subjects WHERE id=?", (subject_id,))
    db.commit()
    flash("Subject and its attendance records deleted.", "ok")
    return redirect(url_for("admin_page"))


@app.post("/admin/reset_device/<int:user_id>")
@login_required("admin")
def admin_reset_device(user_id):
    db = get_db()
    db.execute("UPDATE students SET device_id=NULL WHERE user_id=?", (user_id,))
    db.commit()
    flash("Device binding cleared. The student's next scan binds the new device.", "ok")
    return redirect(url_for("admin_page"))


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
    latest = db.execute("SELECT * FROM qr_tokens WHERE session_id=? ORDER BY id DESC LIMIT 1",
                        (session_id,)).fetchone()
    n = now()
    if latest and latest["created_at"] > ts(n - timedelta(seconds=TOKEN_REFRESH_SECONDS)):
        return latest["token"]
    token = secrets.token_urlsafe(16)
    db.execute("INSERT INTO qr_tokens(session_id, token, created_at, expires_at) VALUES (?,?,?,?)",
               (session_id, token, ts(n), ts(n + timedelta(seconds=TOKEN_LIFETIME_SECONDS))))
    db.commit()
    return token


def make_qr_png(url):
    buf = io.BytesIO()
    qrcode.make(url, box_size=10, border=2).save(buf, format="PNG")
    return buf.getvalue()


@app.route("/teacher")
@login_required("teacher")
def teacher_page():
    db = get_db()
    subjects = db.execute(
        """SELECT sub.*, (SELECT id FROM sessions WHERE subject_id = sub.id AND active = 1
                          ORDER BY id DESC LIMIT 1) AS active_id
           FROM subjects sub WHERE sub.teacher_id=? ORDER BY sub.name""",
        (session["uid"],)).fetchall()
    recent = db.execute(
        """SELECT s.id, s.date, s.start_time, s.active, sub.name AS subject_name,
                  (SELECT COUNT(*) FROM attendance a WHERE a.session_id = s.id) AS present
           FROM sessions s JOIN subjects sub ON sub.id = s.subject_id
           WHERE sub.teacher_id=? ORDER BY s.id DESC LIMIT 10""", (session["uid"],)).fetchall()
    return render_template("teacher.html", subjects=subjects, recent=recent)


@app.post("/teacher/start/<int:subject_id>")
@login_required("teacher")
def start_session(subject_id):
    db = get_db()
    subject = db.execute("SELECT * FROM subjects WHERE id=? AND teacher_id=?",
                         (subject_id, session["uid"])).fetchone()
    if subject is None:
        abort(403)
    running = db.execute("SELECT id FROM sessions WHERE subject_id=? AND active=1",
                         (subject_id,)).fetchone()
    if running:
        return redirect(url_for("session_page", session_id=running["id"]))
    n = now()
    cur = db.execute("INSERT INTO sessions(subject_id, date, start_time, active) VALUES (?,?,?,1)",
                     (subject_id, n.strftime("%Y-%m-%d"), n.strftime("%H:%M:%S")))
    db.commit()
    return redirect(url_for("session_page", session_id=cur.lastrowid))


@app.route("/teacher/session/<int:session_id>")
@login_required("teacher")
def session_page(session_id):
    cls = own_class_or_abort(session_id)
    if cls["active"] and cls["lat"] is None:
        # No QR until the classroom position is known: students are compared against it.
        return redirect(url_for("session_location", session_id=session_id))
    return render_template("session.html", cls=cls, refresh=TOKEN_REFRESH_SECONDS)


@app.route("/teacher/session/<int:session_id>/location", methods=["GET", "POST"])
@login_required("teacher")
def session_location(session_id):
    """Save the teacher's current position as the centre of the classroom."""
    cls = own_class_or_abort(session_id)
    if not cls["active"]:
        abort(410, "This session has ended.")
    if request.method == "POST":
        coords = parse_coords(request.form)
        if coords is None:
            flash("Your location was not received. Allow location access and try again.", "error")
        elif coords[2] > MAX_ACCURACY_M:
            flash(f"This device's location is too imprecise (about {coords[2]:.0f} m). "
                  "Switch on GPS, move near a window, or open this page on your phone.", "error")
        else:
            db = get_db()
            db.execute("UPDATE sessions SET lat=?, lon=?, loc_accuracy=? WHERE id=?",
                       (*coords, session_id))
            db.commit()
            flash("Classroom location saved.", "ok")
            return redirect(url_for("session_page", session_id=session_id))
    return render_template("set_location.html", cls=cls, radius=CLASSROOM_RADIUS_M,
                           max_accuracy=MAX_ACCURACY_M)


@app.get("/teacher/session/<int:session_id>/qr.png")
@login_required("teacher")
def session_qr(session_id):
    cls = own_class_or_abort(session_id)
    if not cls["active"]:
        abort(410, "This session has ended.")
    if qrcode is None:
        return Response("The 'qrcode' package is missing. Run: pip install \"qrcode[pil]\"",
                        status=503, mimetype="text/plain")
    token = current_token(get_db(), session_id)
    url = public_base() + url_for("mark", token=token)
    return Response(make_qr_png(url), mimetype="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/teacher/session/<int:session_id>/live")
@login_required("teacher")
def session_live(session_id):
    cls = own_class_or_abort(session_id)
    db = get_db()
    url = None
    if cls["active"]:
        url = public_base() + url_for("mark", token=current_token(db, session_id))
    rows = db.execute(
        """SELECT st.roll_no, u.name, a.scan_time, a.status
           FROM attendance a JOIN students st ON st.user_id = a.student_id
                             JOIN users u ON u.id = st.user_id
           WHERE a.session_id=? ORDER BY a.scan_time""", (session_id,)).fetchall()
    return jsonify(active=bool(cls["active"]), url=url, count=len(rows),
                   students=[dict(r) for r in rows])


@app.post("/teacher/session/<int:session_id>/end")
@login_required("teacher")
def end_session(session_id):
    own_class_or_abort(session_id)
    db = get_db()
    db.execute("UPDATE sessions SET active=0, end_time=? WHERE id=?",
               (now().strftime("%H:%M:%S"), session_id))
    db.commit()
    flash("Class ended. QR codes no longer work.", "ok")
    return redirect(url_for("session_page", session_id=session_id))


@app.post("/teacher/session/<int:session_id>/manual")
@login_required("teacher")
def manual(session_id):
    cls = own_class_or_abort(session_id)
    db = get_db()
    roll, action = request.form.get("roll_no", "").strip(), request.form.get("action", "")
    stu = db.execute("SELECT * FROM students WHERE roll_no=? AND semester=?",
                     (roll, cls["semester"])).fetchone()
    if stu is None or action not in ("add", "remove"):
        flash("No student with that roll number in this class.", "error")
    else:
        if action == "add":
            db.execute("""INSERT OR IGNORE INTO attendance(session_id, student_id, scan_time, status)
                          VALUES (?,?,?, 'manual')""", (session_id, stu["user_id"], ts(now())))
        else:
            db.execute("DELETE FROM attendance WHERE session_id=? AND student_id=?",
                       (session_id, stu["user_id"]))
        db.execute("""INSERT INTO audit_log(session_id, teacher_id, student_id, action, at)
                      VALUES (?,?,?,?,?)""",
                   (session_id, session["uid"], stu["user_id"], f"manual_{action}", ts(now())))
        db.commit()
        flash(f"{roll}: attendance {'added' if action == 'add' else 'removed'} (logged).", "ok")
    return redirect(url_for("session_page", session_id=session_id))


# ---------------------------------------------------------------- reports
def build_report(db, subject_id):
    subject = db.execute(
        """SELECT sub.*, u.name AS teacher_name FROM subjects sub
           JOIN users u ON u.id = sub.teacher_id WHERE sub.id=?""", (subject_id,)).fetchone()
    if subject is None:
        abort(404)
    total = db.execute("SELECT COUNT(*) FROM sessions WHERE subject_id=?",
                       (subject_id,)).fetchone()[0]
    rows = db.execute(
        """SELECT st.roll_no, u.name,
                  (SELECT COUNT(*) FROM attendance a JOIN sessions s ON s.id = a.session_id
                   WHERE s.subject_id=? AND a.student_id = st.user_id) AS attended
           FROM students st JOIN users u ON u.id = st.user_id
           WHERE st.semester=? ORDER BY st.roll_no""",
        (subject_id, subject["semester"])).fetchall()
    report = []
    for r in sorted(rows, key=lambda r: roll_key(r["roll_no"])):
        pct = round(100.0 * r["attended"] / total, 1) if total else 0.0
        report.append({"roll_no": r["roll_no"], "name": r["name"], "attended": r["attended"],
                       "total": total, "percent": pct,
                       "shortage": total > 0 and pct < SHORTAGE_PERCENT})
    return subject, total, report


@app.route("/report/<int:subject_id>")
@login_required(("admin", "teacher"))
def report(subject_id):
    db = get_db()
    subject, total, rows = build_report(db, subject_id)
    if session["role"] == "teacher" and subject["teacher_id"] != session["uid"]:
        abort(403)
    fmt = request.args.get("format")
    if fmt:
        subtitle = (f"Semester {subject['semester']} | Teacher: {subject['teacher_name']} | "
                    f"Classes held: {total}")
        if request.args.get("view") == "log":
            log = db.execute(
                """SELECT s.id AS session_id, s.date, a.scan_time, st.roll_no, u.name, a.status
                   FROM attendance a JOIN sessions s ON s.id = a.session_id
                                     JOIN students st ON st.user_id = a.student_id
                                     JOIN users u ON u.id = a.student_id
                   WHERE s.subject_id=?""", (subject_id,)).fetchall()
            log = sorted(log, key=lambda r: (r["session_id"], roll_key(r["roll_no"])))
            data = [[r["date"], r["scan_time"][11:], r["roll_no"], r["name"],
                     "Scanned" if r["status"] == "present" else "Added by teacher"] for r in log]
            return send_export(fmt, f"{subject['name']}_attendance_log",
                               f"{subject['name']} - attendance log",
                               ["Date", "Time", "Roll no", "Name", "Marked"], data, subtitle)
        data = [[r["roll_no"], r["name"], r["attended"], r["total"], r["percent"],
                 f"Shortage (below {SHORTAGE_PERCENT}%)" if r["shortage"] else "OK"]
                for r in rows]
        return send_export(fmt, f"{subject['name']}_attendance_report",
                           f"{subject['name']} - attendance report",
                           ["Roll no", "Name", "Attended", "Classes held", "Percent", "Status"],
                           data, subtitle)
    return render_template("report.html", subject=subject, total=total, rows=rows,
                           limit=SHORTAGE_PERCENT)


@app.route("/export/students")
@login_required(("admin", "teacher"))
def export_students():
    rows = get_db().execute(
        """SELECT st.roll_no, u.name, st.course, st.semester
           FROM students st JOIN users u ON u.id = st.user_id""").fetchall()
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
    rows = db.execute(
        """SELECT sub.name,
                  (SELECT COUNT(*) FROM sessions s WHERE s.subject_id = sub.id) AS total,
                  (SELECT COUNT(*) FROM attendance a JOIN sessions s ON s.id = a.session_id
                   WHERE s.subject_id = sub.id AND a.student_id=?) AS attended
           FROM subjects sub WHERE sub.semester=? ORDER BY sub.name""",
        (user_id, stu["semester"])).fetchall()
    data = []
    for r in rows:
        pct = round(100.0 * r["attended"] / r["total"], 1) if r["total"] else 0.0
        data.append({"name": r["name"], "attended": r["attended"], "total": r["total"],
                     "percent": pct, "shortage": r["total"] > 0 and pct < SHORTAGE_PERCENT})
    return stu, data


@app.route("/student")
@login_required("student")
def student_page():
    stu, data = student_summary(get_db(), session["uid"])
    return render_template("student.html", stu=stu, data=data, limit=SHORTAGE_PERCENT)


@app.route("/student/export")
@login_required("student")
def student_export():
    stu, data = student_summary(get_db(), session["uid"])
    rows = [[d["name"], d["attended"], d["total"], d["percent"],
             f"Below {SHORTAGE_PERCENT}%" if d["shortage"] else "OK"] for d in data]
    subtitle = f"Roll no {stu['roll_no']} | {stu['course']} | Semester {stu['semester']}"
    return send_export(request.args.get("format", "pdf"), f"{session['name']}_attendance",
                       f"{session['name']} - attendance record",
                       ["Subject", "Attended", "Classes held", "Percent", "Status"], rows, subtitle)


@app.route("/scan")
@login_required("student")
def scan():
    return render_template("scan.html")


def mark_attendance(db, user_id, token, device_id, coords):
    """Run every check in order. coords is (lat, lon, accuracy_m) or None.
    Returns (ok, message)."""
    row = db.execute(
        """SELECT t.expires_at, s.id AS session_id, s.active, s.lat, s.lon,
                  sub.name AS subject_name, sub.semester
           FROM qr_tokens t JOIN sessions s ON s.id = t.session_id
                            JOIN subjects sub ON sub.id = s.subject_id
           WHERE t.token=?""", (token,)).fetchone()
    if row is None:
        return False, "Invalid QR code."
    if ts(now()) > row["expires_at"]:
        return False, "This QR code has expired. Scan the one currently on the screen."
    if not row["active"]:
        return False, "This class session has ended."
    stu = db.execute("SELECT * FROM students WHERE user_id=?", (user_id,)).fetchone()
    if stu is None:
        return False, "Student profile not found."
    if stu["semester"] != row["semester"]:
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
    if not device_id:
        return False, "Please log out and log in again, then scan once more."
    if stu["device_id"] and stu["device_id"] != device_id:
        return False, ("This account is registered to a different device. "
                       "Ask the admin to reset your device.")
    try:
        if not stu["device_id"]:
            db.execute("UPDATE students SET device_id=? WHERE user_id=?", (device_id, user_id))
        db.execute("INSERT INTO attendance(session_id, student_id, scan_time, distance_m) "
                   "VALUES (?,?,?,?)", (row["session_id"], user_id, ts(now()), round(distance, 1)))
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return False, f"Your attendance for {row['subject_name']} is already marked."
    return True, f"Attendance marked for {row['subject_name']}."


@app.route("/mark", methods=["GET", "POST"])
@login_required("student")
def mark():
    if request.method == "GET":
        # The QR opens this page. It asks the phone for its location, then POSTs it back.
        return render_template("locate.html", token=request.args.get("token", ""))
    ok, message = mark_attendance(get_db(), session["uid"], request.form.get("token", ""),
                                  request.cookies.get("did"), parse_coords(request.form))
    return render_template("mark.html", ok=ok, message=message), (200 if ok else 400)


init_db()

if __name__ == "__main__":
    # host 0.0.0.0 lets other devices reach the app (phones need an https address for location, see README)
    app.run(host="0.0.0.0", port=5000, debug=os.environ.get("FLASK_DEBUG") == "1")
