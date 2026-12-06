const classroom = document.querySelector("[data-live-url]");
const liveStatus = document.getElementById("live-status");
const qr = document.getElementById("qr");
const shareLink = document.getElementById("share-link");
const copy = document.getElementById("copy-link");
const count = document.getElementById("present-count");
const roster = [...classroom.querySelectorAll("[data-roll]")];
let currentQr = "";
let finished = false;
let timer;
let loading = false;

function announce(message) {
  if (liveStatus.textContent !== message) liveStatus.textContent = message;
}

function showMarks(students) {
  const byRoll = new Map(students.map((student) => [student.roll_no, student]));
  for (const row of roster) {
    const student = byRoll.get(row.dataset.roll);
    const mark = row.querySelector("[data-roster-status]");
    const label = student?.label || (finished ? "Closed" : "Pending");
    const tone = ["present", "manual", "late"].includes(student?.status) ? "good" :
      student?.status === "absent" ? "warn" : "neutral";
    if (mark.lastElementChild.textContent !== label) {
      mark.lastElementChild.textContent = label;
      mark.className = "badge " + tone;
    }
    const time = row.querySelector("[data-roster-time]");
    const stamp = student?.scan_time?.slice(11) || "—";
    if (time.textContent !== stamp) time.textContent = stamp;
  }
}

async function updateRoster() {
  if (finished || document.hidden || loading) return;
  loading = true;
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch(classroom.dataset.liveUrl, { cache: "no-store", signal: controller.signal });
    if (response.redirected || response.status === 403) {
      announce("Your session expired. Refresh this page and sign in again.");
      finished = true;
      return;
    }
    if (!response.ok) throw new Error("Could not fetch roster");
    const data = await response.json();
    finished = !data.active;
    showMarks(data.students);
    count.textContent = data.count;
    if (finished) {
      document.getElementById("qr-info").hidden = true;
      document.getElementById("manual-mode").hidden = true;
      document.getElementById("end-actions").hidden = true;
      announce("This class was closed in another window. Refresh to see the final record.");
      return;
    }
    if (data.qr) {
      document.getElementById("manual-mode").hidden = true;
      document.getElementById("qr-info").hidden = false;
      if (data.qr !== currentQr) {
        qr.src = data.qr;
        currentQr = data.qr;
      }
      shareLink.value = data.url;
      copy.disabled = false;
    }
    announce(data.qr ? "Live roster connected" : "Manual roster connected");
  } catch {
    announce("Connection interrupted. Reconnecting to the roster…");
    copy.disabled = true;
  } finally {
    clearTimeout(deadline);
    loading = false;
    if (!finished && !document.hidden) timer = setTimeout(updateRoster, 4000);
  }
}

copy.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(shareLink.value);
    announce("Check-in link copied.");
  } catch {
    shareLink.hidden = false;
    shareLink.select();
    announce("Select and copy the check-in link.");
  }
});

document.addEventListener("visibilitychange", () => {
  clearTimeout(timer);
  if (!document.hidden) updateRoster();
});
updateRoster();
