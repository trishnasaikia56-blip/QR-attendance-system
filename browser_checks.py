"""Chromium journeys with an isolated database, camera fixture and location overrides."""

import io
import os
import statistics
import tempfile
from pathlib import Path
from threading import Thread

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server


class QuietRequests(WSGIRequestHandler):
    def log(self, log_type, message, *args):
        pass


def capture(page, title):
    destination = os.environ.get("TIMEPULSE_SCREENSHOTS")
    if destination:
        folder = Path(destination)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=folder / f"{title}.png", full_page=True)


def inspect_page(page, title):
    expect(page.get_by_role("heading", level=1)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), title
    axe = os.environ.get("TIMEPULSE_AXE")
    if axe:
        # DevTools evaluates the local test script without weakening the page's CSP.
        page.evaluate(Path(axe).read_text(encoding="utf-8"))
        violations = page.evaluate("""async () => (await axe.run({
            runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
        })).violations.map(({id, nodes}) => [id, nodes.map(node => node.target)])""")
        assert not violations, (title, violations)
    capture(page, title)


def login_id(page, login_id):
    page.get_by_label("Student or teacher ID").fill(login_id)
    page.get_by_role("button", name="Sign in", exact=True).click()


def create_person(admin, base, kind, name, roll=None):
    admin.goto(f"{base}/admin/people#add-{kind}")
    accordion = admin.locator(f"#add-{kind}")
    accordion.get_by_label("Full name").fill(name)
    if roll:
        accordion.get_by_label("Roll number").fill(roll)
    accordion.get_by_role("button", name=f"Create {kind} and ID").click()
    return admin.locator(".sid").inner_text()


