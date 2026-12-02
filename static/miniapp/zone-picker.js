"use strict";

function bindZonePicker(input, list) {
  const zones = [...new Set(["UTC", "Europe/Moscow", "Asia/Novosibirsk", "Asia/Yekaterinburg",
    ...(Intl.supportedValuesOf?.("timeZone") || [])])];
  const searchKey = text => text.toLowerCase().replaceAll("_", " ");
  let highlighted = -1;

  function close() {
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function choose(zone) {
    input.value = zone;
    input.dispatchEvent(new Event("change", {bubbles: true}));
    close();
  }

  function show() {
    const query = searchKey(input.value.trim());
    let matches = zones.filter(zone => searchKey(zone).includes(query));
    if (matches.length === 1 && matches[0] === input.value) matches = [input.value, ...zones.filter(z => z !== input.value)];
    highlighted = -1;
    input.removeAttribute("aria-activedescendant");
    const options = matches.slice(0, 12).map((zone, index) => {
      const option = document.createElement("div");
      option.id = "zone-option-" + index;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", "false");
      option.textContent = zone.replaceAll("_", " ");
      option.onpointerdown = event => event.preventDefault();
      option.onclick = () => choose(zone);
      return option;
    });
    list.replaceChildren(...options);
    list.hidden = !options.length;
    input.setAttribute("aria-expanded", String(!list.hidden));
  }

  input.addEventListener("focus", show);
  input.addEventListener("input", show);
  input.addEventListener("blur", close);
  input.addEventListener("keydown", event => {
    if (event.key === "Escape" && !list.hidden) {
      close();
      event.stopPropagation();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (list.hidden) show();
      const count = list.children.length;
      if (!count) return;
      event.preventDefault();
      list.children[highlighted]?.setAttribute("aria-selected", "false");
      highlighted = (highlighted + (event.key === "ArrowDown" ? 1 : highlighted < 0 ? 0 : -1) + count) % count;
      const option = list.children[highlighted];
      option.setAttribute("aria-selected", "true");
      option.scrollIntoView({block: "nearest"});
      input.setAttribute("aria-activedescendant", option.id);
    } else if (event.key === "Enter" && !list.hidden && highlighted >= 0) {
      event.preventDefault();
      list.children[highlighted].click();
    }
  });
}
