// Applies a saved light or dark choice before the first paint. Without a choice the page follows the system setting.
(function () {
  try {
    var t = localStorage.getItem("theme");
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  } catch (e) {}
})();