def fake_camera_file(qr_bytes, destination):
    width, height = 640, 480
    frame = Image.new("L", (width, height), 255)
    qr = Image.open(io.BytesIO(qr_bytes)).convert("L").resize((382, 382), Image.Resampling.NEAREST)
    frame.paste(qr, ((width - qr.width) // 2, (height - qr.height) // 2))
    with destination.open("wb") as out:
        out.write(b"YUV4MPEG2 W640 H480 F5:1 Ip A1:1 C420jpeg\n")
        chroma = bytes([128]) * (width * height // 2)
        for _ in range(5):
            out.write(b"FRAME\n" + frame.tobytes() + chroma)


def run(playwright, base, temporary):
    browser = playwright.chromium.launch()
    errors = []
    external = []

    def observe(context):
        context.set_default_timeout(10000)
        context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
        context.on("request", lambda request: external.append(request.url)
                   if not request.url.startswith(base) else None)
        context.on("dialog", lambda dialog: dialog.accept())
        return context.new_page()

    admin_context = browser.new_context(viewport={"width": 1440, "height": 1000})
    admin = observe(admin_context)
    admin.goto(base)
    inspect_page(admin, "login-1440")
    expect(admin.get_by_role("heading", name="College Attendance")).to_be_visible()
    admin.get_by_text("Administrator sign-in", exact=True).click()
    admin.get_by_label("Username").fill("admin")
    admin.get_by_label("Password", exact=True).fill("admin123")
    admin.get_by_role("button", name="Sign in as administrator").click()
    expect(admin.get_by_role("heading", name="Attendance overview")).to_be_visible()
    teacher_id = create_person(admin, base, "teacher", "Mira Sen")
    student_id = create_person(admin, base, "student", "Asha Das", "BCA-101")
    inspect_page(admin, "login-slips-1440")
    other_id = create_person(admin, base, "student", "Dev Patel", "BCA-102")
    admin.goto(f"{base}/admin/subjects")
    admin.get_by_label("Subject name").fill("Data Structures")
    admin.get_by_label("Course").fill("BCA")
    admin.get_by_role("button", name="Add subject", exact=True).click()
    expect(admin.get_by_text("Subject added.")).to_be_visible()
    inspect_page(admin, "subjects-1440")
    admin.goto(f"{base}/admin/people")
    admin.get_by_label("Search people").fill("BCA-101")
    admin.get_by_role("button", name="Search", exact=True).click()
    expect(admin.get_by_role("cell", name="Asha Das Roll BCA-101")).to_be_visible()
    expect(admin.get_by_role("cell", name="Dev Patel Roll BCA-102")).to_have_count(0)
    inspect_page(admin, "people-1440")
    admin.goto(f"{base}/account/password")
    inspect_page(admin, "settings-1440")
    admin.get_by_label("Current password").fill("admin123")
    admin.get_by_label("New password", exact=True).fill("new-test-password-921")
    admin.get_by_label("Confirm new password").fill("new-test-password-921")
    admin.get_by_role("button", name="Save password").click()
    expect(admin.get_by_text("Password changed.")).to_be_visible()

    position = {"latitude": 26.1445, "longitude": 91.7362, "accuracy": 8}
    teacher_context = browser.new_context(viewport={"width": 1440, "height": 1000},
                                          geolocation=position, permissions=["geolocation"])
    teacher = observe(teacher_context)
    teacher.goto(base)
    login_id(teacher, teacher_id)
    inspect_page(teacher, "teacher-1440")
    teacher.get_by_role("button", name="Start class").click()
    inspect_page(teacher, "location-1440")
    teacher.get_by_role("button", name="Use my location").click()
    expect(teacher.get_by_role("heading", name="Session roster")).to_be_visible()
    expect(teacher.get_by_text("Live roster connected")).to_be_visible()
    checkin_url = teacher.locator("#share-link").input_value()
    qr_path = teacher.locator("#qr").get_attribute("src")
    qr_response = teacher_context.request.get(f"{base}{qr_path}")
    assert qr_response.ok and qr_response.headers["content-type"] == "image/png"
    camera_fixture = temporary / "class-qr.y4m"
    fake_camera_file(qr_response.body(), camera_fixture)

    teacher.route("**/live", lambda route: route.abort(), times=1)
    expect(teacher.get_by_text("Connection interrupted.", exact=False)).to_be_visible(timeout=12000)
    expect(teacher.get_by_text("Live roster connected")).to_be_visible(timeout=12000)

    phone_context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True,
                                        has_touch=True, geolocation=position, permissions=["geolocation"])
    phone = observe(phone_context)
    throttle = phone_context.new_cdp_session(phone)
    throttle.send("Network.emulateNetworkConditions", {
        "offline": False, "latency": 300, "downloadThroughput": 100_000, "uploadThroughput": 40_000,
    })
    phone.goto(checkin_url)
    expect(phone.get_by_text("continue your check-in")).to_be_visible()
    login_id(phone, student_id)
    inspect_page(phone, "check-in-390")
    phone.get_by_role("button", name="Check in with my location").click()
    expect(phone.get_by_role("heading", name="You’re checked in")).to_be_visible()
    inspect_page(phone, "check-in-result-390")
    expect(teacher.locator("#present-count")).to_have_text("1", timeout=12000)
    inspect_page(teacher, "live-session-1440")

    camera_browser = playwright.chromium.launch(args=[
        "--use-fake-device-for-media-stream",
        "--use-fake-ui-for-media-stream",
        f"--use-file-for-fake-video-capture={camera_fixture}",
    ])
    try:
        camera_context = camera_browser.new_context(permissions=["camera", "geolocation"], geolocation=position,
                                                    viewport={"width": 390, "height": 844})
        camera_phone = observe(camera_context)
        camera_phone.goto(base)
        login_id(camera_phone, other_id)
        camera_phone.get_by_role("link", name="Scan class QR").click()
        inspect_page(camera_phone, "scanner-390")
        camera_phone.get_by_role("button", name="Open camera").click()
        expect(camera_phone.get_by_role("heading", name="Confirm you’re in class")).to_be_visible(timeout=15000)
        camera_phone.get_by_role("button", name="Check in with my location").click()
        expect(camera_phone.get_by_role("heading", name="You’re checked in")).to_be_visible()
    finally:
        camera_browser.close()
    expect(teacher.locator("#present-count")).to_have_text("2", timeout=12000)

    teacher.get_by_role("button", name="Edit attendance for Dev Patel").click()
    expect(teacher.get_by_label("Roll number")).to_be_focused()
    teacher.get_by_label("Attendance status").select_option("excused")
    teacher.get_by_label("Reason", exact=True).fill("Approved academic event")
    teacher.get_by_role("button", name="Save attendance").click()
    expect(teacher.get_by_text("attendance updated", exact=False)).to_be_visible()
    teacher.get_by_role("button", name="Finish session").click()
    expect(teacher.get_by_text("Session completed.", exact=False)).to_be_visible()
    teacher.get_by_role("link", name="View attendance report").click()
    expect(teacher.get_by_text("100.0%", exact=True)).to_be_visible()
    inspect_page(teacher, "report-1440")
    with teacher.expect_download() as download:
        teacher.get_by_role("link", name="CSV", exact=True).first.click()
    content = download.value.path().read_text(encoding="utf-8-sig")
    assert "Asha Das,1,1,100.0,On target" in content
    assert "Dev Patel,0,0,,No eligible sessions" in content

    phone.goto(f"{base}/student")
    expect(phone.locator(".stat strong, .breakdown-head strong").filter(has_text="100.0%")).to_have_count(2)
    inspect_page(phone, "student-390")
    phone.get_by_role("link", name="Scan class QR").click()
    qr_photo = temporary / "qr-photo.png"
    qr_photo.write_bytes(qr_response.body())
    with phone.expect_file_chooser() as chooser:
        phone.get_by_role("button", name="Take QR photo").click()
    chooser.value.set_files(qr_photo)
    expect(phone.get_by_role("heading", name="Confirm you’re in class")).to_be_visible(timeout=10000)

    http_lan_context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    http_lan_context.add_init_script("Object.defineProperty(navigator, 'mediaDevices', { value: undefined });")
    http_lan = observe(http_lan_context)
    http_lan.goto(base)
    login_id(http_lan, student_id)
    http_lan.goto(f"{base}/scan")
    expect(http_lan.get_by_role("button", name="Open camera")).to_be_hidden()
    expect(http_lan.locator("#https-tip")).to_be_visible()
    with http_lan.expect_file_chooser() as chooser:
        http_lan.get_by_role("button", name="Take QR photo").click()
    chooser.value.set_files(qr_photo)
    expect(http_lan.get_by_role("heading", name="Confirm you’re in class")).to_be_visible(timeout=10000)
    http_lan_context.close()

    phone.goto(f"{base}/scan")
    phone.get_by_label("Check-in link", exact=True).fill(checkin_url)
    phone.get_by_role("button", name="Open check-in").click()
    phone.get_by_role("button", name="Check in with my location").click()
    expect(phone.get_by_text("already marked")).to_be_visible()

    admin.goto(f"{base}/admin/audit")
    expect(admin.get_by_text("Approved academic event")).to_be_visible()
    inspect_page(admin, "audit-1440")
    admin.goto(f"{base}/admin")
    inspect_page(admin, "overview-1440")
    for width in (320, 390, 768, 1024, 1440):
        admin.set_viewport_size({"width": width, "height": 950})
        for path in ("/admin", "/admin/people", "/admin/subjects", "/admin/audit", "/report/1", "/account/password"):
            admin.goto(base + path)
            assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, path)
    admin.set_viewport_size({"width": 390, "height": 844})
    admin.goto(f"{base}/admin")
    inspect_page(admin, "overview-390")
    admin.keyboard.press("Tab")
    expect(admin.get_by_role("link", name="Skip to content")).to_be_focused()
    admin.keyboard.press("Enter")
    expect(admin.locator("#main")).to_be_focused()
    teacher.set_viewport_size({"width": 390, "height": 844})
    teacher.goto(f"{base}/teacher/session/1")
    inspect_page(teacher, "completed-session-390")
    teacher.goto(f"{base}/report/1")
    inspect_page(teacher, "report-390")

    admin_state = admin_context.storage_state()
    samples = []
    for _ in range(5):
        cold = browser.new_context(storage_state=admin_state)
        page = cold.new_page()
        page.goto(f"{base}/admin", wait_until="networkidle")
        samples.append(page.evaluate("""() => {
          const entries = performance.getEntriesByType('resource');
          const navigation = performance.getEntriesByType('navigation')[0];
          return [navigation.domContentLoadedEventEnd, entries.length + 1,
            navigation.encodedBodySize + entries.reduce((size, entry) => size + entry.encodedBodySize, 0)];
        }"""))
        cold.close()
    print("Uncached local desktop overview, 5 runs (median DCL ms, requests, body bytes):",
          [round(statistics.median(metric), 1) for metric in zip(*samples)])
    assert not errors, errors
    assert not external, external
    browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="timepulse-browser-") as folder:
        temporary = Path(folder)
        os.environ.update(DB_PATH=str(temporary / "browser.sqlite3"), SEED_FILE=str(temporary / "absent.json"),
                          TIMEPULSE_ENV="development", PUBLIC_URL="", LAN_IP="")
        from app import app

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietRequests)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with sync_playwright() as playwright:
                run(playwright, f"http://127.0.0.1:{server.server_port}", temporary)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
    print("Chromium administrator, teacher, mobile student and camera journeys passed.")
