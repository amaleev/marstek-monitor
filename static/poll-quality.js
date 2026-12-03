"use strict";

(() => {
  const panel = document.querySelector(".poll-settings");
  if (!panel) return;

  const summary = document.createElement("p");
  summary.className = "poll-description";
  summary.textContent = l10n.t("Загрузка качества опроса мощности…");
  panel.append(summary);
  const format = new Intl.NumberFormat(l10n.locale, {maximumFractionDigits: 2});
  let pending = false;

  async function refresh() {
    if (!panel.open || document.hidden || pending) return;
    pending = true;
    try {
      const response = await fetch("/api/poll/quality", {signal: AbortSignal.timeout(4000)});
      if (!response.ok) throw new Error("Poll quality is unavailable");
      const sample = await response.json();
      const timing = sample.median_seconds === null
        ? l10n.t("Интервал пока не измерен.")
        : (l10n.t("Медиана") + " ") + format.format(sample.median_seconds) + (" " + l10n.t("с · максимум") + " ") + format.format(sample.max_seconds) + (" " + l10n.t("с."));
      const incomplete = sample.incomplete ? (" " + l10n.t("· неполных ответов") + " ") + format.format(sample.incomplete) : "";
      const downtime = sample.downtime_seconds > 0 ? (" " + l10n.t("Паузы опроса") + " ") + format.format(sample.downtime_seconds) + (" " + l10n.t("с.")) : "";
      const attempts = sample.attempts_detail;
      const detail = attempts
        ? (" " + l10n.t("Детализация Modbus за") + " ") + format.format(attempts.cycles) + (" " + l10n.t("опросов ·") + " ")
          + format.format(attempts.timeouts) + (" " + l10n.t("попыток с тайм-аутом ·") + " ")
          + format.format(attempts.retries) + (" " + l10n.t("повторных попыток."))
        : "";
      const next = (l10n.t("Мощность за") + " ") + format.format(sample.window_seconds / 60) + (" " + l10n.t("мин ·") + " ")
        + format.format(sample.received) + (" " + l10n.t("замеров ·") + " ") + format.format(sample.recovered) + (" " + l10n.t("после повтора ·") + " ")
        + format.format(sample.missed) + (" " + l10n.t("пропусков")) + incomplete + ". " + timing + downtime + detail;
      if (summary.textContent !== next) preserveDashboardScroll(() => { summary.textContent = next; });
    } catch {
      preserveDashboardScroll(() => { summary.textContent = l10n.t("Статистика опроса пока недоступна."); });
    } finally {
      pending = false;
    }
  }

  panel.addEventListener("toggle", refresh);
  setInterval(refresh, 10_000);
  refresh();
})();
