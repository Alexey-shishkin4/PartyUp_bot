"use strict";

const el = id => document.getElementById(id);
const tabs = [...document.querySelectorAll("[data-tab]")];
const tg = window.Telegram?.WebApp;
const localDebug = document.body.dataset.localDebug === "true";
const underlay = createDeckUnderlay(el("player"));
let tab = "feed";
let current;
let busy = false;
const trail = [];
let profileMode = "card";
let editorStart;
let registrationStep = 0;
const accountLabels = {
  steam: ["Steam", "Ссылка на профиль Steam"], xbox: ["Xbox", "Gamertag"],
  psn: ["PlayStation Network", "PSN Online ID"], riot: ["Riot", "Riot ID (Имя#Тег)"],
  fortnite: ["Fortnite", "Ник Epic Games"], pubg: ["PUBG", "Ник PUBG или платформа и ник"],
  faceit: ["FACEIT", "Ник или ссылка на профиль FACEIT"],
};
let ownProfile;
const photos = new WeakMap();
const qaPortraits = new Map();
const socialThumbs = new Map();
const thumbJobs = [];
let activeThumbs = 0;
let draftPhotoUrl;
let draftPhoto;
let upcoming;
let matchRender = 0;
let knownMatches;
let outgoingLikes = [];
let feedArrival;
let achievementAt = 0;
let achievementRequest;

const openDialog = () => document.querySelector("dialog[open]");

function node(tag, text, cls) {
  const out = document.createElement(tag);
  out.textContent = text;
  if (cls) out.className = cls;
  return out;
}

function transportError(writing, cause) {
  const timeout = cause.name === "TimeoutError";
  const error = new Error(writing ? "Результат операции неизвестен. Обнови данные перед повтором."
    : timeout ? "Запрос занял слишком много времени. Попробуй чуть позже."
      : "Сервис временно недоступен. Попробуй чуть позже.");
  error.outcome = writing ? "unknown" : timeout ? "timeout" : "unavailable";
  error.network = true;
  return error;
}

async function api(path, method = "GET", data, conditional = null, signal = null) {
  const file = data instanceof Blob;
  const writing = !["GET", "HEAD", "OPTIONS"].includes(method);
  const identity = localDebug ? { "X-PartyUp-Debug": "1" } : { Authorization: "tma " + tg.initData };
  const psn = (method === "POST" || method === "PUT") && /^(registration|accounts)\/psn(?:\/refresh)?$/.test(path);
  const photo = path.startsWith("photo/");
  const deadline = psn ? Number(document.body.dataset.psnTimeoutMs) || 30000
    : writing || path === "bootstrap" ? 30_000
      : photo ? (/[?&]size=/.test(path) ? 18_000 : 120_000) : path.startsWith("contact/") ? 8000 : 15000;
  let response;
  try {
    response = await fetch("/miniapp/api/" + path, {
      method, headers: { ...identity, "Content-Type": file ? data.type : "application/json",
        ...(conditional?.etag ? {"If-None-Match": conditional.etag} : {}) },
      body: file ? data : (data === undefined ? undefined : JSON.stringify(data)),
      signal: signal || window.AbortSignal?.timeout?.(deadline)
    });
  } catch (cause) {
    throw transportError(writing, cause);
  }
  if (conditional && response.status === 304) return {state: null, etag: conditional.etag};
  if (!response.ok) {
    const outcome = response.headers.get("X-AltTab-Outcome") || (writing && response.status >= 500 ? "unknown" : "");
    const reason = response.headers.get("X-AltTab-Reason");
    const messages = {
      unknown: "Результат операции неизвестен. Обнови данные перед повтором.",
      queue_full: "Сервис занят. Запрос не начался, попробуй чуть позже.",
      admission_timeout: "Не удалось дождаться запуска запроса. Попробуй чуть позже.",
      body_timeout: "Отправка данных заняла слишком много времени. Действие не началось.",
      execution_timeout: "Запрос занял слишком много времени. Попробуй чуть позже.",
    };
    const error = new Error(messages[outcome] || messages[reason] ||
      (response.status >= 500 ? "Сервис временно недоступен. Попробуй чуть позже."
        : (await response.text()) || "Не удалось выполнить запрос."));
    error.status = response.status;
    error.reason = reason;
    error.outcome = outcome;
    const retryAfter = response.headers.get("Retry-After");
    error.retryAfter = (Number(retryAfter) || Math.max(0, (Date.parse(retryAfter) - Date.now()) / 1000)) || 0;
    throw error;
  }
  if (path === "feed") el("undo-button").hidden = response.headers.get("X-Can-Undo") !== "1";
  try {
    if (conditional) return {state: await response.json(), etag: response.headers.get("ETag")};
    return photo ? await response.blob() : await response.json();
  } catch (cause) {
    throw transportError(writing, cause);
  }
}

