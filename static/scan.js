const reader = document.getElementById("scanner");
const stage = document.getElementById("camera-stage");
const video = document.getElementById("camera");
const start = document.getElementById("start-camera");
const capture = document.getElementById("capture-camera");
const fileInput = document.getElementById("qr-capture");
const stop = document.getElementById("stop-camera");
const message = document.getElementById("camera-status");
const httpsTip = document.getElementById("https-tip");
const canvas = document.createElement("canvas");
const context = canvas.getContext("2d", { willReadFrequently: true });
const validToken = /^[A-Za-z0-9_-]{22}$/;
const hasLiveCamera = Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
let stream;
let timer;
let attempt = 0;
let decoder;
let nativeDetector;

if ("BarcodeDetector" in window) {
  try {
    nativeDetector = new window.BarcodeDetector({ formats: ["qr_code"] });
  } catch {
    nativeDetector = undefined;
  }
}

function isLoopbackHost(host) {
  return host === "localhost" || host === "127.0.0.1";
}

function tokenFrom(text) {
  const trimmed = String(text || "").trim();
  if (validToken.test(trimmed)) return trimmed;
  try {
    const url = new URL(trimmed, location.origin);
    const token = url.searchParams.get("token");
    if (!token || !validToken.test(token) || url.pathname !== reader.dataset.markUrl) return null;
    if (url.origin === location.origin) return token;
    if (!isLoopbackHost(location.hostname) && isLoopbackHost(url.hostname)) return token;
    return null;
  } catch {
    return null;
  }
}

function openMark(token) {
  const target = new URL(reader.dataset.markUrl, location.origin);
  target.searchParams.set("token", token);
  location.assign(target.href);
}

function closeCamera() {
  attempt += 1;
  clearTimeout(timer);
  stream?.getTracks().forEach((track) => track.stop());
  stream = undefined;
  video.srcObject = null;
  video.hidden = true;
  stop.hidden = true;
  if (hasLiveCamera) {
    start.hidden = false;
    start.disabled = false;
  }
}

function handleDecoded(rawText) {
  const token = tokenFrom(rawText);
  if (token) {
    closeCamera();
    message.classList.remove("error-text");
    message.textContent = "QR code detected. Opening check-in…";
    openMark(token);
    return true;
  }
  message.classList.add("error-text");
  message.textContent = "Use a class QR code from this site.";
  return false;
}

function scanCanvas(source, sx, sy, sw, sh, maxSide) {
  const scale = Math.min(1, maxSide / Math.max(sw, sh));
  canvas.width = Math.max(1, Math.round(sw * scale));
  canvas.height = Math.max(1, Math.round(sh * scale));
  context.drawImage(source, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
  const frame = context.getImageData(0, 0, canvas.width, canvas.height);
  return window.jsQR(frame.data, frame.width, frame.height, { inversionAttempts: "attemptBoth" });
}

async function detectOnSource(source, width, height, singleFrame = false) {
  if (nativeDetector) {
    try {
      const codes = await nativeDetector.detect(source);
      if (codes?.length && codes[0].rawValue) return codes[0].rawValue;
    } catch {
      nativeDetector = undefined;
    }
  }
  await loadDecoder();
  if (singleFrame) {
    const passes = [
      [0, 0, width, height, 1200],
      [Math.round(width * 0.175), Math.round(height * 0.175), Math.round(width * 0.65), Math.round(height * 0.65), 900],
      [0, 0, width, height, 640],
    ];
    for (const [sx, sy, sw, sh, maxSide] of passes) {
      if (sw < 20 || sh < 20) continue;
      const hit = scanCanvas(source, sx, sy, sw, sh, maxSide);
      if (hit) return hit.data;
    }
    return null;
  }
  const hit = scanCanvas(source, 0, 0, width, height, 640);
  return hit ? hit.data : null;
}

async function findQr() {
  if (!stream) return;
  if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && video.videoWidth > 0) {
    try {
      const raw = await detectOnSource(video, video.videoWidth, video.videoHeight, false);
      if (raw && handleDecoded(raw)) return;
    } catch {
      // Keep polling on transient frame errors.
    }
  }
  if (stream) timer = setTimeout(findQr, 200);
}

