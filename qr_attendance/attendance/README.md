# QR Code Based Attendance System (BCA minor project)

Flask + SQLite web app. A teacher starts a class and shows a QR code that changes every 20 seconds.
Students scan it with their phone and attendance is recorded after several checks, including
a check that the student is **in the same classroom** as the teacher (GPS distance). Teacher and
students can use their own networks (mobile data or any Wi-Fi); they do not need the same Wi-Fi.

**Logins**
- **Students and teachers** log in with a personal **login ID** from their ID slip (like `XXXX-XXXX-XXXX`).
  No username and no password.
- **Admin** logs in with a username and password (`admin` / `admin123` at first. Change it, see below).

**Class data already loaded (BCA, semester 2):** 56 students and these teachers and subjects:

| Subject                                   | Teacher         |
|-------------------------------------------|-----------------|
| Introduction to Computer Graphics         | Pranjal Bora    |
| Operations Research                       | Ujjal Saikia    |
| Cloud Computing                           | Sumpi Saikia    |
| Internet & Web Programming Technology     | Pinakshi Konwar |

## Run it (Windows, VS Code)

1. Put these files in your project folder, replacing the old ones.
2. **Delete the old `attendance.db`** file (and `check_users.py` / `fix_users.py` if you made them).
   The database is rebuilt with the real class the next time the app starts.
3. Open a terminal inside the project folder (the prompt must end with the folder that contains `app.py`).
4. Activate the virtual environment and install: `venv\Scripts\activate`, then `pip install -r requirements.txt`
   (if the `venv` folder is one level up, use `..\venv\Scripts\activate`).
5. Optional: `python test_app.py` (should end with `OK`; 54 tests).
6. `python app.py`, then open http://127.0.0.1:5000

## Give out the login IDs

The IDs are in the separate **Login_IDs_CONFIDENTIAL** zip, not in this project:
- `Individual_student_slips/` one small PDF per student. **Send each student only their own file.**
- `Individual_teacher_slips/` one PDF per teacher.
- `All_student_slips_to_print.pdf` to print and cut out. Do not post it in a class group: anyone who sees
  another student's ID could log in as that student.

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
5. To see the rejection: walk about 40 m away (or ask a friend outside the building) and scan again.
   You get "You are not in the classroom".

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
  Other columns (like phone numbers) are ignored and never saved. `students_bca.csv` is the current class.
- **Add teacher**, **Add subject**, **Reset device** (if a student changes phone), **Delete**.
- **Change admin password**: link at the bottom of the admin page.

## If your class is not semester 2

Students and subjects only match when their semester numbers match. To change it: stop the app, delete
`attendance.db`, change `"semester": 2` in `seed_data.json`, and start the app again.

## How the checks work (for your report and viva)

When a student scans, the server checks in this order:
1. The token exists
2. The token has not expired (valid 60 s, a new one is issued every 20 s)
3. The class session is still active
4. The student is enrolled in that subject's semester
5. The student is in the classroom: the phone's GPS position must be within `CLASSROOM_RADIUS_M`
   (30 m) of the position the teacher saved when starting the class, and the reading must be
   precise enough (`MAX_ACCURACY_M`, 40 m)
6. The device matches the one bound to the student on first scan
7. Attendance is not already marked (UNIQUE constraint on session + student)

**Why 30 m?** A hall for about 70 students is roughly 12 m x 10 m (100-120 square metres). With the
teacher at the front, the far back corner is about 15-20 m away. Indoor phone GPS is often off by
5-20 m, so the limit adds that margin. Each attendance row stores the measured distance in metres;
the student's own coordinates are never saved. Tune it with `CLASSROOM_RADIUS_M`: lower (20-25) if
other classrooms are close to yours, higher (40-50) for a very large hall or lecture theatre.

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
| `PUBLIC_URL`        | Address phones use to reach the app (needed for the phone demo) |
| `CLASSROOM_RADIUS_M`| Allowed distance from the teacher in metres (default 30)        |
| `MAX_ACCURACY_M`    | Location readings blurrier than this are refused (default 40)   |
| `SECRET_KEY`        | Set a long random value for any real use                         |
| `DB_PATH`           | Location of the database file                                    |

## Files

```
app.py            routes and logic
exports.py        PDF / Word / Excel / CSV file makers (no extra libraries)
schema.sql        database tables
seed_data.json    the class: teachers, subjects, students and scrambled IDs
students_bca.csv  names and roll numbers (no contact details)
templates/        HTML pages (locate.html and set_location.html are the new location pages)
static/style.css  styling
static/geo.js     asks the phone for its best GPS reading (new)
test_app.py       54 automated tests
requirements.txt  Flask, qrcode[pil]
```
