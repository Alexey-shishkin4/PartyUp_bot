"use strict";

function bindMLQA() {
  const status = el("qa-status");
  const controls = document.querySelectorAll("[data-qa], #qa-run, #qa-refresh");
  let saved, token, timer, requestId = 0, pending = false;

  function switchLayout(active) {
    el("feed").scrollTop = 0;
    el("feed").classList.toggle("qa-active", active);
    el("qa-top").hidden = el("qa-exit").hidden = !active;
    el("qa-bottom").hidden = true;
    el("qa-report").open = el("qa-pair").open = false;
    el("qa-run").textContent = active ? "Пересчитать" : "Пересчитать и открыть подбор";
  }

  function leave(restore = true) {
    if (!saved) return;
    clearTimeout(timer);
    requestId++;
    pending = false;
    token = null;
    controls.forEach(button => { button.disabled = false; });
    switchLayout(false);
    underlay.hidden = saved.hidden;
    if (restore) void renderFeed(saved.card);
    saved = null;
  }

  function render(data) {
    el("feed").scrollTop = 0;
    token = data.token;
    el("qa-report").open = el("qa-pair").open = false;
    el("qa-bottom").hidden = data.status === "pending";
    el("qa-refresh").hidden = Boolean(token);
    for (const button of document.querySelectorAll("[data-qa]")) button.hidden = !token;
    for (const button of el("qa-modes").children) {
      button.setAttribute("aria-pressed", String(button.dataset.qa === data.mode));
    }
    const card = data.card;
    el("qa-report").hidden = el("qa-bottom").querySelector("[data-qa=block]").hidden = !card;
    if (!card) {
      renderFeed(null);
      status.textContent = {
        idle: "Запусти тест заново в настройках.",
        pending: "Готовим рекомендации…",
        failed: "ML недоступен. Повтори расчёт в настройках.",
        changed: "Каталог изменился. Пересчитай в настройках.",
        ready: "Очередь закончилась"
      }[data.status];
      return;
    }
    status.textContent = "Тест · Анкета " + data.position + " из " + data.count;
    const female = card.gender === "female";
    const photo = renderFeed({
      id: "qa-" + data.number, name: "№" + data.number, age: card.age,
      timezone: female ? "Женская анкета" : "Мужская анкета", is_test: true,
      qaPhoto: "/static/miniapp/qa-" + (female ? "female" : "male") + ".png",
      bio: card.bio, common_games: [],
      games: card.games.map(([id, name, hours]) => ({id, name: name + " · " + Number(hours.toFixed(1)) + " ч"}))
    });
    el("qa-details").textContent = data.details;
    const table = el("qa-features");
    table.replaceChildren();
    for (const [name, value] of Object.entries(data.features || {})) {
      const key = document.createElement("dt"), cell = document.createElement("dd");
      key.textContent = name;
      cell.textContent = value == null ? "—" : Number(value.toPrecision(5));
      table.append(key, cell);
    }
    el("qa-pair").hidden = !data.features;
    return photo;
  }

  async function update(action, animation) {
    if (!saved || pending) return;
    clearTimeout(timer);
    const id = ++requestId;
    pending = true;
    controls.forEach(button => { button.disabled = true; });
    try {
      const body = action ? {action, token} : undefined;
      if (action === "run") {
        const bio = el("qa-bio").value.trim();
        if (bio) body.bio = bio === "-" ? "" : bio;
        const games = el("qa-games").value.trim();
        if (games) body.games = games;
      }
      const [result] = await Promise.all([api("ml-qa", action ? "POST" : "GET", body), animation]);
      if (id !== requestId) return;
      await render(result);
      if (result.status === "pending") timer = setTimeout(() => update(), 1500);
    } catch (error) {
      if (id !== requestId) return;
      render({status: "idle"});
      status.textContent = error.message;
    } finally {
      if (id === requestId) {
        pending = false;
        controls.forEach(button => { button.disabled = false; });
      }
    }
  }

  for (const id of ["qa-report", "qa-pair"]) {
    el(id).addEventListener("toggle", () => {
      if (!saved || tab !== "feed") return;
      const target = el(id).open ? el(id) : id === "qa-report" ? el("qa-top") : null;
      target?.scrollIntoView({
        block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"
      });
    });
  }
  el("qa-run").onclick = () => {
    if (busy || pending) return;
    saved ??= {card: current, hidden: underlay.hidden};
    el("app-settings").close();
    navigate("feed");
    switchLayout(true);
    underlay.hidden = true;
    render({status: "pending"});
    void update("run");
  };
  el("qa-exit").onclick = () => {
    el("app-settings").close();
    leave();
    navigate("feed");
  };
  el("qa-leave").onclick = () => leave();
  el("qa-refresh").onclick = () => update();
  for (const button of document.querySelectorAll("[data-qa]")) {
    button.onclick = () => update(button.dataset.qa);
  }
  return {get active() { return Boolean(saved); }, get busy() { return pending; }, leave, update};
}
