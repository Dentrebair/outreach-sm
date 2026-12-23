// Small behaviours on top of server-rendered pages; everything still works without scripts.

// Dark mode switch. The button stays hidden when scripts are off, because then it could do nothing.
(function () {
  var btn = document.getElementById("theme-toggle");
  if (!btn) return;
  var root = document.documentElement, system = window.matchMedia("(prefers-color-scheme: dark)");
  function dark() { return root.dataset.theme ? root.dataset.theme === "dark" : system.matches; }
  function show() { btn.setAttribute("aria-pressed", String(dark())); }
  btn.hidden = false;
  show();
  system.addEventListener("change", show);
  btn.addEventListener("click", function () {
    var next = dark() ? "light" : "dark";
    root.dataset.theme = next;
    try { localStorage.setItem("theme", next); } catch (e) {}
    show();
  });
})();

// Busy state: once a form is sent, its button says it is working and a second click is ignored, so a slow action
// (a playbook preview takes about a minute) is never run, or paid for, twice.
(function () {
  var note = document.getElementById("busy-note");
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (form.dataset.busy) { e.preventDefault(); return; }
    form.dataset.busy = "1";
    var used = e.submitter;
    form.querySelectorAll("button").forEach(function (b) {
      b.setAttribute("aria-disabled", "true");
      if (b === used) {
        b.setAttribute("aria-busy", "true");
        if (b.classList.contains("icon-btn")) return;          // an icon button keeps its icon, which turns while busy
        b.dataset.label = b.textContent; b.textContent = "Working…";
      }
    });
    if (note) note.textContent = used && used.value === "regenerate" ? "Writing a new version with the model. This takes up to a minute." : "Working on it. The page updates when it is done.";
  });
  // Coming back with the browser's Back button restores a page from memory: make its forms usable again.
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) return;
    document.querySelectorAll("form[data-busy]").forEach(function (form) {
      delete form.dataset.busy;
      form.querySelectorAll("button").forEach(function (b) {
        b.removeAttribute("aria-disabled"); b.removeAttribute("aria-busy");
        if (b.dataset.label) b.textContent = b.dataset.label;
      });
    });
    if (note) note.textContent = "";
  });
})();

// A tick box that applies itself (the image choice under an email): changing it sends its form. Without scripts the
// form shows an Apply button instead.
document.addEventListener("change", function (e) {
  var form = e.target.form;
  if (form && form.hasAttribute("data-autosubmit") && !form.dataset.busy) form.requestSubmit();
});

// D-070: pages showing work in progress reload themselves, unless you are typing or have changed something.
(function () {
  var el = document.querySelector("[data-refresh]");
  if (!el) return;
  var secs = parseInt(el.getAttribute("data-refresh"), 10) || 30, touched = false;
  document.addEventListener("input", function () { touched = true; });
  setInterval(function () {
    var a = document.activeElement, busy = a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName);
    if (!touched && !busy && !document.hidden) window.location.reload();
  }, secs * 1000);
})();

// D-078: Select all on the company list ticks every row that can be run.
document.addEventListener("change", function (e) {
  var name = e.target.getAttribute && e.target.getAttribute("data-select-all");
  if (!name || !e.target.form) return;
  var scope = document.getElementById(e.target.getAttribute("data-select-in") || "") || e.target.form;   // D-096: this page's rows
  scope.querySelectorAll('input[name="' + name + '"]').forEach(function (b) { b.checked = e.target.checked; });
});

// D-090: a delete button asks first; Cancel keeps the form from being sent.
document.addEventListener("click", function (e) {
  var b = e.target.closest && e.target.closest("[data-confirm]");
  if (b && !window.confirm(b.getAttribute("data-confirm"))) e.preventDefault();
});

// D-096: a company being worked on shows a ring instead of Run. Every 5 seconds the ring fills to the steps done; when a
// company's work ends (drafts ready, stopped, or waiting for you) the page reloads once to show what to do next.
(function () {
  var table = document.querySelector("[data-progress]");
  if (!table || !window.fetch) return;
  function tick() {
    var rings = table.querySelectorAll(".ring[data-company]");
    if (!rings.length) return;
    var ids = Array.prototype.map.call(rings, function (r) { return r.getAttribute("data-company"); });
    fetch(table.getAttribute("data-progress") + "?ids=" + ids.join(","), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        var ended = false;
        rings.forEach(function (ring) {
          var p = data[ring.getAttribute("data-company")];
          if (!p || !p.active) { ended = true; return; }
          ring.querySelector(".ring-fill").setAttribute("stroke-dasharray", p.percent + " 100");
          ring.setAttribute("aria-valuenow", p.percent);
          ring.setAttribute("title", "Working: " + p.step);
          var steps = table.querySelector('[data-steps="' + ring.getAttribute("data-company") + '"]');
          if (steps) steps.textContent = p.done + "/" + p.total + " steps";
        });
        if (ended) window.location.reload();
        else setTimeout(tick, 5000);
      })
      .catch(function () { setTimeout(tick, 15000); });
  }
  setTimeout(tick, 5000);
})();

// D-114: "Use the AI's subject" fills the subject field it names.
document.addEventListener("click", function (e) {
  var b = e.target.closest && e.target.closest("[data-fill]");
  if (!b) return;
  var f = document.getElementById(b.getAttribute("data-fill"));
  if (f) { f.value = b.getAttribute("data-value"); f.focus(); }
});

// D-114: "Select done" ticks every finished company (on any page of the list in view).
document.addEventListener("change", function (e) {
  var name = e.target.getAttribute && e.target.getAttribute("data-select-done");
  if (!name || !e.target.form) return;
  e.target.form.querySelectorAll('input[name="' + name + '"][data-done]').forEach(function (b) { b.checked = e.target.checked; });
});

// D-135: the Send selected ring fills as messages go. Every 5 seconds while the batch is busy; when it finishes the
// page reloads once to show each company's result.
(function () {
  var box = document.querySelector("[data-send-progress][data-busy]");
  if (!box || !window.fetch) return;
  var phase = box.querySelector('[aria-current="step"]');
  phase = phase ? phase.getAttribute("data-sp-phase") : null;
  function tick() {
    fetch(box.getAttribute("data-send-progress"), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        var b = data && data.batch;
        if (!b) return;
        if (b.finished) { window.location.reload(); return; }
        box.querySelector(".ring-fill").setAttribute("stroke-dasharray", b.percent + " 100");
        var ring = box.querySelector(".send-ring");
        ring.setAttribute("aria-valuenow", b.percent);
        ring.setAttribute("aria-label", b.headline);
        box.querySelector('[data-sp="count"]').textContent = b.done + "/" + b.of;
        box.querySelector('[data-sp="unit"]').textContent = b.phase === "enriching" ? "checked" : "sent";
        box.querySelector('[data-sp="headline"]').textContent = b.headline;
        box.querySelector('[data-sp="summary"]').textContent = b.summary;
        box.querySelectorAll("[data-sp-phase]").forEach(function (li) {
          if (li.getAttribute("data-sp-phase") === b.phase) li.setAttribute("aria-current", "step");
          else li.removeAttribute("aria-current");
        });
        if (b.phase !== phase) { phase = b.phase; window.location.reload(); return; }
        setTimeout(tick, 5000);
      })
      .catch(function () { setTimeout(tick, 15000); });
  }
  setTimeout(tick, 5000);
})();
