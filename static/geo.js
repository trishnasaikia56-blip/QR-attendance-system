const form = document.querySelector("[data-geolocate]");
const button = form.querySelector("[data-geo-button]");
const status = form.querySelector("[data-geo-status]");

function bestPosition(target, timeout, onUpdate) {
  return new Promise((resolve, reject) => {
    let best;
    let finished = false;
    function complete(error) {
      if (finished) return;
      finished = true;
      navigator.geolocation.clearWatch(watch);
      clearTimeout(timer);
      if (best) resolve(best);
      else reject(error);
    }
    const watch = navigator.geolocation.watchPosition(({ coords }) => {
      if (finished) return;
      if (!best || coords.accuracy < best.accuracy) {
        best = coords;
        onUpdate(best);
      }
      if (best.accuracy <= target) complete();
    }, complete, { enableHighAccuracy: true, maximumAge: 0, timeout });
    const timer = setTimeout(() => complete({ code: 3 }), timeout);
  });
}

function geoMessage(error) {
  if (!window.isSecureContext) return "Location access requires HTTPS. Open your institution’s secure attendance link.";
  if (error?.code === 1) return "Location access was blocked. Allow it in the browser’s site settings and try again.";
  if (error?.code === 3) return "Location timed out. Turn on location services, move closer to a window and try again.";
  return "This device could not get a location. Check your location settings and try again.";
}

button.addEventListener("click", async () => {
  button.disabled = true;
  status.classList.remove("error-text");
  status.textContent = "Waiting for your device location…";
  try {
    if (!window.isSecureContext || !navigator.geolocation) throw new Error("Location unavailable");
    const maximum = Number(form.dataset.maxAccuracy);
    const found = await bestPosition(Math.min(maximum, 30), Number(form.dataset.timeout), (coords) => {
      status.textContent = "Current location accuracy is about " + Math.round(coords.accuracy) + " m.";
    });
    if (found.accuracy > maximum) {
      status.textContent = "Location is too imprecise (" + Math.round(found.accuracy) + " m). Move closer to a window and try again.";
      status.classList.add("error-text");
      button.disabled = false;
      return;
    }
    form.elements.lat.value = found.latitude;
    form.elements.lon.value = found.longitude;
    form.elements.accuracy.value = found.accuracy;
    status.textContent = form.dataset.saving;
    form.requestSubmit();
  } catch (error) {
    status.textContent = geoMessage(error);
    status.classList.add("error-text");
    button.disabled = false;
  }
});

window.addEventListener("pageshow", (event) => {
  if (event.persisted) {
    button.disabled = false;
    status.textContent = "";
  }
});
button.disabled = false;
