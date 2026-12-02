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
let ownProfile;
const photos = new WeakMap();
const contacts = new Map();
const socialThumbs = new Map();
const thumbJobs = [];
let activeThumbs = 0;
let draftPhotoUrl;
let upcoming;
let matchRender = 0;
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

async function api(path, method = "GET", data) {
  const file = data instanceof Blob;
  const identity = localDebug ? { "X-PartyUp-Debug": "1" } : { Authorization: "tma " + tg.initData };
  const response = await fetch("/miniapp/api/" + path, {
    method, headers: { ...identity, "Content-Type": file ? data.type : "application/json" },
    body: file ? data : (data === undefined ? undefined : JSON.stringify(data)),
    signal: method === "GET" ? AbortSignal.timeout?.(/^(photo|contact)\//.test(path) ? 8000 : 15000) : undefined
  });
  if (!response.ok) {
    throw new Error(response.status >= 500 ? "Сервис временно недоступен. Попробуй ещё раз."
      : (await response.text()) || "Не удалось выполнить запрос.");
  }
  if (path === "feed") el("undo-button").hidden = response.headers.get("X-Can-Undo") !== "1";
  return path.startsWith("photo/") ? response.blob() : response.json();
}

function backButton() {
  const inner = trail.length > 0 || profileMode === "edit" || Boolean(openDialog());
  if (localDebug) el("go-back").hidden = !inner;
  el("go-back").textContent = inner ? "← Назад" : "← В чат";
  if (tg?.isVersionAtLeast("6.1")) {
    if (inner) tg.BackButton.show(); else tg.BackButton.hide();
  }
}

function goBack() {
  if (busy) return;
  if (openDialog()) openDialog().close();
  else if (tab === "profile" && profileMode === "edit") navigate("profile", false);
  else if (trail.length) navigate(trail.pop(), false);
  else tg?.close();
}

function showTags(slot, games, empty) {
  slot.replaceChildren(...(games.length ? games.map(name => node("span", name, "tag"))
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
  const loading = {};
  photos.set(img, loading);
  const portrait = img.closest(".portrait");
  const retry = portrait.querySelector(".retry-photo");
  retry.hidden = true;
  retry.onclick = () => loadPhoto(img, card, undefined, query);
  portrait.setAttribute("aria-busy", "true");
  let photoFailed = false;
  try {
    const image = (await prefetched) || (!preview && await photoData(card, query));
    if (photos.get(img) !== loading) return;
    if (image) {
      loading.url = URL.createObjectURL(image);
      loading.generated = image.type === "image/png";
      img.classList.toggle("pixel-avatar", loading.generated);
      img.src = loading.url;
      await img.decode();
    }
  } catch {
    if (photos.get(img) === loading) {
      if (loading.url) URL.revokeObjectURL(loading.url);
      delete loading.url;
      img.removeAttribute("src");
      photoFailed = !preview;
    }
  }
  if (photos.get(img) !== loading) return;
  img.hidden = !img.hasAttribute("src");
  retry.hidden = !photoFailed;
  portrait.setAttribute("aria-busy", "false");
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
  showTags(deckField(surface, "common"), card.common_games, "Пока нет общих игр");
  showTags(deckField(surface, "games"), [...card.games, ...card.additional_games], "Игры ещё не выбраны");
}

function promotePhoto(target, source) {
  const loaded = photos.get(source);
  if (!loaded?.url || source.hidden) return false;
  resetPhoto(target);
  photos.delete(source);
  source.hidden = true;
  source.removeAttribute("src");
  photos.set(target, loaded);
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
  achievementAt = 0;
  const promote = Boolean(upcoming && upcoming.id === card?.id && upcoming.revision === card?.photo_revision);
  const shown = renderFeed(card, promote ? upcoming.photo : undefined, promote);
  if (upcoming?.id !== next?.id || upcoming?.revision !== next?.photo_revision) {
    upcoming = next
      ? {id: next.id, revision: next.photo_revision, photo: photoData(next, "?prefetch=1").catch(() => null)}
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

async function showContact(slot, id, refresh = false) {
  slot.textContent = "Загружаем контакт…";
  try {
    if (refresh || !contacts.has(id)) contacts.set(id, api("contact/" + id));
    const { username } = await contacts.get(id);
    if (!username) { slot.textContent = "У игрока пока нет @username."; return; }
    const link = node("a", "@" + username);
    link.href = "https://t.me/" + username;
    if (tg) link.onclick = event => { event.preventDefault(); tg.openTelegramLink(link.href); };
    else { link.target = "_blank"; link.rel = "noopener"; }
    slot.replaceChildren(link);
  } catch (error) {
    const retry = node("button", "Обновить контакт");
    retry.onclick = () => showContact(slot, id, true);
    slot.replaceChildren(node("small", error.message), retry);
  }
}

async function renderMatches(matches) {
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
  const draftPhoto = el("avatar-file").files[0];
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
  const file = el("avatar-file").files[0];
  draftPhotoUrl = file && ["image/jpeg", "image/png"].includes(file.type) && file.size <= 10 * 1024 * 1024
    ? URL.createObjectURL(file) : undefined;
  const photo = el("draft-photo");
  const source = draftPhotoUrl || (!el("own-photo").hidden && el("own-photo").getAttribute("src"));
  if (source) photo.src = source;
  else photo.removeAttribute("src");
  photo.hidden = !source;
  el("file-name").textContent = file?.name || "JPEG или PNG · до 10 МБ";
}

function editor(profile) {
  profileMode = profile.registered ? "edit" : "create";
  el("own-card").hidden = true;
  el("editor").hidden = false;
  el("refresh-profile").hidden = true;
  el("profile-title").textContent = profile.registered ? "Изменить анкету" : "Создать анкету";
  el("save-profile").textContent = profile.registered ? "Сохранить анкету" : "Опубликовать анкету";
  el("consent-line").hidden = profile.registered;
  el("consent").required = !profile.registered;
  el("consent").checked = false;
  el("avatar-file").value = "";
  updateDraftPhoto();
  el("age").value = profile.age || "";
  el("zone").value = profile.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Moscow";
  el("purpose").querySelector(`input[value="${profile.purpose || "both"}"]`).checked = true;
  el("nickname").value = profile.name;
  el("about").value = profile.bio || "";
  renderGamePicker(profile.catalog, profile.game_ids || []);
  el("editor").querySelectorAll("details").forEach(group => {
    group.open = !profile.registered && ["about-group", "games-group", "zone-group"].includes(group.id);
  });
  updateEditorSummaries();
  backButton();
}

function showProfileCard() {
  if (!ownProfile.registered) { editor(ownProfile); return; }
  el("editor").hidden = true;
  el("own-card").hidden = false;
  el("refresh-profile").hidden = false;
  el("profile-title").textContent = "Моя анкета";
}

function renderProfile(profile) {
  ownProfile = profile;
  document.querySelector("nav").hidden = !profile.registered;
  if (!profile.registered) return;
  el("own-name").textContent = profile.name + ", " + profile.age;
  el("own-zone").textContent = profile.timezone;
  el("own-purpose").textContent = profile.purpose_label;
  el("own-bio").textContent = profile.bio || "Описание пока не заполнено.";
  showTags(el("own-games"), [...profile.games, ...profile.additional_games], "Игры ещё не выбраны");
  return loadPhoto(el("own-photo"), profile);
}

function navigate(next, remember = true) {
  if (remember && next !== tab) trail.push(tab);
  profileMode = "card";
  tab = next;
  for (const button of tabs) {
    const selected = next === button.dataset.tab;
    el(button.dataset.tab).hidden = !selected;
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  el("status").textContent = "";
  if (tab === "profile") showProfileCard();
  backButton();
  window.scrollTo(0, 0);
}

async function action(task) {
  if (busy) return;
  busy = true;
  const controls = [...document.querySelectorAll("nav button, #editor button, #again, #refresh-profile, #refresh-matches, #undo-button")];
  controls.forEach(button => { button.disabled = true; });
  try { await task(); }
  catch (e) { el("status").textContent = e.message; }
  finally { busy = false; controls.forEach(button => { button.disabled = false; }); }
}

function react(kind, animation) {
  return action(async () => {
    if (!current) return;
    const [{ matched, match_id, feed, can_undo }] = await Promise.all([
      api("react", "POST", { target: current.id, kind }), animation
    ]);
    const name = current.name;
    if (kind === "like") renderLikes([current, ...outgoingLikes.filter(card => card.id !== current.id)]);
    el("undo-button").hidden = !can_undo;
    void renderQueue(feed);
    if (matched) {
      void api("matches").then(renderMatches).catch(error => { el("status").textContent = error.message; });
      el("match-message").textContent = "У вас с игроком «" + name + "» взаимная симпатия.";
      el("mutual").showModal();
      const slot = node("div", "");
      el("mutual-contact").replaceChildren(slot);
      void showContact(slot, match_id);
      backButton();
    }
  });
}

async function prepareTabs() {
  const initial = await api("bootstrap");
  el("undo-button").hidden = !initial.can_undo;
  const readyFeed = renderQueue(initial.feed);
  const readyProfile = renderProfile(initial.profile);
  renderLikes(initial.likes ?? []);
  await Promise.all([
    readyProfile,
    readyFeed,
    renderMatches(initial.matches)
  ]);
}

async function start() {
  tabs.forEach(button => { button.disabled = true; });
  if (!tg?.initData && !localDebug) {
    el("startup-animation").hidden = true;
    el("startup-spinner").hidden = true;
    el("loading").querySelector("p").textContent = "Открой AltTab через /miniapp в личном чате с ботом.";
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
el("avatar-file").addEventListener("change", updateDraftPhoto);
el("edit-profile").onclick = () => editor(ownProfile);
el("go-back").onclick = goBack;
el("undo-button").textContent = "Вернуть пропуск";
el("undo-button").disabled = false;
el("undo-button").hidden = true;
el("editor").addEventListener("input", event => { if (event.target.id !== "game-search") updateEditorSummaries(); });
el("editor").addEventListener("invalid", event => {
  const group = event.target.closest("details");
  if (group) group.open = true;
}, true);
bindSocialTabs(() => navigate("feed"));
tabs.forEach(button => { button.onclick = () => navigate(button.dataset.tab); });
el("retry").onclick = start;
el("again").onclick = () => action(async () => { await renderQueue(await api("feed")); });
el("refresh-profile").onclick = () => action(async () => {
  await renderProfile(await api("me"));
  showProfileCard();
});
el("refresh-matches").onclick = () => action(async () => {
  const [matches, likes] = await Promise.all([api("matches"), api("likes")]);
  contacts.clear();
  renderLikes(likes);
  await renderMatches(matches);
});
bindProfileSwipes(el("player"), () => Boolean(current && !busy && tab === "feed"), react);
bindTelegramDeckGestures(tg);
el("undo-button").onclick = () => action(async () => {
  const result = await api("undo", "POST");
  el("undo-button").hidden = true;
  void renderQueue(result.card ? result.feed : await api("feed"));
  el("status").textContent = result.card ? "Предыдущая анкета возвращена." : "Этот пропуск больше нельзя вернуть.";
});
el("editor").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    const creating = profileMode === "create";
    const ids = [...el("choices").querySelectorAll(":checked")].map(input => Number(input.value));
    if (ids.length > 10 || (creating && !ids.length)) {
      el("games-group").open = true;
      el("game-search").focus();
      throw new Error("Выбери от 1 до 10 игр.");
    }
    const file = el("avatar-file").files[0];
    if (file && (file.size > 10 * 1024 * 1024 || !["image/jpeg", "image/png"].includes(file.type))) {
      throw new Error("Выбери фото JPEG или PNG до 10 МБ.");
    }
    await api("me", creating ? "POST" : "PUT", {
      name: el("nickname").value.trim(), bio: el("about").value.trim(), age: Number(el("age").value),
      timezone: el("zone").value.trim(), purpose: el("purpose").querySelector(":checked").value, game_ids: ids,
      ...(creating ? {consent: el("consent").checked} : {})
    });
    let message = creating ? "Анкета опубликована." : "Анкета сохранена.";
    if (file) {
      try { await api("me/photo", "PUT", file); }
      catch (error) { message += " Фото не изменилось. " + error.message; }
    }
    const [profile, feed] = await Promise.all([api("me"), api("feed")]);
    void renderProfile(profile);
    void renderQueue(feed);
    navigate("profile", false);
    el("status").textContent = message;
  });
};
el("continue").onclick = () => el("mutual").close();
el("show-matches").onclick = () => { el("mutual").close(); selectSocialPane(false); navigate("matches"); };
document.querySelectorAll("dialog").forEach(dialog => dialog.addEventListener("close", backButton));
bindThemeTelegram(tg);
bindAppSettings(tg?.initData || localDebug ? loadAchievements : null, backButton);
if (tg?.isVersionAtLeast("6.1")) tg.BackButton.onClick(goBack);
start();
