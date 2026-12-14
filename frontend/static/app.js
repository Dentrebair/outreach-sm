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
  scope.querySelectorAll('input[name="' + name + '"]').forEach(function (b) {
    if (!e.target.checked || b.offsetParent !== null) b.checked = e.target.checked;     // D-103: only the rows shown
  });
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
          if (steps) steps.textContent = p.done + " of " + p.total + " steps done";
        });
        if (!ended) return setTimeout(tick, 5000);
        var moved = document.getElementById("list-moved");     // D-103: a draft is open beside the list: never reload it
        if (document.querySelector("[data-pane-open]") && moved) moved.hidden = false;
        else window.location.reload();
      })
      .catch(function () { setTimeout(tick, 15000); });
  }
  setTimeout(tick, 5000);
})();

// D-103: the company list keeps its scroll position and filter when a company opens beside it.
(function () {
  var list = document.getElementById("list-scroll");
  if (!list || !window.sessionStorage) return;
  var key = "list:" + (list.getAttribute("data-key") || "");
  var show = sessionStorage.getItem(key + ":show");
  var pick = show && list.querySelector('.filters input[value="' + show + '"]');
  if (pick) pick.checked = true;
  var top = sessionStorage.getItem(key + ":top");
  if (top !== null) list.scrollTop = parseInt(top, 10) || 0;
  var cur = list.querySelector('.crow-main[aria-current="page"]');
  if (cur) {
    var r = cur.getBoundingClientRect(), box = list.getBoundingClientRect();
    if (r.top < box.top || r.bottom > box.bottom) cur.scrollIntoView({ block: "nearest" });
  }
  list.addEventListener("change", function (e) {
    if (e.target.name === "show") sessionStorage.setItem(key + ":show", e.target.value);
  });
  window.addEventListener("pagehide", function () { sessionStorage.setItem(key + ":top", String(list.scrollTop)); });
})();
