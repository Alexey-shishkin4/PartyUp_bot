"use strict";

{
  const panorama = document.querySelector(".city-panorama");
  const nav = document.querySelector("nav");
  const track = panorama.querySelector(".city-track");
  const farTrack = panorama.querySelector(".city-far-track");
  const distantShape = farTrack.firstElementChild;
  const wallShape = track.querySelector(".city-walls");
  const windowShapes = [...track.querySelectorAll(".city-windows")];
  const heartShape = track.querySelector(".city-heart");
  const tabs = [...nav.querySelectorAll("[data-tab]")];
  const landmarks = [58, 68, 146, 76];
  const bridgeIndex = 2;
  const farParallax = .62;
  const windowGroups = [0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 3, 4, -1, -1, -1, -1];
  let width = 0;
  let height = 0;
  let buildingWidth = 100;
  let buildingDensity = 100;
  let renderFrame;

  function drawCity() {
    const distant = [];
    const walls = [];
    const windows = windowShapes.map(() => []);
    const hearts = [];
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
      const top = aboveGround(h);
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

    // At 100%, keep the original widths, spacing and seeded street layout.
    function blocks(left, right, seed) {
      function pick(limit) {
        seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
        return (seed >>> 16) % limit;
      }
      const streetScale = buildingWidth / buildingDensity;
      for (let x = left; x < right;) {
        const w = Math.min(Math.round((7 + pick(15)) * streetScale), right - x);
        const top = aboveGround(13 + pick(15));
        // Keep the horizon open at every resting position of the parallax layer.
        const centerDistance = Math.abs((x + w / 2 - width / 2) / (width * farParallax));
        const fromSun = Math.abs(centerDistance - Math.round(centerDistance)) * width * farParallax;
        const roof = Math.max(top, aboveGround(3 + fromSun * .31));
        if (x + w <= bridgeStart || x >= bridgeStart + bridgeWidth) rect(distant, x, roof, w, ground - roof);
        x += w + 1;
      }
      for (let x = left; x < right;) {
        const w = Math.min(Math.round((10 + pick(13)) * streetScale), right - x);
        const fromSun = Math.abs((x + w / 2) % width - width / 2);
        building(x, w, Math.min(7 + pick(18), 3 + fromSun * .32), pick(4));
        x += w + pick(3) + 1;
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
        building(x + 23, 24, 27, 2);
        rect(walls, x + 27, aboveGround(32), 16, aboveGround(27) - aboveGround(32));
        rect(walls, x + 30, aboveGround(36), 10, aboveGround(32) - aboveGround(36));
        rect(walls, x + 34, aboveGround(40), 2, aboveGround(36) - aboveGround(40));
        towerHeart(x + 29, aboveGround(23));
        building(x + 48, 18, 19, 0);
      } else if (index === bridgeIndex) {
        const deck = aboveGround(7);
        const pier = aboveGround(26);
        const towers = [x + 29, x + w - 29];
        rect(walls, x, deck, w, ground - deck);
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
      const start = index * width;
      const end = start + width;
      const landmarkWidth = landmarks[index];
      if (!landmarkWidth || landmarkWidth + 32 > width) {
        blocks(start, end, index + 1);
        continue;
      }
      const anchor = [.08, .92, .5, .12][index];
      const center = start + Math.round((width - landmarkWidth) * anchor);
      blocks(start, center, index * 6 + 8);
      landmark(index, center, landmarkWidth);
      blocks(center + landmarkWidth, end, index * 6 + 11);
    }
    rect(walls, 0, ground, width * tabs.length, height - ground + 1);
    distantShape.setAttribute("d", distant.join(""));
    wallShape.setAttribute("d", walls.join(""));
    windowShapes.forEach((shape, index) => shape.setAttribute("d", windows[index].join("")));
    heartShape.setAttribute("d", hearts.join(""));
  }

  function focusDistrict() {
    // Nested profile screens use the same aria-current as the profile tab.
    const current = Math.max(0, tabs.findIndex(button => button.hasAttribute("aria-current")));
    document.documentElement.style.setProperty("--district", current);
    panorama.style.setProperty("--city-offset", `${-current * width}px`);
    panorama.style.setProperty("--city-far-offset", `${-current * width * farParallax}px`);
  }

  const selection = new MutationObserver(focusDistrict);
  for (const tab of tabs) selection.observe(tab, {attributeFilter: ["aria-current"]});

  let heartTimer;
  document.addEventListener("mutual-match", () => {
    const root = document.documentElement;
    root.style.setProperty("--city-match-inset", Math.max(0, innerHeight - panorama.getBoundingClientRect().top) + "px");
    root.setAttribute("data-city-match", "");
    clearTimeout(heartTimer);
    heartTimer = setTimeout(() => root.removeAttribute("data-city-match"), 1000);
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
