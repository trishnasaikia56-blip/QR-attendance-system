"""Automated tests for the QR attendance app. Run:  python test_app.py"""
import io
import json
import math
import os
import re
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

# Use a throwaway database and no seed file so tests never touch real data.
_tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["SEED_FILE"] = os.path.join(_tmp, "no_seed.json")

try:
    import qrcode  # noqa: F401
    HAVE_QR = True
except ImportError:
    HAVE_QR = False

import app as A  # noqa: E402
import exports  # noqa: E402

# The classroom centre used by the tests (somewhere in Guwahati) and a helper that moves a point
# a number of metres east / north of it.
HALL = (26.1445, 91.7362)


def spot(east=0.0, north=0.0):
    lat = HALL[0] + north / 111320.0
    lon = HALL[1] + east / (111320.0 * math.cos(math.radians(HALL[0])))
    return lat, lon


ID_PATTERN = re.compile(r'class="sid">([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})<')


def csrf_of(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s["csrf"]


def login_id(client, access_id, query=""):
    token = csrf_of(client)
    return client.post("/login" + query,
                       data={"mode": "id", "access_id": access_id, "csrf": token})


def login_admin(client, user="admin", password="admin123", query=""):
    token = csrf_of(client)
    return client.post("/login" + query, data={"mode": "admin", "username": user,
                                               "password": password, "csrf": token})


def post(client, url, **data):
    # A browser always renders a page (which creates the CSRF token) before submitting a form.
    client.get("/", follow_redirects=True)
    with client.session_transaction() as s:
        data["csrf"] = s.get("csrf", "")
    return client.post(url, data=data)


class FlowTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(A.DB_PATH):
            os.remove(A.DB_PATH)
        A.init_db()
        A._failed.clear()
        A._sheets.clear()
        A.app.config["TESTING"] = True
        with A.app.app_context():
            db = A.get_db()
            t1, self.teacher_id = A.create_person(db, "teacher", "Pranjal Bora")
            t2, self.teacher2_id = A.create_person(db, "teacher", "Ujjal Saikia")
            db.execute("INSERT INTO subjects(name, teacher_id, semester) VALUES (?,?,2)",
                       ("Introduction to Computer Graphics", t1))
            db.execute("INSERT INTO subjects(name, teacher_id, semester) VALUES (?,?,2)",
                       ("Operations Research", t2))
            self.ids = {}
            for i in range(1, 6):
                _, aid = A.create_person(db, "student", f"Student {i}", f"BCA50{i}", "BCA", 2)
                self.ids[f"BCA50{i}"] = aid
            db.commit()
        self.teacher = A.app.test_client()
        login_id(self.teacher, self.teacher_id)
        self.s1 = A.app.test_client()
        login_id(self.s1, self.ids["BCA501"])

    # ---------------------------------------------------------- helpers
    def admin(self):
        c = A.app.test_client()
        login_admin(c)
        return c

    def start_class(self, client=None, subject=1, locate=True):
        """Start a class. By default the teacher also saves the classroom position."""
        client = client or self.teacher
        r = post(client, f"/teacher/start/{subject}")
        self.assertEqual(r.status_code, 302)
        sid = int(re.search(r"/session/(\d+)", r.headers["Location"]).group(1))
        if locate:
            lat, lon = spot()
            r = post(client, f"/teacher/session/{sid}/location", lat=lat, lon=lon, accuracy=8)
            self.assertEqual(r.status_code, 302)
        return sid

    def scan(self, client, token, east=0.0, north=0.0, accuracy=8, **override):
        """What the phone does after the QR opens the page: POST its position to /mark."""
        lat, lon = spot(east, north)
        data = {"token": token, "lat": lat, "lon": lon, "accuracy": accuracy}
        data.update(override)
        return post(client, "/mark", **data)

    def marked(self, sid):
        with A.app.app_context():
            return A.get_db().execute("SELECT COUNT(*) FROM attendance WHERE session_id=?",
                                      (sid,)).fetchone()[0]

    def token_for(self, sid):
        with A.app.app_context():
            return A.current_token(A.get_db(), sid)

    def end_class(self, sid):
        post(self.teacher, f"/teacher/session/{sid}/end")

    def sheet_ids(self, response):
        """Follow a redirect to an ID sheet and return the page text and the IDs on it."""
        self.assertEqual(response.status_code, 302)
        page = self.admin_client.get(response.headers["Location"]).get_data(as_text=True)
        return page, ID_PATTERN.findall(page)

    def dump_db_text(self):
        with A.app.app_context():
            db = A.get_db()
            out = []
            for table in ("users", "students", "subjects", "sessions", "attendance", "audit_log"):
                for row in db.execute(f"SELECT * FROM {table}"):
                    out.append(" ".join(str(v) for v in tuple(row)))
        return "\n".join(out)

    # ----------------------------------------------------------- login
    def test_id_login_and_roles(self):
        self.assertEqual(self.s1.get("/student").status_code, 200)
        self.assertEqual(self.teacher.get("/teacher").status_code, 200)
        self.assertEqual(self.s1.get("/admin").status_code, 403)
        self.assertEqual(self.s1.get("/teacher").status_code, 403)
        self.assertEqual(self.teacher.get("/admin").status_code, 403)
        self.assertEqual(A.app.test_client().get("/student").status_code, 302)

    def test_id_is_forgiving_about_case_spaces_and_hyphens(self):
        aid = self.ids["BCA502"]
        for variant in (aid.lower(), aid.replace("-", " "), aid.replace("-", ""),
                        "  " + aid + "  "):
            c = A.app.test_client()
            r = login_id(c, variant)
            self.assertEqual(r.status_code, 302, variant)
            self.assertEqual(c.get("/student").status_code, 200, variant)

    def test_wrong_id_rejected(self):
        c = A.app.test_client()
        r = login_id(c, "AAAA-BBBB-CCCC")
        self.assertIn(b"not recognised", r.data)
        self.assertEqual(c.get("/student").status_code, 302)
        self.assertIn(b"not recognised", login_id(c, "short").data)

    def test_wrong_id_throttle(self):
        c = A.app.test_client()
        for _ in range(A.MAX_FAILED_ID):
            login_id(c, "AAAA-BBBB-CCCC")
        r = login_id(c, self.ids["BCA501"])  # even the right ID is refused while locked
        self.assertIn(b"Too many wrong IDs", r.data)

    def test_students_cannot_use_the_admin_password_form(self):
        c = A.app.test_client()
        for pw in ("", "x", "student123", "!"):
            r = login_admin(c, "stu_bca501", pw)
            self.assertIn(b"Invalid admin", r.data)
        self.assertEqual(c.get("/student").status_code, 302)

    def test_admin_login_and_lockout(self):
        self.assertEqual(self.admin().get("/admin").status_code, 200)
        c = A.app.test_client()
        for _ in range(A.MAX_FAILED_LOGINS):
            login_admin(c, "admin", "wrong")
        self.assertIn(b"Too many failed attempts", login_admin(c, "admin", "admin123").data)

    def test_ids_are_not_stored_readable(self):
        text = self.dump_db_text().upper()
        for aid in list(self.ids.values()) + [self.teacher_id]:
            self.assertNotIn(aid, text)
            self.assertNotIn(aid.replace("-", ""), text)

    def test_csrf_required(self):
        self.assertEqual(self.teacher.post("/teacher/start/1", data={}).status_code, 400)

    def test_open_redirect_blocked(self):
        c = A.app.test_client()
        r = login_id(c, self.ids["BCA501"], "?next=//evil.com")
        self.assertNotIn("evil.com", r.headers["Location"])
        r = login_admin(A.app.test_client(), query="?next=//evil.com")
        self.assertNotIn("evil.com", r.headers["Location"])

    def test_scanning_while_logged_out_returns_to_the_scan_after_login(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        phone = A.app.test_client()
        r = phone.get(f"/mark?token={tok}")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login?next=", r.headers["Location"])
        r = login_id(phone, self.ids["BCA504"], "?next=" + f"/mark?token={tok}")
        self.assertIn("/mark?token=", r.headers["Location"])
        page = phone.get(r.headers["Location"])  # the page that asks the phone for its location
        self.assertEqual(page.status_code, 200)
        self.assertIn(tok.encode(), page.data)
        self.assertEqual(self.marked(sid), 0)    # opening the link alone never marks anyone
        self.assertIn(b"Attendance marked", self.scan(phone, tok).data)

    # ------------------------------------------------------ scanning
    def test_scan_marks_once(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        r = self.scan(self.s1, tok)
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Attendance marked", r.data)
        r = self.scan(self.s1, tok)
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"already marked", r.data)

    def test_invalid_token(self):
        self.start_class()
        r = self.scan(self.s1, "bogus")
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"Invalid QR", r.data)

    def test_expired_token(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        with A.app.app_context():
            db = A.get_db()
            db.execute("UPDATE qr_tokens SET expires_at='2000-01-01 00:00:00'")
            db.commit()
        self.assertIn(b"expired", self.scan(self.s1, tok).data)

    def test_token_rotates(self):
        sid = self.start_class()
        t1 = self.token_for(sid)
        with A.app.app_context():
            db = A.get_db()
            db.execute("UPDATE qr_tokens SET created_at='2000-01-01 00:00:00'")
            db.commit()
        self.assertNotEqual(t1, self.token_for(sid))

    def test_ended_session_rejects(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        self.end_class(sid)
        self.assertIn(b"has ended", self.scan(self.s1, tok).data)

    def test_device_binding(self):
        sid = self.start_class()
        self.scan(self.s1, self.token_for(sid))  # binds this phone to the student
        other = A.app.test_client()
        login_id(other, self.ids["BCA501"])  # same ID typed on a different phone
        self.end_class(sid)
        sid2 = self.start_class()
        r = self.scan(other, self.token_for(sid2))
        self.assertIn(b"different device", r.data)

    def test_wrong_semester_student(self):
        with A.app.app_context():
            db = A.get_db()
            db.execute("UPDATE students SET semester=3 WHERE roll_no='BCA502'")
            db.commit()
        c = A.app.test_client()
        login_id(c, self.ids["BCA502"])
        sid = self.start_class()
        self.assertIn(b"not enrolled", self.scan(c, self.token_for(sid)).data)

    def test_teacher_cannot_open_others_session(self):
        sid = self.start_class()
        t2 = A.app.test_client()
        login_id(t2, self.teacher2_id)
        self.assertEqual(t2.get(f"/teacher/session/{sid}").status_code, 403)
        self.assertEqual(t2.get(f"/teacher/session/{sid}/live").status_code, 403)

    def test_live_and_manual_audit(self):
        sid = self.start_class()
        self.scan(self.s1, self.token_for(sid))
        live = self.teacher.get(f"/teacher/session/{sid}/live").get_json()
        self.assertEqual(live["count"], 1)
        post(self.teacher, f"/teacher/session/{sid}/manual", roll_no="BCA503", action="add")
        self.assertEqual(self.teacher.get(f"/teacher/session/{sid}/live").get_json()["count"], 2)
        post(self.teacher, f"/teacher/session/{sid}/manual", roll_no="BCA503", action="remove")
        with A.app.app_context():
            n = A.get_db().execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        self.assertEqual(n, 2)

    # ------------------------------------------------ classroom location
    def test_opening_the_link_does_not_mark_attendance(self):
        sid = self.start_class()
        page = self.s1.get(f"/mark?token={self.token_for(sid)}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'name="lat"', page.data)
        self.assertEqual(self.marked(sid), 0)

    def test_everyone_in_a_70_seat_hall_is_accepted(self):
        """About 12 m x 10 m: even the far corner, with the teacher in the opposite corner, is
        about 16 m away. Check the corners and the middle of the hall."""
        sid = self.start_class()
        tok = self.token_for(sid)
        for i, (east, north) in enumerate([(12, 10), (-12, 10), (12, -10), (-12, -10), (0, 0)]):
            c = A.app.test_client()
            login_id(c, self.ids[f"BCA50{i + 1}"])
            r = self.scan(c, tok, east, north, accuracy=15)
            self.assertEqual(r.status_code, 200, (east, north))
            self.assertIn(b"Attendance marked", r.data)
        self.assertEqual(self.marked(sid), 5)

    def test_limit_is_the_configured_radius(self):
        self.assertEqual(A.CLASSROOM_RADIUS_M, 30.0)
        sid = self.start_class()
        tok = self.token_for(sid)
        r = self.scan(self.s1, tok, east=A.CLASSROOM_RADIUS_M + 10)
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"not in the classroom", r.data)
        self.assertEqual(self.marked(sid), 0)
        self.assertEqual(self.scan(self.s1, tok, east=A.CLASSROOM_RADIUS_M - 5).status_code, 200)

    def test_student_far_away_is_rejected(self):
        """A friend sends a photo of the QR to someone at home or on another floor/building."""
        sid = self.start_class()
        r = self.scan(self.s1, self.token_for(sid), east=500, north=300)
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"not in the classroom", r.data)
        self.assertEqual(self.marked(sid), 0)

    def test_blurry_location_is_rejected(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        r = self.scan(self.s1, tok, accuracy=A.MAX_ACCURACY_M + 60)
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"too imprecise", r.data)
        self.assertEqual(self.marked(sid), 0)

    def test_missing_or_fake_location_is_rejected(self):
        sid = self.start_class()
        tok = self.token_for(sid)
        for bad in ({"lat": ""}, {"lon": "abc"}, {"accuracy": "nan"}, {"lat": "999"},
                    {"lon": "inf"}, {"accuracy": "-5"}):
            r = self.scan(self.s1, tok, **bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn(b"location was not received", r.data, bad)
        r = post(self.s1, "/mark", token=tok)          # no location fields at all
        self.assertIn(b"location was not received", r.data)
        self.assertEqual(self.marked(sid), 0)

    def test_distance_is_saved_but_not_the_student_position(self):
        sid = self.start_class()
        self.scan(self.s1, self.token_for(sid), east=12, north=5)
        with A.app.app_context():
            dist = A.get_db().execute("SELECT distance_m FROM attendance").fetchone()[0]
        self.assertAlmostEqual(dist, 13.0, delta=0.5)
        dump = self.dump_db_text()
        for value in spot(12, 5):                     # the student's own coordinates
            self.assertNotIn(str(value), dump)

    def test_teacher_must_set_the_classroom_location_first(self):
        sid = self.start_class(locate=False)
        r = self.teacher.get(f"/teacher/session/{sid}")
        self.assertEqual(r.status_code, 302)
        self.assertIn(f"/teacher/session/{sid}/location", r.headers["Location"])
        page = self.teacher.get(f"/teacher/session/{sid}/location")
        self.assertEqual(page.status_code, 200)
        r = self.scan(self.s1, self.token_for(sid))
        self.assertEqual(r.status_code, 400)
        self.assertIn(b"not set the classroom location", r.data)
        lat, lon = spot()
        post(self.teacher, f"/teacher/session/{sid}/location", lat=lat, lon=lon, accuracy=10)
        self.assertEqual(self.teacher.get(f"/teacher/session/{sid}").status_code, 200)
        self.assertEqual(self.scan(self.s1, self.token_for(sid)).status_code, 200)

    def test_teacher_location_must_be_precise_and_real(self):
        sid = self.start_class(locate=False)
        lat, lon = spot()
        post(self.teacher, f"/teacher/session/{sid}/location", lat=lat, lon=lon, accuracy=900)
        post(self.teacher, f"/teacher/session/{sid}/location", lat="abc", lon=lon, accuracy=5)
        post(self.teacher, f"/teacher/session/{sid}/location", lat=95, lon=lon, accuracy=5)
        with A.app.app_context():
            row = A.get_db().execute("SELECT lat FROM sessions WHERE id=?", (sid,)).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(self.teacher.get(f"/teacher/session/{sid}").status_code, 302)

    def test_location_page_permissions(self):
        sid = self.start_class(locate=False)
        t2 = A.app.test_client()
        login_id(t2, self.teacher2_id)
        self.assertEqual(t2.get(f"/teacher/session/{sid}/location").status_code, 403)
        lat, lon = spot()
        self.assertEqual(post(t2, f"/teacher/session/{sid}/location", lat=lat, lon=lon,
                              accuracy=5).status_code, 403)
        self.assertEqual(self.s1.get(f"/teacher/session/{sid}/location").status_code, 403)
        self.end_class(sid)
        self.assertEqual(self.teacher.get(f"/teacher/session/{sid}/location").status_code, 410)

    def test_distance_helper(self):
        self.assertAlmostEqual(A.haversine_m(26.0, 91.0, 26.001, 91.0), 111.2, delta=0.5)
        self.assertAlmostEqual(A.haversine_m(26.0, 91.0, 26.0, 91.0), 0.0)
        self.assertAlmostEqual(A.haversine_m(*spot(), *spot(30, 0)), 30.0, delta=0.2)

    def test_qr_endpoint(self):
        sid = self.start_class()
        r = self.teacher.get(f"/teacher/session/{sid}/qr.png")
        if HAVE_QR:
            self.assertEqual(r.mimetype, "image/png")
            self.assertTrue(r.data.startswith(b"\x89PNG"))
        else:
            self.assertEqual(r.status_code, 503)

    # --------------------------------------------------------- reports
    def make_attendance(self):
        """4 classes: BCA501 present in 3, BCA502 added manually in 1."""
        for i in range(4):
            sid = self.start_class()
            if i < 3:
                self.scan(self.s1, self.token_for(sid))
            if i == 0:
                post(self.teacher, f"/teacher/session/{sid}/manual", roll_no="BCA502", action="add")
            self.end_class(sid)

    def test_report_percentages(self):
        self.make_attendance()
        with A.app.app_context():
            _, total, rows = A.build_report(A.get_db(), 1)
        self.assertEqual(total, 4)
        by = {r["roll_no"]: r for r in rows}
        self.assertEqual(by["BCA501"]["percent"], 75.0)
        self.assertFalse(by["BCA501"]["shortage"])
        self.assertTrue(by["BCA502"]["shortage"])

    def test_roll_numbers_sort_numerically(self):
        self.assertEqual(sorted(["10", "2", "1", "A5"], key=A.roll_key), ["1", "2", "10", "A5"])

    def test_report_downloads_in_every_format(self):
        self.make_attendance()
        for fmt, mime in (("csv", "text/csv"), ("xlsx", "spreadsheetml"), ("docx", "wordprocessingml"),
                          ("pdf", "application/pdf")):
            r = self.teacher.get(f"/report/1?format={fmt}")
            self.assertEqual(r.status_code, 200, fmt)
            self.assertIn(mime, r.content_type)
            self.assertIn("attachment", r.headers["Content-Disposition"])
        csv_text = self.teacher.get("/report/1?format=csv").get_data(as_text=True)
        self.assertIn("BCA501", csv_text)
        self.assertIn("75", csv_text)
        self.assertIn("Shortage", csv_text)

    def test_detailed_log_download(self):
        self.make_attendance()
        text = self.teacher.get("/report/1?format=csv&view=log").get_data(as_text=True)
        self.assertEqual(text.count("Scanned"), 3)
        self.assertEqual(text.count("Added by teacher"), 1)
        self.assertEqual(self.teacher.get("/report/1?format=pdf&view=log").status_code, 200)

    def test_student_list_download(self):
        for client in (self.teacher, self.admin()):
            text = client.get("/export/students?format=csv").get_data(as_text=True)
            for roll in self.ids:
                self.assertIn(roll, text)
            self.assertIn("Student 1", text)
            for fmt in ("xlsx", "docx", "pdf"):
                self.assertEqual(client.get(f"/export/students?format={fmt}").status_code, 200)

    def test_student_downloads_own_record(self):
        self.make_attendance()
        text = self.s1.get("/student/export?format=csv").get_data(as_text=True)
        self.assertIn("Introduction to Computer Graphics", text)
        for fmt in ("xlsx", "docx", "pdf"):
            self.assertEqual(self.s1.get(f"/student/export?format={fmt}").status_code, 200)
        self.assertEqual(self.s1.get("/student/export?format=exe").status_code, 400)

    def test_download_permissions(self):
        self.assertEqual(self.s1.get("/export/students?format=csv").status_code, 403)
        self.assertEqual(self.s1.get("/report/1?format=csv").status_code, 403)
        t2 = A.app.test_client()
        login_id(t2, self.teacher2_id)
        self.assertEqual(t2.get("/report/1?format=csv").status_code, 403)  # not their subject
        self.assertEqual(A.app.test_client().get("/export/students?format=csv").status_code, 302)
        self.assertEqual(self.teacher.get("/export/students?format=exe").status_code, 400)

    def test_downloaded_files_are_valid(self):
        self.make_attendance()
        xlsx = self.teacher.get("/report/1?format=xlsx").data
        docx = self.teacher.get("/report/1?format=docx").data
        pdf = self.teacher.get("/report/1?format=pdf").data
        for blob in (xlsx, docx):
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                self.assertIsNone(z.testzip())
                for name in z.namelist():
                    ET.fromstring(z.read(name))  # every part is well-formed XML
        self.assertTrue(pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF"))
        try:
            import openpyxl
            ws = openpyxl.load_workbook(io.BytesIO(xlsx)).active
            self.assertEqual([c.value for c in ws[1]][:2], ["Roll no", "Name"])
            self.assertEqual(ws.max_row, 6)  # header + 5 students
        except ImportError:
            pass
        try:
            import docx as python_docx
            table = python_docx.Document(io.BytesIO(docx)).tables[0]
            self.assertEqual(len(table.rows), 6)
        except ImportError:
            pass

    def test_export_helpers(self):
        self.assertEqual(exports.guard("=1+1"), "'=1+1")
        self.assertEqual(exports.guard("Rahul"), "Rahul")
        rows = [[str(i), "Name %d with a rather long name to force wrapping across lines" % i, "x"]
                for i in range(120)]
        pdf = exports.to_pdf("Long", ["No", "Name", "Col"], rows, "sub")
        self.assertGreater(pdf.count(b"/Type /Page "), 2)  # paginated
        odd = [["1", "Zoë (Test) \\ & <b> हिन्दी", "ok"]]
        for fmt in ("csv", "xlsx", "docx", "pdf"):
            data, _ = exports.make_file(fmt, "T", ["a", "b", "c"], odd)
            self.assertTrue(len(data) > 20, fmt)
        self.assertIn("Zoë".encode("utf-8"), exports.to_csv(["a", "b", "c"], odd))
        self.assertEqual(len(exports.slips_pdf(
            [{"name": "A", "label": "l", "access_id": "AAAA-BBBB-CCCC"}] * 23, "h").split(b"/Type /Page ")) - 1, 3)

    # ------------------------------------------------- admin: people and IDs
    def test_admin_adds_student_and_student_logs_in(self):
        self.admin_client = self.admin()
        r = post(self.admin_client, "/admin/add_student", name="New Kid", roll_no="BCA599",
                 course="BCA", semester="2")
        page, ids = self.sheet_ids(r)
        self.assertEqual(len(ids), 1)
        self.assertIn("New Kid", page)
        c = A.app.test_client()
        self.assertEqual(login_id(c, ids[0]).status_code, 302)
        self.assertEqual(c.get("/student").status_code, 200)
        # same roll number twice is refused
        r = post(self.admin_client, "/admin/add_student", name="Again", roll_no="BCA599",
                 course="BCA", semester="2")
        self.assertIn("/admin", r.headers["Location"])
        self.assertNotIn("id_sheet", r.headers["Location"])

    def test_admin_adds_teacher_who_can_log_in(self):
        self.admin_client = self.admin()
        r = post(self.admin_client, "/admin/add_teacher", name="New Teacher")
        _, ids = self.sheet_ids(r)
        c = A.app.test_client()
        login_id(c, ids[0])
        self.assertEqual(c.get("/teacher").status_code, 200)

    def test_import_csv(self):
        self.admin_client = self.admin()
        csv_bytes = ("Name,Roll_No,Contact\n"
                     "Asha Das,601,9876543210\n"
                     "Bimal Roy,602,9123456780\n"
                     "Duplicate In File,601,1111111111\n"
                     "Already There,BCA501,2222222222\n"
                     ",,\n"
                     "No Roll,,3333333333\n").encode("utf-8")
        post(self.admin_client, "/admin/import_students")  # makes sure the CSRF token exists
        with self.admin_client.session_transaction() as s:
            token = s["csrf"]
        r = self.admin_client.post("/admin/import_students", data={
            "csrf": token, "course": "BCA", "semester": "2",
            "file": (io.BytesIO(csv_bytes), "students.csv")}, content_type="multipart/form-data")
        page, ids = self.sheet_ids(r)
        self.assertEqual(len(ids), 2)
        self.assertIn("Asha Das", page)
        self.assertIn("Bimal Roy", page)
        self.assertIn("Skipped 3", page)
        dump = self.dump_db_text()
        for phone in ("9876543210", "9123456780", "1111111111", "2222222222", "3333333333"):
            self.assertNotIn(phone, dump)
        c = A.app.test_client()
        self.assertEqual(login_id(c, ids[1]).status_code, 302)
        # the batch can be downloaded in every format
        token_path = r.headers["Location"].rstrip("/")
        for fmt in ("pdf", "docx", "xlsx", "csv"):
            d = self.admin_client.get(f"{token_path}/download?format={fmt}")
            self.assertEqual(d.status_code, 200, fmt)
        self.assertIn(ids[0], self.admin_client.get(f"{token_path}/download?format=csv").get_data(as_text=True))

    def test_import_rejects_bad_files(self):
        admin = self.admin()
        post(admin, "/admin/import_students")
        with admin.session_transaction() as s:
            token = s["csrf"]

        def upload(data, name="s.csv"):
            return admin.post("/admin/import_students", data={
                "csrf": token, "course": "BCA", "semester": "2",
                "file": (io.BytesIO(data), name)}, content_type="multipart/form-data")

        for blob in (b"foo,bar\n1,2\n", b"\xff\xfe\x00bad", b""):
            r = upload(blob)
            self.assertNotIn("id_sheet", r.headers["Location"])
        r = admin.post("/admin/import_students", data={"csrf": token, "course": "BCA", "semester": "2"})
        self.assertNotIn("id_sheet", r.headers["Location"])
        r = admin.post("/admin/import_students", data={"csrf": token, "course": "BCA", "semester": "99",
                                                       "file": (io.BytesIO(b"name,roll_no\nA,1\n"), "s.csv")},
                       content_type="multipart/form-data")
        self.assertNotIn("id_sheet", r.headers["Location"])

    def test_new_id_replaces_the_old_one(self):
        self.admin_client = self.admin()
        with A.app.app_context():
            uid = A.get_db().execute("SELECT user_id FROM students WHERE roll_no='BCA502'").fetchone()[0]
        old = self.ids["BCA502"]
        r = post(self.admin_client, f"/admin/regen_id/{uid}")
        _, ids = self.sheet_ids(r)
        self.assertNotEqual(ids[0], old)
        self.assertIn(b"not recognised", login_id(A.app.test_client(), old).data)
        self.assertEqual(login_id(A.app.test_client(), ids[0]).status_code, 302)

    def test_new_ids_for_all_students(self):
        self.admin_client = self.admin()
        r = post(self.admin_client, "/admin/regen_all")
        _, ids = self.sheet_ids(r)
        self.assertEqual(len(ids), 5)
        self.assertEqual(len(set(ids)), 5)
        for old in self.ids.values():
            self.assertIn(b"not recognised", login_id(A.app.test_client(), old).data)
        self.assertEqual(login_id(A.app.test_client(), ids[0]).status_code, 302)
        self.assertEqual(login_id(A.app.test_client(), self.teacher_id).status_code, 302)  # teachers untouched

    def test_id_sheets_are_admin_only_and_expire(self):
        self.assertEqual(self.teacher.get("/admin/id_sheet/anything").status_code, 403)
        admin = self.admin()
        self.assertEqual(admin.get("/admin/id_sheet/unknown-token").status_code, 410)
        post(admin, "/admin/regen_all")
        token = next(iter(A._sheets))
        A._sheets[token]["expires"] = A.now() - A.timedelta(seconds=1)
        self.assertEqual(admin.get(f"/admin/id_sheet/{token}").status_code, 410)
        self.assertEqual(admin.get(f"/admin/id_sheet/{token}/download?format=pdf").status_code, 410)

    def test_admin_changes_password(self):
        admin = self.admin()
        post(admin, "/account/password", current="wrong", new="newpassword1", again="newpassword1")
        self.assertIn(b"Invalid", login_admin(A.app.test_client(), "admin", "newpassword1").data)
        post(admin, "/account/password", current="admin123", new="short", again="short")
        post(admin, "/account/password", current="admin123", new="newpassword1", again="different1")
        self.assertEqual(login_admin(A.app.test_client(), "admin", "admin123").status_code, 302)
        post(admin, "/account/password", current="admin123", new="newpassword1", again="newpassword1")
        self.assertIn(b"Invalid", login_admin(A.app.test_client(), "admin", "admin123").data)
        self.assertEqual(login_admin(A.app.test_client(), "admin", "newpassword1").status_code, 302)
        self.assertEqual(self.teacher.get("/account/password").status_code, 403)

    def test_admin_page_and_deleting(self):
        admin = self.admin()
        page = admin.get("/admin").get_data(as_text=True)
        for text in ("Add one student", "Import students from CSV", "Add teacher", "Student 1",
                     "Pranjal Bora", "Introduction to Computer Graphics"):
            self.assertIn(text, page)
        with A.app.app_context():
            uid = A.get_db().execute("SELECT user_id FROM students WHERE roll_no='BCA505'").fetchone()[0]
        post(admin, f"/admin/delete_user/{uid}")
        self.assertNotIn("Student 5", admin.get("/admin").get_data(as_text=True))
        self.assertIn(b"not recognised", login_id(A.app.test_client(), self.ids["BCA505"]).data)


class SetupTests(unittest.TestCase):
    """Seed file, upgrade of an old database, and the real class data shipped in the zip."""

    def run_init(self, db_path, seed_path):
        saved = (A.DB_PATH, A.SEED_FILE)
        A.DB_PATH, A.SEED_FILE = db_path, seed_path
        try:
            A.init_db()
        finally:
            A.DB_PATH, A.SEED_FILE = saved

    def test_seed_file_loads_and_ids_work(self):
        seed = {"course": "BCA", "semester": 2,
                "teachers": [{"name": "Test Teacher", "subject": "Sub One",
                              "id_hash": A.hash_id(A.normalize_id("AAAA-BBBB-CCCC"))}],
                "students": [{"name": "Seed Student", "roll_no": "7",
                              "id_hash": A.hash_id(A.normalize_id("DDDD-EEEE-FFFF"))}]}
        seed_path = os.path.join(_tmp, "mini_seed.json")
        with open(seed_path, "w") as f:
            json.dump(seed, f)
        db_path = os.path.join(_tmp, "seeded.db")
        self.run_init(db_path, seed_path)
        saved = A.DB_PATH
        A.DB_PATH = db_path
        try:
            c = A.app.test_client()
            self.assertEqual(login_id(c, "ddddeeeeffff").status_code, 302)
            self.assertEqual(c.get("/student").status_code, 200)
            t = A.app.test_client()
            login_id(t, "AAAA-BBBB-CCCC")
            self.assertIn(b"Sub One", t.get("/teacher").data)
        finally:
            A.DB_PATH = saved

    def test_old_database_is_upgraded(self):
        old = os.path.join(_tmp, "old.db")
        db = sqlite3.connect(old)
        db.executescript(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
            "username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL);"
            "INSERT INTO users(name, username, password_hash, role) VALUES ('Old','admin','x','admin');")
        db.commit()
        db.close()
        self.run_init(old, os.path.join(_tmp, "none.json"))
        cols = [r[1] for r in sqlite3.connect(old).execute("PRAGMA table_info(users)")]
        self.assertIn("access_hash", cols)

    def test_old_database_gets_location_columns(self):
        old = os.path.join(_tmp, "old2.db")
        db = sqlite3.connect(old)
        db.executescript(
            "CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, subject_id INTEGER NOT NULL, "
            "date TEXT NOT NULL, start_time TEXT NOT NULL, end_time TEXT, active INTEGER NOT NULL DEFAULT 1);"
            "CREATE TABLE attendance (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, "
            "student_id INTEGER NOT NULL, scan_time TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'present', "
            "UNIQUE (session_id, student_id));")
        db.commit()
        db.close()
        self.run_init(old, os.path.join(_tmp, "none.json"))
        con = sqlite3.connect(old)
        sess = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
        att = [r[1] for r in con.execute("PRAGMA table_info(attendance)")]
        for col in ("lat", "lon", "loc_accuracy"):
            self.assertIn(col, sess)
        self.assertIn("distance_m", att)
        self.run_init(old, os.path.join(_tmp, "none.json"))  # running it twice is harmless

    def test_shipped_class_data(self):
        with open(os.path.join(A.BASE_DIR, "seed_data.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual((data["course"], data["semester"]), ("BCA", 2))
        self.assertEqual([(t["name"], t["subject"]) for t in data["teachers"]], [
            ("Pranjal Bora", "Introduction to Computer Graphics"),
            ("Ujjal Saikia", "Operations Research"),
            ("Sumpi Saikia", "Cloud Computing"),
            ("Pinakshi Konwar", "Internet & Web Programming Technology")])
        self.assertEqual(len(data["students"]), 56)
        rolls = [s["roll_no"] for s in data["students"]]
        self.assertEqual(len(set(rolls)), 56)
        hashes = [s["id_hash"] for s in data["students"]] + [t["id_hash"] for t in data["teachers"]]
        self.assertEqual(len(set(hashes)), 60)
        for s in data["students"]:
            self.assertEqual(set(s), {"name", "roll_no", "id_hash"})  # no contact numbers
            self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", s["id_hash"]))
        for demo in ("Rahul Gogoi", "Priya Bora", "Mr. Sharma", "Ms. Das"):
            self.assertNotIn(demo, json.dumps(data))

    def test_fresh_database_with_the_shipped_data(self):
        db_path = os.path.join(_tmp, "real.db")
        self.run_init(db_path, os.path.join(A.BASE_DIR, "seed_data.json"))
        db = sqlite3.connect(db_path)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM students").fetchone()[0], 56)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM users WHERE role='teacher'").fetchone()[0], 4)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM subjects").fetchone()[0], 4)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0], 1)
        self.assertEqual(db.execute(
            "SELECT COUNT(*) FROM subjects s JOIN users u ON u.id = s.teacher_id WHERE "
            "(s.name='Cloud Computing' AND u.name='Sumpi Saikia') OR "
            "(s.name='Operations Research' AND u.name='Ujjal Saikia')").fetchone()[0], 2)


if __name__ == "__main__":
    print("qrcode library available:", HAVE_QR)
    unittest.main(verbosity=2)
