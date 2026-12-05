"use strict";

function renderGamePicker(games, selected) {
  const search = document.getElementById("game-search");
  const choices = document.getElementById("choices");
  const status = document.getElementById("game-search-status");
  const normalise = text => text.trim().toLowerCase().replace(/ё/g, "е");
  const checked = new Set(selected);
  const options = games.map(({id, name, aliases = [], media_id = id}) => {
    const label = document.createElement("label");
    label.className = "choice";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = id;
    input.checked = checked.has(id);
    const title = document.createElement("span");
    setGameLabel(title, {id: media_id, name});
    label.append(input, title);
    return {label, input, names: [name, ...aliases].map(normalise)};
  });
  choices.replaceChildren(...options.map(option => option.label));
  search.value = "";
  let matches;
  function filter() {
    const query = normalise(search.value);
    matches = options.filter(({label, names}) => {
      label.hidden = !names.some(name => name.includes(query));
      return !label.hidden;
    });
    status.hidden = !query;
    status.textContent = !query ? "" : matches.length ? "Найдено: " + matches.length : "Игр с таким названием не найдено.";
  }
  search.oninput = filter;
  search.onkeydown = event => {
    if (event.isComposing || !["Enter", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    matches[0]?.input.focus();
  };
  filter();
}
