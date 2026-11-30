# QR Code Based Attendance System (BCA minor project)

Flask + SQLite web app. A teacher starts a class and shows a QR code that changes every 20 seconds.
Students scan it with their phone and attendance is recorded after several checks, including
a check that the student is **in the same classroom** as the teacher (GPS distance). Teacher and
students can use their own networks (mobile data or any Wi-Fi); they do not need the same Wi-Fi.

**Logins**
- **Students and teachers** log in with a personal **login ID** from their ID slip (like `XXXX-XXXX-XXXX`).
  No username and no password.
- **Admin** logs in with a username and password (`admin` / `admin123` at first. Change it, see below).

## Run it on Windows

Install Python and open PowerShell in the repository root:

```powershell
Set-Location qr_attendance/attendance
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Open http://127.0.0.1:5000. The app creates a local SQLite database on first run.
Sign in as admin, change the initial password, and use the admin page to add teachers,
subjects, and students. If you have a private `seed_data.json`, place it beside `app.py`
before creating a new database. Keep any existing database to retain attendance records.

Run the tests from the same folder with `.\.venv\Scripts\python.exe test_app.py`.

## Open the app on a phone hotspot

1. Enable the phone's hotspot and connect the Windows laptop to it.
2. Run `ipconfig` on the laptop and find the **IPv4 Address** under its Wi-Fi adapter.
3. In PowerShell, set the address for QR links and start the app. Replace the example
   address with the laptop's Wi-Fi IPv4 address.

```powershell
$env:PUBLIC_URL = "http://192.168.43.25:5000"
.\.venv\Scripts\python.exe app.py
```

Open that URL on the phone. If the connection times out, check that the laptop is still
connected to the hotspot and that Windows Firewall allows inbound TCP port 5000.
The GPS attendance check requires trusted HTTPS.

## Give out the login IDs

The admin can download ID slips after adding teachers or students. **Send each person
only their own slip.** Anyone with a person's ID can sign in as that person.

The app stores only a scrambled copy of each ID, so it cannot show them again.
If an ID is lost or leaks: log in as admin and click **New ID** next to that person
(or **New IDs for all students**). You get a new sheet to print or download, and the old ID stops working.

## Demo with your phone (needs an https address)

Phones only give out their location on **https** pages, so `http://192.168...` will not work for
the classroom check. Phones on mobile data also cannot reach your laptop's local address. Use a free
tunnel that gives your laptop a public https address, for example Cloudflare Tunnel
(`cloudflared tunnel --url http://localhost:5000`) or ngrok (`ngrok http 5000`).

1. Start the app: `python app.py`. In a second terminal start the tunnel and copy the
   `https://....` address it prints.
2. Stop the app, then in PowerShell: `$env:PUBLIC_URL="https://THE-ADDRESS"` and `python app.py` again.
3. Laptop: open that https address, log in with a **teacher's ID**, click **Start class**.
   The browser asks for location: click **Allow**. The page saves the classroom position and then
   shows the QR. (A laptop without GPS often gives a rough position and is refused. In that case log in
   as the teacher on your **phone**, open the class there once to save the position, then use the laptop.)
4. Phone (any network): scan the QR with the normal camera app, open the link, type the
   **student's ID** when asked, tap **Allow** for location. You will see "Attendance marked".
5. To see a rejection, scan from beyond the configured classroom radius. The app shows
   "You are not in the classroom".

For real use, host the app on any service that gives an https address (PythonAnywhere, Render, a
college server with a certificate) and set `PUBLIC_URL` to it.

## Downloads (PDF, Word, Excel, CSV)

- **Attendance report** for a subject (percentage for every student) and a **detailed log**
  (who was present in which class): open **Attendance report** on the teacher page or in Admin.
- **Student list**: on the teacher page and the admin page.
- **Students** can download their own attendance record from their page.
- **ID sheets** (admin only) can be downloaded right after IDs are made.

## Admin tasks

- **Add one student / Import students from CSV**: the CSV needs the columns `name` and `roll_no`.
  Other columns (like phone numbers) are ignored and never saved.
- **Add teacher**, **Add subject**, **Reset device** (if a student changes phone), **Delete**.
- **Change admin password**: link at the bottom of the admin page.

## Set the class semester

Students and subjects only match when their semester numbers match. Set the semester in
Admin when adding students and subjects. For a fresh database created from a private
seed file, set `semester` in the seed file before starting the app.

## How the checks work (for your report and viva)

When a student scans, the server checks in this order:
1. The token exists
2. The token has not expired (valid 60 s, a new one is issued every 20 s)
3. The class session is still active
4. The student is enrolled in that subject's semester
5. The student is in the classroom: the phone's GPS position must be within `CLASSROOM_RADIUS_M`
   (100 m by default) of the position the teacher saved when starting the class. The reported
   accuracy must be within `MAX_ACCURACY_M` (150 m by default)
6. The device matches the one bound to the student on first scan
7. Attendance is not already marked (UNIQUE constraint on session + student)

Each attendance row stores the measured distance in metres. The app does not store
the student's coordinates. Set `CLASSROOM_RADIUS_M` to suit the room size and the
quality of indoor GPS readings.

**Honest limits (good to mention in your viva):** GPS cannot tell two neighbouring rooms apart
precisely, and a student can fake GPS with a mock-location app or a rooted phone. The check stops the
common cheat (sending a photo of the QR to a friend who is elsewhere). Together with the 20-second QR,
the one-phone-per-student binding and the teacher's manual review it makes cheating much harder, but it
is not impossible.

Security points: location is checked on the server; IDs are random (12 characters, about 60 bits) and stored only as SHA-256 hashes;
wrong IDs are limited per network; the admin password is hashed; CSRF token on every form;
role-based access; teachers can only open their own classes; downloads protect against spreadsheet
formula injection; manual attendance changes go to an audit log.

## Optional settings (environment variables)

| Variable            | Meaning                                                         |
|---------------------|-----------------------------------------------------------------|
| `PUBLIC_URL`        | Address phones use to reach the app and open QR links           |
| `CLASSROOM_RADIUS_M`| Allowed distance from the teacher in metres (default 100)       |
| `MAX_ACCURACY_M`    | Maximum reported GPS uncertainty in metres (default 150)        |
| `SECRET_KEY`        | Set a long random value for any real use                         |
| `DB_PATH`           | Location of the database file                                    |
| `SEED_FILE`         | Optional private class data used to initialize a new database    |

## Files

```
app.py            routes and logic
exports.py        PDF / Word / Excel / CSV file makers (no extra libraries)
schema.sql        database tables
templates/        HTML pages (locate.html and set_location.html are the new location pages)
static/style.css  styling
static/geo.js     asks the phone for its best GPS reading (new)
test_app.py       automated tests
requirements.txt  Flask, qrcode[pil]
```
