// Runs before the app: apply the saved theme so the page never flashes the wrong one.
(function () {
  try {
    var saved = localStorage.getItem("ri.theme");
    var dark = saved ? saved === "dark" : true;
    document.documentElement.classList.toggle("dark", dark);
  } catch (e) {
    /* storage unavailable: keep the default (dark) */
  }
})();
