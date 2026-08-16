// Offline upload queue for the payslip PWA.
//
// Flow: selecting files always stores them in an on-device IndexedDB queue
// first, then tries to sync to the Mac. Each queued item carries a stable
// client id so retries are idempotent (the server returns the existing
// document instead of duplicating it). A phone-side copy is deleted only after
// the Mac confirms it stored the upload.
"use strict";

(function () {
  if (!window.PayslipDB) return;  // no IndexedDB: fall back to the plain form

  var form = document.getElementById("upload-form");
  var fileInput = document.getElementById("file-input");
  var panel = document.getElementById("offline-queue");
  var listEl = document.getElementById("queue-list");
  var countEl = document.getElementById("queue-count");
  var emptyEl = document.getElementById("queue-empty");
  var authNotice = document.getElementById("queue-auth");
  var syncAllBtn = document.getElementById("queue-sync");
  var clearBtn = document.getElementById("queue-clear");
  if (!form || !panel) return;

  var metaCsrf = document.querySelector('meta[name="csrf-token"]');
  var csrf = metaCsrf ? metaCsrf.content : "";
  var syncing = false;

  function newClientId() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var a = new Uint8Array(16);
    (window.crypto || {}).getRandomValues && crypto.getRandomValues(a);
    return Array.prototype.map.call(a, function (b) {
      return ("0" + (b || Math.floor(Math.random() * 256)).toString(16)).slice(-2);
    }).join("");
  }

  function fmtBytes(n) {
    if (!n) return "";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  function fmtTime(ms) {
    try { return new Date(ms).toLocaleString(); } catch (e) { return ""; }
  }

  // --- Rendering ------------------------------------------------------------

  function render() {
    return PayslipDB.queueAll().then(function (items) {
      var pending = items.filter(function (r) { return r.status !== "done"; });
      countEl.textContent = String(pending.length);
      panel.hidden = items.length === 0;
      emptyEl.hidden = items.length !== 0;
      listEl.innerHTML = "";
      items.forEach(function (rec) {
        listEl.appendChild(renderItem(rec));
      });
      return items;
    });
  }

  function renderItem(rec) {
    var li = document.createElement("li");
    li.className = "queue-item queue-" + (rec.status || "waiting");

    var meta = document.createElement("div");
    meta.className = "queue-meta";
    var totalBytes = (rec.files || []).reduce(function (s, f) { return s + (f.size || 0); }, 0);
    var names = (rec.files || []).map(function (f) { return f.name; }).join(", ");
    var title = document.createElement("div");
    title.className = "queue-title";
    title.textContent = rec.files && rec.files.length > 1
      ? rec.files.length + " pages"
      : (names || "Upload");
    var sub = document.createElement("div");
    sub.className = "queue-sub";
    sub.textContent = fmtTime(rec.createdAt) + " \u00b7 " + fmtBytes(totalBytes);
    if (rec.files && rec.files.length > 1) sub.textContent += " \u00b7 " + names;
    meta.appendChild(title);
    meta.appendChild(sub);

    var status = document.createElement("span");
    status.className = "queue-status";
    var labels = {
      waiting: "Waiting to sync", uploading: "Uploading\u2026",
      done: "Uploaded", error: rec.error || "Failed",
    };
    status.textContent = labels[rec.status] || "Waiting to sync";

    var actions = document.createElement("div");
    actions.className = "queue-actions";
    if (rec.status === "done" && rec.docId) {
      var view = document.createElement("a");
      view.className = "btn small ghost";
      view.href = "/document/" + rec.docId;
      view.textContent = "View";
      actions.appendChild(view);
    }
    if (rec.status === "error" || rec.status === "waiting") {
      var retry = document.createElement("button");
      retry.className = "btn small ghost";
      retry.type = "button";
      retry.textContent = "Retry";
      retry.addEventListener("click", function () { syncItem(rec.id); });
      actions.appendChild(retry);
    }
    var remove = document.createElement("button");
    remove.className = "btn small ghost danger";
    remove.type = "button";
    remove.textContent = "Remove";
    remove.addEventListener("click", function () {
      PayslipDB.queueDelete(rec.id).then(render);
    });
    actions.appendChild(remove);

    li.appendChild(meta);
    li.appendChild(status);
    li.appendChild(actions);
    return li;
  }

  function showAuthNotice(show) {
    if (authNotice) authNotice.hidden = !show;
  }

  // --- Networking -----------------------------------------------------------

  function refreshCsrf() {
    return fetch("/api/csrf", { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { if (j && j.csrf_token) csrf = j.csrf_token; return csrf; })
      .catch(function () { return csrf; });
  }

  function buildForm(rec) {
    var fd = new FormData();
    (rec.files || []).forEach(function (f) { fd.append("files", f.blob, f.name); });
    fd.append("client_id", rec.id);
    fd.append("csrf_token", csrf);
    return fd;
  }

  function postUpload(rec, retried) {
    return fetch("/api/upload", {
      method: "POST", credentials: "same-origin", body: buildForm(rec),
    }).then(function (resp) {
      if (resp.status === 401) { return { auth: true }; }
      if (resp.status === 400 && !retried) {
        // Most likely a stale CSRF token after a long offline period.
        return refreshCsrf().then(function () { return postUpload(rec, true); });
      }
      return resp.json().then(function (j) { return { resp: resp, body: j }; },
        function () { return { resp: resp, body: null }; });
    });
  }

  // Sync a single queued record by id. Returns a promise resolving to a result.
  function syncItem(id) {
    return PayslipDB.queueGet(id).then(function (rec) {
      if (!rec || rec.status === "done") return { skipped: true };
      return PayslipDB.queueUpdate(id, { status: "uploading", error: null })
        .then(render)
        .then(function () { return postUpload(rec); })
        .then(function (out) {
          if (out && out.auth) {
            showAuthNotice(true);
            return PayslipDB.queueUpdate(id, { status: "waiting" }).then(render)
              .then(function () { return { auth: true }; });
          }
          var body = out && out.body;
          if (out && out.resp && out.resp.ok && body && body.doc_id) {
            showAuthNotice(false);
            // Confirmed stored on the Mac: safe to drop the phone-side copy.
            return PayslipDB.queueUpdate(id, { status: "done", docId: body.doc_id })
              .then(render)
              .then(function () {
                return PayslipDB.queueDelete(id).then(render);
              })
              .then(function () { return { docId: body.doc_id }; });
          }
          var msg = (body && body.error) || "Upload failed";
          return PayslipDB.queueUpdate(id, { status: "error", error: msg })
            .then(render).then(function () { return { error: msg }; });
        })
        .catch(function () {
          // Network failure: keep it queued for the next opportunity.
          return PayslipDB.queueUpdate(id, { status: "waiting" }).then(render)
            .then(function () { return { offline: true }; });
        });
    });
  }

  function syncAll() {
    if (syncing) return Promise.resolve();
    syncing = true;
    return fetch("/api/health", { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (health) {
        if (!health) { syncing = false; return; }  // offline: try again later
        if (!health.authed) { showAuthNotice(true); syncing = false; return; }
        showAuthNotice(false);
        return PayslipDB.queueAll().then(function (items) {
          var pending = items.filter(function (r) { return r.status !== "done"; });
          var chain = Promise.resolve();
          pending.forEach(function (rec) {
            chain = chain.then(function () { return syncItem(rec.id); });
          });
          return chain;
        }).then(function () { syncing = false; });
      });
  }

  // --- Enqueue on submit ----------------------------------------------------

  function enqueueSelected() {
    var files = fileInput && fileInput.files ? Array.prototype.slice.call(fileInput.files) : [];
    if (!files.length) return Promise.resolve(null);
    return Promise.all(files.map(function (f) {
      return { name: f.name, type: f.type, size: f.size, blob: f };
    })).then(function (stored) {
      var rec = {
        id: newClientId(), files: stored, status: "waiting",
        createdAt: Date.now(), error: null, docId: null,
      };
      return PayslipDB.queueAdd(rec).then(function () { return rec; });
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    enqueueSelected().then(function (rec) {
      if (fileInput) fileInput.value = "";
      return render().then(function () { return rec; });
    }).then(function (rec) {
      if (!rec) return;
      // Try to sync immediately; if it lands, jump to the document page.
      return syncItem(rec.id).then(function (result) {
        if (result && result.docId) {
          window.location.href = "/document/" + result.docId;
        }
      });
    });
  });

  if (syncAllBtn) syncAllBtn.addEventListener("click", function () { syncAll(); });
  if (clearBtn) clearBtn.addEventListener("click", function () {
    if (!window.confirm("Remove all queued files stored on this device?")) return;
    PayslipDB.queueClear().then(render).then(function () { showAuthNotice(false); });
  });

  // Opportunistic sync triggers (iOS has no true background sync).
  window.addEventListener("online", function () { syncAll(); });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") syncAll();
  });

  render().then(function (items) {
    if (items && items.some(function (r) { return r.status !== "done"; })) syncAll();
  });
})();
