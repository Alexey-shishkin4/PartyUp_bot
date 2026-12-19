"use strict";

function gameMediaImage(kind, key) {
  if (key == null || typeof gameMediaIndex === "undefined") return null;
  const file = gameMediaIndex[kind]?.[key];
  if (typeof file !== "string") return null;
  const image = document.createElement("img");
  image.className = "game-media-icon";
  image.dataset.kind = kind;
  if (kind === "platform") image.dataset.platform = key;
  image.alt = "";
  image.width = image.height = kind === "rank" ? 20 : 18;
  image.decoding = "async";
  image.loading = "lazy";
  image.onerror = () => image.classList.add("game-media-unavailable");
  image.src = "/static/miniapp/game-media/" + file;
  return image;
}

function setMediaLabel(element, text, kind, key) {
  const image = gameMediaImage(kind, key);
  element.replaceChildren(...(image ? [image, text] : [text]));
  return element;
}

const platformGameIds = {fortnite: 4294967296, pubg: 578080, deadlock: 1422450};

function setPlatformLabel(element, text, ...platforms) {
  const icons = platforms.map(platform => {
    const id = platformGameIds[platform];
    return gameMediaImage(id ? "game" : "platform", id || platform);
  });
  element.replaceChildren(...icons.filter(Boolean), text);
  return element;
}

function gameRankLabel(gameId, rank, prefix = "", className = "") {
  const element = document.createElement("span");
  if (className) element.className = className;
  return setMediaLabel(element, prefix + rank.label, "rank", rank.id && gameId + ":" + rank.id);
}

function setGameLabel(element, game) {
  if (typeof game === "string") {
    element.textContent = game;
  } else {
    setMediaLabel(element, game.name, "game", game.id);
    const rank = game.rank?.id && gameMediaImage("rank", `${game.id}:${game.rank.id}`);
    if (rank) {
      rank.alt = game.rank.label;
      rank.classList.add("game-label-rank");
      element.append(rank);
    }
  }
  return element;
}

function gameTag(game) {
  const tag = document.createElement("span");
  tag.className = "tag";
  return setGameLabel(tag, game);
}

function profileGameEntries(profile, {includeExtra = true} = {}) {
  const main = profile.game_entries || profile.games || [];
  return includeExtra ? [...main, ...(profile.additional_game_entries || profile.additional_games || [])] : main;
}

// Both deck layers use the same grouping. The common list may omit rank metadata.
function renderDeckGames(surface, entries, shared = []) {
  const name = game => (game.name || game).trim().toLowerCase();
  const byName = new Map(), byId = new Map(), groups = [];
  for (const [games, common] of [[shared, true], [entries, false]]) {
    for (const game of games) {
      const key = name(game);
      const id = game.id == null ? null : String(game.id);
      let group = (id && byId.get(id)) || byName.get(key);
      if (!group) {
        group = {game, common};
        groups.push(group);
      } else if (game.rank || (!group.game.rank && id)) {
        group.game = game;
      }
      byName.set(key, group);
      if (id) byId.set(id, group);
    }
  }
  const common = deckField(surface, "common");
  const other = deckField(surface, "games");
  common.replaceChildren();
  other.replaceChildren();
  for (const group of groups) (group.common ? common : other).append(gameTag(group.game));
  common.parentElement.hidden = !common.childElementCount;
  other.parentElement.hidden = !other.childElementCount && !!common.childElementCount;
  other.previousElementSibling.textContent = common.childElementCount ? "Другие игры" : "Игры";
  if (!groups.length) {
    const empty = document.createElement("span");
    empty.className = "hint";
    empty.textContent = "Игры пока не указаны";
    other.append(empty);
  }
}
