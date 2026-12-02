"use strict";

async function startAsciiIntro(artwork, reducedMotion) {
  if (typeof DecompressionStream !== "function") throw new Error("ASCII playback unavailable");
  const response = await fetch(artwork.dataset.frames, {signal: AbortSignal.timeout?.(6000)});
  if (!response.ok || !response.body) throw new Error("ASCII frames unavailable");

  const decoded = response.body.pipeThrough(new DecompressionStream("deflate"));
  const buffer = await new Response(decoded).arrayBuffer();
  const info = new DataView(buffer);
  if (info.byteLength < 16 || info.getUint32(0, true) !== 0x31415550) throw new Error("Invalid ASCII frames");
  const [cols, rows, interval, count, glyphCount, colorCount] = Array.from({length: 6}, (_, i) => info.getUint16(4 + i * 2, true));
  const cells = cols * rows;
  const firstFrame = 16 + glyphCount + colorCount * 3;
  const frameSize = 4 + cells * 2;
  if (!cells || !interval || !count || info.byteLength !== firstFrame + frameSize * count) {
    throw new Error("Invalid ASCII frame dimensions");
  }
  const bytes = new Uint8Array(buffer);
  const glyphs = Array.from(bytes.subarray(16, 16 + glyphCount), code => String.fromCharCode(code));
  const colorOffset = 16 + glyphCount;
  const palette = Array.from({length: colorCount}, (_, index) => {
    const rgb = bytes.subarray(colorOffset + index * 3, colorOffset + (index + 1) * 3);
    return `rgb(${themeArtRGB(rgb).join(",")})`;
  });
  let extentX = 1;
  let extentY = 1;
  const frames = Array.from({length: count}, (_, index) => {
    const offset = firstFrame + index * frameSize;
    const cx = info.getUint16(offset, true) / 256;
    const cy = info.getUint16(offset + 2, true) / 256;
    const groups = palette.map(() => []);
    for (let pos = 0; pos < cells; pos++) {
      const glyph = bytes[offset + 4 + pos];
      if (!glyph) continue;
      const x = (pos % cols + .5 - cx) * 4;
      const y = (Math.floor(pos / cols) + .5 - cy) * 6;
      const color = bytes[offset + 4 + cells + pos];
      groups[color].push(x, y, glyph);
      extentX = Math.max(extentX, Math.abs(x));
      extentY = Math.max(extentY, Math.abs(y));
    }
    return groups;
  });

  const canvas = artwork.querySelector("canvas");
  const context = canvas.getContext("2d");
  if (!context || reducedMotion.matches) throw new Error("ASCII canvas unavailable");
  const loader = artwork.closest("#loading");
  if (loader.hidden || artwork.hidden) throw new Error("The startup screen is closed");
  const started = performance.now();
  canvas.hidden = false;

  function paint() {
    if (loader.hidden || artwork.hidden || reducedMotion.matches) return;
    const ratio = Math.min(window.devicePixelRatio || 1, 2.5);
    const width = Math.round(canvas.clientWidth * ratio);
    const height = Math.round(canvas.clientHeight * ratio);
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    const scale = Math.max(0, Math.min((width - 24 * ratio) / (2 * extentX + 4),
      (height - 90 * ratio) / (2 * extentY + 6)));
    const elapsed = performance.now() - started;
    const index = Math.floor(elapsed / interval) % count;
    context.resetTransform();
    context.clearRect(0, 0, width, height);
    context.setTransform(scale, 0, 0, scale, width / 2, height / 2);
    context.font = '7.5px Consolas, "Courier New", monospace';
    context.textAlign = "center";
    context.textBaseline = "middle";
    frames[index].forEach((group, color) => {
      if (!group.length) return;
      context.fillStyle = palette[color];
      for (let i = 0; i < group.length; i += 3) context.fillText(glyphs[group[i + 2]], group[i], group[i + 1]);
    });
    canvas.dataset.frame = index;
    setTimeout(paint, Math.max(16, interval - (performance.now() - started) % interval));
  }

  paint();
}
