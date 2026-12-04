"use strict";

const paletteElement = document.documentElement;
const paletteButtons = [...document.querySelectorAll("[data-color-role]")];
const paletteInput = Object.fromEntries(
  ["area", "marker", "hue", "saturation", "value", "hex", "reset"]
    .map(name => [name, document.getElementById("palette-" + name)])
);
const paletteTokens = {ink: "--ink", accent: "--mint", signal: "--arcade-signal", bg: "--bg", surface: "--surface"};
const hexColour = value => typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value);
const rgbChannels = hex => hex.slice(1).match(/../g).map(component => parseInt(component, 16));
const clampColour = (value, max = 255) => Math.max(0, Math.min(max, value));
const asHex = rgb => "#" + rgb.map(value => Math.round(clampColour(value)).toString(16).padStart(2, "0")).join("");
const blend = (first, second, amount) => {
  const next = rgbChannels(second);
  return asHex(rgbChannels(first).map((value, index) => value + amount * (next[index] - value)));
};

let paletteBase, paletteStorageKey, paletteMode, publishPaletteBackground;
let paletteEdits = {};
let paletteOverrides = [];
let paletteArtColours = {};
let activePaletteRole = "ink";
let pickerHue = 0;
let artVersion = 0;
let artURL;
let originalArtwork;

function colourLuminance(hex) {
  return rgbChannels(hex).reduce((sum, value, index) => {
    const channel = value / 255;
    const linear = channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4;
    return sum + linear * [.2126, .7152, .0722][index];
  }, 0);
}

function readableOn(background) {
  return colourLuminance(background) > .179 ? "#000000" : "#ffffff";
}

function clearPaletteOverrides() {
  for (const name of paletteOverrides) paletteElement.style.removeProperty(name);
  paletteOverrides = [];
}

function storedPalettes() {
  try {
    const stored = JSON.parse(localStorage.getItem(paletteStorageKey));
    if (stored && typeof stored === "object" && !Array.isArray(stored)) return stored;
  } catch { /* The default palette is usable without storage. */ }
  return {};
}

function bindPalette(storageKey, mode, publishBackground) {
  paletteStorageKey = storageKey;
  paletteMode = mode;
  publishPaletteBackground = publishBackground;
  const css = getComputedStyle(paletteElement);
  paletteBase = Object.fromEntries(Object.entries(paletteTokens).map(([role, token]) => [role, css.getPropertyValue(token).trim()]));
  const stored = storedPalettes()[paletteMode];
  paletteEdits = Object.fromEntries(Object.keys(paletteTokens).flatMap(role =>
    hexColour(stored?.[role]) ? [[role, stored[role]]] : []));
  paintPalette();
  publishPaletteBackground(paletteEdits.bg || paletteBase.bg);
  readPalettePicker();
}

function paintPalette() {
  clearPaletteOverrides();
  const {ink, accent, signal, bg, surface} = {...paletteBase, ...paletteEdits};
  const edit = paletteEdits;
  const properties = {};
  for (const [role, token] of Object.entries(paletteTokens)) {
    if (edit[role]) properties[token] = edit[role];
  }
  if (edit.ink) Object.assign(properties, {
    "--detail-light": ink, "--muted": blend(ink, surface, .23), "--tint-ink": ink,
  });
  if (edit.accent) Object.assign(properties, {
    "--link": blend(accent, ink, .21), "--positive-ink": blend(accent, ink, .35),
    "--primary-ink": readableOn(blend(accent, ink, .08)),
  });
  if (edit.bg || edit.surface) Object.assign(properties, {
    "--nav": blend(bg, surface, .32), "--panel-dark": blend(bg, surface, .35),
    "--raised": blend(surface, ink, .05), "--portrait-base": blend(bg, surface, .65),
    "--backdrop": bg + "d8",
  });
  if (edit.surface || edit.signal) Object.assign(properties, {
    "--button": blend(surface, signal, .21), "--panel-open": blend(surface, signal, .19),
    "--panel-hover": blend(surface, signal, .27),
    "--tint": blend(surface, signal, .31), "--tint-strong": blend(surface, signal, .53),
    "--portrait-top": blend(surface, signal, .48),
  });
  if (edit.ink || edit.surface || edit.signal) Object.assign(properties, {
    "--line": blend(surface, ink, .28), "--tint-line": blend(signal, ink, .26),
    "--accent-line": blend(signal, ink, .55),
  });
  if (edit.bg || edit.signal) Object.assign(properties, {
    "--glow": signal + "58", "--glow-end": "transparent",
  });
  if (edit.signal) properties["--purple"] = blend(signal, ink, .4);
  for (const [name, value] of Object.entries(properties)) paletteElement.style.setProperty(name, value);
  paletteOverrides = Object.keys(properties);
  const editorText = getComputedStyle(paletteElement).getPropertyValue("--raised").trim();
  if (Object.keys(edit).length && hexColour(editorText)) {
    paletteElement.style.setProperty("--palette-editor-ink", readableOn(editorText));
    paletteOverrides.push("--palette-editor-ink");
  }
  for (const button of paletteButtons) {
    const role = button.dataset.colorRole;
    button.style.setProperty("--swatch-value", edit[role] || paletteBase[role]);
  }
  paletteInput.reset.disabled = !Object.keys(edit).length;
  const artColours = paletteMode === "soft-pink" ? {ink, accent, signal, bg, surface} : edit;
  paletteArtColours = Object.fromEntries(Object.entries(artColours).map(([role, colour]) => [role, rgbChannels(colour)]));
  requestBrandRepaint();
}

