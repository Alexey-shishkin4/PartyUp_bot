"use strict";

{
  const panorama = document.querySelector(".city-panorama");
  const nav = document.querySelector("nav");
  const track = panorama.querySelector(".city-track");
  const farTrack = panorama.querySelector(".city-far-track");
  const distantShape = farTrack.firstElementChild;
  const wallShape = track.querySelector(".city-walls");
  const facadeShape = track.querySelector(".city-facades");
  const windowShapes = [...track.querySelectorAll(":scope > .city-windows")];
  const heartShape = track.querySelector(".city-heart");
  const towerWindows = track.querySelector(".tower-windows");
  const towerShapes = windowShapes.map(shape => towerWindows.appendChild(shape.cloneNode(false)));
  const tabs = [...nav.querySelectorAll("[data-tab]")];
  const landmarks = [58, 68, 146, 76];
  const bridgeIndex = 2;
  const farParallax = .62;
  const buildings = {
    cottage: {height: 10, spread: 5, facade: "plain"},
    flats: {height: 15, spread: 8, facade: "balconies"},
    office: {height: 18, spread: 7, facade: "ribs"},
    highrise: {height: 23, spread: 6, facade: "side"},
    workshop: {height: 9, spread: 6, facade: "ribs"},
    hotel: {height: 17, spread: 8, facade: "side"},
  };
  const districts = {
    feed: ["cottage", "flats", "hotel", "office"],
    matches: ["office", "highrise", "hotel", "flats"],
    party: ["workshop", "office", "cottage", "workshop", "hotel"],
    profile: ["flats", "cottage", "hotel", "flats", "office"],
  };
  const paneSizes = [[2, 2], [3, 2], [2, 3], [5, 1], [1, 2]];

  function randomPicker(seed) {
    return limit => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return (seed >>> 16) % limit;
    };
  }
  const windowGroups = [0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 3, 4, -1, -1, -1, -1];
  let width = 0;
  let height = 0;
  let buildingWidth = 100;
  let buildingDensity = 100;
  let renderFrame;
  let pendingHeart = false;

  function drawCity() {
    const distant = [];
    const walls = [];
    const facades = [];
    const windows = windowShapes.map(() => []);
    const hearts = [];
    const towerLights = towerShapes.map(() => []);
    const ground = height - 2;
    const verticalScale = height / 42;
    const aboveGround = amount => ground - Math.round(amount * verticalScale);
    // Reserve room for the bridge at the position where the distant layer stops on +1.
    const bridgeWidth = landmarks[bridgeIndex];
    const bridgeStart = width >= bridgeWidth + 32 ?
      width * bridgeIndex * farParallax + Math.round((width - bridgeWidth) / 2) : Infinity;

    function rect(path, x, y, w, h) {
      if (w > 0 && h > 0) path.push(`M${x} ${y}h${w}v${h}h${-w}z`);
    }

    function building(x, w, h, style = 2) {
      // Keep space for a row of windows even at minimum skyline height.
      const top = Math.min(aboveGround(h), ground - 8);
      rect(walls, x, top, w, ground - top);
      if (style === 0) rect(walls, x + 3, top - 2, w - 6, 2);
      if (style === 1 && w >= 5) rect(walls, x + Math.floor((w - 2) / 2), top - 4, 2, 4);
      for (let y = top + 4; y <= ground - 3; y += 5) {
        for (let dx = 3; dx < w - 3; dx += 5) {
          const chance = (Math.imul(x + dx, 139) ^ Math.imul(y, 317)) >>> 0;
          const group = windowGroups[chance % windowGroups.length];
          if (group !== -1) rect(windows[group], x + dx, y, 2, 2);
        }
      }
    }

    function towerHeart(x, y) {
      hearts.push(`M${x} ${y}h2v1h2v1h2v-1h2v-1h2v1h1v4h-1v1h-1v1h-1v1h-1v1h-2v-1h-1v-1h-1v-1h-1v-1h-1v-4h1z`);
    }

    function matchTower(x) {
      const top = aboveGround(27);
      rect(walls, x, top, 24, ground - top);
      const pattern = ["0110110", "1111111", "1111111", "0111110", "0011100", "0001000"];
      const firstRow = top + Math.round((ground - top - 17) / 2);
      pattern.forEach((row, i) => {
        for (let j = 0; j < row.length; j++) {
          const left = x + 2 + j * 3;
          const y = firstRow + i * 3;
          const group = windowGroups[(i * 11 + j * 7) % windowGroups.length];
          if (group !== -1) rect(towerLights[group], left, y, 2, 2);
          if (row[j] === "1") rect(hearts, left, y, 2, 2);
        }
      });
    }

    // Absorb a narrow remainder into the last facade instead of drawing a sliver.
    function facadeWidth(requested, remaining, minimum) {
      const width = Math.max(minimum, Math.round(requested));
      return remaining < width + minimum + 1 ? remaining : width;
    }

    function roof(path, x, top, w, style) {
      const axis = x + Math.floor(w / 2);
      if (style === 1) {
        rect(path, x + 2, top - 2, w - 4, 2);
        rect(path, axis - 1, top - 5, 2, 3);
      } else if (style === 2) {
        rect(path, x + 1, top - 3, Math.floor(w * .55), 3);
      } else if (style === 3) {
        rect(path, x + 2, top - 2, w - 4, 2);
        rect(path, x + 3, top - 4, w - 6, 2);
      } else if (style === 4) {
        rect(path, x + 1, top - 4, 2, 4);
        rect(path, x + w - 4, top - 2, 3, 2);
      }
    }

    function streetBuilding(x, w, type, style, pick) {
      const spec = buildings[type];
      const top = Math.min(aboveGround(spec.height + pick(spec.spread)), ground - 8);
      rect(walls, x, top, w, ground - top);
      roof(walls, x, top, w, style);
      const facade = pick(3) ? spec.facade : ["plain", "side", "balconies", "ribs"][pick(4)];
      if (facade === "side") rect(facades, x, top, Math.floor(w / 4), ground - top);
      if (facade === "ribs") {
        for (let dx = 2; dx < w - 1; dx += 5) rect(facades, x + dx, top, 1, ground - top);
      }
      const [pw, ph] = paneSizes[pick(paneSizes.length)];
      const columns = Math.floor((w - 2) / (pw + 2));
      const inset = Math.floor((w - columns * (pw + 2) + 2) / 2);
      for (let y = top + 2; y + ph < ground; y += ph + 3) {
        if (facade === "balconies") rect(facades, x + 1, y + ph, w - 2, 1);
        for (let col = 0; col < columns; col++) {
          const group = windowGroups[pick(windowGroups.length)];
          if (group >= 0) rect(windows[group], x + inset + col * (pw + 2), y, pw, ph);
        }
      }
    }

    function blocks(left, right, seed, district) {
      // Separate streams keep the foreground stable when a resize adds distant houses.
      const far = randomPicker(seed);
      const pick = randomPicker(seed * 7919);
      const streetScale = buildingWidth / buildingDensity;
      const minFar = 7;
      const minNear = 9;
      for (let x = left; x + minFar <= right;) {
        const w = facadeWidth((7 + far(15)) * streetScale, right - x, minFar);
        const top = aboveGround(13 + far(15));
        const style = far(4);
        if (x + w <= bridgeStart || x >= bridgeStart + bridgeWidth) {
          rect(distant, x, top, w, ground - top);
          roof(distant, x, top, w, style);
        }
        x += w + 1;
      }
      let previousRoof = -1;
      for (let x = left; x + minNear <= right;) {
        const w = facadeWidth((10 + pick(13)) * streetScale, right - x, minNear);
        const type = district[pick(district.length)];
        let style = type === "workshop" ? 4 : type === "highrise" ? 3 : pick(5);
        if (style === previousRoof) style = (style + 1 + pick(4)) % 5;
        previousRoof = style;
        streetBuilding(x, w, type, style, randomPicker(pick(65536)));
        const gap = Math.min(pick(3) + 1, right - x - w - minNear);
        if (gap < 1) break;
        x += w + gap;
      }
    }

    function landmark(index, x, w) {
      if (index === 0) {
        building(x + 2, 24, 22, 0);
        building(x + 27, 16, 29, 1);
        towerHeart(x + 29, aboveGround(23));
        building(x + 44, 13, 16, 2);
      } else if (index === 1) {
        building(x + 1, 21, 21, 2);
        matchTower(x + 23);
        rect(walls, x + 27, aboveGround(32), 16, aboveGround(27) - aboveGround(32));
        rect(walls, x + 30, aboveGround(36), 10, aboveGround(32) - aboveGround(36));
        rect(walls, x + 34, aboveGround(40), 2, aboveGround(36) - aboveGround(40));
        building(x + 48, 18, 19, 0);
      } else if (index === bridgeIndex) {
        const deck = aboveGround(7);
        const pier = aboveGround(26);
        const towers = [x + 29, x + w - 29];
        rect(walls, x, deck, w, 3);
        for (const tower of towers) {
          rect(walls, tower - 3, pier, 6, ground - pier);
          rect(windows[0], tower - 1, pier + 2, 2, 2);
        }
        const cable = [
          [x, deck], [x + 12, aboveGround(11)], [x + 21, aboveGround(17)], [towers[0], pier + 2],
          [x + 43, aboveGround(15)], [x + 57, aboveGround(11)], [x + w / 2, aboveGround(10)],
          [x + w - 57, aboveGround(11)], [x + w - 43, aboveGround(15)], [towers[1], pier + 2],
          [x + w - 21, aboveGround(17)], [x + w - 12, aboveGround(11)], [x + w, deck],
        ];
        const upper = cable.map(([cx, cy]) => `${cx} ${cy}`);
        const lower = cable.slice().reverse().map(([cx, cy]) => `${cx} ${cy + 1}`);
        walls.push(`M${[...upper, ...lower].join("L")}z`);
        for (const [cx, cy] of cable.slice(1, -1)) rect(walls, cx, cy + 1, 1, deck - cy);
      } else {
        building(x + 1, 16, 18, 0);
        building(x + 18, 25, 30, 0);
        rect(walls, x + 28, aboveGround(36), 2, aboveGround(30) - aboveGround(36));
        building(x + 44, 19, 25, 1);
        building(x + 64, 10, 14, 2);
      }
    }

    for (const [index] of tabs.entries()) {
      const district = districts[tabs[index].dataset.tab] ?? districts.feed;
      const start = index * width;
      const end = start + width;
      const landmarkWidth = landmarks[index];
      if (!landmarkWidth || landmarkWidth + 32 > width) {
        blocks(start, end, index + 1, district);
        continue;
      }
      const anchor = [.08, .5, .5, .12][index];
      // The stepped tower's axis is 35px from the left of its block.
      const center = start + Math.round((width - landmarkWidth) * anchor) - (index === 1 ? 1 : 0);
      blocks(start, center, index * 6 + 8, district);
      landmark(index, center, landmarkWidth);
      blocks(center + landmarkWidth, end, index * 6 + 11, district);
    }
    rect(walls, 0, ground, width * tabs.length, height - ground + 1);
    distantShape.setAttribute("d", distant.join(""));
    wallShape.setAttribute("d", walls.join(""));
    facadeShape.setAttribute("d", facades.join(""));
    windowShapes.forEach((shape, index) => shape.setAttribute("d", windows[index].join("")));
    heartShape.setAttribute("d", hearts.join(""));
    towerShapes.forEach((shape, index) => shape.setAttribute("d", towerLights[index].join("")));
  }

  function focusDistrict() {
    // Nested profile screens use the same aria-current as the profile tab.
    const current = Math.max(0, tabs.findIndex(button => button.hasAttribute("aria-current")));
    document.documentElement.style.setProperty("--district", current);
    panorama.style.setProperty("--city-offset", `${-current * width}px`);
    panorama.style.setProperty("--city-far-offset", `${-current * width * farParallax}px`);
    if (pendingHeart && tabs[current].dataset.tab === "matches") void revealMatch();
  }

  const selection = new MutationObserver(focusDistrict);
  for (const tab of tabs) selection.observe(tab, {attributeFilter: ["aria-current"]});

  let heartTimer;
  function lightHeart() {
    const root = document.documentElement;
    root.style.setProperty("--city-match-inset", Math.max(0, innerHeight - panorama.getBoundingClientRect().top) + "px");
    root.setAttribute("data-city-match", "");
    clearTimeout(heartTimer);
    heartTimer = setTimeout(() => root.removeAttribute("data-city-match"), 1000);
  }

  async function revealMatch() {
    // Wait for the skyline to settle so the full flash is visible.
    await Promise.allSettled(track.getAnimations().map(animation => animation.finished));
    if (!pendingHeart || !nav.querySelector('[data-tab="matches"][aria-current]')) return;
    pendingHeart = false;
    lightHeart();
  }

  document.addEventListener("mutual-match", () => {
    pendingHeart = true;
    if (nav.querySelector('[data-tab="matches"][aria-current]')) void revealMatch();
    else lightHeart();
  });

  document.addEventListener("city-settings", ({detail}) => {
    buildingWidth = detail.buildingWidth;
    buildingDensity = detail.buildingDensity;
    cancelAnimationFrame(renderFrame);
    renderFrame = requestAnimationFrame(() => { if (width && height) drawCity(); });
  });

  new ResizeObserver(entries => {
    const size = entries[0].contentRect;
    const nextWidth = size.width;
    const nextHeight = Math.round(size.height);
    if (!nextWidth || !nextHeight || (width === nextWidth && height === nextHeight)) return;
    panorama.setAttribute("data-resizing", "");
    width = nextWidth;
    height = nextHeight;
    drawCity();
    focusDistrict();
    // Apply the new bounds before restoring navigation transitions.
    void getComputedStyle(track).transform;
    void getComputedStyle(farTrack).transform;
    panorama.removeAttribute("data-resizing");
  }).observe(panorama);
}
