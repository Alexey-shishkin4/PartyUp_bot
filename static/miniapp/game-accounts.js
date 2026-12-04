"use strict";

function bindGameAccounts({api, labels, action, updateProfile, onDialogOpen}) {
  const el = id => document.getElementById(id);
  const status = el("game-accounts-status");
  const retry = el("retry-game-accounts");
  const lists = el("game-accounts-lists");
  const dialog = el("game-account-dialog");
  const form = el("game-account-form");
  const identity = el("game-account-identity");
  const submit = el("submit-game-account");
  const formStatus = el("game-account-form-status");
  const dateFormat = new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short"});
  let requestNumber = 0;
  let selected;

  function node(type, text, className) {
    const element = document.createElement(type);
    element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function button(text, provider, callback) {
    const element = node("button", text);
    element.type = "button";
    element.setAttribute("aria-label", `${text} ${labels[provider][0]}`);
    element.onclick = callback;
    return element;
  }

  function showStatus(element, text, error = false) {
    element.textContent = text;
    element.toggleAttribute("data-error", error);
  }

  function preview(providers) {
    el("profile-account-logos").replaceChildren(...(providers.length ? providers.map(provider => {
      const label = labels[provider][0];
      const name = setPlatformLabel(node("span"), "", provider);
      const image = name.querySelector("img");
      if (image) image.alt = label;
      else name.textContent = label;
      return name;
    }) : [node("span", "Нет подключённых аккаунтов", "hint")]));
  }

  function prompt(provider, mode) {
    const disconnecting = mode === "Отключить";
    selected = {provider, method: disconnecting ? "DELETE" : "PUT"};
    setPlatformLabel(el("game-account-dialog-title"), `${mode} ${labels[provider][0]}`, provider);
    const field = el("game-account-identity-field");
    field.firstElementChild.textContent = labels[provider][1];
    field.hidden = disconnecting;
    identity.required = !disconnecting;
    identity.value = "";
    const confirmation = el("game-account-confirmation");
    confirmation.hidden = !disconnecting;
    confirmation.textContent = "Импортированная статистика этого аккаунта будет удалена из анкеты.";
    showStatus(formStatus, "");
    submit.textContent = mode === "Сменить" ? "Сохранить" : mode;
    dialog.showModal();
    onDialogOpen();
  }

  function row(provider, account) {
    const item = node("li", "", "profile-group game-account-row");
    const details = node("div", "", "game-account-details");
    const controls = node("div", "", "game-account-actions");
    details.append(setPlatformLabel(node("strong"), labels[provider][0], provider));
    if (account) {
      details.append(node("span", account.identity));
      if (account.checked_at) {
        const time = node("time", "Проверено " + dateFormat.format(new Date(account.checked_at)), "hint");
        time.dateTime = account.checked_at;
        details.append(time);
      }
      if (account.manageable) {
        controls.append(button("Обновить", provider, () => submitChange(provider, "POST")),
          button("Сменить", provider, () => prompt(provider, "Сменить")));
      }
      controls.append(button("Отключить", provider, () => prompt(provider, "Отключить")));
    } else {
      controls.append(button("Подключить", provider, () => prompt(provider, "Подключить")));
    }
    item.append(details, controls);
    return item;
  }

  function render({connected, available}) {
    el("connected-game-accounts").replaceChildren(...connected.map(account => row(account.provider, account)));
    el("available-game-accounts").replaceChildren(...available.map(provider => row(provider)));
    el("no-connected-accounts").hidden = connected.length > 0;
    const empty = el("no-available-accounts");
    empty.textContent = connected.length ? "Других доступных платформ пока нет." : "Подключение аккаунтов пока недоступно.";
    empty.hidden = available.length > 0;
    lists.hidden = false;
  }

  async function open() {
    const request = ++requestNumber;
    retry.hidden = true;
    lists.hidden = true;
    showStatus(status, "Загружаем аккаунты…");
    try {
      const payload = await api("accounts");
      if (request !== requestNumber) return;
      render(payload);
      showStatus(status, "");
    } catch (error) {
      if (request !== requestNumber) return;
      showStatus(status, error.message, true);
      retry.hidden = false;
    }
  }

  function submitChange(provider, method, value) {
    return action(async () => {
      const message = dialog.open ? formStatus : status;
      showStatus(message, method === "DELETE" ? "Отключаем аккаунт…" : "Проверяем аккаунт…");
      try {
        const path = `accounts/${provider}${method === "POST" ? "/refresh" : ""}`;
        const result = await api(path, method, value);
        if (method === "PUT" && !result.connected.some(account => account.provider === provider)) {
          throw new Error("Сервис не подтвердил привязку аккаунта. Попробуй ещё раз.");
        }
        render(result);
        showStatus(status, result.message + (result.missing.length
          ? ` Пока недоступны данные для ${result.missing.join(", ")}.` : ""));
        if (dialog.open) dialog.close();
        await updateProfile(result.profile);
      } catch (error) {
        showStatus(dialog.open ? formStatus : status, error.message, true);
      }
    });
  }

  retry.onclick = open;
  el("cancel-game-account").onclick = () => dialog.close();
  dialog.addEventListener("cancel", event => { if (submit.disabled) event.preventDefault(); });
  form.onsubmit = event => {
    event.preventDefault();
    const {provider, method} = selected;
    const value = identity.value.trim();
    if (method === "PUT" && !value) {
      showStatus(formStatus, "Укажи ссылку или имя аккаунта.", true);
      identity.focus();
      return;
    }
    submitChange(provider, method, method === "PUT" ? {identity: value} : undefined);
  };

  return {open, preview};
}
