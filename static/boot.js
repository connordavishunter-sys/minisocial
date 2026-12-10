// Runs before the page draws: apply the saved theme so it never flashes the wrong colours.
// (A separate file, not inline, because the page's security policy only allows this site's own scripts.)
try {
  const t = localStorage.getItem("theme");
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
} catch (e) {}
