"use strict";

(() => {
  const form = $("outage-form");
  const fields = $("outage-fields");
  const mode = $("outage-mode");
  const region = $("outage-region");
  const queue = $("outage-queue");
  const start = $("outage-start");
  const end = $("outage-end");
  const load = $("outage-load");
  const feedback = $("outage-feedback");
  const period = $("outage-window");
  const result = $("outage-result");
  const verdict = $("outage-verdict");
  const note = $("outage-note");
  const date = new Intl.DateTimeFormat(l10n.locale, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const counts = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 1 });
  const percent = new Intl.NumberFormat(l10n.locale, { style: "percent", maximumFractionDigits: 1 });
  let limits = { reserve: 12, target: 100 };
  let timer, controller;
  let initialized = false;
  let saving = false;

  function show(element, text) {
    if (element.textContent !== text) element.textContent = text;
    element.hidden = !text;
  }

  function setMode() {
    const automatic = mode.value === "auto";
    const manual = mode.value === "manual";
    $("outage-auto-fields").hidden = region.disabled = queue.disabled = !automatic;
    $("outage-manual-fields").hidden = start.disabled = end.disabled = !manual;
    $("outage-load-field").hidden = load.disabled = !automatic && !manual;
  }

  function localDateTime(timestamp) {
    const value = new Date(timestamp * 1000);
    return new Date(value.getTime() - value.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  }

  function populate(config) {
    mode.value = config.mode;
    region.value = config.region;
    queue.value = config.queue;
    start.value = config.start == null ? "" : localDateTime(config.start);
    end.value = config.end == null ? "" : localDateTime(config.end);
    load.value = config.load_w ?? "";
    setMode();
  }

  function duration(seconds) {
    const minutes = Math.floor(seconds / 60);
    if (!minutes) return l10n.t("меньше минуты");
    const hours = Math.floor(minutes / 60);
    if (!hours) return l10n.t("{minutes} мин", { minutes: counts.format(minutes) });
    return l10n.t("{hours} ч {minutes} мин", { hours: counts.format(hours), minutes: counts.format(minutes % 60) });
  }

  function render(data) {
    const forecast = data.forecast;
    const messages = {
      off: "Укажи окно отключения или подключи расписание.",
      ended: "Указанное отключение завершилось.",
      unavailable: "Расписание недоступно или ещё не опубликовано для этой группы.",
      emergency: "Оператор сообщил об аварийных отключениях. Время окончания неизвестно.",
      stale: "В сохранённом расписании больше нет окон.",
      ready: "В опубликованном расписании ближайших отключений нет.",
    };
    const details = [];
    if (data.sources.length) details.push(l10n.t("Источник — {source}", { source: data.sources.map(source => l10n.t(source)).join(", ") }));
    if (data.status === "stale") details.push(l10n.t("Расписание может быть устаревшим."));
    if (!forecast) {
      show(period, "");
      show(verdict, l10n.t(messages[data.status]));
      show(note, details.join(" · "));
      result.dataset.state = "";
      return;
    }

    const from = new Date(forecast.start * 1000);
    const to = new Date(forecast.end * 1000);
    const window = data.uncertain_end ? date.format(from) : date.formatRange(from, to);
    show(period, l10n.t(forecast.current ? "Текущее окно по расписанию — {window}" : "Следующее окно по расписанию — {window}", { window }));
    result.dataset.state = data.uncertain_end || data.status === "stale" ? "" : forecast.status;
    let message;
    if (data.uncertain_end) {
      message = l10n.t("Время окончания отключения ещё не опубликовано.");
    } else if (forecast.status === "telemetry") {
      message = l10n.t("Ждём свежие данные о заряде и ёмкости батареи.");
    } else if (forecast.status === "load") {
      message = l10n.t("Укажи ожидаемую мощность разряда для расчёта.");
    } else if (forecast.status === "enough") {
      message = l10n.t("Заряда должно хватить · к концу останется ≈ {soc}", { soc: percent.format(forecast.end_percent / 100) });
      details.push(l10n.t("Запас времени до резерва — {duration}", { duration: duration(forecast.margin_seconds) }));
    } else {
      message = l10n.t("Заряда может не хватить · дефицит ≈ {duration}", { duration: duration(-forecast.margin_seconds) });
      details.push(l10n.t("Заряд снизится до резерва к {time}", { time: date.format(forecast.reserve_at * 1000) }));
    }
    if (forecast.load_w && !data.uncertain_end) {
      const loadLabels = {
        measured: "Текущий разряд — {load} Вт",
        estimated: "Разряд по потокам мощности — {load} Вт",
        configured: "Заданная нагрузка — {load} Вт",
      };
      details.push(l10n.t(loadLabels[forecast.load_source], { load: counts.format(forecast.load_w) }));
      details.push(l10n.t("Резерв — {soc}", { soc: percent.format(forecast.reserve_percent / 100) }));
    }
    if (!forecast.current && forecast.load_w && !data.uncertain_end) {
      const basis = forecast.charging_assumed ? "Если текущая зарядка продолжится, к началу будет ≈ {soc}" : "Расчёт при текущем заряде — {soc}";
      details.push(l10n.t(basis, { soc: percent.format(forecast.start_percent / 100) }));
    }
    show(verdict, message);
    show(note, details.join(" · "));
  }

  async function request(path, options = {}) {
    const response = await fetch(path, options);
    if (response.status === 401) window.location.replace("/login");
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error ? l10n.t(payload.error) : "HTTP " + response.status);
    return payload;
  }

  async function refresh() {
    clearTimeout(timer);
    if (saving || document.hidden) return;
    controller?.abort();
    const current = new AbortController();
    controller = current;
    try {
      const params = new URLSearchParams(limits);
      const data = await request("/api/outage?" + params, {
        cache: "no-store", signal: AbortSignal.any([current.signal, AbortSignal.timeout(12000)]),
      });
      if (current.signal.aborted) return;
      if (!initialized) {
        region.replaceChildren(...Object.entries(data.regions).map(([id, name]) => new Option(l10n.t(name), id)));
        populate(data.settings);
        fields.disabled = false;
        initialized = true;
      }
      render(data);
    } catch {
      if (!current.signal.aborted) {
        show(period, "");
        result.dataset.state = "";
        show(verdict, l10n.t("Не удалось получить прогноз отключения."));
        show(note, "");
      }
    } finally {
      if (controller === current) {
        controller = null;
        if (!saving) timer = setTimeout(refresh, 15000);
      }
    }
  }

  mode.addEventListener("change", setMode);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving) return;
    const config = { mode: mode.value, load_w: load.disabled || !load.value ? null : load.valueAsNumber };
    if (mode.value === "auto") {
      Object.assign(config, { region: region.value, queue: queue.value.trim() });
    } else if (mode.value === "manual") {
      const from = new Date(start.value).getTime() / 1000;
      const to = new Date(end.value).getTime() / 1000;
      if (!Number.isFinite(from) || !Number.isFinite(to) || localDateTime(from) !== start.value || localDateTime(to) !== end.value || from >= to) {
        feedback.dataset.state = "error";
        show(feedback, l10n.t("Проверь местное время начала и конца отключения."));
        return;
      }
      Object.assign(config, { start: from, end: to });
    }
    saving = fields.disabled = true;
    controller?.abort();
    feedback.dataset.state = "";
    show(feedback, l10n.t("Сохранение…"));
    try {
      const data = await request("/api/outage", {
        method: "PUT", headers: writeHeaders({ "Content-Type": "application/json" }), body: JSON.stringify(config),
        signal: AbortSignal.timeout(8000),
      });
      populate(data.settings);
      show(feedback, l10n.t("Настройки отключения сохранены."));
    } catch (error) {
      feedback.dataset.state = "error";
      show(feedback, error instanceof TypeError || error.name === "TimeoutError"
        ? l10n.t("Не удалось сохранить настройки отключения.") : error.message);
    } finally {
      saving = fields.disabled = false;
      refresh();
    }
  });
  document.addEventListener("marstek:forecast-limits", ({ detail }) => {
    if (limits.reserve !== detail.reserve || limits.target !== detail.target) {
      limits = detail;
      refresh();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
  refresh();
})();
