"use strict";

const byId = id => document.getElementById(id);
const tabs = [...document.querySelectorAll("[data-tab]")];
const underlay = createDeckUnderlay(byId("player"));
const storageKey = "partyup.miniapp.prototype.v1";
const defaults = { name: "Игрок", bio: "", games: ["ELDEN RING", "Phasmophobia", "Dota 2"] };
let cards = [];
let demoCatalog = [];
let current;
let active = "feed";
let tg;
let profile = { ...defaults };
let reactions = [];

function restore() {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
    if (!saved) return;
    if (saved.profile && typeof saved.profile.name === "string" && typeof saved.profile.bio === "string"
        && Array.isArray(saved.profile.games) && saved.profile.games.every(game => typeof game === "string")) {
      profile = saved.profile;
    }
    if (Array.isArray(saved.reactions)) {
      reactions = saved.reactions.filter(r => r && cards.some(c => c.slug === r.slug)
        && ["like", "pass"].includes(r.kind));
    }
  } catch { /* Use fresh in-memory state when storage is unavailable. */ }
}

function persist() {
  try {
    localStorage.setItem(storageKey, JSON.stringify({ profile, reactions }));
  } catch {
    byId("status").textContent = "Хранилище недоступно. Изменения сохранятся до закрытия экрана.";
  }
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function common(card) {
  return card.games.filter(game => profile.games.includes(game));
}

function timeLabel(card) {
  const offset = new Intl.DateTimeFormat("en", { timeZone: card.timezone, timeZoneName: "shortOffset" })
    .formatToParts(new Date()).find(part => part.type === "timeZoneName").value.replace("GMT", "UTC");
  const hour = value => String(value % 24).padStart(2, "0") + ":00";
  return offset + " · " + hour(card.start_hour) + "–" + hour(card.end_hour);
}

function setCardContent(surface, card, remaining) {
  deckField(surface, "photo").src = card.photo;
  deckField(surface, "name").textContent = `${card.name}, ${card.age}`;
  deckField(surface, "schedule").textContent = timeLabel(card);
  deckField(surface, "position").textContent = (cards.length - remaining + 1) + " / " + cards.length;
  renderDeckBio(surface, card.bio || "");
  const entries = profileGameEntries(card);
  const shared = entries.filter(game => profile.games.includes(game.name || game));
  deckField(surface, "common").replaceChildren(...(shared.length ? shared.map(gameTag)
    : [element("span", "Пока нет пересечений", "hint")]));
  deckField(surface, "games").replaceChildren(...entries.map(gameTag));
}

function renderFeed(preferredSlug) {
  const remaining = cards.filter(card => !reactions.some(r => r.slug === card.slug));
  remaining.sort((a, b) => common(b).length - common(a).length);
  current = remaining.find(card => card.slug === preferredSlug) || remaining[0];
  const next = remaining.find(card => card !== current);
  byId("player").hidden = !current;
  byId("card-stack").hidden = !current;
  underlay.hidden = !next;
  byId("empty").hidden = Boolean(current);
  byId("undo-button").disabled = reactions.length === 0;
  if (!current) return;
  setCardContent(byId("player"), current, remaining.length);
  if (next) setCardContent(underlay, next, remaining.length - 1);
}

function renderMatches() {
  const liked = reactions.filter(r => r.kind === "like").reverse()
    .map(r => ({...cards.find(card => card.slug === r.slug), is_test: true}));
  const matched = liked.filter(card => card.incoming_like);
  byId("match-empty").hidden = matched.length > 0;
  byId("count").hidden = matched.length === 0;
  byId("count").textContent = matched.length;
  byId("mutual-count").textContent = matched.length;
  const openCard = card => {
    const photo = byId("liked-photo");
    photo.src = card.photo;
    photo.hidden = false;
    showSocialCard(card);
    syncBackButton();
  };
  renderOutgoingLikes(liked, openCard, card => card.photo);
  const rows = renderSocialCards(byId("match-list"), matched, openCard, card => card.photo);
  for (const row of rows) {
    row.className = "matched-row";
    row.append(element("div", "@ник_игрока · пример контакта", "match-contact"));
  }
}

function renderEditor() {
  byId("nickname").value = profile.name;
  byId("about").value = profile.bio;
  byId("about-summary").textContent = profile.name;
  byId("games-summary").textContent = profile.games.length ? profile.games.length + " выбрано" : "Выбрать игры";
  const games = new Map(demoCatalog.map(game => [game.name, {...game, id: game.name, media_id: game.app_id}]));
  for (const name of [...cards.flatMap(card => card.games), ...profile.games]) {
    if (!games.has(name)) games.set(name, {id: name, name});
  }
  renderGamePicker([...games.values()].sort((a, b) => a.name.localeCompare(b.name)), profile.games);
}

function syncBackButton() {
  if (!tg?.isVersionAtLeast("6.1")) return;
  if (active === "feed" && !document.querySelector("dialog[open]")) tg.BackButton.hide();
  else tg.BackButton.show();
}

function navigate(tab) {
  active = tab;
  for (const button of tabs) {
    const selected = button.dataset.tab === tab;
    byId(button.dataset.tab).hidden = !selected;
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (tab === "profile") renderEditor();
  if (tab === "party") {
    setPlatformLabel(byId("party-unregistered"), "Открой AltTab в Telegram, чтобы найти тиммейтов.", "telegram");
    byId("party-unregistered").hidden = false;
  }
  byId("status").textContent = "";
  syncBackButton();
  scrollMainToTop();
}

function react(kind) {
  if (!current) return;
  const chosen = current;
  reactions.push({ slug: chosen.slug, kind });
  byId("status").textContent = kind === "like" ? "Лайк сохранён в макете." : "Анкета пропущена.";
  persist();
  renderFeed();
  renderMatches();
  window.scrollTo(0, 0);
  if (kind === "like" && chosen.incoming_like) {
    setPlatformLabel(byId("match-message"),
      "У тебя взаимный лайк с игроком «" + chosen.name + "». Теперь доступен пример Telegram-контакта.", "telegram");
    showMutualPictures(null, chosen.photo);
    syncBackButton();
  }
}

async function start() {
  byId("retry").hidden = true;
  byId("startup-animation").hidden = false;
  byId("startup-spinner").hidden = false;
  tabs.forEach(button => { button.disabled = true; });
  try {
    const [response, catalog] = await Promise.all([fetch("/miniapp/deck"), fetch("/miniapp/demo/catalog"), waitForStartup()]);
    if (!response.ok || !catalog.ok) throw new Error("Demo unavailable");
    cards = await response.json();
    demoCatalog = await catalog.json();
    restore();
    renderFeed();
    renderMatches();
    byId("loading").hidden = true;
    tabs.forEach(button => { button.disabled = false; });
  } catch {
    byId("startup-animation").hidden = true;
    byId("loading").querySelector("p").textContent = "Не удалось загрузить анкеты.";
    byId("startup-spinner").hidden = true;
    byId("retry").hidden = false;
  }
}

// A browser preview also works offline from Telegram's script host.
function connectTelegram() {
  const launch = new URLSearchParams(location.hash.slice(1));
  if (!launch.has("tgWebAppVersion") && !launch.has("tgWebAppData")) return;
  const script = document.createElement("script");
  script.src = "https://telegram.org/js/telegram-web-app.js";
  script.onload = () => {
    tg = window.Telegram?.WebApp;
    if (!tg) return;
    bindThemeTelegram(tg);
    tg.ready();
    tg.expand();
    bindTelegramDeckGestures(tg);
    if (tg.isVersionAtLeast("6.1")) {
      tg.BackButton.onClick(() => {
        if (document.querySelector("dialog[open]")) document.querySelector("dialog[open]").close();
        else navigate("feed");
      });
      syncBackButton();
    }
  };
  document.head.append(script);
}

tabs.forEach(button => button.addEventListener("click", () => switchMainTab(button.dataset.tab, navigate)));
bindSocialTabs(() => switchMainTab("feed", navigate));
bindProfileSwipes(byId("player"), () => Boolean(current && active === "feed"), async (kind, animation) => {
  const card = current;
  await animation;
  if (current === card) react(kind === "skip" ? "pass" : kind);
});
byId("retry").onclick = start;
byId("choices").onchange = () => {
  const count = byId("choices").querySelectorAll(":checked").length;
  byId("games-summary").textContent = count ? count + " выбрано" : "Выбрать игры";
};
byId("undo-button").onclick = () => {
  const last = reactions.pop();
  persist();
  renderFeed(last?.slug);
  renderMatches();
  byId("status").textContent = "Последняя реакция отменена.";
};
byId("again").onclick = () => {
  reactions = [];
  persist();
  renderFeed();
  renderMatches();
  byId("status").textContent = "Лайки и взаимности сброшены. Начинаем новый просмотр.";
};
byId("mutual").addEventListener("close", syncBackButton);
byId("liked-card").addEventListener("close", syncBackButton);
byId("app-settings").addEventListener("close", syncBackButton);
byId("continue").onclick = () => byId("mutual").close();
byId("show-matches").onclick = () => {
  byId("mutual").close();
  selectSocialPane(false);
  switchMainTab("matches", navigate);
};
byId("editor").onsubmit = event => {
  event.preventDefault();
  const nickname = byId("nickname");
  if (!nickname.value.trim()) {
    nickname.setCustomValidity("Введите имя или ник.");
    nickname.reportValidity();
    return;
  }
  const games = [...byId("choices").querySelectorAll(":checked")].map(input => input.value);
  if (games.length > 10) {
    byId("games-group").open = true;
    byId("game-search").focus();
    byId("status").textContent = "Можно выбрать до 10 игр.";
    return;
  }
  profile = { name: nickname.value.trim(), bio: byId("about").value.trim(), games };
  navigate("feed");
  renderFeed();
  byId("status").textContent = "Анкета сохранена. Подбор обновлён.";
  persist();
};
byId("nickname").oninput = event => event.target.setCustomValidity("");
bindThemeTelegram();
bindAppSettings(null, syncBackButton);
connectTelegram();
start();
