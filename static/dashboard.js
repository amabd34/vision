// Local-only payroll dashboard. Fetches aggregated data from the same-origin
// API and renders everything with hand-built inline SVG so there is no CDN,
// no charting library, and no external network access whatsoever.
(function () {
  "use strict";

  var PALETTE = {
    gross: "#4f8cff",
    net: "#46c07a",
    cumulative: "#7c9cff",
    overtime: "#e0a34a",
    earnings: {
      festlohn: "#4f8cff",
      schichtzulage: "#46c07a",
      schmutzzulage: "#e0a34a",
      overtime: "#c678dd",
      urlaubsgeld: "#e5544b",
    },
    deductions: {
      lohnsteuer: "#4f8cff",
      solidaritaetszuschlag: "#8a94a6",
      kv: "#46c07a",
      rv: "#e0a34a",
      av: "#c678dd",
      pv: "#e5544b",
    },
  };
  var EARNING_LABELS = {
    festlohn: "Base pay",
    schichtzulage: "Shift allowance",
    schmutzzulage: "Dirt allowance",
    overtime: "Overtime",
    urlaubsgeld: "Holiday pay",
  };
  var DEDUCTION_LABELS = {
    lohnsteuer: "Income tax",
    solidaritaetszuschlag: "Solidarity",
    kv: "Health (KV)",
    rv: "Pension (RV)",
    av: "Unemploy. (AV)",
    pv: "Care (PV)",
  };

  var euro = new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR" });
  var num = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 2 });

  function money(v) { return v === null || v === undefined ? "—" : euro.format(v); }
  function number(v) { return v === null || v === undefined ? "—" : num.format(v); }
  function shortMonth(m) { return m || "—"; }

  var monthFmt = new Intl.DateTimeFormat("en", { month: "long", year: "numeric" });
  function longMonth(m) {
    if (!m) return "—";
    var parts = m.split("-");
    var d = new Date(Number(parts[0]), Number(parts[1]) - 1, 1);
    return isNaN(d) ? m : monthFmt.format(d);
  }

  // --- Tiny SVG helpers ------------------------------------------------------
  function svgEl(tag, attrs, children) {
    var ns = "http://www.w3.org/2000/svg";
    var el = document.createElementNS(ns, tag);
    for (var k in attrs) if (attrs[k] !== null && attrs[k] !== undefined) el.setAttribute(k, attrs[k]);
    (children || []).forEach(function (c) { el.appendChild(c); });
    return el;
  }
  function text(x, y, str, cls, anchor) {
    var t = svgEl("text", { x: x, y: y, class: cls || "axis-text", "text-anchor": anchor || "middle" });
    t.textContent = str;
    return t;
  }
  function chartSvg(width, height) {
    return svgEl("svg", { viewBox: "0 0 " + width + " " + height, role: "img" });
  }

  var W = 720, H = 300, PAD_L = 64, PAD_R = 16, PAD_T = 18, PAD_B = 40;
  function plotArea() {
    return { x0: PAD_L, y0: PAD_T, x1: W - PAD_R, y1: H - PAD_B, w: W - PAD_L - PAD_R, h: H - PAD_T - PAD_B };
  }
  function niceMax(v) {
    if (!v || v <= 0) return 1;
    var mag = Math.pow(10, Math.floor(Math.log10(v)));
    var n = v / mag;
    var step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
    return step * mag;
  }
  function yTicks(svg, area, maxV, fmt) {
    var count = 4;
    for (var i = 0; i <= count; i++) {
      var val = (maxV / count) * i;
      var y = area.y1 - (area.h * i) / count;
      svg.appendChild(svgEl("line", { class: "grid-line", x1: area.x0, y1: y, x2: area.x1, y2: y }));
      svg.appendChild(text(area.x0 - 8, y + 3, fmt(val), "axis-text", "end"));
    }
  }
  function xLabels(svg, area, labels) {
    var n = labels.length;
    var every = Math.ceil(n / 12);
    labels.forEach(function (lab, i) {
      if (i % every !== 0 && i !== n - 1) return;
      var x = n === 1 ? (area.x0 + area.x1) / 2 : area.x0 + (area.w * i) / (n - 1);
      svg.appendChild(text(x, area.y1 + 16, lab, "axis-text", "middle"));
    });
  }
  function bandX(area, i, n) {
    var band = area.w / n;
    return { center: area.x0 + band * i + band / 2, band: band };
  }

  // --- Charts ----------------------------------------------------------------
  function lineChart(container, months, series, fmt) {
    container.textContent = "";
    var area = plotArea();
    var svg = chartSvg(W, H);
    var maxV = niceMax(Math.max.apply(null, [1].concat(
      series.flatMap(function (s) { return months.map(function (m) { return s.value(m) || 0; }); })
    )));
    yTicks(svg, area, maxV, fmt);
    svg.appendChild(svgEl("line", { class: "axis-line", x1: area.x0, y1: area.y1, x2: area.x1, y2: area.y1 }));
    var n = months.length;
    series.forEach(function (s) {
      var pts = [];
      months.forEach(function (m, i) {
        var v = s.value(m);
        if (v === null || v === undefined) return;
        var x = n === 1 ? (area.x0 + area.x1) / 2 : area.x0 + (area.w * i) / (n - 1);
        var y = area.y1 - (area.h * v) / maxV;
        pts.push([x, y]);
      });
      if (pts.length) {
        svg.appendChild(svgEl("polyline", {
          fill: "none", stroke: s.color, "stroke-width": 2.5,
          "stroke-linejoin": "round", "stroke-linecap": "round",
          points: pts.map(function (p) { return p[0] + "," + p[1]; }).join(" "),
        }));
        pts.forEach(function (p) {
          svg.appendChild(svgEl("circle", { class: "point-dot", cx: p[0], cy: p[1], r: 3.5, fill: s.color }));
        });
      }
    });
    xLabels(svg, area, months.map(function (m) { return m.month.slice(2); }));
    container.appendChild(svg);
  }

  function areaChart(container, months, valueFn, color, fmt) {
    container.textContent = "";
    var area = plotArea();
    var svg = chartSvg(W, H);
    var vals = months.map(valueFn);
    var maxV = niceMax(Math.max.apply(null, [1].concat(vals.map(function (v) { return v || 0; }))));
    yTicks(svg, area, maxV, fmt);
    svg.appendChild(svgEl("line", { class: "axis-line", x1: area.x0, y1: area.y1, x2: area.x1, y2: area.y1 }));
    var n = months.length;
    var pts = [];
    months.forEach(function (m, i) {
      var v = valueFn(m); if (v === null || v === undefined) return;
      var x = n === 1 ? (area.x0 + area.x1) / 2 : area.x0 + (area.w * i) / (n - 1);
      pts.push([x, area.y1 - (area.h * v) / maxV]);
    });
    if (pts.length) {
      var poly = pts.map(function (p) { return p[0] + "," + p[1]; }).join(" ");
      var fillPts = area.x0 + "," + area.y1 + " " + poly + " " + pts[pts.length - 1][0] + "," + area.y1;
      svg.appendChild(svgEl("polygon", { points: fillPts, fill: color, opacity: 0.16 }));
      svg.appendChild(svgEl("polyline", { fill: "none", stroke: color, "stroke-width": 2.5, points: poly }));
      pts.forEach(function (p) { svg.appendChild(svgEl("circle", { class: "point-dot", cx: p[0], cy: p[1], r: 3, fill: color })); });
    }
    xLabels(svg, area, months.map(function (m) { return m.month.slice(2); }));
    container.appendChild(svg);
  }

  function barChart(container, months, valueFn, color, fmt) {
    container.textContent = "";
    var area = plotArea();
    var svg = chartSvg(W, H);
    var maxV = niceMax(Math.max.apply(null, [1].concat(months.map(function (m) { return valueFn(m) || 0; }))));
    yTicks(svg, area, maxV, fmt);
    svg.appendChild(svgEl("line", { class: "axis-line", x1: area.x0, y1: area.y1, x2: area.x1, y2: area.y1 }));
    var n = months.length;
    months.forEach(function (m, i) {
      var v = valueFn(m); if (!v) return;
      var b = bandX(area, i, n);
      var bw = Math.min(b.band * 0.62, 46);
      var barH = (area.h * v) / maxV;
      svg.appendChild(svgEl("rect", {
        x: b.center - bw / 2, y: area.y1 - barH, width: bw, height: barH, rx: 3, fill: color,
      }));
    });
    xLabels(svg, area, months.map(function (m) { return m.month.slice(2); }));
    container.appendChild(svg);
  }

  function stackedBar(container, months, keys, palette, groupField) {
    container.textContent = "";
    var area = plotArea();
    var svg = chartSvg(W, H);
    var totals = months.map(function (m) {
      return keys.reduce(function (s, k) { return s + (m[groupField][k] || 0); }, 0);
    });
    var maxV = niceMax(Math.max.apply(null, [1].concat(totals)));
    yTicks(svg, area, maxV, function (v) { return euro.format(v); });
    svg.appendChild(svgEl("line", { class: "axis-line", x1: area.x0, y1: area.y1, x2: area.x1, y2: area.y1 }));
    var n = months.length;
    months.forEach(function (m, i) {
      var b = bandX(area, i, n);
      var bw = Math.min(b.band * 0.62, 46);
      var yCursor = area.y1;
      keys.forEach(function (k) {
        var v = m[groupField][k]; if (!v) return;
        var segH = (area.h * v) / maxV;
        svg.appendChild(svgEl("rect", {
          x: b.center - bw / 2, y: yCursor - segH, width: bw, height: segH, fill: palette[k],
        }));
        yCursor -= segH;
      });
    });
    xLabels(svg, area, months.map(function (m) { return m.month.slice(2); }));
    container.appendChild(svg);
  }

  function renderLegend(container, keys, palette, labels) {
    container.textContent = "";
    keys.forEach(function (k) {
      var item = document.createElement("span");
      item.className = "legend-item";
      // Use an SVG rect (presentation attribute) instead of an inline style
      // attribute so we stay compatible with the strict Content-Security-Policy.
      var swatch = chartSvg(12, 12);
      swatch.setAttribute("class", "legend-swatch");
      swatch.appendChild(svgEl("rect", { x: 0, y: 0, width: 12, height: 12, rx: 3, fill: palette[k] }));
      item.appendChild(swatch);
      item.appendChild(document.createTextNode(labels[k] || k));
      container.appendChild(item);
    });
  }

  // --- Summary + identity + table -------------------------------------------
  function metric(label, value, sub, cls) {
    var card = document.createElement("div");
    card.className = "metric" + (cls ? " " + cls : "");
    var l = document.createElement("div"); l.className = "metric-label"; l.textContent = label;
    var v = document.createElement("div"); v.className = "metric-value"; v.textContent = value;
    card.appendChild(l); card.appendChild(v);
    if (sub) { var s = document.createElement("div"); s.className = "metric-sub"; s.textContent = sub; card.appendChild(s); }
    return card;
  }

  function renderSummary(data) {
    var t = data.totals;
    var grid = document.getElementById("summary-cards");
    grid.textContent = "";
    grid.appendChild(metric("Months", String(t.months), "payslips on record"));
    grid.appendChild(metric("Total gross", money(t.gross), "avg " + money(t.avg_gross), "accent"));
    grid.appendChild(metric("Total net paid", money(t.net_paid), "avg " + money(t.avg_net), "good"));
    grid.appendChild(metric("Net ratio", t.net_ratio !== null ? Math.round(t.net_ratio * 1000) / 10 + " %" : "—", "of gross kept"));
    grid.appendChild(metric("Total deductions", money(t.deductions_total), "tax + social"));
    grid.appendChild(metric("Overtime", number(t.overtime_hours) + " h", money(t.overtime_amount)));
    var conf = data.quality.mean_confidence;
    grid.appendChild(metric("OCR confidence", conf !== null ? conf + " %" : "—",
      data.quality.months_with_warnings + " month(s) with gaps"));
  }

  function identityItem(label, value) {
    var wrap = document.createElement("div");
    wrap.className = "identity-item";
    var l = document.createElement("span"); l.className = "label"; l.textContent = label;
    var v = document.createElement("span"); v.className = "value"; v.textContent = value || "—";
    wrap.appendChild(l); wrap.appendChild(v);
    return wrap;
  }

  function breakdownList(title, entries) {
    // entries: array of [label, value] pairs; null values are skipped.
    var wrap = document.createElement("div");
    wrap.className = "breakdown";
    var h = document.createElement("h3");
    h.className = "breakdown-title";
    h.textContent = title;
    wrap.appendChild(h);
    var any = false;
    entries.forEach(function (pair) {
      if (pair[1] === null || pair[1] === undefined) return;
      any = true;
      var row = document.createElement("div");
      row.className = "breakdown-row";
      var l = document.createElement("span"); l.className = "breakdown-label"; l.textContent = pair[0];
      var v = document.createElement("span"); v.className = "breakdown-value"; v.textContent = money(pair[1]);
      row.appendChild(l); row.appendChild(v);
      wrap.appendChild(row);
    });
    if (!any) {
      var empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "None detected.";
      wrap.appendChild(empty);
    }
    return wrap;
  }

  function renderLatest(data) {
    var section = document.getElementById("latest-month");
    section.textContent = "";
    if (!data.months.length) { section.hidden = true; return; }
    var m = data.months[data.months.length - 1];  // months are sorted ascending

    var header = document.createElement("div");
    header.className = "latest-head";
    var title = document.createElement("h2");
    title.textContent = "Latest month · " + longMonth(m.month);
    header.appendChild(title);
    if (m.document_id) {
      var link = document.createElement("a");
      link.className = "link";
      link.href = "document/" + m.document_id;
      link.textContent = "View source document";
      header.appendChild(link);
    }
    section.appendChild(header);

    var grid = document.createElement("div");
    grid.className = "cards-grid";
    grid.appendChild(metric("Gross", money(m.gross), null, "accent"));
    grid.appendChild(metric("Net paid", money(m.net_paid), null, "good"));
    var ded = m.deductions || {};
    var dedTotal = ["lohnsteuer", "solidaritaetszuschlag", "kv", "rv", "av", "pv"]
      .reduce(function (s, k) { return ded[k] != null ? s + ded[k] : s; }, 0);
    var hasDed = ["lohnsteuer", "solidaritaetszuschlag", "kv", "rv", "av", "pv"]
      .some(function (k) { return ded[k] != null; });
    grid.appendChild(metric("Deductions", hasDed ? money(Math.round(dedTotal * 100) / 100) : "—"));
    grid.appendChild(metric("Overtime", number(m.overtime_hours) + " h",
      m.overtime_amount != null ? money(m.overtime_amount) : null));
    section.appendChild(grid);

    var breakdowns = document.createElement("div");
    breakdowns.className = "breakdowns";
    var e = m.earnings || {};
    breakdowns.appendChild(breakdownList("Earnings", [
      ["Base pay", e.festlohn],
      ["Shift allowance", e.schichtzulage],
      ["Dirt allowance", e.schmutzzulage],
      ["Overtime", e.overtime],
      ["Holiday pay", e.urlaubsgeld],
    ]));
    breakdowns.appendChild(breakdownList("Deductions", [
      ["Income tax", ded.lohnsteuer],
      ["Solidarity", ded.solidaritaetszuschlag],
      ["Health (KV)", ded.kv],
      ["Pension (RV)", ded.rv],
      ["Unemployment (AV)", ded.av],
      ["Care (PV)", ded.pv],
    ]));
    section.appendChild(breakdowns);

    if (m.error) {
      var warn = document.createElement("p");
      warn.className = "error-text";
      warn.textContent = "This month had an OCR error — values may be missing.";
      section.appendChild(warn);
    } else if (m.warnings && m.warnings.length) {
      var note = document.createElement("p");
      note.className = "muted caption";
      note.textContent = m.warnings.length + " field(s) could not be read for this month.";
      section.appendChild(note);
    }

    section.hidden = false;
  }

  function renderIdentity(data) {
    var bar = document.getElementById("identity-bar");
    bar.textContent = "";
    var e = data.employee, emp = data.employer;
    bar.appendChild(identityItem("Employee", e.name));
    bar.appendChild(identityItem("Personal no.", e.personal_number));
    bar.appendChild(identityItem("Tax class", e.tax_class));
    bar.appendChild(identityItem("Health insurance", e.health_insurance));
    bar.appendChild(identityItem("SV number", e.social_security_number));
    bar.appendChild(identityItem("IBAN", e.iban));
    bar.appendChild(identityItem("Employer", emp.name));
  }

  function cell(value, cls) {
    var td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = value;
    return td;
  }

  function renderTable(data) {
    var table = document.getElementById("detail-table");
    table.textContent = "";
    var head = document.createElement("thead");
    var hr = document.createElement("tr");
    ["Month", "Gross", "Net", "Cumul.", "OT h", "Tax", "KV", "RV", "AV", "PV", "Quality"].forEach(function (h, i) {
      var th = document.createElement("th");
      th.textContent = h;
      if (i >= 1 && i <= 9) th.className = "num";
      hr.appendChild(th);
    });
    head.appendChild(hr); table.appendChild(head);
    var body = document.createElement("tbody");
    data.months.forEach(function (m) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(shortMonth(m.month)));
      tr.appendChild(cell(money(m.gross), "num"));
      tr.appendChild(cell(money(m.net_paid), "num"));
      tr.appendChild(cell(money(m.cumulative_gross), "num"));
      tr.appendChild(cell(number(m.overtime_hours), "num"));
      tr.appendChild(cell(money(m.deductions.lohnsteuer), "num"));
      tr.appendChild(cell(money(m.deductions.kv), "num"));
      tr.appendChild(cell(money(m.deductions.rv), "num"));
      tr.appendChild(cell(money(m.deductions.av), "num"));
      tr.appendChild(cell(money(m.deductions.pv), "num"));
      var q = document.createElement("td");
      if (m.error) { q.textContent = "OCR error"; q.className = "error-text"; }
      else if (m.warnings && m.warnings.length) { q.textContent = m.warnings.length + " gaps"; q.className = "warn"; }
      else { q.textContent = "complete"; q.className = "ok"; }
      tr.appendChild(q);
      body.appendChild(tr);
    });
    table.appendChild(body);
  }

  function render(data) {
    document.getElementById("dash-subtitle").textContent =
      data.totals.months + " month(s) aggregated from all uploads · generated " +
      data.generated_at.replace("T", " ");
    renderIdentity(data);
    renderLatest(data);
    renderSummary(data);

    var months = data.months;
    lineChart(document.getElementById("chart-grossnet"), months, [
      { color: PALETTE.gross, value: function (m) { return m.gross; } },
      { color: PALETTE.net, value: function (m) { return m.net_paid; } },
    ], function (v) { return Math.round(v); });

    areaChart(document.getElementById("chart-cumulative"), months,
      function (m) { return m.cumulative_gross; }, PALETTE.cumulative, function (v) { return Math.round(v); });

    barChart(document.getElementById("chart-overtime"), months,
      function (m) { return m.overtime_hours; }, PALETTE.overtime, function (v) { return Math.round(v); });

    var earnKeys = ["festlohn", "schichtzulage", "schmutzzulage", "overtime", "urlaubsgeld"];
    stackedBar(document.getElementById("chart-earnings"), months, earnKeys, PALETTE.earnings, "earnings");
    renderLegend(document.getElementById("legend-earnings"), earnKeys, PALETTE.earnings, EARNING_LABELS);

    var dedKeys = ["lohnsteuer", "kv", "rv", "av", "pv", "solidaritaetszuschlag"];
    stackedBar(document.getElementById("chart-deductions"), months, dedKeys, PALETTE.deductions, "deductions");
    renderLegend(document.getElementById("legend-deductions"), dedKeys, PALETTE.deductions, DEDUCTION_LABELS);

    renderTable(data);
    document.getElementById("quality-note").textContent =
      "Values are OCR estimates — verify against the original scans.";

    document.getElementById("dash-content").hidden = false;
  }

  function showEmpty() { document.getElementById("dash-empty").hidden = false;
    document.getElementById("dash-subtitle").textContent = "Nothing to show yet."; }
  function showError(msg) {
    document.getElementById("dash-error").hidden = false;
    document.getElementById("dash-error-text").textContent = msg;
    document.getElementById("dash-subtitle").textContent = "Something went wrong.";
  }

  function showOfflineBanner(savedAt) {
    var banner = document.getElementById("dash-offline");
    if (!banner) return;
    var when = "";
    try { when = new Date(savedAt).toLocaleString(); } catch (e) { when = ""; }
    banner.textContent = "Offline \u00b7 showing a saved copy from " + when +
      ". Reconnect to your Mac for current figures.";
    banner.hidden = false;
  }

  function saveSnapshot(data) {
    if (window.PayslipDB) { PayslipDB.snapshotSet(data).catch(function () {}); }
  }

  function renderFromSnapshot() {
    if (!window.PayslipDB) { showError("The dashboard is unavailable offline."); return; }
    PayslipDB.snapshotGet().then(function (rec) {
      if (rec && rec.payload && rec.payload.months && rec.payload.months.length) {
        showOfflineBanner(rec.savedAt);
        render(rec.payload);
      } else {
        showError("No saved dashboard is available offline yet.");
      }
    }).catch(function () { showError("No saved dashboard is available offline yet."); });
  }

  fetch("api/dashboard", { headers: { Accept: "application/json" } })
    .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
    .then(function (data) {
      if (!data.months || data.months.length === 0) {
        saveSnapshot(data);  // remember the empty state too, so it's accurate
        showEmpty();
        return;
      }
      saveSnapshot(data);
      render(data);
    })
    .catch(function () { renderFromSnapshot(); });
})();
