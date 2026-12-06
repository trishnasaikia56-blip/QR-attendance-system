CREATE TABLE session_roster (
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(user_id),
    roll_no TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (session_id, student_id)
) WITHOUT ROWID;

-- Legacy enrollment ended at the semester level. Recover the current cohort plus
-- everyone who already has a mark, even if their enrollment changed.
INSERT INTO session_roster(session_id, student_id, roll_no, name)
SELECT s.id, st.user_id, st.roll_no, u.name
FROM sessions s JOIN subjects sub ON sub.id = s.subject_id
JOIN students st ON st.semester = sub.semester JOIN users u ON u.id = st.user_id
UNION
SELECT a.session_id, st.user_id, st.roll_no, u.name
FROM attendance a JOIN students st ON st.user_id = a.student_id
JOIN users u ON u.id = st.user_id;

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_access_hash ON users(access_hash);
CREATE INDEX idx_subjects_teacher ON subjects(teacher_id, archived);
CREATE INDEX idx_students_cohort ON students(semester, course);
CREATE INDEX idx_sessions_subject ON sessions(subject_id, active, date);
CREATE INDEX idx_sessions_date ON sessions(date, subject_id);
CREATE INDEX idx_session_roster_student ON session_roster(student_id, session_id);
CREATE INDEX idx_qr_tokens_session ON qr_tokens(session_id, id DESC);
CREATE INDEX idx_qr_tokens_expiration ON qr_tokens(expires_at);
CREATE INDEX idx_attendance_student ON attendance(student_id);

CREATE TRIGGER sessions_one_active_insert BEFORE INSERT ON sessions
WHEN NEW.active = 1 AND EXISTS (
    SELECT 1 FROM sessions WHERE subject_id = NEW.subject_id AND active = 1
)
BEGIN
    SELECT RAISE(ABORT, 'An active session already exists for this subject');
END;

CREATE TRIGGER attendance_enrollment_insert BEFORE INSERT ON attendance
WHEN NOT EXISTS (
    SELECT 1 FROM session_roster WHERE session_id = NEW.session_id AND student_id = NEW.student_id
)
BEGIN
    SELECT RAISE(ABORT, 'Student is outside the session roster');
END;

CREATE TRIGGER attendance_enrollment_update BEFORE UPDATE OF session_id, student_id ON attendance
WHEN NOT EXISTS (
    SELECT 1 FROM session_roster WHERE session_id = NEW.session_id AND student_id = NEW.student_id
)
BEGIN
    SELECT RAISE(ABORT, 'Student is outside the session roster');
END;

CREATE TRIGGER attendance_status_insert BEFORE INSERT ON attendance
WHEN NEW.status NOT IN ('present', 'manual', 'late', 'excused', 'absent')
BEGIN
    SELECT RAISE(ABORT, 'Unknown attendance status');
END;

CREATE TRIGGER attendance_status_update BEFORE UPDATE OF status ON attendance
WHEN NEW.status NOT IN ('present', 'manual', 'late', 'excused', 'absent')
BEGIN
    SELECT RAISE(ABORT, 'Unknown attendance status');
END;

CREATE TABLE login_limits (
    scope TEXT NOT NULL PRIMARY KEY,
    failures INTEGER NOT NULL,
    expires_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX idx_login_limits_expiration ON login_limits(expires_at);

CREATE TABLE auth_sessions (
    token_hash TEXT NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX idx_auth_sessions_expiration ON auth_sessions(expires_at);

CREATE TABLE session_requests (
    subject_id INTEGER NOT NULL REFERENCES subjects(id),
    request_id TEXT NOT NULL,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    PRIMARY KEY (subject_id, request_id)
) WITHOUT ROWID;

-- Ephemeral legacy QR timestamps used the server's local clock.
DELETE FROM qr_tokens;
