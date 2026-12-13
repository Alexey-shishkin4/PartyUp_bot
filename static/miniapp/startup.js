"use strict";

let startupPlayback;

function waitForStartup() {
  if (!startupPlayback) startupPlayback = playStartup();
  return startupPlayback;
}

async function playStartup() {
  const artwork = document.getElementById("startup-animation");
  const duration = Number(artwork.dataset.durationMs);
  const assetBudget = 6000;
  const started = performance.now();
  let remaining = duration;

  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  if (!reducedMotion.matches) {
    const controller = new AbortController();
    const assetDeadline = setTimeout(() => controller.abort(), assetBudget);
    try {
      await startAsciiIntro(artwork, reducedMotion, controller.signal);
    } catch (error) {
      artwork.querySelector("canvas").hidden = true;
      const image = artwork.querySelector("img");
      let deadline;
      const timeLeft = assetBudget - (performance.now() - started);
      if (error.name === "TimeoutError" || error.name === "AbortError" || timeLeft <= 0) {
        remaining = Math.max(0, duration - (performance.now() - started));
      } else if (!artwork.hidden && !reducedMotion.matches) {
        image.src = image.dataset.src;
        try {
          await Promise.race([image.decode(), new Promise((_, reject) => { deadline = setTimeout(reject, timeLeft); })]);
          image.hidden = false;
        } catch {
          image.removeAttribute("src");
          remaining = Math.max(0, duration - (performance.now() - started));
        } finally {
          clearTimeout(deadline);
        }
      }
    } finally {
      clearTimeout(assetDeadline);
    }
  }

  // Show at least one full loop. The animation keeps playing while data is pending.
  await new Promise(resolve => setTimeout(resolve, remaining));
}
