# College Attendance

College Attendance is a Flask and SQLite app for one educational institution. Administrators manage people, cohorts and reports. Teachers take attendance through a rotating QR code or the manual roster. Students check in and view their own attendance.

## Run locally on Windows

From the project directory in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). A fresh development database starts with username `admin` and password `admin123`. Under **People**, add a teacher and students or upload a UTF-8 CSV with `name` and `roll_no` columns. Assign the teacher a subject with the matching semester and course. Issue one private login slip to each person. A development restart signs users out unless you supply a persistent `SECRET_KEY`.

The optional private `seed_data.json` is read when a database is first created. Keep real seeds, login slips, and databases outside source control. A subject with a blank course includes all courses in its semester. The semester and course on a student's account apply to future sessions.

## Open the app on a phone over Wi-Fi

Connect both devices to the same Wi-Fi. In PowerShell, run `ipconfig` to find the computer's Wi-Fi IPv4 address, then stop the current server and restart it with that address in `LAN_IP`:

```powershell
$env:LAN_IP = "192.168.1.25"
.\.venv\Scripts\python.exe app.py
```

The app listens on localhost and the selected Wi-Fi address. Open `http://192.168.1.25:5000` on the phone, replacing the example IP with your own. Check-in links and login slips use the Wi-Fi address by default. If Windows Firewall blocks incoming connections, allow TCP port 5000 for this Wi-Fi network.

Change the default administrator password from localhost before signing in as administrator from another device. Over plain `http://`, mobile browsers allow **Take QR photo** on `/scan` to open the phone camera and decode QR codes, while live continuous video preview and GPS check-in require HTTPS. To enable local HTTPS on the Wi-Fi IP (so live camera scanning and GPS work directly on the phone after accepting the local certificate warning once):

```powershell
$env:LAN_IP = "192.168.1.25"
$env:LAN_HTTPS = "1"
.\.venv\Scripts\python.exe app.py
```

Then open `https://192.168.1.25:5000` on your phone.

## Attendance rules

- Starting a session records the eligible roster as it stands at that moment. Starting the same subject twice concurrently opens the same live session. Multiple distinct sessions can take place on the same day.
- A teacher can start manually or set a classroom position. A new QR code is issued about every 20 seconds while the session display is open. Each code can accept a new check-in for up to 60 seconds.
- The student signs in, chooses to share their location, and checks in. The server validates enrollment, session state, GPS accuracy, distance, and device binding. It saves the measured distance. It stores the teacher’s classroom location once per session.
- The first scanned mark links the student’s browser to their account. Administrators can reset the link and revoke existing sign-ins. A repeated check-in from the linked device returns the original success without creating a second mark.
- Finishing the class includes it in reports. Present and late count as attended. A completed session without a mark counts as absent. Excused sessions are exempt for that student. Live and cancelled sessions are excluded from totals. A student with zero eligible sessions has no percentage.
- Teachers can correct a mark and provide a reason. The audit trail includes the actor, student and session, timestamp, old and new status, and reason. Cancellation requires a reason and preserves the session. Admins can archive or restore people and subjects without erasing attendance.
- The target is configurable per subject. The shortage forecast assumes attendance at each upcoming eligible class. Reports and exports use the selected date, roster search, and shortage filters. The student record and teacher report use the same eligibility rules.

Indoor GPS accuracy varies with the device and building. A teacher can use the manual roster when a classroom position is unavailable. Proximity and browser device binding provide limited assurance and cannot establish physical presence independently.

## Database upgrades, backups and recovery

At startup, the app upgrades legacy SQLite databases in one transaction and checks foreign keys. A version-zero database receives a pre-migration copy at `<DB_PATH>.pre-timepulse.sqlite3`. The upgrade keeps existing people, hashed login IDs, subjects, records, and audits. For historical sessions, it reconstructs the roster from the current semester memberships and includes everyone who already had a mark. Past join and leave dates were unavailable in the original schema. Previously issued QR codes are cleared during the upgrade.

Create an online snapshot at a new destination, on a secured volume, and move a copy to protected backup storage:

```powershell
.\.venv\Scripts\python.exe -m flask --app app backup 'D:\PrivateBackups\attendance-2026-12-01.sqlite3'
```