function savePalette() {
  try {
    const stored = storedPalettes();
    stored[paletteMode] = paletteEdits;
    localStorage.setItem(paletteStorageKey, JSON.stringify(stored));
  } catch { /* The current preview stays applied if storage is unavailable. */ }
  publishPaletteBackground(paletteEdits.bg || paletteBase.bg);
}

function rgbToHSV([red, green, blue]) {
  const maximum = Math.max(red, green, blue);
  const delta = maximum - Math.min(red, green, blue);
  let hue = pickerHue;
  if (delta) {
    if (maximum === red) hue = (green - blue) / delta;
    else if (maximum === green) hue = 2 + (blue - red) / delta;
    else hue = 4 + (red - green) / delta;
    hue = (hue * 60 + 360) % 360;
  }
  return [Math.min(359, Math.round(hue)), Math.round((maximum ? delta / maximum : 0) * 100),
    Math.round(maximum / 255 * 100)];
}

function hsvToHex(hue, saturation, value) {
  const s = saturation / 100;
  const v = value / 100;
  return asHex([5, 3, 1].map(offset => {
    const k = (offset + hue / 60) % 6;
    return 255 * v * (1 - s * Math.max(0, Math.min(k, 4 - k, 1)));
  }));
}

function updatePaletteMarker() {
  const {area, hue, saturation, value} = paletteInput;
  pickerHue = Number(hue.value);
  area.style.setProperty("--picker-hue", hue.value);
  area.style.setProperty("--picker-x", saturation.value + "%");
  area.style.setProperty("--picker-y", 100 - Number(value.value) + "%");
}

function readPalettePicker() {
  const hex = paletteEdits[activePaletteRole] || paletteBase[activePaletteRole];
  const [hue, saturation, value] = rgbToHSV(rgbChannels(hex));
  paletteInput.hue.value = hue;
  paletteInput.saturation.value = saturation;
  paletteInput.value.value = value;
  paletteInput.hex.value = hex.toUpperCase();
  paletteInput.hex.setCustomValidity("");
  updatePaletteMarker();
}

function changePaletteColour(hex) {
  if (hex === paletteBase[activePaletteRole].toLowerCase()) delete paletteEdits[activePaletteRole];
  else paletteEdits[activePaletteRole] = hex;
  paintPalette();
}

for (const button of paletteButtons) {
  button.addEventListener("click", () => {
    activePaletteRole = button.dataset.colorRole;
    for (const item of paletteButtons) item.setAttribute("aria-pressed", String(item === button));
    readPalettePicker();
  });
}

function updatePaletteFromPicker() {
  const {hue, saturation, value, hex} = paletteInput;
  updatePaletteMarker();
  const colour = hsvToHex(Number(hue.value), Number(saturation.value), Number(value.value));
  hex.value = colour.toUpperCase();
  hex.setCustomValidity("");
  changePaletteColour(colour);
}

for (const input of [paletteInput.hue, paletteInput.saturation, paletteInput.value]) {
  input.addEventListener("input", updatePaletteFromPicker);
  input.addEventListener("change", savePalette);
}

