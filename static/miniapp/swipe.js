"use strict";

const deckBios = new WeakMap();

function paintBio(card, state, progress) {
  state.progress = progress;
  card.style.setProperty("--bio-progress", String(progress));
  card.toggleAttribute("data-bio-expanded", progress > 0);
  if (card.id === "player" && state.mobile) card.parentElement.scrollTop = state.growth * progress;
}

function createDeckUnderlay(card) {
  const underlay = card.cloneNode(true);
  underlay.id = "upcoming-player";
  underlay.classList.add("card-underlay");
  underlay.inert = true;
  underlay.removeAttribute("tabindex");
  underlay.removeAttribute("aria-describedby");
  underlay.setAttribute("aria-hidden", "true");
  underlay.querySelectorAll("[id]").forEach(part => {
    part.dataset.cardField = part.id;
    part.removeAttribute("id");
  });
  card.before(underlay);
  fitDeckCopy(card.parentElement, [card, underlay]);
  return underlay;
}

// Leave the square portrait at its usual size and compact only the text on short screens.
function fitDeckCopy(stack, cards) {
  function fit() {
    if (!stack.clientHeight) return;
    const mobile = getComputedStyle(document.body).display === "grid";
    for (const card of cards) {
      if (card.hidden) continue;
      const state = deckBios.get(card);
      if (!state) continue;
      card.setAttribute("data-bio-measuring", "");
      card.style.removeProperty("--deck-copy-scale");
      if (mobile) {
        const portrait = card.querySelector(".portrait").offsetHeight;
        const badge = card.querySelector(".counter");
        const reserved = badge.hidden ? 0 : badge.offsetTop + badge.offsetHeight + 4;
        const summary = card.querySelector(".card-summary").offsetHeight;
        const footer = card.querySelector(".card-footer").scrollHeight;
        const footerSpace = stack.clientHeight - (card.offsetHeight - card.clientHeight) - portrait;
        const scale = Math.min(1, (portrait - reserved) / summary, footerSpace / footer);
        if (scale > 0 && scale < 1) card.style.setProperty("--deck-copy-scale", String(scale));
      }
      const bio = deckField(card, "bio");
      const content = bio.firstElementChild;
      const preview = bio.getBoundingClientRect().height;
      const full = content.getBoundingClientRect().height;
      const line = parseFloat(getComputedStyle(bio).lineHeight);
      const natural = parseFloat(getComputedStyle(content).height);
      state.growth = Math.max(0, full - preview);
      state.mobile = mobile;
      // Even an exactly two-line bio has a second line to bring into focus.
      state.travel = natural > line + 1 ? Math.max(72, state.growth) : 0;
      card.style.setProperty("--bio-extra", Math.max(0, natural - 2 * line) + "px");
      card.style.setProperty("--bio-growth", state.growth + "px");
      card.style.setProperty("--bio-base-height", card.offsetHeight + "px");
      card.removeAttribute("data-bio-measuring");
      if (!state.travel) {
        cancelAnimationFrame(state.frame);
        state.target = 0;
      }
      paintBio(card, state, state.travel ? state.progress : 0);
    }
  }
  // On desktop the stack grows with the card. Only remeasure external resizes.
  let lastSize;
  new ResizeObserver(() => {
    const mobile = getComputedStyle(document.body).display === "grid";
    const size = [stack.clientWidth, mobile ? stack.clientHeight : 0].join("/");
    if (size === lastSize) return;
    lastSize = size;
    fit();
  }).observe(stack);
  new MutationObserver(fit).observe(stack, {
    subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["hidden"],
  });
}

function deckField(card, name) {
  return card.querySelector(`[id="${name}"], [data-card-field="${name}"]`);
}

function renderDeckBio(card, text) {
  const previous = deckBios.get(card);
  if (previous) cancelAnimationFrame(previous.frame);
  const state = { progress: 0, target: 0, travel: 0, growth: 0, mobile: previous?.mobile };
  deckBios.set(card, state);
  paintBio(card, state, 0);
  const content = document.createElement("span");
  content.textContent = text;
  deckField(card, "bio").replaceChildren(content);
}

function bindTelegramDeckGestures(tg) {
  if (!tg?.isVersionAtLeast?.("7.7") || !tg.disableVerticalSwipes) return;
  const feed = document.getElementById("feed");
  const stack = document.getElementById("card-stack");
  function sync() {
    const enable = feed.hidden || stack.hidden;
    if (tg.isVerticalSwipesEnabled === enable) return;
    if (enable) tg.enableVerticalSwipes();
    else tg.disableVerticalSwipes();
  }
  const observer = new MutationObserver(sync);
  for (const section of [feed, stack]) observer.observe(section, {attributeFilter: ["hidden"]});
  sync();
}

