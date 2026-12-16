"use strict";

(() => {
  const panel = $("outage");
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
  const dateOptions = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
  const localDate = new Intl.DateTimeFormat(l10n.locale, dateOptions);
  const operatorDate = new Intl.DateTimeFormat(l10n.locale, { ...dateOptions, timeZone: "Europe/Kyiv", hourCycle: "h23" });
  const operatorTime = new Intl.DateTimeFormat(l10n.locale, {
    hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "Europe/Kyiv",
  });
  const calendarDate = new Intl.DateTimeFormat(l10n.locale, {
    weekday: "long", day: "numeric", month: "short", timeZone: "UTC",
  });
  const counts = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 1 });
  const percent = new Intl.NumberFormat(l10n.locale, { style: "percent", maximumFractionDigits: 1 });
  const scheduleMessages = {
    ended: "Указанное отключение завершилось.",
    unavailable: "Расписание недоступно или ещё не опубликовано для этой группы.",
    emergency: "Оператор сообщил об аварийных отключениях. Время окончания неизвестно.",
    stale: "Расписание может быть устаревшим.",
    ready: "В опубликованном расписании ближайших отключений нет.",
  };
  let limits = { reserve: 12, target: 100 };
  let timer, controller;
  let initialized = false;
  let saving = false;
  let editing = false;
  let scheduleSignature = "";
  let settingsSignature = "";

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
    settingsSignature = JSON.stringify(config);
    mode.value = config.mode;
    region.value = config.region;
    queue.value = config.queue;
    start.value = config.start == null ? "" : localDateTime(config.start);
    end.value = config.end == null ? "" : localDateTime(config.end);
    load.value = config.load_w ?? "";
    setMode();
  }

  function duration(seconds) {
    if (seconds === 0) return l10n.t("{minutes} мин", { minutes: counts.format(0) });
    const minutes = Math.floor(seconds / 60);
    if (!minutes) return l10n.t("меньше минуты");
    const hours = Math.floor(minutes / 60);
    if (!hours) return l10n.t("{minutes} мин", { minutes: counts.format(minutes) });
    if (minutes % 60 === 0) return l10n.t("{count} ч", { count: counts.format(hours) });
    return l10n.t("{hours} ч {minutes} мин", { hours: counts.format(hours), minutes: counts.format(minutes % 60) });
  }

  function time(timestamp, display = operatorTime) {
    return display.format(new Date(timestamp * 1000));
  }

  function formatScheduleRow(window, now) {
    const start = time(window.start);
    const end = time(window.end);
    const current = window.start <= now && window.end > now;
    const timeRange = window.uncertain_end
      ? l10n.t("Начало в {time}", { time: start }) : start + " – " + end;
    const boundary = window.uncertain_end ? "Время окончания отключения ещё не опубликовано."
      : window.continues ? "Продолжится после полуночи" : "";
    return {
      range: timeRange,
      state: current ? "current" : window.end <= now ? "past" : "next",
      note: [current && "Сейчас по графику", boundary].filter(Boolean).map(text => l10n.t(text)).join(" · "),
    };
  }

  function scheduleContent(days) {
    const fragment = document.createDocumentFragment();
    for (const day of days) {
      const section = element("section", "outage-day");
      const title = calendarDate.format(new Date(day.date + "T00:00:00Z"));
      section.append(element("h3", "", title));
      if (day.status === "stale") section.append(element("p", "outage-note", l10n.t(scheduleMessages.stale)));
      if (day.status === "emergency" || !day.rows.length) {
        const message = day.status === "emergency" ? scheduleMessages.emergency : "Отключений по графику нет";
        section.append(element("p", "outage-note", l10n.t(message)));
      } else {
        const list = element("ul", "outage-day-windows");
        for (const row of day.rows) {
          const item = element("li", "", row.range);
          item.dataset.state = row.state;
          if (row.state === "current") item.setAttribute("aria-current", "time");
          if (row.note) item.append(element("small", "outage-note", row.note));
          list.append(item);
        }
        section.append(list);
      }
      fragment.append(section);
    }
    return fragment;
  }

  function renderSchedule(data) {
    const days = (data.days ?? []).map(day => ({
      date: day.date, status: day.status, rows: day.windows.map(window => formatScheduleRow(window, data.server_time)),
    }));
    const signature = JSON.stringify(days);
    if (signature !== scheduleSignature) {
      $("outage-days").replaceChildren(scheduleContent(days));
      $("outage-settings-days").replaceChildren(scheduleContent(days));
      scheduleSignature = signature;
    }
    const group = data.settings.mode === "auto" ? l10n.t("Группа {group}", { group: data.settings.queue }) : "";
    show($("outage-schedule-group"), group);
    $("outage-schedule").hidden = !days.length;
    $("outage-settings-schedule").hidden = !days.length;
    const notes = [];
    if (days.length) notes.push(l10n.t("Время расписания · Киев"));
    if (data.sources.length) {
      notes.push(l10n.t("Источник — {source}", { source: data.sources.map(source => l10n.t(source)).join(", ") }));
    }
    show($("outage-schedule-note"), notes.join(" · "));
    show($("outage-settings-schedule-note"), notes.join(" · "));
    return days.length > 0;
  }

  function renderSettingsStatus(data) {
    const config = data.settings;
    let message = l10n.t(config.mode === "manual" ? "Вручную" : "Выключено");
    if (config.mode === "auto") {
      message = [l10n.t(data.regions[config.region]), l10n.t("Группа {group}", { group: config.queue })].join(" · ");
    }
    const scheduleMessage = $("outage-settings-message");
    show($("outage-settings-status"), message);
    show(scheduleMessage, !data.forecast && config.mode !== "off" ? l10n.t(scheduleMessages[data.status]) : "");
  }

  function displayForecast(forecast, hasSchedule, showError = false) {
    panel.hidden = !forecast && !hasSchedule && !showError;
    $("outage-forecast-heading").hidden = result.hidden = !forecast && !showError;
    $("overview-forecast").hidden = Boolean(forecast?.current
      && (forecast.grid_outage_confirmed || Number.isFinite(forecast.runtime_seconds)));
  }

  function render(data) {
    const forecast = data.forecast;
    const hasSchedule = renderSchedule(data);
    renderSettingsStatus(data);
    displayForecast(forecast, hasSchedule);
    if (!forecast) return;

    const details = [];
    const date = data.schedule_timezone ? operatorDate : localDate;
    const stale = data.forecast_stale ?? (data.status === "stale");
    const from = new Date(forecast.start * 1000);
    const to = new Date(forecast.end * 1000);
    const window = data.uncertain_end ? date.format(from) : date.formatRange(from, to);
    show(period, l10n.t(forecast.current ? "Текущее окно по расписанию — {window}" : "Следующее окно по расписанию — {window}", { window }));
    show($("outage-title"), l10n.t(forecast.current && forecast.grid_outage_confirmed ? "Сеть отключена" : "Прогноз на отключение"));
    const runtime = Number.isFinite(forecast.runtime_seconds) && (!stale || forecast.current);
    const remaining = !stale && !data.uncertain_end && Number.isFinite(forecast.remaining_seconds)
      && (forecast.current || runtime);
    $("outage-runtime").hidden = !runtime;
    $("outage-remaining").hidden = !remaining;
    if (runtime) show($("outage-runtime-value"), "≈ " + duration(forecast.runtime_seconds));
    if (remaining) {
      const label = !forecast.current ? "Длительность окна"
        : data.settings.mode === "manual" ? "До конца отключения" : "До конца по графику";
      show($("outage-remaining-label"), l10n.t(label));
      show($("outage-remaining-value"), duration(forecast.remaining_seconds));
    }
    result.dataset.state = data.uncertain_end || stale ? "" : forecast.status;
    let message;
    if (stale) {
      message = l10n.t(scheduleMessages.stale);
    } else if (data.uncertain_end) {
      message = l10n.t("Время окончания отключения ещё не опубликовано.");
    } else if (forecast.status === "telemetry") {
      message = l10n.t("Ждём свежие данные о заряде и ёмкости батареи.");
    } else if (forecast.status === "load") {
      message = l10n.t(forecast.current ? "Ожидает нагрузку" : "Укажи ожидаемую мощность разряда для расчёта.");
    } else if (forecast.status === "enough") {
      message = l10n.t("Заряда должно хватить · к концу останется ≈ {soc}", { soc: percent.format(forecast.end_percent / 100) });
    } else {
      message = l10n.t("Заряда может не хватить · дефицит ≈ {duration}", { duration: duration(-forecast.margin_seconds) });
      details.push(l10n.t("Заряд снизится до резерва к {time}", { time: time(forecast.reserve_at, date) }));
    }
    if (runtime) {
      const loadLabels = {
        measured: forecast.load_averaged ? "Средний разряд — {load} Вт" : "Текущий разряд — {load} Вт",
        estimated: "Разряд по потокам мощности — {load} Вт",
        configured: "Заданная нагрузка — {load} Вт",
      };
      details.push(l10n.t(loadLabels[forecast.load_source], { load: counts.format(forecast.load_w) }));
      details.push(l10n.t("Резерв — {soc}", { soc: percent.format(forecast.reserve_percent / 100) }));
      if (!forecast.current) {
        const basis = forecast.charging_assumed ? "Если текущая зарядка продолжится, к началу будет ≈ {soc}" : "Расчёт при текущем заряде — {soc}";
        details.push(l10n.t(basis, { soc: percent.format(forecast.start_percent / 100) }));
      }
    }
    show(verdict, message);
    show(note, details.join(" · "));
  }

  function renderUnavailable() {
    const message = l10n.t("Не удалось получить прогноз отключения.");
    displayForecast(null, false, !panel.hidden);
    $("outage-schedule").hidden = $("outage-settings-schedule").hidden = true;
    show($("outage-settings-message"), message);
    if (panel.hidden) return;

    show($("outage-title"), l10n.t("Прогноз на отключение"));
    show(period, "");
    $("outage-runtime").hidden = $("outage-remaining").hidden = true;
    result.dataset.state = "";
    show(verdict, message);
    show(note, "");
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
        fields.disabled = false;
        initialized = true;
      }
      if (!editing && settingsSignature !== JSON.stringify(data.settings)) populate(data.settings);
      render(data);
    } catch {
      if (!current.signal.aborted) renderUnavailable();
    } finally {
      if (controller === current) {
        controller = null;
        if (!saving) timer = setTimeout(refresh, 15000);
      }
    }
  }

  mode.addEventListener("change", setMode);
  form.addEventListener("input", () => { editing = true; });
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
      editing = false;
      displayForecast(null, false);
      $("outage-settings-schedule").hidden = true;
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