function pollingBackoff(baseMs) {
  let failures = 0;
  let next = 0;
  let retryUntil = 0;
  return {
    ready: (manual = false) => Date.now() >= (manual ? retryUntil : Math.max(next, retryUntil)),
    waitForServer: () => Math.max(0, retryUntil - Date.now()),
    success() { failures = 0; next = 0; },
    failure(error) {
      if (!error.network && error.status !== 429 && !(error.status >= 500)) return;
      failures = Math.min(failures + 1, 6);
      const delay = Math.min(60000, baseMs * 2 ** failures * (.75 + Math.random() * .5));
      const now = Date.now();
      next = now + delay;
      retryUntil = Math.max(retryUntil, now + (error.retryAfter || 0) * 1000);
    },
  };
}

function backButton() {
  const inner = trail.length > 0 || tab === "accounts" || profileMode === "edit" ||
    (profileMode === "create" && registrationStep > 0) || Boolean(openDialog());
  if (localDebug) el("go-back").hidden = !inner;
  if (inner) el("go-back").textContent = "← Назад";
  else setPlatformLabel(el("go-back"), "В чат", "telegram");
  if (tg?.isVersionAtLeast("6.1")) {
    if (inner) tg.BackButton.show(); else tg.BackButton.hide();
  }
}

function goBack() {
  if (busy) return;
  if (openDialog()) openDialog().close();
  else if (tab === "party" && partySearch.closePicker(true)) return;
  else if (tab === "accounts") {
    navigate("profile", false);
    el("manage-game-accounts").focus({preventScroll: true});
  } else if (tab === "profile" && profileMode === "edit") navigate("profile", false);
  else if (profileMode === "create" && registrationStep > 0) el("registration-back").click();
  else if (trail.length) navigate(trail.pop(), false);
  else tg?.close();
}

function showTags(slot, games, empty) {
  slot.replaceChildren(...(games.length ? games.map(gameTag)
    : [node("span", empty, "hint")]));
}

function runThumbJobs() {
  while (activeThumbs < 2 && thumbJobs.length) {
    const {card, key, scope, finish} = thumbJobs.shift();
    activeThumbs++;
    photoData(card, `${scope}&size=thumb`).then(finish, () => {
      socialThumbs.delete(key);
      finish(null);
    }).finally(() => {
      activeThumbs--;
      runThumbJobs();
    });
  }
}

function socialThumbnail(card, scope = "?liked=1") {
  const key = `${card.id}:${card.photo_revision ?? "avatar"}:${card.has_photo}`;
  if (socialThumbs.has(key)) {
    const request = socialThumbs.get(key);
    socialThumbs.delete(key);
    socialThumbs.set(key, request);
    return request;
  }
  const request = new Promise(finish => thumbJobs.push({card, key, scope, finish}));
  socialThumbs.set(key, request);
  if (socialThumbs.size > 128) socialThumbs.delete(socialThumbs.keys().next().value);
  runThumbJobs();
  return request;
}

function photoData(card, query = "") {
  return api("photo/" + card.id + query);
}

function photoRequest(card, query = "") {
  if (card.qaPhoto) {
    const full = qaPortraits.get(card.qaPhoto) || fetch(card.qaPhoto, {cache: "force-cache"})
      .then(r => r.ok ? r.blob() : null).catch(() => null);
    qaPortraits.set(card.qaPhoto, full);
    full.then(blob => { if (!blob) qaPortraits.delete(card.qaPhoto); });
    return {first: full, full};
  }
  const full = photoData(card, query).catch(() => null);
  if (!card.has_photo) return {first: full, full};

  const preview = new Promise(resolve => {
    const timer = setTimeout(() => {
      resolve(photoData(card, `${query}${query ? "&" : "?"}size=preview`).catch(() => null));
    }, 1400);
    full.then(image => {
      if (!image) return;
      clearTimeout(timer);
      resolve(null);
    });
  });
  const first = Promise.race([full.then(image => image ?? preview), preview.then(image => image ?? full)]);
  return {first, full};
}

function resetPhoto(img) {
  const previous = photos.get(img);
  if (previous?.url) URL.revokeObjectURL(previous.url);
  img.hidden = true;
  img.removeAttribute("src");
  img.classList.remove("pixel-avatar");
  photos.delete(img);
}

async function loadPhoto(img, card, prefetched, query = "", preview = false) {
  resetPhoto(img);
  const loading = {target: img};
  photos.set(img, loading);
  const portrait = img.closest(".portrait");
  const retry = portrait.querySelector(".retry-photo");
  retry.hidden = true;
  retry.onclick = () => loadPhoto(img, card, undefined, query);
  portrait.setAttribute("aria-busy", "true");
  let request = prefetched || photoRequest(card, query);
  let first = await request.first;
  if (photos.get(loading.target) !== loading) return;
  if (!first && prefetched && !preview) {
    request = photoRequest(card, query);
    first = await request.first;
  }
  if (first) await paintPhoto(loading, first);
  if (photos.get(loading.target) !== loading) return;
  retry.hidden = Boolean(loading.url) || preview;
  portrait.setAttribute("aria-busy", "false");

  void request.full.then(image => {
    if (image && image !== first) return paintPhoto(loading, image);
  });
}

