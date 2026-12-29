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

// D-138: work in progress updates in place, never by reloading the page. Every few seconds the page is fetched in the
// background and each [data-live] section whose content changed is swapped; open <details> stay open. A section you
// are using (typing in it, or with a box ticked in it) is left alone until you are done.
(function () {
  if (!window.fetch || !window.DOMParser || !document.querySelector("[data-live][id]")) return;
  function secs() {
    var all = document.querySelectorAll("[data-live][id]"), n = 60;
    all.forEach(function (el) { n = Math.min(n, parseInt(el.getAttribute("data-live"), 10) || 30); });
    return n;
  }
  function inUse(el) {
    var a = document.activeElement;
    if (a && el.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return true;
    // D-140: only a field you changed (a tick, a typed edit) holds the section; untouched text boxes don't
    return Array.prototype.some.call(el.querySelectorAll("input, textarea, select"), function (f) {
      if (f.type === "checkbox" || f.type === "radio") return f.checked !== f.defaultChecked;
      if (f.tagName === "SELECT") return Array.prototype.some.call(f.options, function (o) { return o.selected !== o.defaultSelected; });
      if (f.type === "hidden") return false;
      return f.value !== f.defaultValue;
    });
  }
  function swap(el, fresh) {
    el.setAttribute("data-live", fresh.getAttribute("data-live") || "30");
    if (el.innerHTML === fresh.innerHTML || inUse(el)) return;
    var open = Array.prototype.map.call(el.querySelectorAll("details"), function (d) { return d.open; });
    var bars = {};          // D-150: a progress bar moves from where it was to where it is now, not back from zero
    el.querySelectorAll("[data-bar]").forEach(function (b) { bars[b.getAttribute("data-bar")] = b.getAttribute("style"); });
    el.innerHTML = fresh.innerHTML;
    el.querySelectorAll("details").forEach(function (d, i) { if (open[i]) d.open = true; });
    el.querySelectorAll("[data-bar]").forEach(function (b) {
      var was = bars[b.getAttribute("data-bar")], now = b.getAttribute("style");
      if (was == null || was === now) return;
      b.setAttribute("style", was);
      void b.offsetWidth;
      b.setAttribute("style", now);
    });
    localTimes(el);
  }
  function tick() {
    if (document.hidden) { setTimeout(tick, secs() * 1000); return; }
    fetch(window.location.href, { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (html) {
          var doc = new DOMParser().parseFromString(html, "text/html");
          document.querySelectorAll("[data-live][id]").forEach(function (el) {
            var fresh = doc.getElementById(el.id);
            if (fresh) swap(el, fresh);
          });
        }
        setTimeout(tick, secs() * 1000);
      })
      .catch(function () { setTimeout(tick, 60000); });
  }
  setTimeout(tick, secs() * 1000);
})();

// D-138: times marked data-local-time show in your own time zone (the server writes them in UTC).
function localTimes(root) {
  (root || document).querySelectorAll("time[data-local-time]").forEach(function (t) {
    var d = new Date(t.getAttribute("datetime"));
    if (!isNaN(d)) t.textContent = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  });
}
localTimes();

// D-078: Select all on the company list ticks every row that can be run.
document.addEventListener("change", function (e) {
  var name = e.target.getAttribute && e.target.getAttribute("data-select-all");
  if (!name || !e.target.form) return;
  var scope = document.getElementById(e.target.getAttribute("data-select-in") || "") || e.target.form;   // D-096: this page's rows
  scope.querySelectorAll('input[name="' + name + '"]').forEach(function (b) {
    if (!b.closest("tr[hidden]")) b.checked = e.target.checked;     // D-148: only the rows shown by the picked days
  });
});

// D-148: picking days on a follow-up's calendar lists, and ticks, only the people whose last email went on them.
document.addEventListener("change", function (e) {
  var box = e.target.closest && e.target.closest("[data-cal-day]");
  if (!box) return;
  var cal = box.closest("[data-fu-cal]"), step = box.closest("[data-step]");
  var picked = Array.prototype.filter.call(cal.querySelectorAll("[data-cal-day]"), function (b) { return b.checked; })
    .map(function (b) { return b.getAttribute("data-cal-day"); });
  var shown = 0;
  step.querySelectorAll("tr[data-day]").forEach(function (tr) {
    var on = !picked.length || picked.indexOf(tr.getAttribute("data-day")) !== -1;
    tr.hidden = !on;
    var tick = tr.querySelector('td.pick input[type="checkbox"]');
    if (tick) tick.checked = picked.length > 0 && on;
    if (on) shown++;
  });
  var note = cal.querySelector("[data-cal-note]");
  if (note) note.textContent = picked.length
    ? shown + (shown === 1 ? " person" : " people") + " ticked from " + picked.length + (picked.length === 1 ? " day" : " days")
    : "Pick days to list and tick the people emailed on them.";
});

// D-090: a delete button asks first; Cancel keeps the form from being sent.
document.addEventListener("click", function (e) {
  var b = e.target.closest && e.target.closest("[data-confirm]");
  if (b && !window.confirm(b.getAttribute("data-confirm"))) e.preventDefault();
});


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


// D-149: a follow-up tile opens that follow-up in place (its link reloads the page without scripts).
document.addEventListener("click", function (e) {
  var tab = e.target.closest && e.target.closest("[data-step-tab]");
  if (!tab) return;
  e.preventDefault();
  var v = tab.getAttribute("data-step-tab");
  document.querySelectorAll("section[data-step]").forEach(function (s) { s.hidden = s.getAttribute("data-step") !== v; });
  document.querySelectorAll("[data-step-tab]").forEach(function (t) {
    if (t.getAttribute("data-step-tab") === v) t.setAttribute("aria-current", "true"); else t.removeAttribute("aria-current");
  });
  if (window.history && window.URL) {
    var u = new URL(window.location.href);
    u.searchParams.set("step", v); u.searchParams.delete("done"); u.searchParams.delete("saved");
    window.history.replaceState(null, "", u.toString());
  }
});
