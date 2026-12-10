"use strict";

function bindPartySearch(api, isOpen, openTab, onDialogOpen) {
  const el = id => document.getElementById(id);
  const form = el("party-form");
  const status = el("party-status");
  const loadState = el("party-load-state");
  const loadMessage = el("party-load-message");
  const retry = el("party-retry");
  const notices = el("party-notices");
  const badge = el("party-count");
  const submit = el("party-submit");
  const description = el("party-description");
  const consent = el("party-consent");
  const seats = form.elements.namedItem("party-seats");
  const wanted = form.elements.namedItem("party-wanted");
  const newLobby = el("party-new");
  const dialog = el("party-action-dialog");
  const dialogForm = el("party-action-form");
  const dialogFields = el("party-action-fields");
  const dialogStatus = el("party-action-status");
  const dialogSubmit = el("party-action-submit");
  const lobbyPicker = bindPartyPicker(el("party-lobby-picker"), () => {
    navigatePage(0);
  });
  const listings = el("party-lobbies");
  const pagination = el("party-pagination");
  const chooseGame = "Выберите игру.";
  const announced = new Set();
  const expanded = new Set();
  const urls = new Set();
  const lobbyBackoff = pollingBackoff(8000);
  const noticeBackoff = pollingBackoff(8000);
  let payload;
  let pending;
  let loaded = false;
  let manualRetry;
  let refreshError;
  let writing = false;
  let running = false;
  let drafting = false;
  let signature;
  let page = 0;
  let revision = 0;
  let catalogNeeded = true;
  let cached;
  let end = 0;
  let previewStats;
  let dialogAction;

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

  function rankEntries(stats) {
    return stats?.rank_entries || stats?.ranks?.map(label => ({label})) || [];
  }

  function statTags(element, gameId, stats) {
    const tags = rankEntries(stats).map(rank => gameRankLabel(gameId, rank, "", "tag"));
    if (stats?.minutes != null) tags.push(node("span", Math.floor(stats.minutes / 60) + " ч " + stats.minutes % 60 + " мин", "tag"));
    if (stats?.matches != null) tags.push(node("span", "Матчей: " + stats.matches, "tag"));
    element.replaceChildren(...tags);
    element.hidden = !tags.length;
  }

  function check(label, required = false) {
    const container = node("label", undefined, "party-consent");
    const input = node("input");
    input.type = "checkbox";
    input.required = required;
    container.append(input, label);
    return {container, input};
  }

  const space = lobby => lobby.used + "/" + lobby.capacity;
  const leader = lobby => lobby?.leader_id === payload.viewer_id;

  function seatLine(lobby, own = false) {
    const free = lobby.capacity - lobby.used;
    const line = node("div", undefined, "party-seat-line");
    const slots = node("div", undefined, "party-seat-slots");
    slots.setAttribute("aria-hidden", "true");
    for (const [count, occupied] of [[lobby.used, true], [free, false]]) {
      const variant = occupied ? " is-occupied" : "";
      const shown = count > 5 ? 4 : count;
      for (let index = 0; index < shown; index++) {
        const seat = node("span", occupied ? undefined : "+", "party-seat" + variant);
        if (occupied) {
          const ns = "http://www.w3.org/2000/svg";
          const icon = document.createElementNS(ns, "svg");
          const use = document.createElementNS(ns, "use");
          icon.setAttribute("class", "icon");
          use.setAttribute("href", "#person");
          icon.append(use);
          seat.append(icon);
        }
        slots.append(seat);
      }
      if (shown < count) slots.append(node("span", "+" + (count - shown), "party-seat party-seat-extra" + variant));
    }
    const label = free ? (own ? "Ищем +" : "Ищут +") + free : "Лобби заполнено";
    const remaining = node("strong", label, free ? "party-seat-open" : "party-seat-full");
    line.append(slots, remaining);
    return line;
  }

  function selectedGame() {
    const game = lobbyPicker.selected();
    return game?.id ? game : null;
  }

  function updateDraft() {
    if (!payload) return;
    const game = selectedGame();
    const missing = [];
    const occupied = +seats.value;
    const additional = +wanted.value;
    const limit = payload.max_capacity;
    const capacity = occupied + additional;
    const validCounts = occupied > 0 && additional > 0 && capacity <= limit;
    for (const option of seats) option.disabled = +option.value + additional > limit;
    for (const option of wanted) option.disabled = occupied + +option.value > limit;
    if (!game) missing.push(chooseGame);
    if (!validCounts) missing.push("Проверь размер компании и число свободных мест.");
    if (!consent.checked) missing.push("Подтверди согласие на обмен контактами.");
    submit.disabled = writing || form.hidden || missing.length > 0;
    const hint = el("party-missing");
    hint.textContent = missing.join(" ");
    hint.hidden = !missing.length;
    el("party-preview").hidden = !game;
    if (!game) return;
    el("party-preview-sizes").textContent = validCounts ? occupied + "/" + capacity : "";
    const statsKey = JSON.stringify([game.id, game.name, game.stats]);
    if (previewStats !== statsKey) {
      previewStats = statsKey;
      setGameLabel(el("party-preview-game"), game);
      statTags(el("party-preview-stats"), game.id, game.stats);
    }
    const previewDescription = el("party-preview-description");
    previewDescription.textContent = description.value.trim();
    previewDescription.hidden = !previewDescription.textContent;
  }

  function clock() {
    const timer = el("party-clock");
    if (!timer) return;
    const seconds = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    timer.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }

  async function portrait(image, member, lobby) {
    try {
      const blob = await api("photo/" + member.id + "?party=" + lobby.id + "&size=thumb");
      if (!image.isConnected) return;
      const url = URL.createObjectURL(blob);
      urls.add(url);
      image.src = url;
    } catch { /* Keep the default portrait. */ }
  }

  function members(lobby) {
    const list = node("div", undefined, "party-results");
    for (const member of lobby.members) {
      const card = node("article", undefined, "party-peer");
      const image = node("img", undefined, "party-portrait");
      image.alt = "";
      image.width = image.height = 56;
      image.src = "/miniapp/avatar";
      const info = node("div", undefined, "party-peer-info");
      const name = member.name + (member.id === lobby.leader_id ? " · лидер" : "");
      info.append(node("h3", name), node("p", "Мест в компании: " + member.seats, "party-peer-sizes"));
      const tags = node("div", undefined, "party-stat-list");
      statTags(tags, lobby.game_id, member.stats);
      info.append(tags);
      if (member.contact) info.append(...contactElements(member.contact));
      if (lobby.id === payload.mine?.id && leader(lobby) && member.id !== payload.viewer_id) {
        info.append(button("Исключить компанию", () => actionForm("kick", lobby, member)));
      }
      card.append(image, info);
      list.append(card);
      queueMicrotask(() => { if (image.isConnected) portrait(image, member, lobby); });
    }
    return list;
  }

  function ownLobby(lobby) {
    const panel = node("article", undefined, "panel party-running");
    const top = node("div", undefined, "party-running-head");
    const timer = node("span");
    timer.id = "party-clock";
    timer.setAttribute("aria-label", "До закрытия лобби");
    top.append(node("h2", "Моё лобби"), timer);
    const overview = node("div", undefined, "party-lobby-head");
    overview.append(setGameLabel(node("h3"), {id: lobby.game_id, name: lobby.game}),
                    node("strong", space(lobby), "party-lobby-count"));
    panel.append(top, overview);
    if (lobby.description) panel.append(node("p", lobby.description, "party-description"));
    panel.append(seatLine(lobby, true));
    panel.append(members(lobby));
    if (lobby.used < lobby.capacity && !payload.incoming.length && leader(lobby)) {
      const waiting = node("div", undefined, "party-waiting");
      const radar = node("span", undefined, "party-radar");
      radar.setAttribute("aria-hidden", "true");
      radar.append(node("span"), node("span"), node("span"));
      waiting.append(radar, node("p", "Лобби открыто для заявок", "hint"));
      panel.append(waiting);
    }
    const actions = node("div", undefined, "party-actions");
    actions.append(button("Изменить размер компании", () => actionForm("resize", lobby)));
    if (leader(lobby)) {
      if (lobby.can_extend) actions.append(button("Продлить на 60 минут", () => change("party/extend/" + lobby.id), true));
      actions.append(button("Закрыть лобби", () => actionForm("stop", lobby)));
    }
    actions.append(button("Выйти", () => actionForm("leave", lobby)));
    panel.append(actions);
    end = Date.parse(lobby.expires_at);
    return panel;
  }

  function publicLobby(lobby) {
    const card = node("article", undefined, "panel party-lobby");
    const head = node("div", undefined, "party-lobby-head");
    const labels = node("div", undefined, "party-lobby-labels");
    labels.append(setGameLabel(node("h3"), {id: lobby.game_id, name: lobby.game}));
    const host = lobby.members.find(member => member.id === lobby.leader_id);
    if (host) {
      const heading = node("p", host.name, "party-lobby-host");
      for (const rank of rankEntries(host.stats)) heading.append(" · ", gameRankLabel(lobby.game_id, rank));
      labels.append(heading);
    }
    head.append(labels, node("strong", space(lobby), "party-lobby-count"));
    card.append(head);
    if (lobby.description) card.append(node("p", lobby.description, "party-description"));
    card.append(seatLine(lobby));

    const details = node("details", undefined, "party-lobby-members");
    details.open = expanded.has(lobby.id);
    const summary = node("summary", "Состав лобби");
    const body = node("div");
    details.append(summary, body);
    if (details.open) body.append(members(lobby));
    details.addEventListener("toggle", () => {
      if (details.open) {
        expanded.add(lobby.id);
        if (!body.children.length) body.append(members(lobby));
      } else {
        expanded.delete(lobby.id);
      }
    });
    card.append(details);
    const mine = payload.mine;
    let action;
    if (!mine) action = button("Подать заявку", () => actionForm("join", lobby));
    else if (leader(mine) && mine.game_id === lobby.game_id && mine.used + lobby.used <= payload.max_capacity) {
      action = button("Предложить объединение", () => actionForm("merge", lobby));
    }
    if (action) {
      action.classList.add("party-lobby-action");
      card.append(action);
    }
    return card;
  }

  function offerRow(offer, incoming) {
    const row = node("article", undefined, "panel party-running");
    const kind = offer.source_id ? "Объединение" : "Вступление";
    const name = incoming ? offer.sender : offer.target;
    const heading = node("strong", kind + " · " + name);
    if (offer.game) heading.append(" · ", setGameLabel(node("span"), {id: offer.game_id, name: offer.game}));
    row.append(heading,
               node("p", "Игроков в компании: " + offer.size + " · Итог: " + space(offer), "hint"));
    const actions = node("div", undefined, "party-actions");
    if (incoming) {
      const ranks = rankEntries(offer);
      if (ranks.length) {
        const badges = node("div", undefined, "party-stat-list");
        badges.append(...ranks.map(rank => gameRankLabel(offer.game_id, rank, "Ранг: ", "tag")));
        row.append(badges);
      } else {
        row.append(node("p", "Ранг недоступен", "hint"));
      }
      actions.append(button("Принять", () => change("party/accept/" + offer.id, {size: offer.size,
        used: offer.used, capacity: offer.capacity}), true),
                     button("Отклонить", () => change("party/reject/" + offer.id)));
    } else {
      actions.append(button("Отозвать", () => change("party/withdraw/" + offer.id)));
    }
    row.append(actions);
    return row;
  }

  function syncForm() {
    form.hidden = !payload?.registered || Boolean(payload?.mine) || !drafting;
    newLobby.textContent = form.hidden ? "Создать лобби" : "Отменить создание";
    newLobby.setAttribute("aria-expanded", String(!form.hidden));
    updateDraft();
  }

  function render(next) {
    payload = next;
    el("party-unregistered").hidden = payload.registered;
    el("party-public").hidden = !payload.registered;
    newLobby.hidden = !payload.registered || Boolean(payload.mine);
    el("party-capacity-hint").textContent = "Максимум мест в лобби — " + payload.max_capacity + ".";
    if (payload.games) lobbyPicker.update([{id: "", name: "Все игры"}, ...payload.games]);
    const game = selectedGame()?.id;
    if (game && status.textContent === chooseGame) status.textContent = "";
    syncForm();
    const nextSignature = JSON.stringify([
      payload.mine, payload.lobbies, payload.incoming, payload.outgoing, payload.pagination, game,
    ]);
    if (nextSignature === signature) return;
    signature = nextSignature;
    for (const id of expanded) if (!payload.lobbies.some(lobby => lobby.id === id)) expanded.delete(id);
    for (const url of urls) URL.revokeObjectURL(url);
    urls.clear();
    el("party-active").replaceChildren(...(payload.mine ? [ownLobby(payload.mine)] : []));
    clock();
    const offers = el("party-offers");
    offers.replaceChildren();
    for (const [label, list, incoming] of [
      ["Входящие заявки", payload.incoming, true], ["Отправленные предложения", payload.outgoing, false],
    ]) {
      if (list.length) offers.append(node("h2", label), ...list.map(offer => offerRow(offer, incoming)));
    }
    const lobbies = payload.lobbies;
    listings.replaceChildren(...(lobbies.length
      ? lobbies.map(publicLobby) : [node("p", "Свободных лобби пока нет.", "hint")]));
    const {size, total, has_next: more} = payload.pagination;
    page = payload.pagination.page;
    pagination.hidden = !page && !more;
    const previous = button("← Назад", () => navigatePage(page - 1));
    previous.disabled = page === 0;
    const nextPage = button("Дальше →", () => navigatePage(page + 1));
    nextPage.disabled = !more;
    pagination.replaceChildren(previous, node("span", (page + 1) + " / " + Math.max(1, Math.ceil(total / size))), nextPage);
  }

  function navigatePage(next) {
    page = next;
    revision++;
    cached = null;
    signature = undefined;
    listings.replaceChildren(node("p", "Загружаем лобби…", "hint"));
    pagination.hidden = true;
    syncForm();
    void refresh(true);
  }

  function countChoices(title, {first, last, min, max, selected}) {
    const field = node("fieldset", undefined, "party-count");
    const options = node("div", undefined, "party-count-options");
    field.setAttribute("aria-describedby", "party-action-count-hint");
    for (let value = first; value <= last; value++) {
      const label = node("label", undefined, "choice");
      const input = node("input");
      input.type = "radio";
      input.name = "party-action-count";
      input.value = value;
      input.required = true;
      input.disabled = value < min || value > max;
      input.checked = value === selected;
      label.append(input, node("span", value));
      options.append(label);
    }
    field.append(node("legend", title), options);
    return field;
  }

  function actionForm(action, lobby, member) {
    const mine = payload.mine;
    const copy = {
      join: ["Подать заявку", "Отправить заявку"],
      merge: ["Объединить лобби", "Предложить объединение"],
      resize: ["Размер твоей компании", "Сохранить"],
      kick: ["Исключить компанию?", "Исключить"],
      stop: ["Закрыть лобби?", "Закрыть лобби"],
      leave: ["Выйти из лобби?", "Выйти"],
    };
    el("party-action-title").textContent = copy[action][0];
    dialogSubmit.textContent = copy[action][1];
    dialogStatus.textContent = "";
    dialogFields.replaceChildren();
    let count, agreed;
    const merging = action === "merge";
    const resizing = action === "resize";
    if (["join", "merge", "resize"].includes(action)) {
      const limit = payload.max_capacity;
      const free = lobby.capacity - lobby.used;
      const current = resizing ? mine.members.find(person => person.id === payload.viewer_id).seats : 0;
      const min = merging ? mine.used + lobby.used : 1;
      const max = merging ? limit : free + current;
      const selected = merging ? Math.max(min, mine.capacity, lobby.capacity) : current || 1;
      const field = countChoices(merging ? "Итоговое число мест" : "Сколько вас, включая тебя?", {
        first: merging ? 2 : 1,
        last: merging ? limit : resizing ? lobby.capacity : limit - 1,
        min, max, selected,
      });
      const info = node("p", "", "hint");
      info.id = "party-action-count-hint";
      dialogFields.append(field, info);
      count = dialogForm.elements.namedItem("party-action-count");
      if (!resizing) {
        agreed = check("Согласен поделиться контактами из настроек анкеты после принятия", true);
        dialogFields.append(agreed.container);
      }
      function summary() {
        info.textContent = merging
          ? space(mine) + " + " + space(lobby) + " → " + min + "/" + (count.value || "—")
          : "Максимальный размер компании — " + max + ".";
      }
      field.addEventListener("input", summary);
      summary();
    } else {
      const hint = {
        kick: member ? member.name + " освободит все места своей компании." : "",
        stop: "Участники и связанные предложения будут удалены из лобби.",
        leave: "Все места твоей компании освободятся.",
      };
      dialogFields.append(node("p", hint[action], "hint"));
    }
    dialogAction = () => change("party/" + action + "/" + lobby.id, {
      seats: count && !merging ? +count.value : undefined,
      capacity: merging ? +count.value : undefined,
      peer_id: member?.id,
      consent: agreed?.input.checked,
    }, dialogStatus);
    dialog.showModal();
    onDialogOpen();
  }
  function announce(items) {
    badge.textContent = items.length > 99 ? "99+" : items.length;
    badge.hidden = !items.length;
    const messages = {
      join: "Новая заявка на вступление",
      merge: "Предложение объединить лобби",
      accepted: "Предложение принято",
      rejected: "Предложение отклонено",
      joined: "К лобби присоединились игроки",
      left: "Участник вышел из лобби",
      removed: "Твоя компания исключена из лобби",
      full: "Лобби заполнено",
      extend: "Можно продлить лобби",
      outdated: "Предложение больше недоступно",
    };
    const remove = item => {
      item.remove();
      notices.hidden = !notices.children.length;
    };
    for (const notice of items) {
      if (announced.has(notice.id)) continue;
      announced.add(notice.id);
      const item = node("li");
      item.append(button((messages[notice.kind] || "Уведомление +1") + " · " + notice.game, () => {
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

  function showLoadState(message, canRetry = false) {
    loadMessage.textContent = message;
    loadState.hidden = !message;
    retry.hidden = !canRetry;
  }

  async function load(foreground, open, backoff, signal) {
    const requestRevision = revision;
    try {
      if (!open) {
        const {notices: items} = await api("party/notices", "GET", undefined, null, signal);
        backoff.success();
        return announce(items);
      }
      const query = new URLSearchParams();
      if (page) query.set("page", page);
      if (selectedGame()) query.set("game", selectedGame().id);
      if (!catalogNeeded) query.set("catalog", "0");
      const path = query.size ? "party?" + query : "party";
      const {state, etag} = await api(path, "GET", undefined, {etag: cached?.path === path ? cached.etag : null}, signal);
      if (!isOpen() || requestRevision !== revision || writing) return;
      if (state) {
        cached = {path, etag};
        if (state.games) catalogNeeded = false;
        announce(state.notices);
        render(state);
        loaded = true;
      }
      showLoadState("");
      const items = state?.notices || payload?.notices || [];
      if (items.length) {
        // The server only marks unread IDs, so sending the same IDs from the next poll is safe.
        await api("party/seen", "POST", {ids: items.map(notice => notice.id)});
        badge.hidden = true;
      }
      backoff.success();
      if (refreshError && status.textContent === refreshError) status.textContent = "";
      refreshError = null;
    } catch (error) {
      if (signal.aborted && signal.reason?.name !== "TimeoutError") return;
      if (requestRevision !== revision) {
        if (error.retryAfter) backoff.failure(error);
        return;
      }
      backoff.failure(error);
      if (isOpen() && !loaded) {
        showLoadState(error.outcome === "timeout" ? "Лобби долго отвечают." : "Не удалось загрузить лобби.", true);
      } else if (foreground && isOpen()) status.textContent = refreshError = error.message;
    }
  }

  async function refresh(foreground = false) {
    const open = isOpen();
    const backoff = open ? lobbyBackoff : noticeBackoff;
    if (writing || (!foreground && (document.hidden || pending))) return;
    if (foreground) window.clearTimeout(manualRetry);
    if (!backoff.ready(foreground)) {
      if (foreground && open) {
        const requested = revision;
        const delay = backoff.waitForServer();
        const message = `Сервер попросил подождать ${Math.ceil(delay / 1000)} с.`;
        if (loaded) status.textContent = refreshError = message;
        else showLoadState(message);
        manualRetry = window.setTimeout(() => {
          if (isOpen() && requested === revision) void refresh(true);
        }, Math.max(1, delay));
      }
      return;
    }
    if (open && (!loaded || (foreground && !loadState.hidden))) showLoadState("Загружаем лобби…");
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const deadline = window.setTimeout(() => controller.abort(new DOMException("Deadline", "TimeoutError")), 15000);
    try {
      await load(foreground, open, backoff, controller.signal);
    } finally {
      window.clearTimeout(deadline);
      if (pending === controller) pending = null;
    }
  }

  retry.onclick = () => refresh(true);

  async function change(path, data, message = status) {
    if (writing) return;
    writing = true;
    revision++;
    updateDraft();
    dialogSubmit.disabled = true;
    message.textContent = "";
    try {
      pending?.abort();
      const result = await api(path, "POST", data);
      if (result.ok === false) throw new Error("Действие больше недоступно или данные изменились.");
      lobbyBackoff.success();
      if (path === "party") {
        drafting = false;
        form.reset();
      }
      if (message === dialogStatus) dialog.close();
    } catch (error) {
      message.textContent = error.message;
    } finally {
      writing = false;
      dialogSubmit.disabled = false;
      updateDraft();
    }
    await refresh(true);
  }

  newLobby.onclick = () => {
    if (!drafting && !selectedGame()) {
      status.textContent = chooseGame;
      el("party-lobby-filter").focus();
      return;
    }
    drafting = !drafting;
    syncForm();
  };
  el("party-action-cancel").onclick = () => dialog.close();
  dialogForm.onsubmit = event => {
    event.preventDefault();
    dialogAction?.();
  };
  form.addEventListener("input", updateDraft);
  form.addEventListener("submit", event => {
    event.preventDefault();
    updateDraft();
    if (submit.disabled) return;
    change("party", {
      game_id: selectedGame().id, seats: +seats.value, wanted: +wanted.value,
      description: description.value, consent: consent.checked,
    });
  });

  function start() {
    if (running) return;
    running = true;
    window.setInterval(refresh, 8000);
    window.setInterval(clock, 1000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  }

  function closePicker(focus = false) {
    return lobbyPicker.close(focus);
  }

  function enter() {
    revision++;
    catalogNeeded = true;
    cached = null;
    void refresh(true);
  }

  return {start, enter, closePicker};
}
