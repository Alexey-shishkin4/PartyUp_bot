"use strict";

let startupPlayback;

function waitForStartup() {
  if (!startupPlayback) startupPlayback = playStartup();
  return startupPlayback;
}

async function playStartup() {
  const artwork = document.getElementById("startup-animation");
  const duration = Number(artwork.dataset.durationMs);
  const started = performance.now();
  let remaining = duration;

  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  if (!reducedMotion.matches) {
    try {
      await startAsciiIntro(artwork, reducedMotion);
    } catch (error) {
      artwork.querySelector("canvas").hidden = true;
      const image = artwork.querySelector("img");
      let deadline;
      if (error.name === "TimeoutError") {
        artwork.hidden = true;
        remaining = Math.max(0, duration - (performance.now() - started));
      } else if (!artwork.hidden && !reducedMotion.matches) {
        image.src = image.dataset.src;
        try {
          await Promise.race([image.decode(), new Promise((_, reject) => { deadline = setTimeout(reject, 6000); })]);
          image.hidden = false;
        } catch {
          artwork.hidden = true;
          remaining = Math.max(0, duration - (performance.now() - started));
        } finally {
          clearTimeout(deadline);
        }
      }
    }
  }

  // Show at least one full loop. The animation keeps playing while data is pending.
  await new Promise(resolve => setTimeout(resolve, remaining));
}
