// Tiny promise-based IndexedDB wrapper scoped to this app on the phone.
//
// Two stores:
//   - "queue":    payslip uploads waiting to reach the Mac. Each record keeps
//                 the original image/PDF Blobs plus metadata and status.
//   - "snapshot": the most recent dashboard payload, so the dashboard can be
//                 viewed offline (clearly labelled as a saved copy).
//
// Everything lives in app-scoped storage on the device and never leaves it
// except as an authenticated upload to your own Mac.
"use strict";

window.PayslipDB = (function () {
  var DB_NAME = "payslip-offline";
  var DB_VERSION = 1;
  var QUEUE = "queue";
  var SNAPSHOT = "snapshot";
  var dbPromise = null;

  function open() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise(function (resolve, reject) {
      if (!("indexedDB" in window)) {
        reject(new Error("IndexedDB is not available."));
        return;
      }
      var req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(QUEUE)) {
          db.createObjectStore(QUEUE, { keyPath: "id" });
        }
        if (!db.objectStoreNames.contains(SNAPSHOT)) {
          db.createObjectStore(SNAPSHOT, { keyPath: "key" });
        }
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
    });
    return dbPromise;
  }

  function tx(store, mode, run) {
    return open().then(function (db) {
      return new Promise(function (resolve, reject) {
        var t = db.transaction(store, mode);
        var os = t.objectStore(store);
        var out = run(os);
        t.oncomplete = function () { resolve(out && out.result !== undefined ? out.result : out); };
        t.onerror = function () { reject(t.error); };
        t.onabort = function () { reject(t.error); };
      });
    });
  }

  function reqValue(request) {
    // Helper so callers can `return reqValue(store.getAll())` inside tx().
    var box = {};
    request.onsuccess = function () { box.result = request.result; };
    return box;
  }

  return {
    // --- Upload queue -------------------------------------------------------
    queueAdd: function (record) {
      return tx(QUEUE, "readwrite", function (os) { return reqValue(os.put(record)); });
    },
    queueAll: function () {
      return tx(QUEUE, "readonly", function (os) { return reqValue(os.getAll()); })
        .then(function (list) {
          list = list || [];
          list.sort(function (a, b) { return (a.createdAt || 0) - (b.createdAt || 0); });
          return list;
        });
    },
    queueGet: function (id) {
      return tx(QUEUE, "readonly", function (os) { return reqValue(os.get(id)); });
    },
    queueUpdate: function (id, changes) {
      return this.queueGet(id).then(function (rec) {
        if (!rec) return null;
        Object.keys(changes).forEach(function (k) { rec[k] = changes[k]; });
        return tx(QUEUE, "readwrite", function (os) { return reqValue(os.put(rec)); });
      });
    },
    queueDelete: function (id) {
      return tx(QUEUE, "readwrite", function (os) { return reqValue(os.delete(id)); });
    },
    queueClear: function () {
      return tx(QUEUE, "readwrite", function (os) { return reqValue(os.clear()); });
    },

    // --- Dashboard snapshot -------------------------------------------------
    snapshotSet: function (payload) {
      return tx(SNAPSHOT, "readwrite", function (os) {
        return reqValue(os.put({ key: "dashboard", payload: payload, savedAt: Date.now() }));
      });
    },
    snapshotGet: function () {
      return tx(SNAPSHOT, "readonly", function (os) { return reqValue(os.get("dashboard")); });
    },
    snapshotClear: function () {
      return tx(SNAPSHOT, "readwrite", function (os) { return reqValue(os.delete("dashboard")); });
    },
  };
})();
