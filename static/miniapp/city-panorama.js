"use strict";

{
  const panorama = document.querySelector(".city-panorama");
  const nav = panorama.closest("nav");
  const track = panorama.querySelector(".city-track");
  const tabs = [...nav.querySelectorAll("[data-tab]")];
  const landmarks = [58, 68, 146, 76];
  let width = 0;
  let height = 0;

  function drawCity() {
    const distant = [];
    const walls = [];
    const windows = [];
    const ground = height - 2;

    function rect(path, x, y, w, h) {
      if (w > 0 && h > 0) path.push(`M${x} ${y}h${w}v${h}h${-w}z`);
    }

    function building(x, w, h, style) {
      const top = ground - h;
      rect(walls, x, top, w, h);
      if (style === 0) rect(walls, x + 3, top - 2, w - 6, 2);
      if (style === 1) rect(walls, x + Math.floor(w / 2), top - 4, 2, 4);
      for (let y = top + 4; y <= ground - 3; y += 5) {
        for (let dx = 3; dx < w - 3; dx += 5) {
          if ((x + dx + y * 3) % 7 !== 0) rect(windows, x + dx, y, 2, 2);
        }
      }
    }

    // Generate more buildings as the district widens. Geometry stays in CSS pixels.
    function blocks(left, right, seed) {
      function pick(limit) {
        seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
        return (seed >>> 16) % limit;
      }
      for (let x = left; x < right;) {
        const w = Math.min(7 + pick(15), right - x);
        const h = 9 + pick(15);
        rect(distant, x, ground - h - 4, w, h + 4);
        x += w + 1;
      }
      for (let x = left; x < right;) {
        const w = Math.min(10 + pick(13), right - x);
        building(x, w, 7 + pick(18), pick(4));
        x += w + pick(3) + 1;
      }
    }

    function landmark(index, x, w) {
      if (index === 0) {
        building(x + 2, 24, 22, 0);
        building(x + 27, 16, 29, 1);
        building(x + 44, 13, 16, 2);
      } else if (index === 1) {
        building(x + 1, 21, 21, 2);
        building(x + 23, 24, 27, 2);
        rect(walls, x + 27, ground - 32, 16, 5);
        rect(walls, x + 30, ground - 36, 10, 4);
        rect(walls, x + 34, ground - 40, 2, 4);
        building(x + 48, 18, 19, 0);
      } else if (index === 2) {
        const deck = ground - 7;
        const pier = ground - 26;
        const towers = [x + 29, x + w - 29];
        rect(walls, x, deck, w, 3);
        rect(distant, x + 7, ground - 1, w - 14, 1);
        for (const tower of towers) {
          rect(walls, tower - 3, pier, 6, ground - pier);
          rect(windows, tower - 1, pier + 2, 2, 2);
        }
        const cable = [
          [x, deck], [x + 12, deck - 4], [x + 21, deck - 10], [towers[0], pier + 2],
          [x + 43, deck - 8], [x + 57, deck - 4], [x + w / 2, deck - 3],
          [x + w - 57, deck - 4], [x + w - 43, deck - 8], [towers[1], pier + 2],
          [x + w - 21, deck - 10], [x + w - 12, deck - 4], [x + w, deck],
        ];
        const upper = cable.map(([cx, cy]) => `${cx} ${cy}`);
        const lower = cable.slice().reverse().map(([cx, cy]) => `${cx} ${cy + 1}`);
        walls.push(`M${[...upper, ...lower].join("L")}z`);
        for (const [cx, cy] of cable.slice(1, -1)) rect(walls, cx, cy + 1, 1, deck - cy);
      } else {
        building(x + 1, 16, 18, 0);
        building(x + 18, 25, 30, 0);
        rect(walls, x + 28, ground - 36, 2, 4);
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
      const center = start + Math.round((width - landmarkWidth) / 2);
      blocks(start, center, index * 6 + 8);
      landmark(index, center, landmarkWidth);
      blocks(center + landmarkWidth, end, index * 6 + 11);
    }
    rect(walls, 0, ground, width * tabs.length, height - ground);
    track.children[0].setAttribute("d", distant.join(""));
    track.children[1].setAttribute("d", walls.join(""));
    track.children[2].setAttribute("d", windows.join(""));
  }

  function focusDistrict() {
    // Nested profile screens use the same aria-current as the profile tab.
    const current = Math.max(0, tabs.findIndex(button => button.hasAttribute("aria-current")));
    track.style.setProperty("--city-offset", `${-current * width}px`);
  }

  const selection = new MutationObserver(focusDistrict);
  for (const tab of tabs) selection.observe(tab, {attributeFilter: ["aria-current"]});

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
    panorama.removeAttribute("data-resizing");
  }).observe(panorama);
}