async function paintPhoto(loading, image) {
  if (photos.get(loading.target) !== loading) return;
  const url = URL.createObjectURL(image);
  const candidate = new Image();
  candidate.src = url;
  try { await candidate.decode(); }
  catch { URL.revokeObjectURL(url); return; }
  const target = loading.target;
  if (photos.get(target) !== loading) {
    URL.revokeObjectURL(url);
    return;
  }
  if (loading.url) URL.revokeObjectURL(loading.url);
  loading.url = url;
  loading.blob = image;
  loading.generated = image.type === "image/png" && !target.closest("#feed.qa-active");
  target.src = url;
  target.classList.toggle("pixel-avatar", loading.generated);
  target.hidden = false;
  target.closest(".portrait").querySelector(".retry-photo").hidden = true;
}

function setCardContent(surface, card) {
  deckField(surface, "name").textContent = `${card.name}, ${card.age}`;
  renderDeckBio(surface, card.bio || "Описание пока не заполнено.");
  deckField(surface, "position").hidden = !card.is_test;
  deckField(surface, "like-contact-note").hidden = card.is_test;
  deckField(surface, "position").textContent = "Тестовая анкета";
  const hour = n => String(n % 24).padStart(2, "0") + ":00";
  deckField(surface, "schedule").textContent = card.timezone + (card.schedule_set ?
    " · " + hour(card.start_hour) + "–" + hour(card.end_hour) : "");
  deckField(surface, "common").parentElement.hidden = Boolean(card.qaPhoto);
  showTags(deckField(surface, "common"), card.common_game_entries || card.common_games, "Пока нет общих игр");
  showTags(deckField(surface, "games"), profileGameEntries(card), "Игры ещё не выбраны");
}

function promotePhoto(target, source) {
  const loaded = photos.get(source);
  if (!loaded?.url || source.hidden) return false;
  resetPhoto(target);
  photos.delete(source);
  source.hidden = true;
  source.removeAttribute("src");
  photos.set(target, loaded);
  loaded.target = target;
  target.classList.toggle("pixel-avatar", loaded.generated);
  target.src = loaded.url;
  target.hidden = false;
  const portrait = target.closest(".portrait");
  portrait.setAttribute("aria-busy", "false");
  portrait.querySelector(".retry-photo").hidden = true;
  return true;
}

function renderFeed(card, prefetched, promote) {
  if (current?.id !== card?.id && card && !el("card-stack").dataset.swiping &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    feedArrival?.cancel();
    feedArrival = el("player").animate([{opacity: .55, translate: "0 10px"}, {opacity: 1, translate: "0 0"}],
      {duration: 235, easing: "cubic-bezier(.2,.75,.25,1)"});
  }
  current = card;
  el("card-stack").hidden = !card;
  el("player").hidden = !card;
  el("empty").hidden = Boolean(card);
  if (!card) return;
  setCardContent(el("player"), card);
  if (promote && promotePhoto(el("photo"), deckField(underlay, "photo"))) return;
  return loadPhoto(el("photo"), card, prefetched);
}

function renderQueue([card, next]) {
  if (qa.active) qa.leave(false);
  achievementAt = 0;
  const promote = Boolean(upcoming && upcoming.id === card?.id && upcoming.revision === card?.photo_revision);
  const shown = renderFeed(card, promote ? upcoming.photo : undefined, promote);
  if (upcoming?.id !== next?.id || upcoming?.revision !== next?.photo_revision) {
    upcoming = next
      ? {id: next.id, revision: next.photo_revision, photo: photoRequest(next, "?prefetch=1")}
      : undefined;
    if (next) {
      setCardContent(underlay, next);
      void loadPhoto(deckField(underlay, "photo"), next, upcoming.photo, "", true);
    } else resetPhoto(deckField(underlay, "photo"));
  }
  underlay.hidden = !next;
  return shown;
}

function loadAchievements(force = false) {
  if (achievementRequest) return achievementRequest;
  if (!force && Date.now() - achievementAt < 20_000) return;
  const status = el("achievement-status");
  if (!el("achievement-list").children.length) {
    status.textContent = "Загружаем прогресс…";
    status.hidden = false;
  }
  el("retry-achievements").hidden = true;
  achievementRequest = api("achievements").then(items => {
    renderAchievements(items);
    achievementAt = Date.now();
    status.hidden = true;
  }).catch(() => {
    status.textContent = "Не удалось обновить прогресс.";
    status.hidden = false;
    el("retry-achievements").hidden = false;
  }).finally(() => { achievementRequest = undefined; });
  return achievementRequest;
}