function loadDecoder() {
  if (window.jsQR) return Promise.resolve();
  if (!decoder) {
    decoder = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = reader.dataset.decoderUrl;
      script.onload = resolve;
      script.onerror = () => {
        script.remove();
        decoder = undefined;
        reject(new Error("QR decoder unavailable"));
      };
      document.head.append(script);
    });
  }
  return decoder;
}

function loadImageFromFile(file) {
  if (typeof createImageBitmap === "function") {
    return createImageBitmap(file).then((bitmap) => ({
      source: bitmap,
      width: bitmap.width,
      height: bitmap.height,
      cleanup: () => bitmap.close?.(),
    }));
  }
  return new Promise((resolve, reject) => {
    const fileReader = new FileReader();
    fileReader.onload = () => {
      const img = new Image();
      img.onload = () => resolve({
        source: img,
        width: img.naturalWidth,
        height: img.naturalHeight,
        cleanup: () => {},
      });
      img.onerror = () => reject(new Error("Image could not be read"));
      img.src = fileReader.result;
    };
    fileReader.onerror = () => reject(new Error("File could not be read"));
    fileReader.readAsDataURL(file);
  });
}

start.addEventListener("click", async () => {
  const opening = ++attempt;
  start.disabled = true;
  stop.hidden = false;
  message.classList.remove("error-text");
  message.textContent = "Waiting for camera permission…";
  if (!hasLiveCamera) {
    closeCamera();
    message.textContent = "Live camera requires HTTPS. Tap Take QR photo to open your phone’s camera.";
    return;
  }
  try {
    await loadDecoder();
    if (opening !== attempt) return;
    const camera = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" } }, audio: false });
    if (opening !== attempt) {
      camera.getTracks().forEach((track) => track.stop());
      return;
    }
    stream = camera;
    video.srcObject = stream;
    video.hidden = false;
    start.hidden = true;
    message.textContent = "Align the class QR code inside the camera preview.";
    findQr();
  } catch {
    if (opening !== attempt) return;
    closeCamera();
    message.classList.add("error-text");
    message.textContent = "The camera could not start. Allow camera access, or tap Take QR photo.";
  }
});

capture.addEventListener("click", () => {
  fileInput.click();
});

fileInput.addEventListener("change", async () => {
  const file = fileInput.files?.[0];
  if (!file) return;
  closeCamera();
  capture.disabled = true;
  message.classList.remove("error-text");
  message.textContent = "Reading QR code from photo…";
  let loaded;
  try {
    loaded = await loadImageFromFile(file);
    const raw = await detectOnSource(loaded.source, loaded.width, loaded.height, true);
    if (raw) {
      handleDecoded(raw);
    } else {
      message.classList.add("error-text");
      message.textContent = "No class QR code was found in that photo. Move closer so the code fills the frame and try again.";
    }
  } catch {
    message.classList.add("error-text");
    message.textContent = "Could not read that photo. Try taking another picture of the QR code.";
  } finally {
    loaded?.cleanup();
    fileInput.value = "";
    capture.disabled = false;
  }
});

stop.addEventListener("click", () => {
  closeCamera();
  message.classList.remove("error-text");
  message.textContent = "Camera closed.";
  start.focus();
});

window.addEventListener("pagehide", closeCamera);

if (hasLiveCamera) {
  start.disabled = false;
} else {
  start.hidden = true;
  stage.hidden = true;
  capture.classList.remove("subtle");
  httpsTip.hidden = false;
  message.textContent = "Tap Take QR photo to open your phone’s camera directly over this local IP connection.";
}
capture.disabled = false;
