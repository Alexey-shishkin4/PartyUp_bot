"use strict";

function scrollMainToTop() {
  document.querySelector("main").scrollTop = 0;
  window.scrollTo(0, 0);
}

const switchMainTab = (() => {
  const root = document.documentElement;
  const nav = document.querySelector("nav");
  const navTabs = [...nav.querySelectorAll("[data-tab]")];
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  let running;

  document.querySelector("main").addEventListener("pointerdown", () => running?.skipTransition(), {passive: true});
  document.getElementById("open-settings").addEventListener("pointerdown", () => running?.skipTransition(), {passive: true});

  function clipAboveMenu() {
    const bottom = Math.max(0, innerHeight - nav.getBoundingClientRect().top);
    root.style.setProperty("--tab-menu-inset", Math.ceil(bottom) + "px");
  }

  return (selected, navigate) => {
    const from = navTabs.findIndex(tab => tab.hasAttribute("aria-current"));
    const to = navTabs.findIndex(tab => tab.dataset.tab === selected);
    if (running) {
      running.skipTransition();
      running = undefined;
      delete root.dataset.tabMotion;
    }
    if (preference.matches || from === to || to < 0 || from < 0) return navigate(selected);

    const direction = Math.sign(to - from);
    if (!document.startViewTransition) {
      navigate(selected);
      document.getElementById(selected).animate(
        [{transform: `translateX(${direction * 36}px)`, opacity: .48},
         {transform: "translateX(0)", opacity: 1}],
        {duration: 380, easing: "cubic-bezier(.22,.7,.25,1)"}
      );
      return;
    }

    clipAboveMenu();
    root.dataset.tabMotion = direction > 0 ? "forward" : "back";
    const transition = document.startViewTransition(() => {
      if (running !== transition) return;
      navigate(selected);
      clipAboveMenu();
    });
    running = transition;
    const finish = () => {
      if (running === transition) {
        running = undefined;
        delete root.dataset.tabMotion;
      }
    };
    void transition.ready.catch(() => {});
    void transition.finished.then(finish, finish);
  };
})();
