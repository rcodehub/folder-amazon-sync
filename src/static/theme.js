// Applies the saved theme before first paint (classic script, no inline code: CSP).
(function () {
  try {
    var theme = localStorage.getItem("ias-theme");
    if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  } catch (e) { /* storage blocked: follow the system */ }
})();
