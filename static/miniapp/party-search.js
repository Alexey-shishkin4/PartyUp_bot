"use strict";

function bindPartySearch(api, isOpen, openTab) {
  const el = id => document.getElementById(id);
  const form = el("party-form");
  const status = el("party-status");
  const notices = el("party-notices");
  const badge = el("party-count");
  const submit = el("party-submit");
  const description = el("party-description");
  const consent = el("party-consent");
  let pending;
  let writing = false;
  let running = false;
  let signature;
  let end = 0;
  let previewStats;
  const announced = new Set();
  const urls = new Set();
  const picker = bindPartyPicker(updateDraft);

  function node(kind, text, style) {
    const element = document.createElement(kind);
    if (text !== undefined) element.textContent = text;
    if (style) element.className = style;
    return element;
  }

  function button(text, callback, primary = false) {
    const element = node("button", text, primary ? "primary" : undefined);
    element.type = "button";
    element.onclick = callback;
    return element;
  }

  const sizes = values => values.map(value => "+" + value).join(" · ");

  function statLabels(stats, includeMatches = false) {
    if (!stats) return [];
    const labels = [...stats.ranks];
    if (stats.minutes !== null) {
      labels.push(Math.floor(stats.minutes / 60) + " ч " + stats.minutes % 60 + " мин");
    }
    if (includeMatches && stats.matches !== null) labels.push("Матчей: " + stats.matches);
    return labels;
  }

  function statTags(element, labels) {
    element.replaceChildren(...labels.map(label => node("span", label, "tag")));
    element.hidden = !labels.length;
  }

  function selectedSizes() {
    return [...form.querySelectorAll("[name=party-size]:checked")].map(input => Number(input.value));
  }

  function updateDraft() {
    const game = picker.selected();
    const chosen = selectedSizes();
    const bio = description.value.trim();
    const missing = [!game && "игру", !chosen.length && "количество игроков"].filter(Boolean);
    const needs = [];
    if (missing.length) needs.push("Выбери " + missing.join(" и ") + ".");
    if (!consent.checked) needs.push("Подтверди согласие на обмен контактами.");
    if (bio.length > 200 || bio.includes("\0")) needs.push("Проверь описание, максимум 200 символов.");
    submit.disabled = writing || form.hidden || needs.length > 0;
    const hint = el("party-missing");
    hint.textContent = needs.join(" ");
    hint.hidden = !needs.length;
    el("party-preview").hidden = !game;
    if (!game) return;
    el("party-preview-game").textContent = game.name;
    el("party-preview-sizes").textContent = chosen.length ? sizes(chosen) : "";
    const labels = statLabels(game.stats);
    const statsKey = JSON.stringify([game.id, labels]);
    if (previewStats !== statsKey) {
      previewStats = statsKey;
      statTags(el("party-preview-stats"), labels);
    }
    const previewDescription = el("party-preview-description");
    previewDescription.textContent = bio;
    previewDescription.hidden = !bio;
  }

  function clock() {
    const timer = el("party-clock");
    if (!timer) return;
    const seconds = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    timer.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }

  async function portrait(image, match) {
    try {
      const blob = await api("photo/" + match.player_id + "?party=" + match.id + "&size=thumb");
      if (!image.isConnected) return;
      const url = URL.createObjectURL(blob);
      urls.add(url);
      image.src = url;
    } catch { /* Keep the default portrait. */ }
  }

  function showMatches(search) {
    const list = node("div", undefined, "party-results");
    for (const match of search.matches) {
      const card = node("article", undefined, "party-peer");
      const image = node("img", undefined, "party-portrait");
      image.alt = "";
      image.width = image.height = 56;
      image.src = "/miniapp/avatar";
      const info = node("div", undefined, "party-peer-info");
      info.append(node("h3", match.name), node("p", sizes(match.sizes), "party-peer-sizes"));
      if (match.description) info.append(node("p", match.description, "party-description"));
      const numbers = statLabels(match.stats, true);
      if (numbers.length) info.append(node("p", numbers.join(" · "), "hint"));
      if (!match.available) info.append(node("p", "Заявка недоступна", "hint"));
      if (match.contact) {
        info.append(contactLink(match.contact));
      } else if (match.available) {
        info.append(button("Выбрать тиммейта", () => change("party/choose/" + match.id)));
      }
      card.append(image, info);
      list.append(card);
      queueMicrotask(() => { if (image.isConnected) portrait(image, match); });
    }
    if (!search.matches.length) {
      const waiting = node("div", undefined, "party-waiting");
      const radar = node("span", undefined, "party-radar");
      radar.setAttribute("aria-hidden", "true");
      radar.append(node("span"), node("span"), node("span"));
      waiting.append(radar, node("p", "Проверяем новые заявки", "hint"));
      list.append(waiting);
    }
    return list;
  }

  function contactLink(contact) {
    const link = node("a", contact.label, "party-contact");
    link.href = contact.url;
    link.rel = "noreferrer";
    if (contact.url.startsWith("https://t.me/")) {
      link.onclick = event => {
        const telegram = window.Telegram?.WebApp;
        if (telegram?.openTelegramLink) {
          event.preventDefault();
          telegram.openTelegramLink(contact.url);
        }
      };
    }
    return link;
  }

  function render(payload) {
    const active = payload.searches.find(search => search.active);
    el("party-unregistered").hidden = payload.registered;
    form.hidden = !payload.registered || Boolean(active);
    if (form.hidden) picker.close();
    picker.update(payload.games);
    updateDraft();
    const activeStats = active ? statLabels(payload.games.find(game => game.id === active.game_id)?.stats) : [];
    const nextSignature = JSON.stringify([payload.searches, activeStats, payload.contacts]);
    if (nextSignature === signature) return;
    signature = nextSignature;
    for (const url of urls) URL.revokeObjectURL(url);
    urls.clear();
    const current = el("party-active");
    current.replaceChildren();
    if (active) {
      const panel = node("div", undefined, "panel party-running");
      const timer = node("span");
      timer.id = "party-clock";
      timer.setAttribute("aria-label", "До окончания поиска");
      const top = node("div", undefined, "party-running-head");
      top.append(node("h2", "Ищем вам тиммейтов"), timer);
      const actions = node("div", undefined, "party-actions");
      if (active.can_extend) actions.append(button("Продлить на 60 минут", () => change("party/extend/" + active.id), true));
      actions.append(button("Завершить поиск", () => change("party/stop/" + active.id)));
      panel.append(top, node("p", active.game + " · " + sizes(active.sizes)));
      const stats = node("div", undefined, "party-stat-list");
      statTags(stats, activeStats);
      panel.append(stats);
      if (active.description) panel.append(node("p", active.description, "party-description"));
      panel.append(node("p", "Поиск продолжится, даже если закрыть AltTab.", "hint"), actions);
      current.append(panel, node("h2", "Тиммейты · " + active.matches.length), showMatches(active));
      end = Date.parse(active.expires_at);
      clock();
    }
    const contacts = el("party-contacts");
    contacts.replaceChildren();
    const visible = new Set((active?.matches || []).filter(match => match.contact).map(match => match.player_id));
    const saved = payload.contacts.filter(item => !visible.has(item.player_id));
    if (saved.length) contacts.append(node("h2", "Открытые контакты"));
    for (const item of saved) {
      const row = node("div", undefined, "party-saved-contact");
      row.append(node("strong", item.name), contactLink(item.contact));
      contacts.append(row);
    }
  }

  function announce(items) {
    badge.textContent = items.length > 99 ? "99+" : items.length;
    badge.hidden = !items.length;
    const messages = {
      match: "Найден новый тиммейт",
      contact: "Открыт Telegram-контакт",
      extend: "Можно продлить поиск",
    };
    const remove = item => {
      item.remove();
      notices.hidden = !notices.children.length;
    };
    for (const notice of items) {
      if (announced.has(notice.id)) continue;
      announced.add(notice.id);
      const item = node("li");
      item.append(button(messages[notice.kind] + " · " + notice.game, () => {
        remove(item);
        openTab();
      }));
      notices.prepend(item);
      window.setTimeout(() => {
        if (!item.isConnected) return;
        item.classList.add("party-toast-exiting");
        const animation = item.getAnimations?.().find(effect => effect.animationName === "party-toast-exit");
        if (animation) {
          const finish = () => remove(item);
          animation.finished.then(finish, finish);
        } else {
          remove(item);
        }
      }, 5000);
    }
    while (notices.children.length > 3) notices.lastChild.remove();
    notices.hidden = !notices.children.length;
  }

  async function load(foreground) {
    try {
      if (!isOpen()) {
        const {notices: items} = await api("party/notices");
        return announce(items);
      }
      const state = await api("party");
      announce(state.notices);
      if (isOpen()) {
        render(state);
        if (state.notices.length) {
          await api("party/seen", "POST", {ids: state.notices.map(notice => notice.id)});
          badge.hidden = true;
        }
      }
    } catch (error) {
      if (foreground && isOpen()) status.textContent = error.message;
    }
  }

  async function refresh(foreground = false) {
    if (writing || (document.hidden && !foreground)) return;
    if (pending) {
      if (foreground) {
        await pending;
        return refresh();
      }
      return;
    }
    pending = load(foreground);
    try {
      await pending;
    } finally {
      pending = null;
    }
  }

  async function change(path, data) {
    if (writing) return;
    writing = true;
    updateDraft();
    status.textContent = "";
    try {
      await pending;
      await api(path, "POST", data);
      if (path === "party") {
        form.reset();
        picker.reset();
      }
    } catch (error) {
      status.textContent = error.message;
    } finally {
      writing = false;
      updateDraft();
    }
    await refresh(true);
  }

  form.addEventListener("input", updateDraft);
  form.addEventListener("submit", event => {
    event.preventDefault();
    updateDraft();
    if (submit.disabled) return;
    change("party", {
      game_id: picker.selected().id, sizes: selectedSizes(), description: description.value, consent: consent.checked,
    });
  });

  function start() {
    if (running) return;
    running = true;
    window.setInterval(refresh, 8000);
    window.setInterval(clock, 1000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  }

  return {start, refresh, closePicker: picker.close};
}