async function showContact(slot, id) {
  slot.textContent = "Загружаем контакт…";
  try {
    const data = await api("contact/" + id);
    if (!data.telegram && data.username) {
      data.telegram = {label: "@" + data.username, url: "https://t.me/" + data.username};
    }
    const links = contactElements(data);
    slot.replaceChildren(...(links.length ? links : ["У игрока пока нет @username."]));
  } catch (error) {
    const retry = node("button", "Обновить контакт");
    retry.onclick = () => showContact(slot, id);
    slot.replaceChildren(node("small", error.message), retry);
  }
}

async function renderMatches(matches) {
  if (knownMatches && matches.some(match => !knownMatches.has(match.id))) {
    document.dispatchEvent(new Event("mutual-match"));
  }
  knownMatches = new Set(matches.map(match => match.id));
  const version = ++matchRender;
  el("match-empty").hidden = matches.length > 0;
  el("mutual-count").textContent = matches.length;
  el("count").hidden = matches.length === 0;
  el("count").textContent = matches.length;
  const cards = matches.map(match => ({...match.profile, matchId: match.id}));
  const rows = renderSocialCards(el("match-list"), cards,
    card => openSocialCard(card, card.matchId),
    card => socialThumbnail(card, `?match=${card.matchId}`));
  const pending = matches.map((match, index) => {
    const row = rows[index];
    row.className = "matched-row";
    const contact = node("div", "Загружаем контакт…", "match-contact");
    row.append(contact);
    return () => showContact(contact, match.id);
  });
  // Prepare the first visible contacts. Longer histories continue with four workers.
  const visible = pending.splice(0, 4);
  await Promise.all(visible.map(load => load()));
  async function nextContacts() {
    while (version === matchRender && pending.length) await pending.shift()();
  }
  const workers = Math.min(4, pending.length);
  for (let i = 0; i < workers; i++) void nextContacts();
}

function openSocialCard(card, matchId) {
  showSocialCard(card);
  void loadPhoto(el("liked-photo"), card, undefined, matchId ? `?match=${matchId}` : "?liked=1");
  if (matchId) {
    const contact = el("liked-contact");
    const slot = node("div", "");
    contact.append(slot);
    contact.hidden = false;
    void showContact(slot, matchId);
  }
  backButton();
}

function renderLikes(cards) {
  outgoingLikes = cards;
  renderOutgoingLikes(cards, openSocialCard, socialThumbnail);
}

function updateEditorSummaries() {
  el("photo-summary").textContent = draftPhoto ? "Готово к загрузке"
    : ownProfile.has_photo && !ownProfile.use_default_avatar ? "Фото добавлено" : "Пиксельный аватар";
  el("about-summary").textContent = [el("nickname").value.trim(), el("age").value].filter(Boolean).join(", ");
  el("purpose-summary").textContent = el("purpose").querySelector(":checked + span")?.textContent || "";
  el("zone-summary").textContent = el("zone").value.replaceAll("_", " ");
  const games = [...el("choices").querySelectorAll(":checked")].map(input => input.nextElementSibling.textContent);
  el("games-summary").textContent = games.length ? `${games.length} · ${games.slice(0, 2).join(", ")}` : "Выбрать игры";
}

function updateDraftPhoto() {
  if (draftPhotoUrl) URL.revokeObjectURL(draftPhotoUrl);
  draftPhotoUrl = draftPhoto ? URL.createObjectURL(draftPhoto) : undefined;
  const photo = el("draft-photo");
  const source = draftPhotoUrl || (!el("own-photo").hidden && el("own-photo").getAttribute("src"));
  if (source) photo.src = source;
  else photo.removeAttribute("src");
  photo.hidden = !source;
  el("file-name").textContent = draftPhoto?.name || "JPEG или PNG · до 10 МБ";
}

function selectedGames() {
  return [...el("choices").querySelectorAll(":checked")];
}

function registrationPicker(profile, selected) {
  const found = profile.found || [];
  const catalog = new Map(profile.catalog.map(game => [game.id, game]));
  for (const game of found) {
    if (!catalog.has(game.id)) catalog.set(game.id, game);
  }
  renderGamePicker([...catalog.values()], selected);
  el("registration-found").hidden = !found.length;
  el("found-games").replaceChildren(...found.slice(0, 5).map(game => {
    const time = game.minutes == null ? "часы неизвестны" : `${(game.minutes / 60).toLocaleString("ru", {maximumFractionDigits: 1})} ч`;
    const item = setGameLabel(node("li"), {id: game.id, name: game.name});
    item.append(" · " + time);
    if (game.rank_info) item.append(" · ", gameRankLabel(game.id, game.rank_info));
    else if (game.rank) item.append(" · " + game.rank);
    return item;
  }));
  el("linked-accounts").replaceChildren(...(profile.linked || []).map(name =>
    setPlatformLabel(node("span", undefined, "tag"), "✓ " + accountLabels[name][0], name)));
}

