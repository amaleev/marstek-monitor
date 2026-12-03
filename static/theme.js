"use strict";

(() => {
  const root = document.documentElement;
  const key = "marstek.theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = "system";

  function normalize(value) {
    return value === "light" || value === "dark" ? value : "system";
  }

  try {
    preference = normalize(localStorage.getItem(key));
  } catch {
    // The system setting is available independently of browser storage.
  }

  function apply() {
    const theme = preference === "system" ? (system.matches ? "dark" : "light") : preference;
    if (root.dataset.theme !== theme) {
      root.dataset.theme = theme;
      document.dispatchEvent(new Event("marstek:theme"));
    }
  }

  apply();
  system.addEventListener("change", () => {
    if (preference === "system") apply();
  });

  document.addEventListener("DOMContentLoaded", () => {
    const toggle = document.getElementById("theme-toggle");
    const icon = document.getElementById("theme-icon");
    const options = document.getElementById("theme-options");
    const picker = toggle.parentElement;
    const choices = Array.from(options.querySelectorAll("[data-theme-option]"));

    function updateSelection() {
      const selected = choices.find((choice) => choice.dataset.themeOption === preference);
      for (const choice of choices) choice.setAttribute("aria-pressed", choice === selected);
      icon.setAttribute("href", "/icons.svg#" + selected.dataset.icon);
      toggle.setAttribute("aria-label", (l10n.t("Тема оформления:") + " ") + selected.querySelector(".theme-option-label").textContent);
      toggle.title = toggle.getAttribute("aria-label");
      return selected;
    }

    function close(restoreFocus = false) {
      options.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      if (restoreFocus) toggle.focus();
    }

    toggle.addEventListener("click", () => {
      if (!options.hidden) {
        close();
        return;
      }
      options.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      updateSelection().focus();
    });

    options.addEventListener("click", (event) => {
      const choice = event.target.closest("[data-theme-option]");
      if (!choice) return;
      preference = normalize(choice.dataset.themeOption);
      apply();
      updateSelection();
      close(true);
      try {
        localStorage.setItem(key, preference);
      } catch {
        // The selection still works during this visit.
      }
    });

    window.addEventListener("storage", (event) => {
      if (event.key !== key && event.key !== null) return;
      preference = normalize(event.newValue);
      apply();
      updateSelection();
    });
    document.addEventListener("click", (event) => {
      if (!options.hidden && !picker.contains(event.target)) close();
    });
    document.addEventListener("focusin", (event) => {
      if (!options.hidden && !picker.contains(event.target)) close();
    });
    picker.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || options.hidden) return;
      event.preventDefault();
      close(true);
    });
    updateSelection();
  }, {once: true});
})();
