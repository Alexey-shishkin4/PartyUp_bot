"use strict";

const socialObservers = new WeakMap();

function selectSocialPane(likes) {
  document.getElementById("view-mutual").setAttribute("aria-pressed", String(!likes));
  document.getElementById("view-likes").setAttribute("aria-pressed", String(likes));
  document.getElementById("mutual-pane").hidden = likes;
  document.getElementById("likes-pane").hidden = !likes;
}

function renderSocialCards(list, cards, openCard, previewPhoto) {
  socialObservers.get(list)?.disconnect();
  const delayed = new Map();
  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      void delayed.get(entry.target)?.();
      delayed.delete(entry.target);
    }
  }, {rootMargin: "160px"});
  socialObservers.set(list, observer);
  const rows = cards.map(card => {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "liked-row";
    button.innerHTML = '<span class="liked-avatar" aria-hidden="true"><svg class="icon"><use href="#person"/></svg><img alt="" hidden></span><span class="liked-meta">' +
      '<strong></strong><small></small></span><svg class="icon" aria-hidden="true"><use href="#chevron"/></svg>';
    const photo = button.querySelector("img");
    delayed.set(row, async () => {
      let objectUrl;
      try {
        const source = await previewPhoto(card);
        if (!source || !photo.isConnected) return;
        if (source instanceof Blob) {
          objectUrl = URL.createObjectURL(source);
          photo.classList.toggle("pixel-avatar", source.type === "image/png");
        }
        photo.src = objectUrl || source;
        await photo.decode();
        photo.hidden = false;
      } catch { /* Leave the generic avatar in place if the photo is unavailable. */ }
      finally { if (objectUrl) URL.revokeObjectURL(objectUrl); }
    });
    button.querySelector("strong").textContent = `${card.name}, ${card.age}`;
    button.querySelector("small").textContent = card.is_test ? "Тестовая анкета"
      : card.games.slice(0, 3).join(" · ") || "Открыть анкету";
    button.onclick = () => openCard(card);
    row.append(button);
    return row;
  });
  list.replaceChildren(...rows);
  rows.forEach((row, index) => {
    if (index < 8) { void delayed.get(row)(); delayed.delete(row); }
    else observer.observe(row);
  });
  return rows;
}

function renderOutgoingLikes(cards, openCard, previewPhoto) {
  document.getElementById("likes-empty").hidden = cards.length > 0;
  document.getElementById("likes-count").textContent = cards.length;
  renderSocialCards(document.getElementById("likes-list"), cards, openCard, previewPhoto);
}

function bindSocialTabs(openFeed) {
  document.getElementById("view-mutual").onclick = () => selectSocialPane(false);
  document.getElementById("view-likes").onclick = () => selectSocialPane(true);
  document.querySelectorAll("[data-open-feed]").forEach(button => { button.onclick = openFeed; });
}

function showSocialCard(card) {
  document.getElementById("liked-name").textContent = `${card.name}, ${card.age}`;
  document.getElementById("liked-about").textContent = card.bio || "Описание пока не заполнено.";
  document.getElementById("liked-test").hidden = !card.is_test;
  const tags = [...card.games, ...(card.additional_games || [])].map(name => {
    const tag = document.createElement("span");
    tag.className = "tag";
    tag.textContent = name;
    return tag;
  });
  document.getElementById("liked-games").replaceChildren(...tags);
  const contact = document.getElementById("liked-contact");
  contact.hidden = true;
  contact.replaceChildren();
  document.getElementById("liked-card").showModal();
}
