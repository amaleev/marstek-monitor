"use strict";

(() => {
  const { locale, preference, languages, messages } = window.MarstekLanguage ?? {
    locale: "ru", preference: "ru", languages: { ru: "Русский" }, messages: {},
  };
  const russian = /[А-ЯЁа-яё]/u;
  const normalize = (text) => text.trim().replace(/\s+/gu, " ");
  const placeholder = /\{([A-Za-z_][A-Za-z_0-9]*)\}/g;
  const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const attributeNames = ["aria-label", "title", "placeholder", "alt"];
  const ignoreText = "script, style, svg, [data-no-translation]";
  let templates;

  function interpolate(text, values) {
    return text.replace(placeholder, (match, name) => Object.hasOwn(values, name) ? String(values[name]) : match);
  }

  function messageTemplates() {
    return Object.entries(messages).flatMap(([source, translation]) => {
      const tokens = [...source.matchAll(placeholder)];
      if (!tokens.length) return [];
      const prefix = source.slice(0, tokens[0].index);
      let end = 0;
      let pattern = "^";
      for (const token of tokens) {
        pattern += escape(source.slice(end, token.index)) + "(.+?)";
        end = token.index + token[0].length;
      }
      pattern += escape(source.slice(end)) + "$";
      return [{ prefix, pattern: new RegExp(pattern, "u"), names: tokens.map(token => token[1]), translation }];
    });
  }

  function t(source, values) {
    if (typeof source !== "string") return source;
    const key = normalize(source);
    if (Object.hasOwn(messages, key)) {
      return values ? interpolate(messages[key], values) : messages[key];
    }
    if (values) return interpolate(source, values);
    if (locale !== "ru" && key.length <= 1200 && russian.test(key)) {
      // Some metric captions and errors come from the API with values already filled in.
      templates ??= messageTemplates();
      for (const { prefix, pattern, names, translation } of templates) {
        if (!key.startsWith(prefix)) continue;
        const matches = key.match(pattern);
        if (matches) return interpolate(translation, Object.fromEntries(names.map((name, i) => [name, matches[i + 1]])));
      }
      if (key.includes(" · ")) return key.split(" · ").map((part) => t(part)).join(" · ");
    }
    return source;
  }

  function applyStatic(root) {
    if (locale === "ru") return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let item = walker.nextNode(); item; item = walker.nextNode()) {
      if (!russian.test(item.data) || item.parentElement?.closest(ignoreText)) continue;
      const prefix = item.data.match(/^\s*/u)[0];
      const suffix = item.data.match(/\s*$/u)[0];
      item.data = prefix + t(item.data.trim()) + suffix;
    }
    const selector = attributeNames.map((attribute) => `[${attribute}]`).join(", ");
    for (const item of root.querySelectorAll(selector)) {
      if (item.closest(ignoreText)) continue;
      for (const attribute of attributeNames) {
        if (item.hasAttribute(attribute)) item.setAttribute(attribute, t(item.getAttribute(attribute)));
      }
    }
  }

  function setPreference(mode) {
    if (mode !== "system" && !Object.hasOwn(languages, mode)) return;
    if (mode === preference) return;
    const secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `marstek_language=${mode}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
    location.reload();
  }

  document.documentElement.lang = locale;
  window.l10n = Object.freeze({ locale, preference, languages, t, applyStatic, setPreference });
  if (preference === "system") window.addEventListener("languagechange", () => location.reload());
})();