function showRegistrationStep(step) {
  registrationStep = step;
  for (const id of ["about-group", "zone-group", "purpose-group", "avatar-tools"]) el(id).hidden = step !== 0;
  el("registration-accounts").hidden = step !== 0 || !ownProfile.providers?.length;
  el("games-group").hidden = step !== 1;
  el("registration-playtime").hidden = step !== 2;
  contactSettings.registrationStep(step === 3);
  el("consent-line").hidden = step !== 3;
  el("consent").required = step === 3;
  el("registration-back").hidden = step === 0;
  el("registration-skip").hidden = step !== 1 && step !== 2;
  el("registration-skip").textContent = step === 1 ? "Пропустить игры" : "Пропустить часы";
  el("profile-title").textContent = ["Создать анкету", "Твои игры", "Наигрыш", "Публикация анкеты"][step];
  el("save-profile").textContent = step === 3 ? "Опубликовать анкету" : "Далее";
  if (step === 1) el("games-group").open = true;
  if (step === 2) playtimeFields();
  el("status").textContent = "";
  scrollMainToTop();
  backButton();
}

function playtimeFields() {
  const previous = new Map([...el("playtime-entries").children].map(row => [row.dataset.game, row]));
  el("playtime-entries").replaceChildren(...selectedGames().map(input => {
    if (previous.has(input.value)) return previous.get(input.value);
    const group = node("fieldset", "", "profile-fields");
    group.dataset.game = input.value;
    group.append(setGameLabel(node("legend"), {id: Number(input.value), name: input.nextElementSibling.textContent}));
    const choices = node("div", "", "tags");
    for (const [level, title] of [["low", "Мало"], ["medium", "Средне"], ["high", "Много"]]) {
      const option = node("label", "", "choice");
      const radio = document.createElement("input");
      Object.assign(radio, {type: "radio", value: level, name: "playtime-" + input.value});
      option.append(radio, node("span", title));
      choices.append(option);
    }
    const label = node("label", "Точное число часов");
    const hours = document.createElement("input");
    Object.assign(hours, {type: "number", min: 0, max: 1000000, step: 1, inputMode: "numeric"});
    label.append(hours);
    group.append(choices, label);
    return group;
  }));
}

function reportedPlaytime() {
  const result = {};
  for (const group of el("playtime-entries").children) {
    const level = group.querySelector(":checked")?.value;
    const hours = group.querySelector("input[type=number]").value;
    if (level || hours !== "") result[group.dataset.game] = {level, hours: hours === "" ? undefined : Number(hours)};
  }
  return result;
}

function profileFields() {
  return {
    name: el("nickname").value.trim(), bio: el("about").value.trim(), age: Number(el("age").value),
    timezone: el("zone").value.trim(), purpose: el("purpose").querySelector(":checked").value,
    game_ids: selectedGames().map(input => Number(input.value)),
  };
}

function editor(profile) {
  profileMode = profile.registered ? "edit" : "create";
  el("own-card").hidden = true;
  el("profile-accounts").hidden = true;
  el("editor").hidden = false;
  el("refresh-profile").hidden = true;
  el("profile-title").textContent = profile.registered ? "Изменить анкету" : "Создать анкету";
  el("save-profile").textContent = profile.registered ? "Сохранить анкету" : "Опубликовать анкету";
  el("consent-line").hidden = profile.registered;
  el("consent").required = !profile.registered;
  el("consent").checked = false;
  el("avatar-file").value = "";
  draftPhoto = undefined;
  el("photo-error").hidden = true;
  updateDraftPhoto();
  el("age").value = profile.age || "";
  el("age").required = !profile.registered;
  el("nickname").minLength = 2;
  el("zone").value = profile.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Moscow";
  el("purpose").querySelector(`input[value="${profile.purpose || "both"}"]`).checked = true;
  el("nickname").value = profile.name;
  el("about").value = profile.bio || "";
  if (profile.registered) {
    for (const id of ["about-group", "zone-group", "purpose-group", "avatar-tools", "games-group"]) el(id).hidden = false;
    for (const id of ["registration-accounts", "registration-found", "registration-playtime",
      "registration-back", "registration-skip", "registration-contact-settings"]) el(id).hidden = true;
    renderGamePicker(profile.catalog, profile.game_ids || []);
  } else {
    const provider = el("registration-provider");
    provider.replaceChildren(...(profile.providers || []).map(name => new Option(accountLabels[name][0], name)));
    provider.onchange();
    el("registration-import-status").textContent = "";
    el("playtime-entries").replaceChildren();
    registrationPicker(profile, (profile.found || []).slice(0, 5).map(game => game.id));
    showRegistrationStep(0);
  }
  el("editor").querySelectorAll("details").forEach(group => {
    group.open = !profile.registered && ["about-group", "games-group", "zone-group"].includes(group.id);
  });
  editorStart = profile.registered ? profileFields() : null;
  updateEditorSummaries();
  backButton();
}

