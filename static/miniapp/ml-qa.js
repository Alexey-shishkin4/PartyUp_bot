function bindMLQA(el, api) {
  const panel = el("ml-qa");
  const status = el("qa-status");
  let token, busy = false, timer;

  function render(data) {
    token = data.token;
    el("qa-results").hidden = data.status !== "ready";
    if (data.status !== "ready") {
      status.textContent = {
        idle: "Нажми «Пересчитать», чтобы загрузить свою анкету.",
        pending: "Готовим три очереди… Первый запуск может занять минуту.",
        failed: "ML недоступен. Проверь веса, каталог и окружение воркера.",
        changed: "Каталог изменился. Пересчитай рекомендации."
      }[data.status];
      return;
    }
    for (const button of el("qa-modes").children) {
      button.setAttribute("aria-pressed", String(button.dataset.qa === data.mode));
    }
    const card = data.card;
    el("qa-card").hidden = !card;
    status.textContent = card ? "Анкета " + data.position + " из " + data.count : "Очередь закончилась";
    if (!card) return;
    el("qa-number").textContent = "№" + data.number + " · " + (card.gender === "male" ? "М" : "Ж") + ", " + card.age;
    el("qa-description").textContent = card.bio || "Без описания";
    el("qa-tags").replaceChildren(...card.games.map(([, name, hours]) => {
      const tag = document.createElement("span");
      tag.textContent = name + " · " + Number(hours.toFixed(1)) + " ч";
      return tag;
    }));
    el("qa-details").textContent = data.details;
    const table = el("qa-features");
    table.replaceChildren();
    for (const [name, value] of Object.entries(data.features || {})) {
      const key = document.createElement("dt"), cell = document.createElement("dd");
      key.textContent = name;
      cell.textContent = value == null ? "—" : Number(value.toPrecision(5));
      table.append(key, cell);
    }
    table.parentElement.hidden = !data.features;
  }

  async function update(action) {
    if (busy) return;
    clearTimeout(timer);
    busy = true;
    const buttons = panel.querySelectorAll("button");
    buttons.forEach(button => { button.disabled = true; });
    try {
      const body = action ? {action, token} : undefined;
      if (action === "run") {
        const bio = el("qa-bio").value.trim();
        if (bio) body.bio = bio === "-" ? "" : bio;
        const games = el("qa-games").value.trim();
        if (games) body.games = games;
      }
      const result = await api("ml-qa", action ? "POST" : "GET", body);
      render(result);
      if (result.status === "pending" && panel.open) timer = setTimeout(() => update(), 1500);
    } catch (error) {
      status.textContent = error.message + " Закрой и открой раздел для обновления.";
      el("qa-results").hidden = true;
    } finally {
      busy = false;
      buttons.forEach(button => { button.disabled = false; });
    }
  }

  panel.ontoggle = () => { if (panel.open) update(); else clearTimeout(timer); };
  panel.onclick = event => {
    const button = event.target.closest("button");
    if (button) update(button.id === "qa-run" ? "run" : button.dataset.qa);
  };
}
