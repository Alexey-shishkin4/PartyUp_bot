"use strict";

function bindPartyPicker(picker, changed) {
  const trigger = picker.querySelector(".party-game-trigger");
  const value = picker.querySelector(".party-game-value");
  const glyph = picker.querySelector(".party-game-glyph");
  const defaultGlyph = glyph.firstElementChild;
  const panel = picker.querySelector(".party-game-panel");
  const filter = picker.querySelector("[role=combobox]");
  const options = picker.querySelector(".party-game-list");
  const empty = picker.querySelector(".party-game-empty");
  const placeholder = value.textContent;
  const normalize = text => text.trim().toLowerCase().replace(/ё/g, "е");
  let games = [];
  let matches = [];
  let active = -1;
  let selectedId;
  let signature;

  function selected() {
    return games.find(game => game.id === selectedId);
  }

  function syncLabel() {
    value.textContent = selected()?.name || placeholder;
    trigger.dataset.selected = String(selectedId != null && selectedId !== "");
    glyph.replaceChildren(gameMediaImage("game", selectedId) || defaultGlyph);
  }

  function highlight(index) {
    active = index;
    for (const [offset, option] of [...options.children].entries()) {
      option.toggleAttribute("data-highlighted", offset === index);
    }
    const option = options.children[index];
    if (option) {
      filter.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({block: "nearest"});
    } else {
      filter.removeAttribute("aria-activedescendant");
    }
  }

  function makeOptions(query = "") {
    matches = games.filter(game => [game.name, ...(game.aliases || [])].some(name => normalize(name).includes(query)));
    options.replaceChildren(...matches.map((game, offset) => {
      const option = document.createElement("div");
      option.id = picker.id + "-option-" + offset;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", String(game.id === selectedId));
      option.append(setGameLabel(document.createElement("span"), game));
      option.addEventListener("click", () => choose(game));
      return option;
    }));
    empty.hidden = Boolean(matches.length);
    highlight(-1);
  }

  function close(focus = false) {
    if (panel.hidden) return false;
    panel.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    filter.removeAttribute("aria-activedescendant");
    if (focus) trigger.focus({preventScroll: true});
    return true;
  }

  function choose(game) {
    selectedId = game?.id;
    syncLabel();
    close(Boolean(game));
    changed();
  }

  function open(indexFromEnd = false, focus = true) {
    filter.value = "";
    makeOptions();
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    if (focus) filter.focus({preventScroll: true});
    const index = matches.findIndex(game => game.id === selectedId);
    highlight(index >= 0 ? index : indexFromEnd ? matches.length - 1 : 0);
  }

  trigger.onclick = event => { if (panel.hidden) open(false, event.detail === 0); else close(); };
  trigger.onkeydown = event => {
    if (event.key === "Escape" && close(true)) {
      event.preventDefault();
      event.stopPropagation();
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      open(event.key === "ArrowUp");
    }
  };
  filter.oninput = () => { makeOptions(normalize(filter.value)); highlight(0); };
  filter.onkeydown = event => {
    if (event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (matches[active]) choose(matches[active]);
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      if (matches.length) highlight(Math.max(0, Math.min(matches.length - 1,
        active + (event.key === "ArrowDown" ? 1 : -1))));
    }
  };
  document.addEventListener("pointerdown", event => { if (!picker.contains(event.target)) close(); });
  picker.addEventListener("focusout", event => {
    if (event.relatedTarget && !picker.contains(event.relatedTarget)) close();
  });

  return {
    selected, close,
    reset: () => choose(null),
    update(next) {
      const nextSignature = JSON.stringify(next);
      if (nextSignature === signature) return;
      signature = nextSignature;
      games = next;
      if (!selected()) selectedId = games.find(game => game.id === "")?.id;
      syncLabel();
      if (!panel.hidden) makeOptions(normalize(filter.value));
    },
  };
}