function movePalettePoint(event) {
  const bounds = paletteInput.area.getBoundingClientRect();
  paletteInput.saturation.value = Math.round(clampColour((event.clientX - bounds.left) / bounds.width * 100, 100));
  paletteInput.value.value = Math.round(100 - clampColour((event.clientY - bounds.top) / bounds.height * 100, 100));
  updatePaletteFromPicker();
}
paletteInput.area.addEventListener("pointerdown", event => {
  if (event.button !== 0 || !event.isPrimary) return;
  paletteInput.area.setPointerCapture(event.pointerId);
  movePalettePoint(event);
});
paletteInput.area.addEventListener("pointermove", event => {
  if (paletteInput.area.hasPointerCapture(event.pointerId)) movePalettePoint(event);
});
paletteInput.area.addEventListener("lostpointercapture", savePalette);

function commitPaletteHex() {
  const input = paletteInput.hex;
  const value = "#" + input.value.trim().replace(/^#/, "").toLowerCase();
  if (!hexColour(value)) {
    input.setCustomValidity("Укажи 6 цифр или букв A–F, например #D7F0FF.");
    input.reportValidity();
    return;
  }
  changePaletteColour(value);
  readPalettePicker();
  savePalette();
}
paletteInput.hex.addEventListener("input", () => paletteInput.hex.setCustomValidity(""));
paletteInput.hex.addEventListener("change", commitPaletteHex);
paletteInput.hex.addEventListener("keydown", event => {
  if (event.key === "Enter") {
    event.preventDefault();
    commitPaletteHex();
  }
});
paletteInput.reset.addEventListener("click", () => {
  paletteEdits = {};
  paintPalette();
  readPalettePicker();
  savePalette();
});

// Recolour only the fixed decorative artwork. Profile images never enter this pipeline.
function themeArtRGB(rgb) {
  const [r, g, b] = rgb;
  const lightness = .213 * r + .715 * g + .072 * b;
  let role, original;
  if (lightness >= 166) { role = "ink"; original = 222; }
  else if (lightness < 34 && r > 28 && r > g * 2) { role = "bg"; original = 12; }
  else if (lightness < 34) { role = "surface"; original = 16; }
  else if (r > g * 1.45 || b > g * 1.25) { role = "signal"; original = 83; }
  else { role = "accent"; original = 138; }
  const next = paletteArtColours[role];
  return next ? next.map(channel => Math.round(clampColour(channel + .67 * (lightness - original)))) : rgb;
}

function updateBrandURL(url) {
  for (const image of document.querySelectorAll("[data-theme-art]")) {
    if (image.getAttribute("src") !== url) image.src = url;
  }
  const icon = document.querySelector('link[rel="icon"]');
  if (icon.getAttribute("href") !== url) icon.href = url;
  if (artURL) URL.revokeObjectURL(artURL);
  artURL = url.startsWith("blob:") ? url : undefined;
}

function requestBrandRepaint() {
  const original = "/static/miniapp/alttab.png";
  const version = ++artVersion;
  if (!Object.keys(paletteArtColours).length) {
    updateBrandURL(original);
    return;
  }
  requestAnimationFrame(async () => {
    if (version !== artVersion) return;
    try {
      if (!originalArtwork) {
        const img = new Image();
        img.src = original;
        originalArtwork = img.decode().then(() => img);
      }
      const source = await originalArtwork;
      if (version !== artVersion) return;
      const canvas = document.createElement("canvas");
      canvas.width = source.naturalWidth;
      canvas.height = source.naturalHeight;
      const context = canvas.getContext("2d", {willReadFrequently: true});
      context.drawImage(source, 0, 0);
      const frame = context.getImageData(0, 0, canvas.width, canvas.height);
      const colours = new Map();
      const pixels = frame.data;
      for (let i = 0; i < pixels.length; i += 4) {
        const key = (pixels[i] << 16) | (pixels[i + 1] << 8) | pixels[i + 2];
        if (!colours.has(key)) colours.set(key, themeArtRGB([pixels[i], pixels[i + 1], pixels[i + 2]]));
        pixels.set(colours.get(key), i);
      }
      context.putImageData(frame, 0, 0);
      canvas.toBlob(blob => {
        if (blob && version === artVersion) updateBrandURL(URL.createObjectURL(blob));
      }, "image/png");
    } catch {
      originalArtwork = undefined;
      if (version === artVersion) updateBrandURL(original);
    }
  });
}