SQLite’s backup API includes committed transactions from the write-ahead log and the command verifies the copy with `integrity_check`. To restore, stop the service, retain the current database and its sidecar files, and copy the verified snapshot to a new database path. Point `DB_PATH` at that file. For migration rollback, pair the pre-migration copy with the previous application version. Attendance written after the snapshot is absent from that copy. Rehearse restoration against an isolated instance and compare counts and a sample report.

The ad hoc command can run while a service is live. Schedule it through your host’s backup tooling, with appropriate access permissions and retention.

## Deploy a single-institution instance

Run the production process behind a trusted HTTPS reverse proxy. Forward the original `Host` and set `X-Forwarded-For` and `X-Forwarded-Proto` at that proxy. Restrict access to the Waitress backend. Configure access logs to omit the query strings on check-in, login and QR routes.

| Setting | Purpose |
|---|---|
| `TIMEPULSE_ENV=production` | Starts Waitress, enables secure cookies and HSTS, and restricts the accepted host |
| `SECRET_KEY` | Persistent random secret, at least 32 characters, supplied by the host secret store |
| `PUBLIC_URL` | Exact HTTPS origin opened by students and teachers |
| `INITIAL_ADMIN_PASSWORD` | A 12–256 character password for first initialization or replacement of the original default password during upgrade |
| `DB_PATH` | SQLite file on persistent local storage with restricted permissions |
| `SEED_FILE` | Optional path to private initial data |
| `INSTITUTION_TZ` | IANA time zone for session dates and audit display, default `Asia/Kolkata` |
| `CLASSROOM_RADIUS_M` | Maximum teacher-to-student distance, default 100 metres |
| `MAX_ACCURACY_M` | Maximum reported location uncertainty, default 150 metres |
| `BIND_HOST`, `PORT` | Waitress listen address and port, default `127.0.0.1:5000` |
| `TRUSTED_PROXY` | Reverse proxy IP (or `*` behind a PaaS router) trusted by Waitress, default `127.0.0.1` |

A `render.yaml` Blueprint and `Procfile` are included for Python-capable HTTPS hosts with a persistent disk for SQLite. Static-only hosts (such as Netlify) cannot run the Flask WSGI backend or persist `attendance.db`.

Start with `.\.venv\Scripts\python.exe app.py`. Remove the initial-password setting from the deployment after initialization. Use `/healthz` with the configured host for the availability check. Phone camera and location access require HTTPS on a real deployment. Verify both on the institution’s devices before opening access.

The current deployment uses one Waitress process and one SQLite database. Short-lived plain-text slip data is held in memory for the issuing administrator’s sign-in and expires after 30 minutes. The database stores the hashed IDs. Plan separate deployments and databases for different institutions.

The legacy PDF renderer uses a limited character repertoire. CSV, Excel and Word exports support Unicode names.

## Verify changes

```powershell
.\.venv\Scripts\python.exe -m unittest test_app
.\.venv\Scripts\python.exe -m compileall -q app.py attendance.py database.py exports.py
```

The browser suite uses a fresh temporary database and a Chromium camera fixture. Install Playwright as an optional test dependency:

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe browser_checks.py
```

Set `TIMEPULSE_AXE` to a local axe-core JavaScript file to run automated WCAG A/AA checks. Set `TIMEPULSE_SCREENSHOTS` to a folder to save screenshots made with synthetic accounts. The browser suite runs the role journeys, camera and location check-in, a disconnected live poll, a throttled student connection, and responsive layout checks.

## Project layout

| Path | Responsibility |
|---|---|
| `app.py` | HTTP routes, role checks, authentication, check-in and correction workflows |
| `local_tls.py` | Self-signed SAN TLS certificates for local Wi-Fi HTTPS (`LAN_HTTPS=1`) |
| `database.py`, `schema.sql`, `migration_001.sql` | SQLite access, transactions, versioned migration and backups |
| `attendance.py` | Roster snapshots, attendance calculations and trend queries |
| `exports.py` | CSV, Excel, Word and PDF output |
| `templates/`, `static/` | Server-rendered interface and first-party browser interactions |
| `test_app.py`, `browser_checks.py` | Unit, integration, migration and browser tests |

The scanner loads [jsQR 1.4.0](https://github.com/cozmo/jsQR/tree/v1.4.0) locally when opened. The interface uses the local variable [Manrope font](https://github.com/sharanda/manrope). Their licenses are in `static/vendor/`. No frontend build step is required.
