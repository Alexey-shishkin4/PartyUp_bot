"use strict";

const paletteChoices = new Set(["auto", "dark", "light", "sunset", "soft-pink"]);
const themeControls = [...document.querySelectorAll("[data-theme-choice]")];
const themeRoot = document.documentElement;
const validThemeColor = value => typeof value === "string" && /^#[\da-f]{6}$/i.test(value);
let themeTelegram;
let themeChoice = "soft-pink";
let themeRevision = 0;

function themeStorageKey() {
  return "partyup.theme." + (themeTelegram?.initDataUnsafe?.user?.id || "local");
}

function updateTheme() {
  clearPaletteOverrides();
  const params = themeTelegram?.initData && themeTelegram.themeParams;
  const scheme = themeTelegram?.initData && themeTelegram.colorScheme;
  const auto = themeChoice === "auto";
  const components = validThemeColor(params?.bg_color) ? params.bg_color.slice(1).match(/../g).map(n => parseInt(n, 16)) : null;
  const lightBackground = components && (.299 * components[0] + .587 * components[1] + .114 * components[2] > 150);
  const light = scheme === "light" || (scheme !== "dark" && lightBackground);
  const preset = auto ? (light ? "light" : "dark") : themeChoice;
  themeRoot.dataset.palette = preset;
  themeRoot.dataset.theme = preset;
  if (auto && validThemeColor(params?.bg_color) && validThemeColor(params?.text_color)) {
    const defaults = getComputedStyle(themeRoot);
    const colors = {
      bg: params.bg_color,
      surface: params.secondary_bg_color,
      text: params.text_color,
      muted: params.hint_color,
      button: params.button_color,
      "button-text": params.button_text_color,
      link: params.link_color,
      nav: params.bottom_bar_bg_color || params.secondary_bg_color,
    };
    const fallback = {bg: "bg", surface: "surface", text: "ink", muted: "muted", button: "mint",
      "button-text": "primary-ink", link: "link", nav: "nav"};
    for (const [key, value] of Object.entries(colors)) {
      themeRoot.style.setProperty("--native-" + key,
        validThemeColor(value) ? value : defaults.getPropertyValue("--" + fallback[key]).trim());
    }
    themeRoot.dataset.theme = "telegram";
  }
  themeControls.forEach(button => button.setAttribute("aria-pressed", String(button.dataset.themeChoice === themeChoice)));
  bindPalette(themeStorageKey() + ".colors", auto ? `auto-${preset}` : preset, syncThemeBackground);
}

function syncThemeBackground(background) {
  document.querySelector('meta[name="theme-color"]').content = background;
  if (themeTelegram?.initData && themeTelegram.isVersionAtLeast?.("6.1") && validThemeColor(background)) {
    themeTelegram.setBackgroundColor?.(background);
    if (themeTelegram.isVersionAtLeast?.("6.9")) themeTelegram.setHeaderColor?.(background);
    if (themeTelegram.isVersionAtLeast?.("7.10")) themeTelegram.setBottomBarColor?.(background);
  }
}

function bindThemeTelegram(telegram) {
  themeTelegram?.offEvent?.("themeChanged", updateTheme);
  themeTelegram = telegram;
  const hasTelegramTheme = telegram?.initData && (
    validThemeColor(telegram.themeParams?.bg_color) || ["light", "dark"].includes(telegram.colorScheme)
  );
  const fallback = hasTelegramTheme ? "auto" : "soft-pink";
  bindSceneSettings(themeStorageKey() + ".scene");
  try {
    const stored = localStorage.getItem(themeStorageKey());
    themeChoice = paletteChoices.has(stored) ? stored : fallback;
  } catch { themeChoice = fallback; }
  updateTheme();
  themeTelegram?.onEvent?.("themeChanged", updateTheme);
  const revision = ++themeRevision;
  if (telegram?.initData && telegram.isVersionAtLeast?.("6.9")) {
    telegram.CloudStorage?.getItem("partyup_theme", (error, saved) => {
      if (!error && revision === themeRevision && paletteChoices.has(saved)) {
        themeChoice = saved;
        updateTheme();
      }
    });
  }
}

themeControls.forEach(button => button.addEventListener("click", () => {
  themeRevision++;
  themeChoice = button.dataset.themeChoice;
  try { localStorage.setItem(themeStorageKey(), themeChoice); }
  catch { /* Applying the theme still works for this session. */ }
  updateTheme();
  if (themeTelegram?.initData && themeTelegram.isVersionAtLeast?.("6.9")) {
    themeTelegram.CloudStorage?.setItem("partyup_theme", themeChoice);
  }
}));

function renderAchievements(items) {
  const svgNamespace = "http://www.w3.org/2000/svg";
  const rows = items.map(item => {
    const row = document.createElement("li");
    row.className = "achievement";
    row.dataset.code = item.code;
    row.dataset.unlocked = String(item.unlocked);
    const badge = document.createElement("span");
    badge.className = "achievement-icon";
    badge.setAttribute("aria-hidden", "true");
    const icon = document.createElementNS(svgNamespace, "svg");
    icon.setAttribute("class", "icon");
    const shape = document.createElementNS(svgNamespace, "use");
    shape.setAttribute("href", `#badge-${item.code}`);
    icon.append(shape);
    badge.append(icon);
    const body = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.title;
    const description = document.createElement("small");
    description.textContent = item.description;
    const progress = document.createElement("progress");
    progress.max = item.goal;
    progress.value = item.progress;
    progress.setAttribute("aria-label", `Прогресс «${item.title}»`);
    body.append(title, description, progress);
    const count = document.createElement("span");
    count.className = "achievement-score";
    count.textContent = item.unlocked ? "✓" : `${item.progress}/${item.goal}`;
    count.setAttribute("aria-label", item.unlocked ? "Получено" : `${item.progress} из ${item.goal}`);
    row.append(badge, body, count);
    return row;
  });
  document.getElementById("achievement-list").replaceChildren(...rows);
  const count = document.getElementById("achievement-count");
  count.textContent = `${items.filter(item => item.unlocked).length}/${items.length}`;
  count.hidden = false;
}

function bindAppSettings(load, syncBack) {
  const dialog = document.getElementById("app-settings");
  const body = dialog.querySelector(".settings-body");
  const autoTheme = dialog.querySelector('[data-theme-choice="auto"]');
  let scrollTop = 0;
  body.addEventListener("scroll", () => { if (dialog.open) scrollTop = body.scrollTop; }, {passive: true});
  setPlatformLabel(autoTheme, autoTheme.textContent, "telegram");
  document.getElementById("personal-achievements").hidden = !load;
  document.getElementById("open-settings").addEventListener("click", () => {
    if (dialog.open) return;
    const main = document.querySelector("main");
    const pageOffset = window.scrollY;
    const panelOffset = main.scrollTop;
    dialog.showModal();
    // Stop inertial scrolling before the first modal frame on mobile.
    main.scrollTo({top: panelOffset, behavior: "instant"});
    window.scrollTo({top: pageOffset, behavior: "instant"});
    body.scrollTop = scrollTop;
    syncBack();
    if (load) void load();
  });
  document.getElementById("retry-achievements").onclick = () => load?.(true);
}

window.addEventListener("wheel", event => {
  if (event.ctrlKey) event.preventDefault();
}, {capture: true, passive: false});
