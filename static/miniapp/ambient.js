"use strict";

{
  const sceneRoot = document.documentElement;
  const stars = document.getElementById("sky-stars");
  const timeLabel = document.getElementById("scene-local-time");
  const timeControl = document.getElementById("sun-time");
  const timeOutput = document.getElementById("sun-time-value");
  const autoTime = document.getElementById("sun-time-auto");
  const phaseNames = {night: "Ночь", dawn: "Рассвет", day: "День", dusk: "Закат"};
  let previewMinutes;

  function updateSky() {
    const now = new Date();
    const minutes = previewMinutes ?? (now.getHours() * 60 + now.getMinutes());
    const hours = minutes / 60;
    const angle = (hours - 6) * Math.PI / 12;
    const altitude = Math.sin(angle);
    const daylight = Math.max(0, altitude);
    const darkness = 1 - Math.min(1, Math.max(0, (altitude + .13) / .42));
    const twilight = Math.max(0, 1 - Math.abs(altitude) / .35);
    const phase = hours < 5 || hours >= 20 ? "night" : hours < 7 ? "dawn" : hours < 17 ? "day" : "dusk";
    const time = [Math.floor(hours), minutes % 60].map(part => String(part).padStart(2, "0")).join(":");

    sceneRoot.dataset.skyPeriod = phase;
    sceneRoot.style.setProperty("--sky-daylight", daylight.toFixed(3));
    sceneRoot.style.setProperty("--sky-darkness", darkness.toFixed(3));
    sceneRoot.style.setProperty("--sky-twilight", twilight.toFixed(3));
    stars.toggleAttribute("data-day-hidden", darkness === 0);
    sceneRoot.style.setProperty("--sun-altitude", altitude.toFixed(4));
    sceneRoot.style.setProperty("--sun-visibility", Math.min(1, Math.max(0, altitude * 5 + .72)).toFixed(3));
    timeControl.value = String(minutes);
    timeControl.setAttribute("aria-valuetext", time);
    timeOutput.value = time;
    timeLabel.textContent = phaseNames[phase] + " · " + time;
    autoTime.disabled = previewMinutes === undefined;
  }

  function useLocalTime() {
    previewMinutes = undefined;
    updateSky();
  }

  timeControl.addEventListener("input", () => {
    previewMinutes = timeControl.valueAsNumber;
    updateSky();
  });
  autoTime.addEventListener("click", useLocalTime);
  document.getElementById("scene-reset").addEventListener("click", useLocalTime);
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
  const backgroundDots = document.getElementById("background-dots");
  const cloudHeights = [.16, .27, .38, .5, .62, .73, .84];
  const svgNamespace = "http://www.w3.org/2000/svg";
  const recentContours = new Set();
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const defaultCloudInterval = Number(document.getElementById("cloud-shape-interval").defaultValue);
  let cloudSeed = Math.floor(Math.random() * 0x100000000);
  let cloudDensity = 100;
  let cloudMotionRate = 1;
  let cloudShapeRate = 1;
  let storageKey;
  let lastCity = {};

  function applyCloudRate() {
    for (const animation of clouds.getAnimations({subtree: true})) {
      animation.updatePlaybackRate(animation.animationName === "cloud-frame" ? cloudShapeRate : cloudMotionRate);
    }
  }

  function cloudRandom(min, max) {
    cloudSeed = (Math.imul(1664525, cloudSeed) + 1013904223) >>> 0;
    return min + (max - min) * cloudSeed / 0x100000000;
  }

  function cloudPath(top, bottom) {
    const upper = top.map(y => `V${y}h2`).join("");
    const lower = bottom.slice().reverse().map(y => `V${y}h-2`).join("");
    return `M0 ${top[0]}${upper}${lower}Z`;
  }

  function paintCloud(frame, depth) {
    let profile;
    let contour;
    do {
      // Overlapping elliptical lobes are sampled in two-pixel columns to give the cloud a stepped edge.
      const lobes = [
        [cloudRandom(.22, .37), cloudRandom(.13, .25), cloudRandom(9, 17)],
        [cloudRandom(.4, .61), cloudRandom(.17, .3), cloudRandom(16, 23)],
        [cloudRandom(.65, .82), cloudRandom(.12, .24), cloudRandom(7, 17)],
      ];
      const left = cloudRandom(0, .13);
      const right = cloudRandom(.88, 1);
      profile = Array.from({length: 48}, (_, column) => {
        const x = ((column + .5) / 48 - left) / (right - left);
        const base = 5 * Math.max(0, Math.min(1, x * 7, (1 - x) * 7));
        const height = Math.max(base, ...lobes.map(([center, radius, peak]) => {
          const across = (x - center) / radius;
          return peak * Math.sqrt(Math.max(0, 1 - across * across));
        }));
        return Math.round(height * depth / 2) * 2;
      });
      contour = profile.join(",");
    } while (recentContours.has(contour));
    recentContours.add(contour);
    if (recentContours.size > 512) recentContours.delete(recentContours.values().next().value);

    const top = profile.map(height => 24 - height);
    const lightEdge = profile.map((height, column) => {
      const shaded = Math.round(height * (.48 + .18 * column / profile.length) / 2) * 2;
      return 24 - shaded;
    });
    frame.firstElementChild.setAttribute("d", cloudPath(top, profile.map(() => 24)));
    frame.children[1].setAttribute("d", cloudPath(top, lightEdge));
    const rim = top.map((y, i) => Math.min(lightEdge[i], y + (i % 5 === 0 ? 4 : 2)));
    frame.lastElementChild.setAttribute("d", cloudPath(top, rim));
  }

  function makeCloud(variant) {
    const cloud = variant.cloneNode(true);
    cloud.style.setProperty("--cloud-frame-phase", Math.random());
    const depth = Number(cloud.dataset.cloudDepth);
    for (let index = 0; index < 2; index++) {
      const frame = document.createElementNS(svgNamespace, "g");
      frame.setAttribute("class", "cloud-frame");
      for (const layer of ["cloud-shade", "cloud-light", "cloud-rim"]) {
        const path = document.createElementNS(svgNamespace, "path");
        path.setAttribute("class", layer);
        frame.append(path);
      }
      paintCloud(frame, depth);
      cloud.append(frame);
    }
    return cloud;
  }

  function shuffledSlots(count) {
    const slots = Array.from({length: count}, (_, index) => index);
    for (let index = count - 1; index > 0; index--) {
      const swap = Math.floor(Math.random() * (index + 1));
      [slots[index], slots[swap]] = [slots[swap], slots[index]];
    }
    return slots;
  }

  function fillSky(width) {
    const count = Math.min(40, Math.round(width * cloudDensity / 14000));
    if (count === clouds.children.length) return;

    while (clouds.children.length > count) clouds.lastElementChild.remove();
    for (let i = clouds.children.length; i < count; i++) {
      clouds.append(makeCloud(cloudVariants[i % cloudVariants.length]));
    }

    const horizontalSlots = shuffledSlots(count);
    const verticalSlots = shuffledSlots(count);
    [...clouds.children].forEach((cloud, index) => {
      const position = (horizontalSlots[index] + .7) / count;
      cloud.style.setProperty("--cloud-phase", position);
      cloud.style.setProperty("--cloud-rest", position * 89 + "vw");
      cloud.style.setProperty("--cloud-y", .16 + .68 * (verticalSlots[index] + .5) / count);
    });
    applyCloudRate();
  }

  clouds.addEventListener("animationiteration", ({animationName, target}) => {
    if (animationName === "cloud-frame") {
      const cloud = target.parentElement;
      const retired = target.previousElementSibling ?? cloud.lastElementChild;
      // The new frame has just become opaque. Replace its predecessor while it is fully hidden.
      if (Number(getComputedStyle(retired).opacity) <= .001) paintCloud(retired, Number(cloud.dataset.cloudDepth));
      return;
    }
    if (animationName !== "cloud-crossing" || target.parentElement !== clouds) return;
    const cloud = target;
    // At the start of the next pass the cloud is just outside the left edge.
    const current = Number(cloud.style.getPropertyValue("--cloud-y"));
    const candidates = cloudHeights.filter(height => Math.abs(height - current) > .09);
    const occupied = Array.from(clouds.children, other => Number(other.style.getPropertyValue("--cloud-y")));
    const free = candidates.filter(height => occupied.every(other => Math.abs(height - other) > .075));
    const choices = free.length ? free : candidates;
    cloud.style.setProperty("--cloud-y", choices[Math.floor(Math.random() * choices.length)]);
  });

  motion.addEventListener("change", applyCloudRate);
  new ResizeObserver(([entry]) => fillSky(entry.contentRect.width)).observe(clouds);
  new ResizeObserver(() => {
    sceneRoot.style.setProperty("--sky-dock-height", nav.getBoundingClientRect().height + "px");
  }).observe(nav);

  function applySceneSettings() {
    const values = {};
    for (const control of controls) {
      const value = Number(control.value);
      const name = control.dataset.sceneSetting;
      values[name] = value;
      const unit = name === "starCount" ? "" : (control.dataset.unit ?? "%");
      panel.querySelector(`output[for="${control.id}"]`).value =
        value + unit;
    }

    sceneRoot.style.setProperty("--cloud-size", values.cloudSize / 100);
    sceneRoot.style.setProperty("--twinkle-rate", Math.max(.1, values.twinkleSpeed / 100));
    const motionRate = values.cloudSpeed / 100;
    const shapeRate = defaultCloudInterval / values.cloudShapeInterval;
    if (cloudMotionRate !== motionRate || cloudShapeRate !== shapeRate) {
      cloudMotionRate = motionRate;
      cloudShapeRate = shapeRate;
      applyCloudRate();
    }
    values.backgroundDots = backgroundDots.checked;
    sceneRoot.toggleAttribute("data-background-plain", !values.backgroundDots);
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

  panel.addEventListener("input", event => {
    if (event.target === backgroundDots || event.target.hasAttribute("data-scene-setting")) save();
  });
  document.getElementById("scene-reset").onclick = () => {
    controls.forEach(control => { control.value = control.defaultValue; });
    backgroundDots.checked = backgroundDots.defaultChecked;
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
    backgroundDots.checked = stored?.backgroundDots ?? backgroundDots.defaultChecked;
    applySceneSettings();
  };
})();
