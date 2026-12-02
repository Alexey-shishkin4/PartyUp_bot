"use strict";

(() => {
  const date = document.getElementById("edition-date");
  const format = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "short", year: "numeric"});
  let timer;
  function update() {
    clearTimeout(timer);
    if (document.hidden) return;
    const now = new Date();
    date.textContent = format.format(now);
    date.dateTime = [now.getFullYear(), String(now.getMonth() + 1).padStart(2, "0"),
      String(now.getDate()).padStart(2, "0")].join("-");
    const midnight = new Date(now);
    midnight.setHours(24, 0, 0, 0);
    timer = setTimeout(update, midnight - now);
  }
  document.addEventListener("visibilitychange", update);
  update();
})();