function showProfileCard() {
  if (!ownProfile.registered) { editor(ownProfile); return; }
  el("editor").hidden = true;
  el("own-card").hidden = false;
  el("profile-accounts").hidden = false;
  el("refresh-profile").hidden = false;
  el("profile-title").textContent = "Моя анкета";
}

async function renderProfile(profile) {
  ownProfile = profile;
  el("ml-qa").hidden = !profile.ml_qa;
  document.querySelector("nav").hidden = !profile.registered;
  if (!profile.registered) return;
  el("own-name").textContent = profile.name + ", " + profile.age;
  el("own-zone").textContent = profile.timezone;
  el("own-purpose").textContent = profile.purpose_label;
  el("own-bio").textContent = profile.bio || "Описание пока не заполнено.";
  showTags(el("own-games"), profileGameEntries(profile), "Игры ещё не выбраны");
  gameAccounts.preview(profile.linked || []);
  const icons = document.querySelectorAll("#own-games img, #profile-account-logos img");
  await Promise.all([
    loadPhoto(el("own-photo"), profile),
    Promise.allSettled([...icons].map(image => {
      image.loading = "eager";
      return image.decode();
    })),
  ]);
}

function navigate(next, remember = true) {
  const previous = tab === "accounts" ? "profile" : tab;
  if (remember && next !== previous) trail.push(previous);
  profileMode = "card";
  tab = next;
  for (const button of tabs) {
    const selected = next === button.dataset.tab;
    el(button.dataset.tab).hidden = !selected;
    if (selected || (next === "accounts" && button.dataset.tab === "profile")) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  el("game-accounts").hidden = tab !== "accounts";
  el("status").textContent = "";
  if (tab === "profile") showProfileCard();
  if (tab === "accounts") {
    el("game-accounts-title").focus({preventScroll: true});
    void gameAccounts.open();
  }
  if (tab === "party") partySearch.enter();
  else partySearch.closePicker();
  backButton();
  scrollMainToTop();
}

const partySearch = bindPartySearch(api, () => tab === "party", () => {
  openDialog()?.close();
  navigate("party");
}, backButton);

async function action(task) {
  if (busy) return;
  busy = true;
  const controls = [...document.querySelectorAll("nav button, #editor button, #again, #refresh-profile, #refresh-matches, #undo-button, #game-accounts button, #game-account-dialog button, #manage-game-accounts")];
  controls.forEach(button => { button.disabled = true; });
  try { await task(); }
  catch (e) { el("status").textContent = e.message; }
  finally { busy = false; controls.forEach(button => { button.disabled = false; }); }
}

const gameAccounts = bindGameAccounts({api, labels: accountLabels, action, onDialogOpen: backButton,
  updateProfile: profile => renderProfile({...ownProfile, ...profile})});
const contactSettings = bindContactSettings(api, backButton);

function react(kind, animation) {
  if (qa.active) return qa.update(kind, animation);
  return action(async () => {
    if (!current || current.qaPhoto) return;
    const [{ matched, match_id, feed, can_undo }] = await Promise.all([
      api("react", "POST", { target: current.id, kind }), animation
    ]);
    const name = current.name;
    const likedPhoto = matched ? photos.get(el("photo"))?.blob : null;
    if (kind === "like") renderLikes([current, ...outgoingLikes.filter(card => card.id !== current.id)]);
    el("undo-button").hidden = !can_undo;
    void renderQueue(feed);
    if (matched) {
      knownMatches?.add(match_id);
      void api("matches").then(renderMatches).catch(error => { el("status").textContent = error.message; });
      el("match-message").textContent = "У вас с игроком «" + name + "» взаимная симпатия.";
      showMutualPictures(photos.get(el("own-photo"))?.blob, likedPhoto);
      const slot = node("div", "");
      el("mutual-contact").replaceChildren(slot);
      void showContact(slot, match_id);
      backButton();
    }
  });
}

async function prepareTabs() {
  const initial = await api("bootstrap");
  contactSettings.setEnabled(Boolean(initial.features?.discord));
  el("undo-button").hidden = !initial.can_undo;
  const readyFeed = renderQueue(initial.feed);
  const readyProfile = renderProfile(initial.profile);
  renderLikes(initial.likes ?? []);
  const media = Promise.all([readyProfile, readyFeed, renderMatches(initial.matches)]);
  let deadline;
  // Give images a head start, but never block all tabs on a slow media request.
  await Promise.race([media, new Promise(resolve => { deadline = setTimeout(resolve, 6000); })]);
  clearTimeout(deadline);
  if (initial.profile.registered) showProfileCard();
}

async function start() {
  tabs.forEach(button => { button.disabled = true; });
  if (!tg?.initData && !localDebug) {
    el("startup-animation").hidden = true;
    el("startup-spinner").hidden = true;
    setPlatformLabel(el("loading").querySelector("p"), "Открой AltTab через /miniapp в личном чате с ботом.", "telegram");
    el("preview").hidden = false;
    return;
  }
  tg?.ready();
  tg?.expand();
  el("retry").hidden = true;
  el("startup-animation").hidden = false;
  el("startup-spinner").hidden = false;
  el("loading").querySelector("p").textContent = "Открываем AltTab…";
  try {
    await Promise.all([prepareTabs(), waitForStartup()]);
    el("loading").hidden = true;
    tabs.forEach(button => { button.disabled = false; });
    if (!localDebug) el("go-back").hidden = false;
    navigate(ownProfile.registered ? "feed" : "profile", false);
    partySearch.start();
    if (new URLSearchParams(location.search).get("view") === "contacts") contactSettings.open();
  } catch (e) {
    el("startup-animation").hidden = true;
    el("startup-spinner").hidden = true;
    el("loading").querySelector("p").textContent = e.name === "TimeoutError" ? "AltTab долго отвечает. Попробуй ещё раз." : e.message;
    el("retry").hidden = false;
  }
}

el("empty").querySelector("p").textContent = "Новые анкеты появятся здесь. Поиск можно обновить.";
el("again").textContent = "Обновить подбор";
el("demo-storage").hidden = true;
for (const id of ["age-line", "zone-group", "purpose-group", "avatar-tools", "refresh-matches"]) el(id).hidden = false;
el("age").required = el("zone").required = true;
bindZonePicker(el("zone"), el("zone-options"));
el("zone").addEventListener("change", updateEditorSummaries);
const cropPhoto = bindPhotoCrop(file => {
  draftPhoto = file;
  updateDraftPhoto();
  updateEditorSummaries();
}, backButton);
const avatarTools = el("avatar-tools");
const pastePhoto = el("paste-photo");
const photoTypes = ["image/jpeg", "image/png"];

function showPhotoError(message) {
  const error = el("photo-error");
  error.textContent = message;
  error.hidden = !message;
}

function canSelectPhoto() {
  return tab === "profile" && !busy && !openDialog() && avatarTools.open && !avatarTools.closest("[hidden]");
}

function selectPhoto(file) {
  if (!file || !canSelectPhoto()) return;
  if (!photoTypes.includes(file.type) || !file.size || file.size > 10 * 1024 * 1024) {
    showPhotoError("Выбери фото JPEG или PNG до 10 МБ.");
    return;
  }
  showPhotoError("");
  void cropPhoto(file);
}

el("avatar-file").addEventListener("change", event => {
  const file = event.target.files[0];
  // Allow the same image to be selected again. Only the confirmed frame is a draft.
  event.target.value = "";
  selectPhoto(file);
});

document.addEventListener("paste", event => {
  if (!canSelectPhoto() || !event.clipboardData) return;
  if (event.target.closest?.("input:not([type=file]), textarea, [contenteditable=true]") &&
      event.clipboardData.types.includes("text/plain")) return;
  const image = [...event.clipboardData.files].find(file => photoTypes.includes(file.type)) ||
    [...event.clipboardData.files].find(file => file.type.startsWith("image/"));
  if (!image) return;
  event.preventDefault();
  selectPhoto(image);
});

if (typeof navigator.clipboard?.read === "function") {
  pastePhoto.hidden = false;
  pastePhoto.onclick = async () => {
    if (!canSelectPhoto()) return;
    pastePhoto.disabled = true;
    try {
      const items = await navigator.clipboard.read();
      for (const item of items) {
        const type = item.types.find(type => photoTypes.includes(type));
        if (!type) continue;
        const blob = await item.getType(type);
        selectPhoto(new File([blob], type === "image/png" ? "Фото.png" : "Фото.jpg", {type}));
        return;
      }
      if (canSelectPhoto()) showPhotoError("Скопируй изображение JPEG или PNG и попробуй снова.");
    } catch {
      if (canSelectPhoto()) showPhotoError("Буфер обмена недоступен. Попробуй Ctrl+V, ⌘V или выбери файл.");
    } finally {
      pastePhoto.disabled = false;
    }
  };
}
el("edit-profile").onclick = () => editor(ownProfile);
el("manage-game-accounts").onclick = () => navigate("accounts", false);
el("go-back").onclick = goBack;
el("undo-button").textContent = "Вернуть пропуск";
el("undo-button").disabled = false;
el("undo-button").hidden = true;
el("editor").addEventListener("input", event => { if (event.target.id !== "game-search") updateEditorSummaries(); });
el("registration-provider").onchange = () => {
  const provider = el("registration-provider").value;
  setPlatformLabel(el("registration-platform-label"), "Платформа", provider);
  el("registration-identity-label").firstElementChild.textContent = accountLabels[provider]?.[1] || "Профиль";
  el("registration-identity").value = "";
};
el("registration-identity").onkeydown = event => {
  if (event.key !== "Enter" || event.isComposing) return;
  event.preventDefault();
  el("import-registration-account").click();
};
el("import-registration-account").onclick = () => action(async () => {
  const provider = el("registration-provider").value;
  const identity = el("registration-identity").value.trim();
  const status = el("registration-import-status");
  status.textContent = "Проверяем профиль…";
  try {
    const result = await api("registration/" + provider, "POST", {identity});
    const previousTop = new Set((ownProfile.found || []).slice(0, 5).map(game => game.id));
    const checked = new Set(selectedGames().map(input => Number(input.value)));
    const manual = [...checked].filter(id => !previousTop.has(id));
    const available = new Set([...ownProfile.catalog, ...result.found].map(game => game.id));
    const top = result.found.slice(0, 5).filter(game => !previousTop.has(game.id) || checked.has(game.id));
    Object.assign(ownProfile, result);
    registrationPicker(ownProfile, [...new Set([...manual.filter(id => available.has(id)), ...top.map(game => game.id)])].slice(0, 10));
    updateEditorSummaries();
    el("registration-identity").value = "";
    status.textContent = result.missing.length ? "Часть статистики недоступна." : "Аккаунт добавлен.";
  } catch (error) {
    status.textContent = error.message;
  }
});
el("registration-back").onclick = () => showRegistrationStep(
  registrationStep === 3 && !selectedGames().length ? 1 : registrationStep - 1
);
el("registration-skip").onclick = () => {
  if (registrationStep === 1) {
    for (const input of selectedGames()) input.checked = false;
    updateEditorSummaries();
  }
  el("playtime-entries").replaceChildren();
  showRegistrationStep(3);
};
el("editor").addEventListener("invalid", event => {
  const group = event.target.closest("details");
  if (group) group.open = true;
}, true);
bindSocialTabs(() => switchMainTab("feed", navigate));
tabs.forEach(button => { button.onclick = () => switchMainTab(button.dataset.tab, navigate); });
el("retry").onclick = start;
el("again").onclick = () => action(async () => { await renderQueue(await api("feed")); });
el("refresh-profile").onclick = () => action(async () => {
  await renderProfile(await api("me"));
  showProfileCard();
});
el("refresh-matches").onclick = () => action(async () => {
  const [matches, likes] = await Promise.all([api("matches"), api("likes")]);
  renderLikes(likes);
  await renderMatches(matches);
});
bindProfileSwipes(el("player"), () => Boolean(current && !busy && !qa.busy && tab === "feed"), react);
bindTelegramDeckGestures(tg);
el("undo-button").onclick = () => action(async () => {
  const result = await api("undo", "POST");
  el("undo-button").hidden = true;
  void renderQueue(result.card ? result.feed : await api("feed"));
  el("status").textContent = result.card ? "Предыдущая анкета возвращена." : "Этот пропуск больше нельзя вернуть.";
});
el("editor").onsubmit = event => {
  event.preventDefault();
  if (busy) return;
  if (profileMode === "create" && registrationStep < 3) {
    if (registrationStep === 1 && selectedGames().length > 10) {
      el("status").textContent = "Выбери до 10 игр.";
      return;
    }
    showRegistrationStep(registrationStep === 1 && !selectedGames().length ? 3 : registrationStep + 1);
    return;
  }
  action(async () => {
    const creating = profileMode === "create";
    const fields = profileFields();
    if (fields.game_ids.length > 10) {
      el("games-group").open = true;
      el("game-search").focus();
      throw new Error("Выбери до 10 игр.");
    }
    const file = draftPhoto;
    if (creating) {
      await api("me", "POST", {...fields, consent: el("consent").checked, linked: ownProfile.linked || [],
        reported_playtime: reportedPlaytime(), contact_mode: contactSettings.mode()});
    } else {
      const changes = Object.fromEntries(Object.entries(fields).filter(([key, value]) =>
        JSON.stringify(value) !== JSON.stringify(editorStart[key])));
      if (Object.keys(changes).length) await api("me", "PATCH", changes);
    }
    let message = creating ? "Анкета опубликована." : "Анкета сохранена.";
    if (file) {
      try { await api("me/photo", "PUT", file); }
      catch (error) { message += " Фото не изменилось. " + error.message; }
    }
    const [profile, feed] = await Promise.all([api("me"), api("feed")]);
    const readyProfile = renderProfile(profile);
    void renderQueue(feed);
    await readyProfile;
    navigate("profile", false);
    el("status").textContent = message;
  });
};
el("continue").onclick = () => el("mutual").close();
el("show-matches").onclick = () => {
  el("mutual").close();
  selectSocialPane(false);
  switchMainTab("matches", navigate);
};
document.querySelectorAll("dialog").forEach(dialog => dialog.addEventListener("close", backButton));
bindThemeTelegram(tg);
const qa = bindMLQA();
bindAppSettings(tg?.initData || localDebug ? loadAchievements : null, backButton);
if (tg?.isVersionAtLeast("6.1")) tg.BackButton.onClick(goBack);
start();
