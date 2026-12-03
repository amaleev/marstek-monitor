"use strict";

(() => {
  const find = (name) => document.getElementById("discharge-" + name);
  const previousStorageKey = "marstek.discharge";
  const storageKey = previousStorageKey + ".v2";
  const pendingSaveKey = storageKey + ".pendingSave";
  // The measurement history was reset. Discard drafts and submissions from its old namespace.
  try {
    localStorage.removeItem(previousStorageKey);
    sessionStorage.removeItem(previousStorageKey + ".pendingSave");
  } catch {
    // Browser storage may be unavailable.
  }
  const number = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 1 });
  const date = new Intl.DateTimeFormat(l10n.locale, { dateStyle: "medium", timeStyle: "medium" });
  const shortDate = new Intl.DateTimeFormat(l10n.locale, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const reasonList = new Intl.ListFormat(l10n.locale);
  const panel = document.getElementById("discharge");
  const station = document.getElementById("station-summary");
  const fields = {
    start: find("start"),
    end: find("end"),
    meter: find("meter"),
    reference: find("reference"),
    manual_soc_start: find("manual-soc-start"),
    manual_soc_end: find("manual-soc-end"),
    temperature_c: find("temperature"),
    load_w: find("load"),
    name: find("session-name"),
    notes: find("notes"),
    comparison_confirmed: find("confirmed"),
  };
  let draft = loadMeasurement();
  let measurement = draft;
  let viewingHistory = false;
  let report = null;
  let request = null;
  let savedSession = null;
  let sessions = [];
  let sessionListRevision = 0;
  let saving = false;
  let pendingSave = null;
  const deletingSessions = new Set();
  const numericFields = ["meter", "reference", "manual_soc_start", "manual_soc_end", "temperature_c", "load_w"];

  function loadMeasurement() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey));
      if (!Number.isFinite(saved?.start) || saved.start <= 0) return null;
      const end = Number.isFinite(saved.end) && saved.end > saved.start ? saved.end : null;
      return {
        start: saved.start,
        end,
        meter: Number.isFinite(saved.meter) && saved.meter > 0 ? saved.meter : null,
        reference: Number.isFinite(saved.reference) && saved.reference > 0 ? saved.reference : null,
        manual_soc_start: Number.isFinite(saved.manual_soc_start) ? saved.manual_soc_start : null,
        manual_soc_end: Number.isFinite(saved.manual_soc_end) ? saved.manual_soc_end : null,
        temperature_c: Number.isFinite(saved.temperature_c) ? saved.temperature_c : null,
        load_w: Number.isFinite(saved.load_w) ? saved.load_w : null,
        comparison_confirmed: saved.comparison_confirmed === true,
        historicalPeriod: saved.historicalPeriod === true,
        name: typeof saved.name === "string" ? saved.name : "",
        notes: typeof saved.notes === "string" ? saved.notes : "",
        sessionId: Number.isInteger(saved.sessionId) ? saved.sessionId : null,
      };
    } catch {
      return null;
    }
  }

  function persistDraft(value) {
    draft = value;
    try {
      localStorage.setItem(storageKey, JSON.stringify(draft));
    } catch {
      // The report remains usable when browser storage is unavailable.
    }
  }

  function saveMeasurement() {
    if (!viewingHistory) persistDraft(measurement);
  }

  function running() {
    return measurement !== null && measurement.end === null;
  }

  function canReturnToDraft() {
    return viewingHistory && draft && !draft.sessionId;
  }

  function hasMeterReading() {
    return Number.isFinite(measurement?.meter) && measurement.meter > 0;
  }

  function canSave() {
    return measurement && !running() && !savedSession && !measurement.sessionId
      && (hasMeterReading() || Number.isFinite(report?.delivered_wh));
  }

  function formatDate(seconds) {
    return date.format(new Date(seconds * 1000));
  }

  function dateInput(seconds) {
    if (!Number.isFinite(seconds)) return "";
    const instant = new Date(seconds * 1000);
    const wallTime = new Date(instant.getTime() - instant.getTimezoneOffset() * 60_000);
    return wallTime.toISOString().slice(0, 19);
  }

  function setStatus(message, error = false) {
    const status = find("status");
    status.dataset.state = error ? "error" : "";
    if (status.textContent !== message) status.textContent = message;
  }

  function periodLabel() {
    if (!measurement) return "";
    if (running()) return l10n.t("Замер идёт");
    const range = date.formatRange(new Date(measurement.start * 1000), new Date(measurement.end * 1000));
    if (savedSession) return savedSession.name + " · " + range;
    if (report && !canSave()) return (l10n.t("Недостаточно данных ·") + " ") + range;
    return (measurement.historicalPeriod ? l10n.t("Выбранный период") : l10n.t("Замер завершён")) + " · " + range;
  }

  function format(value, unit) {
    return Number.isFinite(value) ? number.format(value) + "\u00a0" + l10n.t(unit) : "—";
  }

  function durationText(seconds) {
    const total = Math.round(seconds);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor(total / 60) % 60;
    const remainder = total % 60;
    return [
      hours ? number.format(hours) + (" " + l10n.t("ч")) : null,
      minutes ? number.format(minutes) + (" " + l10n.t("мин")) : null,
      remainder ? number.format(remainder) + (" " + l10n.t("с")) : null,
    ].filter(Boolean).join(" ");
  }

  function renderElapsed() {
    if (!running()) return;
    const elapsed = Math.max(0, Math.floor(Date.now() / 1000 - measurement.start));
    const hours = Math.floor(elapsed / 3600);
    const minutes = String(Math.floor(elapsed / 60) % 60);
    const seconds = String(elapsed % 60).padStart(2, "0");
    const value = hours ? hours + ":" + minutes.padStart(2, "0") + ":" + seconds : minutes + ":" + seconds;
    const timer = find("elapsed");
    if (timer.textContent !== value) timer.textContent = value;
  }

  function suggestedName(start) {
    return (l10n.t("Разряд") + " ") + shortDate.format(new Date(start * 1000));
  }

  function renderReadiness() {
    const active = running();
    const resume = canReturnToDraft();
    const charging = station.dataset.state === "charging";
    const toggle = find("toggle");
    toggle.disabled = !active && !resume && charging;
    const label = active ? l10n.t("Завершить") : resume ? l10n.t("Вернуться к замеру") : measurement ? l10n.t("Новый замер") : l10n.t("Начать замер");
    if (toggle.textContent.trim() !== label || !toggle.querySelector(".ui-icon")) {
      toggle.replaceChildren(uiIcon(active ? "stop" : resume ? "resume" : "play"), label);
    }
    toggle.dataset.active = active;
    const instruction = find("instruction");
    const description = active ? l10n.t("Заверши замер, когда станция перестанет питать нагрузку.") :
      resume ? l10n.t("Твой замер сохранён в браузере.") :
      charging ? l10n.t("Станция заряжается. Дождись начала разряда.") :
      !measurement ? l10n.t("Для полного теста заряди батарею до 100% и начни замер, когда нагрузка питается от батареи.") : "";
    if (instruction.textContent !== description) instruction.textContent = description;
    instruction.hidden = !description;
  }

  function renderControls() {
    const active = running();
    const finished = measurement && !active;
    const stage = savedSession ? "saved" : active ? "running" : finished ? "finished" : "idle";
    panel.dataset.stage = stage;
    renderReadiness();
    find("comparison").hidden = !measurement;
    find("save-test").hidden = !finished || Boolean(savedSession || measurement.sessionId);
    find("copy-test").hidden = !savedSession;
    find("session-save").disabled = saving || !canSave();
    find("timer").hidden = !active;
    renderElapsed();
    fields.end.setCustomValidity("");
    if (!measurement) {
      const now = Math.floor(Date.now() / 1000);
      fields.start.value = dateInput(now - 3600);
      fields.end.value = dateInput(now);
      return;
    }
    fields.start.value = dateInput(measurement.start);
    fields.end.value = dateInput(measurement.end);
    for (const key of [...numericFields, "name", "notes"]) fields[key].value = measurement[key] ?? "";
    if (finished && !measurement.name) {
      fields.name.value = suggestedName(measurement.start);
      measurement.name = fields.name.value;
    }
    fields.comparison_confirmed.checked = measurement.comparison_confirmed === true;
  }

  const comparisonMessages = {
    charging_detected: l10n.t("Станция получала энергию из сети или от солнечных панелей."),
    missing_reference: l10n.t("Введи эталонную энергию в Вт·ч, чтобы увидеть долю от эталона."),
    conditions_unconfirmed: l10n.t("Подтверди отсутствие подзарядки и сопоставимость условий для сравнения по ваттметру."),
    soc_span: l10n.t("Укажи заряд в начале и в конце. Для сравнения нужна разница от 20 процентных пунктов."),
    api_incomplete: l10n.t("По телеметрии недостаточно данных для сравнения."),
    missing_energy: l10n.t("Для сравнения нужно положительное значение отданной энергии."),
    invalid_ratio: l10n.t("Проверь значения энергии и эталона."),
  };

  function draftComparison() {
    const meter = hasMeterReading();
    const source = meter ? "meter" : "api";
    const energy = meter ? measurement.meter : report?.delivered_wh;
    const start = meter ? measurement.manual_soc_start ?? report?.soc_start : report?.soc_start;
    const end = meter ? measurement.manual_soc_end ?? report?.soc_end : report?.soc_end;
    let reason = null;
    if (report?.charging_detected || report?.charging_seconds > 0) reason = "charging_detected";
    else if (!measurement.reference) reason = "missing_reference";
    else if (meter && !measurement.comparison_confirmed) reason = "conditions_unconfirmed";
    else if (meter && (start == null || end == null || start - end < 20)) reason = "soc_span";
    else if (!meter && !report?.valid_for_comparison) reason = "api_incomplete";
    else if (!energy) reason = "missing_energy";
    const percent = reason ? null : 100 * energy / measurement.reference;
    if (!reason && !Number.isFinite(percent)) reason = "invalid_ratio";
    return { source, ratio_percent: reason ? null : percent, reason };
  }

  function energySourceLabel(telemetry) {
    if (telemetry?.energy_source === "counter") return l10n.t("По счётчику станции");
    if (telemetry?.energy_source === "mixed") return l10n.t("Счётчик станции и оценка по мощности");
    return l10n.t("Оценка по мощности");
  }

  function renderComparison() {
    const ratio = find("ratio");
    find("manual").hidden = !hasMeterReading() && savedSession?.comparison?.source !== "meter";
    ratio.dataset.ready = "false";
    if (running()) {
      ratio.textContent = l10n.t("Сравнение появится после завершения замера.");
      return;
    }
    if (!report) {
      ratio.textContent = l10n.t("Ожидание данных за выбранный период.");
      return;
    }
    const result = savedSession?.comparison ?? draftComparison();
    if (result.reason) {
      ratio.textContent = result.reason === "api_incomplete" && report?.counter_conflicts?.length
        ? l10n.t("Сравнение недоступно из-за расхождения счётчика и замеров мощности.")
        : comparisonMessages[result.reason] || l10n.t("Сравнение недоступно.");
      return;
    }
    const source = result.source === "meter" ? l10n.t("По ваттметру") : energySourceLabel(report);
    ratio.textContent = format(result.ratio_percent, "%") + (" " + l10n.t("от эталона AC ·") + " ") + source;
    ratio.dataset.ready = "true";
  }

  function renderResult() {
    const results = find("results");
    const savedResult = savedSession?.comparison;
    const manual = savedResult?.source === "meter" || (!running() && hasMeterReading());
    const energy = manual ? savedResult?.energy_wh ?? measurement.meter : report?.delivered_wh;
    const start = manual ? savedResult?.soc_start ?? measurement.manual_soc_start ?? report?.soc_start : report?.soc_start;
    const end = manual ? savedResult?.soc_end ?? measurement.manual_soc_end ?? report?.soc_end : report?.soc_end;
    results.hidden = !report && !running() && !manual;
    find("session-save").disabled = saving || !canSave();
    find("energy").textContent = format(energy, "Вт·ч");
    find("soc").textContent = format(start, "%") + " → " + format(end, "%");
    find("soc-result").hidden = running() || (!Number.isFinite(start) && !Number.isFinite(end));
    const note = find("outputs");
    const source = energySourceLabel(report);
    if (manual) note.textContent = l10n.t("По ваттметру");
    else if (!Number.isFinite(energy)) note.textContent = running() ? l10n.t("Ждём данные станции") : l10n.t("Нет данных об отдаче энергии");
    else if (energy === 0) note.textContent = source + (" " + l10n.t("· на учтённых участках"));
    else if (report.grid_wh > 0) note.textContent = source + " · BACKUP "
      + format(report.backup_wh, "Вт·ч") + (" " + l10n.t("· в сеть") + " ") + format(report.grid_wh, "Вт·ч");
    else note.textContent = source + (" " + l10n.t("· через BACKUP"));
    const gapEstimate = find("short-gap-estimate");
    const estimatedTotal = report?.short_gap_estimate?.delivered_wh;
    gapEstimate.hidden = !Number.isFinite(estimatedTotal);
    gapEstimate.textContent = gapEstimate.hidden ? "" : (manual
      ? (l10n.t("Данные станции с оценкой коротких пропусков ≈") + " ")
      : (l10n.t("С оценкой коротких пропусков ≈") + " ")) + format(estimatedTotal, "Вт·ч");
    const noResult = measurement && !running() && !savedSession && report && !canSave();
    find("missing-result").hidden = !noResult;
    const estimate = find("api-estimate");
    estimate.hidden = !manual || !report;
    estimate.textContent = Number.isFinite(report?.delivered_wh)
      ? source + " · " + format(report.delivered_wh, "Вт·ч")
      : l10n.t("Нет результата по данным станции.");
  }

  function renderReport() {
    const observed = find("observed");
    const issues = find("issues");
    const exclusions = find("exclusions");
    const warning = find("counter-conflict");
    const conflicts = report?.counter_conflicts || [];
    warning.hidden = conflicts.length === 0;
    warning.textContent = conflicts.map(({ output, counter_wh, power_wh }) => {
      const label = output === "backup" ? "BACKUP" : l10n.t("Выход в сеть");
      return label + (" " + l10n.t("· На участках расхождения счётчик показал") + " ") + format(counter_wh, "Вт·ч")
        + (l10n.t(", по мощности получилось") + " ") + format(power_wh, "Вт·ч") + l10n.t(". Учтена оценка по мощности.");
    }).join(" ");
    find("calculation").hidden = !report;
    exclusions.hidden = true;
    observed.hidden = !report || !Number.isFinite(report.observed_start) || !Number.isFinite(report.observed_end);
    issues.replaceChildren();
    renderResult();
    if (report) {
      const duration = report.end - report.start;
      const coverage = duration > 0 && Number.isFinite(report.covered_seconds)
        ? Math.min(100, Math.max(0, 100 * report.covered_seconds / duration))
        : null;
      find("coverage").textContent = format(coverage, "%");
      const gaps = (report.gap_seconds || 0) + (report.coverage?.seconds.no_data || 0);
      const incoming = report.charging_seconds || 0;
      const edges = report.coverage?.seconds.edges ?? Math.max(0, report.excluded_seconds - gaps - incoming);
      const reasons = [];
      if (gaps >= 1 && (!running() || report.samples > 0)) reasons.push(durationText(gaps) + (" " + l10n.t("без данных")));
      if (incoming >= 1) reasons.push(durationText(incoming) + (" " + l10n.t("с поступлением энергии из сети или от солнечных панелей")));
      if (edges >= 1 && !running()) reasons.push(durationText(edges) + (" " + l10n.t("до первого и после последнего показания")));
      if (reasons.length) {
        exclusions.textContent = (l10n.t("При расчёте по данным станции исключены") + " ") + reasonList.format(reasons) + ".";
        exclusions.hidden = false;
      }
      if (!observed.hidden) {
        const timestamps = date.formatRange(new Date(report.observed_start * 1000), new Date(report.observed_end * 1000));
        observed.textContent = timestamps + (" " + l10n.t("· замеров") + " ") + number.format(report.samples)
          + (" " + l10n.t("· номинальная ёмкость") + " ") + format(report.rated_wh, "Вт·ч");
      }
      for (const message of report.issues || []) {
        const item = document.createElement("li");
        item.textContent = l10n.t(message);
        issues.append(item);
      }
    }
    issues.hidden = issues.children.length === 0;
    renderComparison();
    document.dispatchEvent(new CustomEvent("discharge:report", { detail: report }));
  }

  async function refreshReport() {
    if (!measurement || request) return;
    const controller = new AbortController();
    request = controller;
    const params = new URLSearchParams({ start: measurement.start });
    if (!running()) params.set("end", measurement.end);
    try {
      const response = await fetch("/api/discharge?" + params, {
        cache: "no-store",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12_000)]),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(l10n.t(data.error || "Не удалось получить данные."));
      if (request !== controller) return;
      report = data;
      preserveDashboardScroll(() => {
        setStatus(periodLabel());
        renderReport();
      });
    } catch (error) {
      if (request !== controller) return;
      const reason = error.name === "TimeoutError" ? l10n.t("Сервер не ответил вовремя.")
        : error.name === "TypeError" ? l10n.t("Сервер недоступен.") : error.message;
      preserveDashboardScroll(() => setStatus(periodLabel() + " · " + reason, true));
    } finally {
      if (request === controller) request = null;
    }
  }

  function showMeasurement() {
    request?.abort();
    request = null;
    report = null;
    savedSession = null;
    find("save-feedback").textContent = "";
    find("calculation").open = false;
    renderControls();
    saveMeasurement();
    renderReport();
    setStatus(periodLabel() + (" " + l10n.t("· загрузка данных")));
    refreshReport();
  }

  function selectPeriod(start, end, details = {}, historical = false) {
    viewingHistory = historical;
    measurement = { meter: null, reference: null, ...details, start, end, sessionId: null };
    showMeasurement();
  }

  find("toggle").addEventListener("click", () => {
    const now = Date.now() / 1000;
    if (canReturnToDraft()) {
      viewingHistory = false;
      measurement = draft;
      showMeasurement();
    } else if (running()) {
      if (now <= measurement.start) {
        setStatus(l10n.t("Окончание замера должно быть позже начала."), true);
        return;
      }
      selectPeriod(measurement.start, now, measurement);
    } else if (station.dataset.state !== "charging") {
      selectPeriod(now, null);
    }
  });

  for (const input of [fields.start, fields.end]) {
    input.addEventListener("input", () => fields.end.setCustomValidity(""));
  }
  find("period").addEventListener("submit", (event) => {
    event.preventDefault();
    const start = new Date(fields.start.value).getTime() / 1000;
    const end = new Date(fields.end.value).getTime() / 1000;
    if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end || end > Date.now() / 1000) {
      fields.end.setCustomValidity(l10n.t("Выбери окончание позже начала, без будущего времени."));
      fields.end.reportValidity();
      return;
    }
    selectPeriod(start, end, { historicalPeriod: true }, Boolean(draft && !draft.sessionId));
    event.currentTarget.closest("details").open = false;
    find("status").focus();
  });

  function updateDraft(key, value) {
    if (!measurement) return;
    measurement = { ...measurement, [key]: value, sessionId: null };
    if (savedSession) {
      if (!draft || draft.sessionId) viewingHistory = false;
      savedSession = null;
      find("save-feedback").textContent = "";
      setStatus(periodLabel());
      renderControls();
    }
    saveMeasurement();
    if (!running() && (report || hasMeterReading())) setStatus(periodLabel());
    renderResult();
    renderComparison();
  }

  for (const key of numericFields) {
    fields[key].addEventListener("input", () => {
      const value = fields[key].valueAsNumber;
      const requiresPositive = key === "reference" || key === "meter";
      const allowed = fields[key].validity.valid && Number.isFinite(value) && (!requiresPositive || value > 0);
      updateDraft(key, allowed ? value : null);
    });
  }
  for (const key of ["name", "notes"]) {
    fields[key].addEventListener("input", () => updateDraft(key, fields[key].value));
  }
  fields.comparison_confirmed.addEventListener("change", () =>
    updateDraft("comparison_confirmed", fields.comparison_confirmed.checked));

  find("copy-test").addEventListener("click", () => {
    if (!savedSession) return;
    updateDraft("name", measurement.name.slice(0, 92).trimEnd() + (" " + l10n.t("(копия)")));
    fields.name.focus();
    fields.name.select();
  });

  function sessionMeasurement(session) {
    const { start, end, name, notes, comparison_confirmed, temperature_c, load_w, manual_soc_start, manual_soc_end } = session;
    return {
      start, end, name, notes, comparison_confirmed, temperature_c, load_w, manual_soc_start, manual_soc_end,
      meter: session.meter_wh > 0 ? session.meter_wh : null, reference: session.reference_wh, sessionId: session.id,
    };
  }

  function showSession(session, historical = true) {
    request?.abort();
    request = null;
    savedSession = session;
    report = session.report;
    viewingHistory = historical;
    measurement = sessionMeasurement(session);
    find("save-feedback").textContent = "";
    find("calculation").open = false;
    saveMeasurement();
    renderControls();
    setStatus(periodLabel());
    renderReport();
  }

  async function deleteSession(session, button) {
    if (deletingSessions.has(session.id) || !window.confirm(l10n.t("Удалить тест «{name}»?", { name: session.name }))) return;
    const feedback = find("history-feedback");
    const position = sessions.findIndex((item) => item.id === session.id);
    deletingSessions.add(session.id);
    button.disabled = true;
    feedback.dataset.state = "";
    feedback.textContent = l10n.t("Удаление…");

    try {
      const response = await fetch("/api/discharge/sessions/" + session.id, {
        method: "DELETE",
        headers: writeHeaders(),
        signal: AbortSignal.timeout(12_000),
      });
      const absent = response.status === 404;
      if (!response.ok && !absent) {
        const data = await response.json().catch(() => null);
        throw new Error(l10n.t(data?.error || "Не удалось удалить тест."));
      }
      sessionListRevision++;
      sessions = sessions.filter((item) => item.id !== session.id);
      if (draft?.sessionId === session.id) persistDraft({ ...draft, sessionId: null });
      if (measurement?.sessionId === session.id) {
        savedSession = null;
        measurement = { ...measurement, sessionId: null };
        saveMeasurement();
        renderControls();
        setStatus(periodLabel());
        renderReport();
      }
      const focused = button.closest("li")?.contains(document.activeElement) || document.activeElement === document.body;
      renderSessions();
      feedback.textContent = absent ? l10n.t("Тест уже удалён.") : l10n.t("Тест удалён.");
      if (focused) {
        const items = find("session-list").children;
        const next = items[Math.min(position, items.length - 1)]?.querySelector("button");
        (next || find("session-history").querySelector("summary")).focus();
      }
    } catch (error) {
      feedback.dataset.state = "error";
      feedback.textContent = error.name === "TimeoutError" ? l10n.t("Сервер не ответил вовремя.")
        : error.name === "TypeError" ? l10n.t("Сервер недоступен.") : error.message;
    } finally {
      deletingSessions.delete(session.id);
      button.disabled = false;
      const currentButton = find("session-list").querySelector('[data-delete-session="' + session.id + '"]');
      if (currentButton) currentButton.disabled = false;
    }
  }

  function renderSessions() {
    const list = find("session-list");
    const items = sessions.map((session) => {
      const item = document.createElement("li");
      item.dataset.sessionId = session.id;
      const details = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = session.name;
      const summary = document.createElement("p");
      summary.className = "discharge-detail";
      const result = session.comparison;
      const source = result.source === "meter" ? l10n.t("По ваттметру") : energySourceLabel(session.report);
      summary.textContent = [
        formatDate(session.start),
        result.energy_wh != null ? format(result.energy_wh, "Вт·ч") + " · " + source : l10n.t("Недостаточно данных"),
        result.soc_start != null && result.soc_end != null ? format(result.soc_start, "%") + " → " + format(result.soc_end, "%") : null,
        result.ratio_percent != null ? format(result.ratio_percent, "%") + (" " + l10n.t("от эталона AC")) : null,
      ].filter(Boolean).join(" · ");
      const conditions = document.createElement("p");
      conditions.className = "discharge-detail";
      const temp = session.temperature_c ?? session.observed_temperature_c;
      const load = session.load_w ?? session.observed_mean_w;
      conditions.textContent = [Number.isFinite(temp) ? format(temp, "°C") : null,
        Number.isFinite(load) ? format(load, "Вт") : null, session.notes].filter(Boolean).join(" · ");
      conditions.hidden = !conditions.textContent;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button with-icon";
      button.append(uiIcon("folder-open"), l10n.t("Открыть"));
      button.setAttribute("aria-label", (l10n.t("Открыть тест") + " ") + session.name);
      button.addEventListener("click", () => {
        showSession(session);
        find("status").focus();
      });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "button session-delete with-icon";
      remove.append(uiIcon("trash"), l10n.t("Удалить"));
      remove.dataset.deleteSession = session.id;
      remove.setAttribute("aria-label", (l10n.t("Удалить тест") + " ") + session.name);
      remove.disabled = deletingSessions.has(session.id);
      remove.addEventListener("click", () => deleteSession(session, remove));
      const actions = document.createElement("div");
      actions.className = "session-actions";
      actions.append(button, remove);
      details.append(title, summary, conditions);
      item.append(details, actions);
      return item;
    });
    list.replaceChildren(...items);
    const feedback = find("history-feedback");
    feedback.dataset.state = "";
    feedback.textContent = sessions.length ? "" : l10n.t("Сохранённых тестов пока нет.");
  }

  async function loadSessions() {
    const revision = ++sessionListRevision;
    const selected = measurement;
    try {
      const response = await fetch("/api/discharge/sessions", { cache: "no-store", signal: AbortSignal.timeout(12_000) });
      if (!response.ok) throw new Error();
      const refreshed = (await response.json()).sessions;
      if (revision !== sessionListRevision) return;
      // Saved snapshots are immutable. Keep their DOM nodes when the list is identical.
      const changed = refreshed.length !== sessions.length || refreshed.some((session, index) => session.id !== sessions[index].id);
      if (changed || !sessions.length || find("history-feedback").dataset.state === "error") {
        const focused = document.activeElement;
        const list = find("session-list");
        const rowId = list.contains(focused) ? focused.closest("li")?.dataset.sessionId : null;
        sessions = refreshed;
        renderSessions();
        if (rowId) {
          const selector = focused.hasAttribute("data-delete-session") ? ".session-delete" : "button";
          const action = list.querySelector('[data-session-id="' + rowId + '"] ' + selector);
          (action || find("session-history").querySelector("summary")).focus({ preventScroll: true });
        }
      }
      if (measurement !== selected || !selected?.sessionId) return;
      const existing = sessions.find((session) => session.id === selected.sessionId);
      if (existing) {
        if (!savedSession) showSession(existing, viewingHistory);
      } else {
        savedSession = null;
        measurement = { ...selected, sessionId: null };
        saveMeasurement();
        renderControls();
        setStatus(periodLabel());
        refreshReport();
      }
    } catch {
      if (revision !== sessionListRevision) return;
      const feedback = find("history-feedback");
      feedback.dataset.state = "error";
      feedback.textContent = l10n.t("Не удалось загрузить историю тестов.");
    }
    if (!savedSession && measurement === selected && selected?.sessionId) refreshReport();
  }

  function prepareSubmission(current) {
    const payload = {
      start: current.start, end: current.end, name: current.name,
      notes: current.notes ?? "", comparison_confirmed: current.comparison_confirmed === true,
      meter_wh: current.meter ?? null, reference_wh: current.reference ?? null,
      temperature_c: current.temperature_c ?? null, load_w: current.load_w ?? null,
      manual_soc_start: current.manual_soc_start ?? null, manual_soc_end: current.manual_soc_end ?? null,
    };
    const signature = JSON.stringify(payload);
    if (!pendingSave) {
      try {
        pendingSave = JSON.parse(sessionStorage.getItem(pendingSaveKey));
      } catch { /* The in-memory retry still works if browser storage is unavailable. */ }
    }
    if (pendingSave?.signature !== signature || !/^[0-9a-f]{32}$/.test(pendingSave.id)) {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      const id = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
      pendingSave = { id, signature };
      try {
        sessionStorage.setItem(pendingSaveKey, JSON.stringify(pendingSave));
      } catch { /* Keep the key for retries in this tab. */ }
    }
    return { ...payload, submission_id: pendingSave.id };
  }

  find("session-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving || !canSave()) return;
    const submitted = measurement;
    const historical = viewingHistory;
    const submit = find("session-save");
    const feedback = find("save-feedback");
    submit.disabled = true;
    saving = true;
    feedback.dataset.state = "";
    feedback.textContent = l10n.t("Сохранение…");
    try {
      const response = await fetch("/api/discharge/sessions", {
        method: "POST",
        headers: writeHeaders({ "Content-Type": "application/json" }),
        signal: AbortSignal.timeout(30_000),
        body: JSON.stringify(prepareSubmission(submitted)),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(l10n.t(data.error || "Не удалось сохранить тест."));
      pendingSave = null;
      try {
        sessionStorage.removeItem(pendingSaveKey);
      } catch { /* Browser storage may be unavailable. */ }
      sessionListRevision++;
      sessions = [data.session, ...sessions.filter((session) => session.id !== data.session.id)];
      renderSessions();
      const stillOpen = measurement === submitted;
      if (stillOpen) showSession(data.session, historical);
      else if (!historical && draft === submitted) persistDraft(sessionMeasurement(data.session));
      feedback.textContent = l10n.t("Тест сохранён.");
      if (stillOpen) feedback.focus();
    } catch (error) {
      feedback.dataset.state = "error";
      feedback.textContent = error.name === "TimeoutError" ? l10n.t("Сервер не ответил вовремя.") : error.message;
    } finally {
      saving = false;
      submit.disabled = !canSave();
      renderReadiness();
    }
  });

  renderControls();
  renderReport();
  new MutationObserver(() => preserveDashboardScroll(renderReadiness))
    .observe(station, { attributes: true, attributeFilter: ["data-state"] });
  if (measurement) {
    setStatus(periodLabel() + (" " + l10n.t("· загрузка данных")));
    if (!measurement.sessionId) refreshReport();
  }
  const sessionHistory = find("session-history");
  sessionHistory.addEventListener("toggle", () => {
    if (sessionHistory.open) loadSessions();
  });
  loadSessions();
  setInterval(renderElapsed, 1000);
  setInterval(() => {
    if (running() && !document.hidden) refreshReport();
  }, 10_000);
})();
