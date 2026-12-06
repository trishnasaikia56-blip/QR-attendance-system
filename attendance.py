"""Roster snapshots and shared attendance calculations."""

from datetime import timedelta


STATUS_LABELS = {"present": "Scanned", "manual": "Added by teacher", "late": "Late",
                 "excused": "Excused", "absent": "Absent"}
PRESENT = ("present", "manual", "late")

# All reporting surfaces share these two counts. An unmarked roster member is
# absent when the class closes. Excused marks are exempt from the denominator.
COUNTS = """
    COUNT(CASE WHEN a.status IN ('present', 'manual', 'late') THEN 1 END) AS attended,
    COUNT(CASE WHEN r.student_id IS NOT NULL AND a.status IS NOT 'excused' THEN 1 END) AS total
"""


def snapshot_roster(db, session_id, subject):
    db.execute("""
        INSERT INTO session_roster(session_id, student_id, roll_no, name)
        SELECT ?, st.user_id, st.roll_no, u.name
        FROM students st JOIN users u ON u.id=st.user_id
        WHERE u.archived=0 AND st.semester=? AND (? IS NULL OR st.course=? COLLATE NOCASE)
    """, (session_id, subject["semester"], subject["course"], subject["course"]))


def metrics(attended, total, target):
    shortage = bool(total and attended * 100 < target * total)
    needed = None
    if shortage and target < 100:
        deficit = target * total - 100 * attended
        gain = 100 - target
        needed = (deficit + gain - 1) // gain
    return {"attended": attended, "total": total, "target": target,
            "percent": round(attended * 100 / total, 1) if total else None,
            "shortage": shortage, "needed": needed}


def subject_report(db, subject, start, end):
    args = {"sid": subject["id"], "semester": subject["semester"], "course": subject["course"],
            "archived": subject["archived"], "start": start, "end": end}
    records = db.execute(f"""
        WITH held AS (
            SELECT id FROM sessions WHERE subject_id=:sid AND active=0 AND cancel_reason IS NULL
                AND date BETWEEN :start AND :end
        ),
        totals AS (
            SELECT r.student_id, {COUNTS}
            FROM held JOIN session_roster r ON r.session_id=held.id
            LEFT JOIN attendance a ON a.session_id=r.session_id AND a.student_id=r.student_id
            GROUP BY r.student_id
        ),
        members AS (
            SELECT student_id FROM totals
            UNION
            SELECT st.user_id FROM students st JOIN users u ON u.id=st.user_id
            WHERE :archived=0 AND u.archived=0 AND st.semester=:semester
                AND (:course IS NULL OR st.course=:course COLLATE NOCASE)
        )
        SELECT st.roll_no, u.name, COALESCE(t.attended, 0) AS attended, COALESCE(t.total, 0) AS total
        FROM members m JOIN students st ON st.user_id=m.student_id JOIN users u ON u.id=m.student_id
        LEFT JOIN totals t ON t.student_id=m.student_id
    """, args).fetchall()
    held = db.execute("""
        SELECT COUNT(*) FROM sessions WHERE subject_id=? AND active=0 AND cancel_reason IS NULL
            AND date BETWEEN ? AND ?
    """, (subject["id"], start, end)).fetchone()[0]
    return held, [dict(roll_no=r["roll_no"], name=r["name"],
                       **metrics(r["attended"], r["total"], subject["target"])) for r in records]


def student_report(db, student):
    rows = db.execute(f"""
        WITH totals AS (
            SELECT s.subject_id, {COUNTS}
            FROM session_roster r JOIN sessions s ON s.id=r.session_id
            LEFT JOIN attendance a ON a.session_id=r.session_id AND a.student_id=r.student_id
            WHERE r.student_id=? AND s.active=0 AND s.cancel_reason IS NULL
            GROUP BY s.subject_id
        )
        SELECT sub.name, sub.target, COALESCE(t.attended, 0) AS attended, COALESCE(t.total, 0) AS total
        FROM subjects sub LEFT JOIN totals t ON t.subject_id=sub.id
        WHERE t.subject_id IS NOT NULL OR (
            sub.archived=0 AND sub.semester=? AND (sub.course IS NULL OR sub.course=? COLLATE NOCASE)
        ) ORDER BY sub.name
    """, (student["user_id"], student["semester"], student["course"])).fetchall()
    return [dict(name=r["name"], **metrics(r["attended"], r["total"], r["target"])) for r in rows]


def trend(db, today, teacher_id=None):
    days = [today - timedelta(days=n) for n in reversed(range(14))]
    records = db.execute(f"""
        SELECT s.date, COUNT(DISTINCT s.id) AS classes, {COUNTS}
        FROM sessions s JOIN subjects sub ON sub.id=s.subject_id
        LEFT JOIN session_roster r ON r.session_id=s.id
        LEFT JOIN attendance a ON a.session_id=r.session_id AND a.student_id=r.student_id
        WHERE s.date BETWEEN ? AND ? AND s.active=0 AND s.cancel_reason IS NULL
            AND (? IS NULL OR sub.teacher_id=?)
        GROUP BY s.date
    """, (days[0].isoformat(), days[-1].isoformat(), teacher_id, teacher_id)).fetchall()
    by_date = {r["date"]: r for r in records}
    series = []
    for day in days:
        row = by_date.get(day.isoformat())
        counts = metrics(row["attended"], row["total"], 75) if row else metrics(0, 0, 75)
        series.append(dict(date=day, classes=row["classes"] if row else 0, **counts))
    return series, metrics(sum(d["attended"] for d in series), sum(d["total"] for d in series), 75)
