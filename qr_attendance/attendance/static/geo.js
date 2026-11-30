/* Location helpers shared by the student scan page and the teacher class page.
   getBestPosition() watches the GPS for a few seconds and returns the most precise reading,
   because the first reading on a phone is often blurry (tens of metres). */
function getBestPosition(options) {
  options = options || {};
  var targetAccuracy = options.targetAccuracy || 20;   // stop early once this precise (metres)
  var timeoutMs = options.timeoutMs || 10000;          // otherwise stop after this long
  return new Promise(function (resolve, reject) {
    if (!navigator.geolocation) {
      reject({ code: 2, message: "unsupported" });
      return;
    }
    var best = null, finished = false, watchId = null, timer = null;
    function stop() {
      finished = true;
      navigator.geolocation.clearWatch(watchId);
      clearTimeout(timer);
    }
    function finish() {
      if (finished) return;
      stop();
      if (best) resolve(best); else reject({ code: 3, message: "timeout" });
    }
    watchId = navigator.geolocation.watchPosition(function (pos) {
      var c = pos.coords;
      if (!best || c.accuracy < best.accuracy) {
        best = { lat: c.latitude, lon: c.longitude, accuracy: c.accuracy };
      }
      if (options.onUpdate) options.onUpdate(best);
      if (best.accuracy <= targetAccuracy) finish();
    }, function (err) {
      if (finished) return;
      if (best) { finish(); return; }
      stop();
      reject(err);
    }, { enableHighAccuracy: true, maximumAge: 0, timeout: timeoutMs });
    timer = setTimeout(finish, timeoutMs);
  });
}

function geoErrorMessage(err) {
  if (!window.isSecureContext) {
    return "Location only works on a secure (https) address. Ask the admin to open the app with an https link.";
  }
  if (err && err.code === 1) {
    return "Location is blocked. Allow location for this site (browser menu, Site settings, Location), " +
           "switch on your phone's location, then tap Try again.";
  }
  if (err && err.code === 3) {
    return "Finding your location took too long. Switch on GPS, stand near a window or the door, and tap Try again.";
  }
  return "Your device could not work out its position. Switch on location (GPS) and tap Try again.";
}
