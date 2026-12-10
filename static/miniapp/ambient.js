"use strict";

{
  const sceneRoot = document.documentElement;
  const stars = document.getElementById("sky-stars");
  const timeLabel = document.getElementById("scene-local-time");
  const localClock = new Intl.DateTimeFormat("ru", {hour: "2-digit", minute: "2-digit"});
  const phaseNames = {night: "Ночь", dawn: "Рассвет", day: "День", dusk: "Закат"};

  function updateSky() {
    const now = new Date();
    const hours = now.getHours() + now.getMinutes() / 60;
    const altitude = Math.sin((hours - 6) * Math.PI / 12);
    const daylight = Math.max(0, altitude);
    const darkness = 1 - Math.min(1, Math.max(0, (altitude + .13) / .42));
    const starVisibility = darkness.toFixed(3);
    const sunriseProgress = Math.min(1, Math.max(0, (hours - 6) / 12));
    const phase = hours < 5 || hours >= 20 ? "night" : hours < 7 ? "dawn" : hours < 17 ? "day" : "dusk";

    sceneRoot.dataset.skyPeriod = phase;
    sceneRoot.style.setProperty("--sky-daylight", daylight.toFixed(3));
    sceneRoot.style.setProperty("--sky-darkness", starVisibility);
    stars.toggleAttribute("data-day-hidden", Number(starVisibility) === 0);
    sceneRoot.style.setProperty("--sun-progress", sunriseProgress.toFixed(3));
    sceneRoot.style.setProperty("--sun-visibility", Math.min(1, Math.max(0, altitude * 5 + .72)).toFixed(3));
    timeLabel.textContent = phaseNames[phase] + " · " + localClock.format(now);
  }

  updateSky();
  setInterval(() => { if (!document.hidden) updateSky(); }, 30_000);
  document.addEventListener("visibilitychange", () => {
    sceneRoot.toggleAttribute("data-scene-hidden", document.hidden);
    if (!document.hidden) updateSky();
  });

  // Use stable coordinates so increasing the count leaves the existing stars in place.
  const starLimit = Number(document.getElementById("star-count").max);
  for (let i = 0; i < starLimit; i++) {
    const star = document.createElement("i");
    const across = 2 + Math.random() * 96;
    const down = 3 + (i % 4 + Math.random()) * 23;
    star.style.setProperty("--star-x", across + "%");
    star.style.setProperty("--star-y", down + "%");
    star.style.setProperty("--star-size", (i % 7 === 0 ? 5 : 2 + i % 2) + "px");
    star.style.setProperty("--star-period", (3 + (i * 7) % 13) / 2 + "s");
    star.style.setProperty("--star-delay", (-i * 0.39) + "s");
    stars.append(star);
  }
}

const bindSceneSettings = (() => {
  const sceneRoot = document.documentElement;
  const panel = document.getElementById("scene-settings");
  const stars = [...document.getElementById("sky-stars").children];
  const clouds = document.getElementById("sky-clouds");
  const nav = document.querySelector("nav");
  const cloudVariants = [...document.getElementById("sky-cloud-variants").content.children];
  const controls = [...panel.querySelectorAll("[data-scene-setting]")];
  let cloudDensity = 100;
  let storageKey;
  let lastCity = {};

  function fillSky(width) {
    const count = Math.min(40, Math.round(width * cloudDensity / 14000));
    if (count === clouds.children.length) return;

    while (clouds.children.length > count) clouds.lastElementChild.remove();
    for (let i = clouds.children.length; i < count; i++) {
      clouds.append(cloudVariants[i % cloudVariants.length].cloneNode(true));
    }

    [...clouds.children].forEach((cloud, index) => {
      const position = (index + .7) / count;
      cloud.style.setProperty("--cloud-phase", position);
      cloud.style.setProperty("--cloud-rest", position * 89 + "vw");
      cloud.style.setProperty("--cloud-offset", ((index * 5) % 17 - 8) / 100);
    });
  }

  new ResizeObserver(([entry]) => fillSky(entry.contentRect.width)).observe(clouds);
  new ResizeObserver(() => {
    clouds.parentElement.style.setProperty("--sky-dock-height", nav.offsetHeight + "px");
  }).observe(nav);

  function applySceneSettings() {
    const values = {};
    for (const control of controls) {
      const value = Number(control.value);
      const name = control.dataset.sceneSetting;
      values[name] = value;
      panel.querySelector(`output[for="${control.id}"]`).value =
        name === "starCount" ? String(value) : value + "%";
    }

    sceneRoot.style.setProperty("--cloud-rate", Math.max(.1, values.cloudSpeed / 100));
    sceneRoot.style.setProperty("--cloud-size", values.cloudSize / 100);
    sceneRoot.style.setProperty("--twinkle-rate", Math.max(.1, values.twinkleSpeed / 100));
    sceneRoot.toggleAttribute("data-clouds-still", values.cloudSpeed === 0);
    sceneRoot.toggleAttribute("data-stars-still", values.twinkleSpeed === 0);
    stars.forEach((star, index) => { star.hidden = index >= values.starCount; });
    if (cloudDensity !== values.cloudDensity) {
      cloudDensity = values.cloudDensity;
      fillSky(clouds.clientWidth);
    }

    const {buildingWidth, buildingHeight, buildingDensity} = values;
    if (buildingWidth !== lastCity.buildingWidth || buildingHeight !== lastCity.buildingHeight ||
        buildingDensity !== lastCity.buildingDensity) {
      lastCity = {buildingWidth, buildingHeight, buildingDensity};
      sceneRoot.style.setProperty("--city-height", Math.round(42 * buildingHeight / 100) + "px");
      document.dispatchEvent(new CustomEvent("city-settings", {detail: lastCity}));
    }
    return values;
  }

  function save() {
    const values = applySceneSettings();
    try { localStorage.setItem(storageKey, JSON.stringify(values)); }
    catch { /* The settings can still be adjusted for the session. */ }
  }

  panel.addEventListener("input", save);
  document.getElementById("scene-reset").onclick = () => {
    controls.forEach(control => { control.value = control.defaultValue; });
    save();
  };

  return key => {
    if (storageKey === key) return;
    storageKey = key;
    let stored;
    try { stored = JSON.parse(localStorage.getItem(key)); }
    catch { /* Invalid or unavailable storage falls back to the defaults. */ }
    for (const control of controls) {
      const saved = stored?.[control.dataset.sceneSetting];
      control.value = Number.isFinite(saved) ? saved : control.defaultValue;
    }
    applySceneSettings();
  };
})();
