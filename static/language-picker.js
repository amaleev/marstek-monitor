"use strict";

(() => {
  const locale = window.l10n;
  if (!locale) return;
  locale.applyStatic(document);

  const dialog = document.createElement("dialog");
  const triggers = document.querySelectorAll("[data-language-picker]");
  if (typeof dialog.showModal !== "function" || !triggers.length) return;
  dialog.id = "language-picker-dialog";
  dialog.className = "language-picker-dialog";
  dialog.setAttribute("aria-labelledby", "language-picker-title");

  function icon(name) {
    const namespace = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(namespace, "svg");
    const use = document.createElementNS(namespace, "use");
    svg.setAttribute("class", "ui-icon");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "/icons.svg#" + name);
    svg.append(use);
    return svg;
  }

  const heading = document.createElement("header");
  heading.className = "language-picker-heading";
  const title = document.createElement("h2");
  title.id = "language-picker-title";
  title.textContent = locale.t("Выберите язык");
  const close = document.createElement("button");
  close.type = "button";
  close.className = "button language-picker-icon";
  close.setAttribute("aria-label", locale.t("Закрыть"));
  close.append(icon("close"));
  close.addEventListener("click", () => dialog.close());
  heading.append(title, close);

  const options = document.createElement("div");
  options.className = "language-picker-options";
  const choices = [["system", locale.t("Следовать системе")], ...Object.entries(locale.languages)];
  for (const [mode, name] of choices) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.languageOption = mode;
    button.className = "language-picker-option";
    button.setAttribute("aria-pressed", String(mode === locale.preference));
    const label = document.createElement("span");
    label.textContent = name;
    if (mode !== "system") label.lang = mode;
    button.append(label, icon("check"));
    button.addEventListener("click", () => {
      dialog.close();
      if (mode !== locale.preference) locale.setPreference(mode);
    });
    options.append(button);
  }

  dialog.append(heading, options);
  document.body.append(dialog);
  let trigger;
  for (const button of triggers) {
    button.hidden = false;
    button.addEventListener("click", () => {
      trigger = button;
      dialog.showModal();
      const selected = options.querySelector('[aria-pressed="true"]');
      if (selected) {
        selected.focus({ preventScroll: true });
        const choice = selected.getBoundingClientRect();
        const list = options.getBoundingClientRect();
        if (choice.top < list.top) options.scrollTop += choice.top - list.top;
        else if (choice.bottom > list.bottom) options.scrollTop += choice.bottom - list.bottom;
      }
    });
  }
  dialog.addEventListener("close", () => trigger?.focus({ preventScroll: true }));
  dialog.addEventListener("click", event => {
    if (event.target === dialog) dialog.close();
  });
})();
