// Poll the local status endpoint until processing finishes, then reload once
// so the server can render the full results table. Same-origin only.
(function () {
  "use strict";
  var root = document.getElementById("doc-root");
  if (!root) return;
  var statusUrl = root.getAttribute("data-status-url");
  var label = document.getElementById("status-label");
  var progressText = document.getElementById("progress-text");

  var current = label ? label.textContent.trim() : "";
  if (current === "done" || current === "error") return;

  function render(data) {
    if (label && data.status) {
      label.textContent = data.status;
      label.className = "status status-" + data.status;
    }
    if (progressText) {
      if (data.pages_total) {
        var done = data.pages_done || 0;
        progressText.textContent = "Page " + done + " of " + data.pages_total;
      } else {
        progressText.textContent = "Preparing…";
      }
    }
  }

  function poll() {
    fetch(statusUrl, { headers: { "Accept": "application/json" } })
      .then(function (resp) { return resp.json(); })
      .then(function (data) {
        render(data);
        if (data.status === "done" || data.status === "error") {
          window.location.reload();
        } else {
          setTimeout(poll, 1500);
        }
      })
      .catch(function () {
        setTimeout(poll, 3000);
      });
  }

  poll();
})();