function bindProfileSwipes(card, canReact, reactToCard) {
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const stack = card.parentElement;
  const deadZone = 10;
  let gesture;
  let exiting = false;

  function scrollBio(pixels, smooth = false) {
    if (card.closest(".qa-active")?.querySelector("#qa-report[open]")) return false;
    const state = deckBios.get(card);
    if (!state?.travel) return false;
    const target = Math.min(1, Math.max(0, state.target + pixels / state.travel));
    if (target === state.target) return false;
    cancelAnimationFrame(state.frame);
    state.target = target;
    if (smooth && !reducedMotion.matches) {
      const from = state.progress;
      const start = performance.now();
      function tick(now) {
        const t = Math.min(1, Math.max(0, (now - start) / 90));
        paintBio(card, state, t === 1 ? target : from + (target - from) * t);
        if (t < 1) state.frame = requestAnimationFrame(tick);
      }
      state.frame = requestAnimationFrame(tick);
    } else {
      paintBio(card, state, target);
    }
    return true;
  }

  card.addEventListener("wheel", event => {
    if (!canReact() || exiting || gesture || event.ctrlKey || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
    const unit = event.deltaMode === 2 ? stack.clientHeight : event.deltaMode === 1 ? 16 : 1;
    if (scrollBio(event.deltaY * unit, true)) event.preventDefault();
  }, {passive: false});

  function showFeedback(direction, progress) {
    if (direction && progress > 0) card.dataset.swipe = direction > 0 ? "like" : "skip";
    else delete card.dataset.swipe;
    card.toggleAttribute("data-swipe-ready", progress >= 1);
    stack.style.setProperty("--swipe-progress", progress.toFixed(3));
  }

  function reset() {
    gesture = undefined;
    delete card.dataset.swipe;
    card.removeAttribute("data-swipe-ready");
    card.classList.remove("dragging");
    card.style.removeProperty("--drag-x");
    card.style.removeProperty("--drag-rotation");
    delete stack.dataset.swiping;
    stack.style.removeProperty("--swipe-progress");
  }

  async function settle(direction, commit) {
    const transform = getComputedStyle(card).transform;
    gesture = undefined;
    card.classList.remove("dragging");
    if (reducedMotion.matches && !commit) { reset(); return; }
    exiting = true;
    const kind = direction > 0 ? "like" : "skip";
    showFeedback(direction, commit ? 1 : 0);
    if (!reducedMotion.matches) stack.dataset.swiping = "true";
    // Include the corner's overhang so a rotated, tall card fully clears the screen.
    const travel = innerWidth + Math.ceil(card.offsetHeight * .15);
    const target = commit ? `translateX(${direction * travel}px) rotate(${direction * 16}deg)` : "none";
    const animation = !reducedMotion.matches && card.animate?.([
      { transform }, { transform: target }
    ], { duration: commit ? 225 : 235,
      easing: commit ? "cubic-bezier(.28,.65,.4,1)" : "cubic-bezier(.17,.9,.3,1.08)", fill: "forwards" });
    try {
      if (commit) await reactToCard(kind, animation?.finished);
      else await animation?.finished;
    } finally {
      if (animation) animation.cancel();
      reset();
      exiting = false;
    }
  }

  card.addEventListener("pointerdown", event => {
    if (exiting || !canReact() || gesture || !event.isPrimary || event.button !== 0 ||
        event.target.closest("button, a, input, textarea, select")) return;
    gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, horizontal: false,
      threshold: Math.max(deadZone + 1, Math.min(92, card.clientWidth * 0.23)) };
  });

  card.addEventListener("pointermove", event => {
    if (gesture?.id !== event.pointerId) return;
    const dx = event.clientX - gesture.x;
    const dy = event.clientY - gesture.y;
    const distance = Math.abs(dx);
    if (gesture.vertical) {
      const delta = gesture.lastY - event.clientY;
      if (!scrollBio(delta) && stack.parentElement.classList.contains("qa-active") &&
          !document.getElementById("qa-report").open) stack.parentElement.scrollTop += delta;
      gesture.lastY = event.clientY;
      return;
    }
    if (!gesture.horizontal) {
      if (Math.abs(dy) > deadZone && Math.abs(dy) >= distance) {
        scrollBio(-dy);
        gesture.vertical = true;
        gesture.lastY = event.clientY;
        card.setPointerCapture(event.pointerId);
        return;
      }
      if (distance < deadZone) return;
      gesture.horizontal = true;
      card.setPointerCapture(event.pointerId);
      card.classList.add("dragging");
      if (!reducedMotion.matches) stack.dataset.swiping = "true";
    }
    const progress = Math.min(1, Math.max(0, (distance - deadZone) / (gesture.threshold - deadZone)));
    showFeedback(Math.sign(dx), progress);
    card.style.setProperty("--drag-x", dx + "px");
    card.style.setProperty("--drag-rotation", Math.max(-13, Math.min(13, dx / 16)) + "deg");
  });

  card.addEventListener("pointerup", async event => {
    if (gesture?.id !== event.pointerId) return;
    const dx = event.clientX - gesture.x;
    const commit = gesture.horizontal && Math.abs(dx) >= gesture.threshold && canReact();
    if (gesture.horizontal) await settle(Math.sign(dx), commit);
    else reset();
  });

  card.addEventListener("keydown", event => {
    if (event.target !== card || exiting || gesture || !canReact() || event.repeat) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (scrollBio(event.key === "ArrowDown" ? Infinity : -Infinity, true)) event.preventDefault();
      return;
    }
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    void settle(event.key === "ArrowRight" ? 1 : -1, true);
  });

  for (const type of ["pointercancel", "lostpointercapture", "pointerleave"]) {
    card.addEventListener(type, event => {
      if (gesture?.id !== event.pointerId) return;
      // A touch starts with implicit capture on the child under the finger.
      if (type === "lostpointercapture" && event.target !== card) return;
      if (type !== "pointerleave" || !gesture.horizontal) {
        if (gesture.horizontal) void settle(0, false);
        else reset();
      }
    });
  }
}
