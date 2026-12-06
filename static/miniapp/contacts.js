"use strict";

function contactElements(channels) {
  const nodes = [];
  if (channels.telegram) {
    const link = document.createElement("a");
    link.className = "party-contact";
    setPlatformLabel(link, channels.telegram.label, "telegram");
    link.href = channels.telegram.url;
    link.rel = "noreferrer";
    if (link.href.startsWith("https://t.me/")) {
      link.addEventListener("click", event => {
        const telegram = window.Telegram?.WebApp;
        if (telegram?.openTelegramLink) {
          event.preventDefault();
          telegram.openTelegramLink(link.href);
        }
      });
    }
    nodes.push(link);
  }
  if (channels.discord) {
    const row = document.createElement("div");
    row.className = "contact-channel";
    const username = channels.discord.username;
    row.append(setPlatformLabel(document.createElement("span"), "Discord · " + username, "discord"));
    if (navigator.clipboard) {
      const copy = document.createElement("button");
      copy.type = "button";
      copy.className = "subtle";
      copy.textContent = "Копировать";
      copy.setAttribute("aria-label", "Скопировать имя Discord");
      copy.onclick = async () => {
        try {
          await navigator.clipboard.writeText(username);
          copy.textContent = "Скопировано";
        } catch {
          copy.textContent = "Не удалось скопировать";
        }
      };
      row.append(copy);
    }
    nodes.push(row);
  }
  return nodes;
}

function bindContactSettings(api, onOpen) {
  const find = id => document.getElementById(id);
  const dialog = find("contact-settings");
  const settings = find("open-contact-settings");
  const registration = find("registration-contact-settings");
  const modes = [...dialog.querySelectorAll("[data-contact-mode]")];
  const status = find("contact-settings-status");
  const account = find("contact-discord-account");
  const start = find("start-discord");
  const link = find("open-discord");
  const check = find("check-discord");
  const confirm = find("confirm-discord");
  const cancel = find("cancel-discord");
  const unlink = find("unlink-discord");
  const labels = {telegram: "Telegram", discord: "Discord", both: "Telegram и Discord"};
  const platforms = {telegram: ["telegram"], discord: ["discord"], both: ["telegram", "discord"]};
  const feedback = {
    waiting: "Войди в Discord, затем вернись сюда.",
    working: "Проверяем аккаунт Discord…",
    cancelled: "Авторизация отменена.",
    failed: "Не удалось подтвердить аккаунт. Попробуй авторизоваться ещё раз.",
  };
  let state;
  let enabled = false;
  let working = false;
  let polling;
  let authLink;

  setPlatformLabel(find("contact-discord-heading"), "Discord", "discord");
  setPlatformLabel(settings, settings.textContent, ...platforms.both);
  for (const button of modes) setPlatformLabel(button, button.textContent, ...platforms[button.dataset.contactMode]);
  for (const control of [link, check, confirm, cancel, unlink]) setPlatformLabel(control, control.textContent, "discord");

  function render() {
    const active = ["waiting", "working"].includes(state?.status);
    const pending = state?.pending;
    const linked = state?.account;
    for (const button of modes) {
      button.setAttribute("aria-pressed", String(button.dataset.contactMode === state?.mode));
      button.disabled = working || !state || (button.dataset.contactMode !== "telegram" && !linked);
    }
    if (linked) setPlatformLabel(account, "Привязан аккаунт " + linked.username, "discord");
    else account.textContent = "Аккаунт пока не привязан.";
    setPlatformLabel(start, linked ? "Заменить аккаунт" : "Подключить Discord", "discord");
    start.hidden = !state || active || Boolean(pending);
    link.hidden = !active || !authLink;
    check.hidden = !active;
    confirm.hidden = !pending;
    cancel.hidden = !active && !pending;
    unlink.hidden = !linked || active || Boolean(pending);
    for (const control of [start, check, confirm, cancel, unlink]) control.disabled = working;
    const mode = state?.mode;
    setPlatformLabel(registration, mode ? "Способы связи · " + labels[mode] : "Способы связи",
      ...platforms[mode || "both"]);
  }

  function update(next) {
    state = next;
    if (next.status !== "waiting") authLink = null;
    status.textContent = next.pending
      ? "Подтвердить привязку аккаунта " + next.pending.username + "?"
      : feedback[next.status] || "";
    render();
  }

  async function run(task) {
    if (working) return;
    working = true;
    render();
    try { await task(); }
    catch (error) { status.textContent = error.message; }
    finally { working = false; render(); }
  }

  const backoff = pollingBackoff(3000);
  let manualRetry;
  const refresh = (manual = false) => run(async () => {
    if (manual) window.clearTimeout(manualRetry);
    if (!backoff.ready(manual)) {
      if (manual) {
        const delay = backoff.waitForServer();
        status.textContent = `Сервер попросил подождать ${Math.ceil(delay / 1000)} с.`;
        manualRetry = window.setTimeout(() => { if (dialog.open) void refresh(true); }, Math.max(1, delay));
      }
      return;
    }
    try {
      update(await api("contact-settings"));
      backoff.success();
    } catch (error) {
      backoff.failure(error);
      throw error;
    }
  });
  function refreshPending() {
    if (dialog.open && !document.hidden && backoff.ready() && ["waiting", "working"].includes(state?.status)) void refresh();
  }
  function open() {
    if (!enabled || dialog.open) return;
    dialog.showModal();
    onOpen();
    void refresh(true);
    polling = setInterval(refreshPending, 3000);
  }
  dialog.addEventListener("close", () => {
    clearInterval(polling);
    window.clearTimeout(manualRetry);
  });
  document.addEventListener("visibilitychange", refreshPending);
  window.addEventListener("focus", refreshPending);
  settings.onclick = () => { find("app-settings").close(); open(); };
  registration.onclick = open;
  for (const button of modes) {
    button.onclick = () => run(async () => update(await api("contact-settings", "PUT", {mode: button.dataset.contactMode})));
  }
  start.onclick = () => run(async () => {
    const {url} = await api("discord/start", "POST");
    authLink = url;
    link.href = url;
    update({...state, status: "waiting", pending: null});
    link.focus();
  });
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.onclick = event => {
    const telegram = window.Telegram?.WebApp;
    if (telegram?.openLink) {
      event.preventDefault();
      telegram.openLink(link.href);
    }
    authLink = null;
    render();
  };
  check.onclick = () => refresh(true);
  confirm.onclick = () => run(async () => {
    const next = await api("discord/confirm", "POST", {id: state.pending.id});
    update(next);
    status.textContent = "Discord привязан. Выбери, показывать ли его как способ связи.";
  });
  cancel.onclick = () => run(async () => update(await api("discord/pending", "DELETE")));
  unlink.onclick = () => run(async () => {
    update(await api("discord", "DELETE"));
    status.textContent = "Discord отвязан.";
  });
  return {
    open,
    setEnabled(value) { enabled = value; settings.hidden = !value; },
    registrationStep(visible) {
      registration.hidden = !enabled || !visible;
      if (!registration.hidden) render();
    },
    mode: () => enabled ? state?.mode : undefined,
  };
}
