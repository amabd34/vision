// App-shell bootstrap shared by every page: registers the service worker so
// the app can be installed and opened offline, and reflects connectivity in a
// small, unobtrusive status pill.
"use strict";

(function () {
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/service-worker.js").catch(function () {
        // Registration only works over HTTPS or on localhost; failing here just
        // means the app runs online-only, which is a safe fallback.
      });
    });
  }

  function reflectConnectivity() {
    document.body.classList.toggle("is-offline", navigator.onLine === false);
  }
  window.addEventListener("online", reflectConnectivity);
  window.addEventListener("offline", reflectConnectivity);
  window.addEventListener("load", reflectConnectivity);
})();
