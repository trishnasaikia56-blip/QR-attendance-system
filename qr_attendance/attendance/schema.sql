-- QR Code Based Attendance System: database schema (SQLite)

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,                  -- only the admin has a usable password
    role          TEXT NOT NULL CHECK (role IN ('admin', 'teacher', 'student')),
    access_hash   TEXT                            -- hash of a teacher's/student's login ID
);

CREATE TABLE IF NOT EXISTS students (
    user_id   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    roll_no   TEXT NOT NULL UNIQUE,
    course    TEXT NOT NULL,
    semester  INTEGER NOT NULL,
    device_id TEXT                      -- bound on first successful scan
);

CREATE TABLE IF NOT EXISTS subjects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    teacher_id INTEGER NOT NULL REFERENCES users(id),
    semester   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    date       TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time   TEXT,
    active     INTEGER NOT NULL DEFAULT 1,
    lat          REAL,                  -- classroom position, set by the teacher when class starts
    lon          REAL,
    loc_accuracy REAL
);

CREATE TABLE IF NOT EXISTS qr_tokens (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    token      TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attendance (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(user_id) ON DELETE CASCADE,
    scan_time  TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'present',   -- 'present' (scanned) or 'manual'
    distance_m REAL,                              -- how far the student was from the teacher
    UNIQUE (session_id, student_id)               -- nobody can be marked twice
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    teacher_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    action     TEXT NOT NULL,                     -- 'manual_add' or 'manual_remove'
    at         TEXT NOT NULL
);
