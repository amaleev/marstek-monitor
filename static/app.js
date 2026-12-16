"use strict";

const $ = (id) => document.getElementById(id);

function writeHeaders(extra = {}) {
  const csrf = document.querySelector('meta[name="marstek-csrf"]')?.content;
  return csrf ? { ...extra, "X-Marstek-CSRF": csrf } : extra;
}
const batterySoc = "Bat.GetStatus.soc";
const energySystemSoc = "ES.GetStatus.bat_soc";
const energyRemaining = "Bat.GetStatus.bat_capacity";
const batteryPower = "Computed.battery_power";
const backupPower = "ES.GetStatus.offgrid_power";
const deviceModel = "Marstek.GetDevice.device";
const firmwareVersion = "Marstek.GetDevice.ver";
const chargeKeys = [energySystemSoc, batterySoc, "ES.GetMode.bat_soc"];
const defaultKeys = [backupPower, batteryPower, energySystemSoc];
const palette = ["#6ce7bd", "#77aeff", "#fac17a", "#dd9dff", "#ff8f9b", "#f0df73", "#67d8e6", "#a4b6cd"];
const chartTitles = {
  "%": l10n.t("Уровень заряда"),
  "Вт": l10n.t("Мощность"),
  "Вт·ч": l10n.t("Энергия и ёмкость"),
  "°C": l10n.t("Температура"),
  "В": l10n.t("Напряжение"),
  "А": l10n.t("Сила тока"),
};
const chartIcons = { "%": "battery", "Вт": "bolt", "Вт / %": "bolt", "Вт·ч": "storage", "°C": "temperature", "В": "plug", "А": "plug" };
const stationIcons = { charging: "charging", discharging: "discharging", idle: "pause", waiting: "clock", unknown: "alert" };
const linePatterns = [[], [6, 4], [2, 3]];
const numberFormat = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 2 });
const ringEnergyFormat = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 1 });
const dateFormat = new Intl.DateTimeFormat(l10n.locale, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const clockFormat = new Intl.DateTimeFormat(l10n.locale, { hour: "2-digit", minute: "2-digit" });
const fullDateFormat = new Intl.DateTimeFormat(l10n.locale, { dateStyle: "full", timeStyle: "medium" });
const calendarModes = ["day", "month", "year"];
const historyModes = [...calendarModes, "all", "rolling"];
const calendarMonthFormat = new Intl.DateTimeFormat(l10n.locale, { month: "long" });
const calendarNames = { day: [l10n.t("Предыдущий день"), l10n.t("Следующий день")], month: [l10n.t("Предыдущий месяц"), l10n.t("Следующий месяц")], year: [l10n.t("Предыдущий год"), l10n.t("Следующий год")] };
const firstCalendarYear = 1970;
let refreshTimer = null;

const saved = readSettings();
const state = {
  keys: saved.keys,
  hours: saved.hours,
  historyPeriod: saved.historyPeriod,
  historyDate: saved.historyDate,
  historyLayout: saved.historyLayout,
  showChartGaps: saved.showChartGaps,
  interval: 300,
  protocol: "udp",
  pollReady: false,
  pollDraft: false,
  pollSaving: false,
  pollRevision: 0,
  metrics: {},
  methods: {},
  forecast: null,
  forecastLimits: { reserve: 12, target: 100 },
  history: null,
  historyWindow: null,
  historyOutdated: false,
  historyStatus: "",
  historyFirst: null,
  historyBoundsLoaded: false,
  historyBoundsCheckedAt: -Infinity,
  historyClockOffset: 0,
  lastHistory: 0,
  lastHistoryKey: "",
  historySignature: "",
  historyVisible: false,
  lastChartInteraction: 0,
  touchChart: null,
  request: null,
  group: "",
  query: "",
  availableOnly: saved.availableOnly,
  collapsed: new Set(saved.collapsed),
  expandedMetricGroups: new Set(saved.expandedMetricGroups),
  historyPending: false,
  groupsSignature: "",
  pickSignature: "",
  pickerQuery: "",
  pickerGroups: [],
  searchCollapsedGroups: new Set(),
  chartCleanup: [],
  seriesSlots: new Map(),
  rows: new Map(),
};

function readSettings() {
  try {
    const stored = JSON.parse(localStorage.getItem("marstek.dashboard") || "{}");
    return {
      keys: Array.isArray(stored.keys)
        ? [...new Set(stored.keys.filter((key) => typeof key === "string"))]
        : defaultKeys.slice(),
      hours: Number.isFinite(stored.hours) && stored.hours >= 0.25 && stored.hours <= 8760 ? stored.hours : 1,
      historyPeriod: historyModes.includes(stored.historyPeriod) ? stored.historyPeriod : Object.hasOwn(stored, "hours") ? "rolling" : "day",
      historyDate: parseCalendarDate(stored.historyDate) ? stored.historyDate : null,
      historyLayout: stored.historyLayout === "separate" ? "separate" : "combined",
      showChartGaps: stored.showChartGaps !== false,
      availableOnly: stored.availableOnly === true,
      collapsed: Array.isArray(stored.collapsed) ? stored.collapsed.filter((key) => typeof key === "string") : [],
      expandedMetricGroups: Array.isArray(stored.expandedMetricGroups)
        ? stored.expandedMetricGroups.filter((name) => typeof name === "string")
        : [],
    };
  } catch {
    return { keys: defaultKeys.slice(), hours: 1, historyPeriod: "day", historyDate: null, historyLayout: "combined", showChartGaps: true, availableOnly: false, collapsed: [], expandedMetricGroups: [] };
  }
}

function saveSettings() {
  try {
    localStorage.setItem("marstek.dashboard", JSON.stringify({
      keys: state.keys,
      hours: state.hours,
      historyPeriod: state.historyPeriod,
      historyDate: state.historyDate,
      historyLayout: state.historyLayout,
      showChartGaps: state.showChartGaps,
      availableOnly: state.availableOnly,
      collapsed: [...state.collapsed],
      expandedMetricGroups: [...state.expandedMetricGroups],
    }));
  } catch {
    // Display still works when browser storage is unavailable.
  }
}

function element(tag, className = "", content = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== "") node.textContent = content;
  return node;
}

function preserveDashboardScroll(update) {
  // Anchor the visible content when a live render changes the height above it.
  const scrollY = window.scrollY;
  if (scrollY <= 0) return update();
  const headerBottom = document.querySelector(".topbar").getBoundingClientRect().bottom;
  const y = Math.min(window.innerHeight - 1, Math.max(0, headerBottom + 12));
  const hit = document.elementFromPoint(window.innerWidth / 2, y);
  let chart = hit?.closest(".chart");
  const history = hit?.closest("#history-content");
  if (!chart && history) {
    chart = [...history.querySelectorAll(".chart")].find((item) => {
      const rect = item.getBoundingClientRect();
      return rect.bottom > y && rect.top < window.innerHeight;
    });
  }
  const chartBodyId = chart?.querySelector(".chart-body")?.id;
  const chartPart = hit?.closest(".chart-plot, .state-scroll");
  const anchor = chartPart || chart || hit?.closest("main *");
  const top = anchor?.getBoundingClientRect().top;

  update();

  let currentAnchor = anchor;
  if (!anchor?.isConnected) {
    const updatedBody = chartBodyId && document.getElementById(chartBodyId);
    currentAnchor = chartPart ? updatedBody?.querySelector(chartPart.matches(".chart-plot") ? ".chart-plot" : ".state-scroll")
      : updatedBody?.closest(".chart");
  }
  const delta = currentAnchor ? currentAnchor.getBoundingClientRect().top - top : scrollY - window.scrollY;
  if (Math.abs(delta) > 1) window.scrollBy(0, delta);
}

function setIcon(use, name) {
  const reference = "/icons.svg#" + name;
  if (use.getAttribute("href") !== reference) use.setAttribute("href", reference);
}

function uiIcon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  icon.classList.add("ui-icon");
  icon.setAttribute("aria-hidden", "true");
  setIcon(use, name);
  icon.append(use);
  return icon;
}

function renderFold(button, body, collapsed) {
  const section = l10n.t(button.dataset.foldLabel);
  const label = collapsed ? l10n.t("Развернуть {section}", { section }) : l10n.t("Свернуть {section}", { section });
  body.hidden = collapsed;
  button.setAttribute("aria-expanded", String(!collapsed));
  button.setAttribute("aria-label", label);
  button.title = label;
}

function rememberFold(key, collapsed) {
  if (collapsed) state.collapsed.add(key);
  else state.collapsed.delete(key);
  saveSettings();
}

function activateFoldFromHeader(header, button) {
  header.addEventListener("click", (event) => {
    if (event.target.closest("button, a, input, select, textarea, label, summary")) return;
    button.focus({ preventScroll: true });
    button.click();
  });
}

function setupPanelFolds() {
  const buttons = new Map();
  for (const button of document.querySelectorAll("[data-panel-toggle]")) {
    const id = button.dataset.panelToggle;
    const panel = $(id);
    const body = $(button.getAttribute("aria-controls"));
    const key = "panel:" + id;
    const apply = (collapsed) => {
      panel.dataset.collapsed = String(collapsed);
      renderFold(button, body, collapsed);
    };
    apply(state.collapsed.has(key));
    const toggle = (collapsed) => {
      if (collapsed === body.hidden) return;
      apply(collapsed);
      rememberFold(key, collapsed);
      if (id !== "history") return;
      if (collapsed) {
        state.request?.abort();
        state.request = null;
        state.lastHistory = 0;
        state.touchChart = null;
        $("history-content").setAttribute("aria-busy", "false");
      } else {
        const force = state.historyPending;
        state.historyPending = false;
        refreshHistory(force);
      }
    };
    button.addEventListener("click", () => toggle(!body.hidden));
    for (const header of panel.querySelectorAll('[data-panel-header="' + id + '"]')) {
      activateFoldFromHeader(header, button);
    }
    buttons.set(id, toggle);
  }
  return buttons;
}

function setupSectionNavigation(folds) {
  const nav = document.querySelector(".nav");
  const sections = [...nav.querySelectorAll("a")].map(link => ({ link, panel: $(link.hash.slice(1)) }));
  const header = document.querySelector(".topbar");
  const pollSettings = $("poll-settings");
  const outageSettings = $("outage-settings");
  const parameterSettings = [pollSettings, outageSettings];
  const mobile = matchMedia("(max-width: 720px), (pointer: coarse) and (orientation: landscape) and (max-height: 500px)");
  const storageKey = "marstek.mobile-navigation";
  const positions = {};
  const desktopScrollRestoration = history.scrollRestoration;
  const navigationType = performance.getEntriesByType("navigation")[0]?.type;
  let lastSection = null;
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    lastSection = sections.find(({ panel }) => panel.id === saved?.active) ?? null;
    for (const [id, top] of Object.entries(saved?.positions ?? {})) {
      const knownView = sections.some(({ panel }) => panel.id === id) || /^suite:[a-z]{1,12}$/.test(id);
      if (knownView && Number.isSafeInteger(top) && top >= 0) positions[id] = top;
    }
  } catch {
    // Navigation still remembers positions while this page is open.
  }
  let mobileSection = null;
  let diagnosticTab = null;
  let useInitialDiagnosticPosition = true;
  let restoreTop = null;
  let pageShown = document.readyState === "complete";
  let scrollTimer = 0;
  let frame = 0;

  function markCurrent(section) {
    for (const { link } of sections) {
      if (link === section.link) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  }

  function saveMobileView() {
    try {
      localStorage.setItem(storageKey, JSON.stringify({ active: lastSection.panel.id, positions }));
    } catch {
      // Browser storage can be disabled.
    }
  }

  function scrollPositionKey() {
    const id = mobileSection?.panel.id;
    if (id === "suite") return diagnosticTab ? "suite:" + diagnosticTab : null;
    return id;
  }

  function rememberScroll() {
    clearTimeout(scrollTimer);
    scrollTimer = 0;
    const id = scrollPositionKey();
    if (!id || restoreTop !== null) return;
    const top = Math.max(0, Math.round(scrollY));
    if (top === positions[id]) return;
    positions[id] = top;
    saveMobileView();
  }

  function restoreScroll(waitForContent = false) {
    if (restoreTop === null) return;
    const page = document.scrollingElement;
    // Graphs and diagnostic readings may fill in after the initial layout.
    if (waitForContent && restoreTop > page.scrollHeight - page.clientHeight + 1) return;
    window.scrollTo({ top: restoreTop, behavior: "instant" });
    if (pageShown && Math.abs(scrollY - restoreTop) <= 1) restoreTop = null;
  }

  function showMobileSection(section, useSavedPosition = true) {
    if (mobileSection === section) return;
    rememberScroll();
    mobileSection = section;
    lastSection = section;
    for (const item of sections) item.panel.hidden = item !== section;
    for (const settings of parameterSettings) settings.hidden = section.panel.id !== "telemetry";
    markCurrent(section);
    if (section.panel.id === "suite") useInitialDiagnosticPosition = useSavedPosition;
    restoreTop = useSavedPosition ? (positions[scrollPositionKey()] ?? 0) : 0;
    restoreScroll();
    saveMobileView();
  }

  function openLocation(directLink = false, reloaded = false) {
    const target = $(location.hash.slice(1));
    if (target === outageSettings) outageSettings.open = true;
    if (!mobile.matches) {
      if (target?.id === "outage") folds.get("overview")?.(false);
      if (target?.id === "telemetry") pollSettings.scrollIntoView({ block: "start", behavior: "instant" });
      if (target === outageSettings) outageSettings.scrollIntoView({ block: "start", behavior: "instant" });
      return schedule();
    }
    const panel = parameterSettings.includes(target) ? $("telemetry") : target?.closest("[data-dashboard-panel]");
    const section = sections.find(item => item.panel === panel);
    if (!section) {
      if (!location.hash || !mobileSection) showMobileSection(sections[0]);
      return;
    }
    showMobileSection(section, !directLink);
    if (target !== panel) {
      folds.get(panel.id)?.(false);
      const details = target.closest("details");
      if (details) details.open = true;
      if (reloaded && Object.hasOwn(positions, scrollPositionKey())) return;
      restoreTop = null;
      target.scrollIntoView({ block: "start", behavior: "instant" });
    }
  }

  function updateViewport(initial = false) {
    if (mobile.matches) {
      history.scrollRestoration = "manual";
      const directLink = initial && Boolean(location.hash) && navigationType === "navigate";
      if (!location.hash && lastSection) history.replaceState(history.state, "", lastSection.link.hash);
      openLocation(directLink, initial && navigationType === "reload");
      return;
    }
    if (mobileSection) {
      const { panel } = mobileSection;
      rememberScroll();
      const previousTop = panel.getBoundingClientRect().top;
      mobileSection = null;
      restoreTop = null;
      for (const item of sections) item.panel.hidden = false;
      for (const settings of parameterSettings) settings.hidden = false;
      history.scrollRestoration = desktopScrollRestoration;
      window.scrollBy({ top: panel.getBoundingClientRect().top - previousTop, behavior: "instant" });
    }
    if (initial && location.hash === "#outage") return openLocation(true);
    if (initial && location.hash === "#outage-settings") outageSettings.open = true;
    schedule();
  }

  for (const link of document.querySelectorAll(".nav a, .brand, .overview-measure")) {
    link.addEventListener("click", (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const id = link.hash.slice(1);
      if (!mobile.matches) {
        folds.get(id)?.(false);
        if (id === "telemetry") {
          event.preventDefault();
          if (location.hash !== link.hash) history.pushState(null, "", link.hash);
          openLocation();
        }
        return;
      }
      event.preventDefault();
      const section = sections.find(item => item.panel.id === id);
      if (mobileSection === section) return;
      if (link.classList.contains("overview-measure")) folds.get(id)?.(false);
      if (location.hash !== link.hash) history.pushState(null, "", link.hash);
      showMobileSection(section);
      section.panel.focus({ preventScroll: true });
    });
  }
  $("outage-settings-link").addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const destination = event.currentTarget.hash;
    if (location.hash !== destination) history.pushState(null, "", destination);
    openLocation(true);
    outageSettings.querySelector("summary").focus({ preventScroll: true });
  });

  function update() {
    frame = 0;
    if (mobile.matches) return;
    const readingLine = header.getBoundingClientRect().bottom + 32;
    let current = sections[0];
    for (const item of sections) {
      const start = item.panel.id === "telemetry" ? pollSettings : item.panel;
      if (start.getBoundingClientRect().top <= readingLine) current = item;
    }
    if (scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 2) {
      const target = sections.find(item => item.link.hash === location.hash && item.panel.getBoundingClientRect().top >= readingLine);
      current = target || sections[sections.length - 1];
    }
    markCurrent(current);
  }
  function schedule() {
    if (!frame) frame = requestAnimationFrame(update);
  }
  function updateLayout() {
    if (mobileSection) restoreScroll(true);
    else schedule();
  }
  function letUserScroll() { restoreTop = null; }
  window.addEventListener("scroll", () => {
    if (!mobileSection) return schedule();
    if (restoreTop === null && !scrollTimer) scrollTimer = setTimeout(rememberScroll, 150);
  }, { passive: true });
  window.addEventListener("wheel", letUserScroll, { passive: true });
  window.addEventListener("touchmove", letUserScroll, { passive: true });
  window.addEventListener("pageshow", () => {
    // The browser can still apply the URL fragment as it presents the page.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      pageShown = true;
      updateLayout();
    }));
  });
  window.addEventListener("pagehide", rememberScroll);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) rememberScroll();
  });
  window.addEventListener("hashchange", () => openLocation());
  window.addEventListener("resize", updateLayout);
  mobile.addEventListener("change", () => updateViewport());
  const observer = new ResizeObserver(updateLayout);
  observer.observe(header);
  for (const settings of parameterSettings) observer.observe(settings);
  for (const { panel } of sections) observer.observe(panel);
  updateViewport(true);

  return function renderDiagnosticTab(tab, render, legacyTab = tab) {
    if (diagnosticTab === tab) return render();
    const firstTab = diagnosticTab === null;
    const diagnosticsOpen = mobileSection?.panel.id === "suite";
    if (diagnosticsOpen) rememberScroll();
    diagnosticTab = tab;
    const id = "suite:" + tab;
    // Older versions saved one position for all of Diagnostics.
    if (firstTab && positions.suite !== undefined) {
      positions["suite:" + legacyTab] ??= positions.suite;
      delete positions.suite;
    }
    render();
    if (diagnosticsOpen) {
      restoreTop = !firstTab || useInitialDiagnosticPosition ? (positions[id] ?? 0) : 0;
      restoreScroll();
      saveMobileView();
    }
  };
}

function formatTime(timestamp, format = dateFormat) {
  return Number.isFinite(timestamp) ? format.format(new Date(timestamp * 1000)) : "—";
}

function timeElement(timestamp) {
  const time = element("time", "", formatTime(timestamp));
  if (Number.isFinite(timestamp)) {
    time.dateTime = new Date(timestamp * 1000).toISOString();
    time.title = formatTime(timestamp, fullDateFormat);
  }
  return time;
}

function numeric(value) {
  if (typeof value === "string" && /^[-+]?(?:\d+(?:\.\d+)?|\.\d+)$/.test(value.trim())) value = Number(value);
  return Number.isFinite(value) ? value : null;
}

function metricValue(value, metric = {}, key = "") {
  if (value === undefined || value === null) return "—";
  if (typeof value === "boolean") return value ? l10n.t("Да") : l10n.t("Нет");
  if (typeof value === "object") return JSON.stringify(value);
  const number = metric.kind === "text" ? null : numeric(value);
  const reading = number !== null ? numberFormat.format(number)
    : /_details$/.test(key) ? String(value).split("; ").map((item) => l10n.t(item)).join("; ")
    : /(?:mode|state|status)$/.test(key) ? l10n.t(String(value)) : String(value);
  return reading + (metric.unit ? " " + l10n.t(metric.unit) : "");
}

function metricLabel(key) {
  return l10n.t(state.metrics[key]?.label || {
    [backupPower]: l10n.t("Нагрузка BACKUP"),
    [batteryPower]: l10n.t("Мощность батареи по балансу"),
  }[key] || key);
}

function formatInterval(seconds) {
  return seconds >= 60 && seconds % 60 === 0
    ? l10n.t("{count} мин", { count: numberFormat.format(seconds / 60) })
    : l10n.t("{count} с", { count: numberFormat.format(seconds) });
}

function renderPollSettings() {
  const interval = $("poll-interval");
  const seconds = interval.valueAsNumber;
  const modbus = state.protocol === "modbus";
  $("poll-source").textContent = modbus ? "Marstek Modbus TCP" : "Marstek Local API";
  $("poll-fields").disabled = !state.pollReady || state.pollSaving;
  if (state.pollReady) {
    $("poll-saved").textContent = formatInterval(state.interval);
    const source = modbus ? "Modbus TCP" : "ES.GetStatus";
    $("poll-rate").textContent = l10n.t("Интервал {source} · {interval}", { source, interval: formatInterval(state.interval) });
  }
  for (const button of $("poll-presets").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", Number(button.dataset.interval) === seconds);
  }

  const version = numeric(state.metrics[firmwareVersion]?.value);
  const warning = $("poll-warning");
  if (!modbus && version === 148) {
    warning.textContent = l10n.t("При частом опросе на прошивке 148 наблюдались сбои Local API. Для этой версии выбран интервал по умолчанию 5 минут.");
  } else if (seconds === 1 || state.interval === 1) {
    warning.textContent = l10n.t("Опрос каждую секунду может приводить к тайм-аутам. При сбоях увеличь интервал.");
  } else {
    warning.textContent = "";
  }
  warning.hidden = !warning.textContent;
}

function setPollInterval(seconds) {
  if (!Number.isFinite(seconds) || seconds < 1 || seconds > 86400) return;
  state.interval = seconds;
  state.pollReady = true;
  if (!state.pollDraft) $("poll-interval").value = seconds;
}

function pollFeedback(text, status = "") {
  const feedback = $("poll-feedback");
  feedback.dataset.state = status;
  feedback.textContent = text;
}

async function savePollInterval(event) {
  event.preventDefault();
  if (state.pollSaving || !state.pollReady || !event.currentTarget.reportValidity()) return;
  const value = $("poll-interval").valueAsNumber;
  state.pollSaving = true;
  state.pollRevision += 1;
  pollFeedback(l10n.t("Сохраняем…"));
  renderPollSettings();
  try {
    const response = await fetch("/api/settings", {
      method: "PUT",
      headers: writeHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ interval: value }),
      signal: AbortSignal.timeout(8000),
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !Number.isFinite(result.interval) || result.interval < 1 || result.interval > 86400) {
      throw new Error(result.error ? l10n.t(result.error) : l10n.t("Не удалось сохранить интервал."));
    }
    state.pollDraft = false;
    setPollInterval(result.interval);
    pollFeedback(l10n.t("Интервал сохранён"), "ok");
    if (refreshTimer !== null) {
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refreshLoop, 0);
    }
  } catch (error) {
    pollFeedback(error.name === "TimeoutError" ? l10n.t("Сервер не ответил вовремя.") : error.message, "error");
  } finally {
    state.pollSaving = false;
    state.pollRevision += 1;
    renderPollSettings();
  }
}

function setConnection(status, text) {
  $("connection").dataset.state = status;
  setIcon($("connection-icon"), status === "error" ? "wifi-off" : "wifi");
  const label = $("connection-label");
  if (label.textContent !== text) label.textContent = text;
}

function metricMethod(key) {
  return key.startsWith("Computed.") ? "Computed" : key.split(".").slice(0, 2).join(".");
}

function isOld(key) {
  const metric = state.metrics[key];
  const method = state.methods[metricMethod(key)];
  return metric?.timestamp != null && method?.state === "error" && method.timestamp >= metric.timestamp;
}

function overviewMetric(key, now, offline, parse = numeric) {
  const metric = state.metrics[key];
  const value = parse(metric?.value);
  const timestamp = Number.isFinite(metric?.timestamp) ? metric.timestamp : null;
  const maxAge = Math.max({ "Bat.GetStatus": 60, "ES.GetMode": 90, "Modbus.GetWorkMode": 60 }[metricMethod(key)] || 0,
    state.interval * 2 + 20);
  return { value, timestamp, stale: value !== null && (offline || timestamp === null || isOld(key) || now - timestamp > maxAge) };
}

function renderReading(id, noteId, metric, unit, divisor = 1, caption = "") {
  const reading = $(id);
  const { value, stale, timestamp, approximate } = metric;
  const label = value === null ? "—" : typeof value === "string" ? value
    : (approximate ? "≈ " : "") + numberFormat.format(value / divisor);
  const suffix = value === null ? "" : l10n.t(unit);
  if (reading.textContent !== label + suffix) {
    reading.replaceChildren(document.createTextNode(label));
    if (suffix) reading.append(element("small", "", suffix));
  }
  reading.dataset.state = stale ? "stale" : "";
  const note = $(noteId);
  note.replaceChildren();
  if (stale && timestamp !== null) {
    note.append((l10n.t("Последний замер") + " "), timeElement(timestamp));
  } else {
    note.textContent = stale ? l10n.t("Данные устарели") : value === null ? l10n.t("Нет данных") : caption;
  }
  note.hidden = !note.textContent;
}

function operatingMode(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const labels = { auto: l10n.t("Авто"), manual: l10n.t("Ручной"), anti_feed: l10n.t("Без экспорта"), ai: "AI", passive: l10n.t("Пассивный"), ups: l10n.t("ИБП") };
  const mode = value.trim();
  return Object.hasOwn(labels, mode.toLowerCase()) ? labels[mode.toLowerCase()] : l10n.t(mode);
}

function setOverviewReadingLabel(id, value) {
  const label = $(id).parentElement.querySelector("dt > span:first-child");
  if (label.textContent !== value) label.textContent = value;
}

function formatForecastDuration(hours) {
  const total = Math.round(hours * 60);
  if (total < 1) return l10n.t("< 1 мин");
  const fullHours = Math.floor(total / 60);
  const minutes = total % 60;
  return "≈ " + [
    fullHours && l10n.t("{count} ч", { count: numberFormat.format(fullHours) }),
    minutes && l10n.t("{count} мин", { count: numberFormat.format(minutes) }),
  ].filter(Boolean).join(" ");
}

function renderBatteryForecast(offline = false) {
  const { forecast, forecastLimits } = state;
  const current = forecast?.reserve_percent === forecastLimits.reserve && forecast.target_percent === forecastLimits.target;
  let status = offline ? "unavailable" : current ? forecast.state : "waiting";
  if (status === "discharging" && $("station-summary").dataset.state === "idle") status = "idle";
  const reserve = numberFormat.format(forecastLimits.reserve) + " %";
  const target = numberFormat.format(forecastLimits.target) + " %";
  let label = l10n.t("Прогноз работы");
  let reading = "—";
  let note = l10n.t("Ждём данные");
  if (status === "discharging" || status === "reserve_reached") {
    label = l10n.t("До резерва");
    if (status === "discharging" && Number.isFinite(forecast.hours_to_floor)) {
      reading = formatForecastDuration(forecast.hours_to_floor);
      note = l10n.t("Порог {reserve} · при текущей нагрузке", { reserve });
    } else {
      note = l10n.t("Порог {reserve} достигнут", { reserve });
    }
  } else if (status === "charging" || status === "target_reached") {
    label = l10n.t("До цели заряда");
    if (status === "charging" && Number.isFinite(forecast.hours_to_target)) {
      reading = formatForecastDuration(forecast.hours_to_target);
      note = l10n.t("Цель {target} · при текущей мощности", { target });
    } else {
      note = l10n.t("Цель {target} достигнута", { target });
    }
  } else if (status === "idle") {
    note = l10n.t("Ожидает нагрузку");
  } else if (status === "unavailable") {
    note = l10n.t("Нет свежих данных");
  }

  const card = $("overview-forecast");
  if (card.dataset.state !== status) card.dataset.state = status;
  for (const [id, text] of [["overview-forecast-label", label], ["overview-forecast-value", reading],
      ["overview-forecast-note", note]]) {
    const element = $(id);
    if (element.textContent !== text) element.textContent = text;
  }
}

function renderOverview(data, offline = false) {
  const now = data.server_time ?? Date.now() / 1000;
  const health = [state.methods["Bat.GetStatus"], state.methods["ES.GetStatus"]];
  const healthy = health.some((method) => method?.state === "ok" && now - method.timestamp <= state.interval * 2 + 20);
  const waiting = health.every((method) => method == null || method.state === "waiting");
  const power = overviewMetric(batteryPower, now, offline);
  const system = overviewMetric(energySystemSoc, now, offline);
  const battery = overviewMetric(batterySoc, now, offline);
  const chooseBattery = system.value === null || (battery.value !== null && (
    (battery.stale === system.stale && battery.timestamp > system.timestamp) || (!battery.stale && system.stale)
  ));
  const soc = chooseBattery ? battery : system;
  const powerAvailable = power.value !== null && !power.stale;
  const socAvailable = soc.value !== null && !soc.stale;
  if (offline) setConnection("error", l10n.t("Сервер недоступен"));
  else if (powerAvailable && socAvailable) setConnection("ok", l10n.t("На связи"));
  else if (healthy) setConnection("partial", l10n.t("Часть данных недоступна"));
  else if (waiting) setConnection("waiting", l10n.t("Подключение"));
  else setConnection("error", l10n.t("Нет ответа"));

  $("device-name").textContent = state.metrics[deviceModel]?.value || "Marstek";
  let status = "waiting";
  let label = l10n.t("Ждём данные");
  if (offline || power.stale || (!waiting && power.value === null)) {
    status = "unknown";
    label = l10n.t("Нет свежих данных");
  } else if (power.value !== null) {
    status = power.value > 0 ? "charging" : power.value < 0 ? "discharging" : "idle";
    label = { charging: l10n.t("Заряжается"), discharging: l10n.t("Разряжается"), idle: l10n.t("Ожидает") }[status];
  }
  const headline = $("station-state");
  if (headline.textContent !== label) headline.textContent = label;
  $("overview-compact-state").textContent = label;
  $("overview-compact-soc").textContent = socAvailable ? numberFormat.format(soc.value) + " %" : "—";
  setIcon($("station-icon"), stationIcons[status]);
  const station = $("station-summary");
  if (station.dataset.state !== status) station.dataset.state = status;
  renderBatteryForecast(offline);
  const magnitude = power.value === null ? null : Math.abs(power.value);
  renderReading("battery-power", "power-note", { ...power, value: magnitude }, "Вт", 1, l10n.t("Мощность батареи · оценка"));

  renderReading("soc", "soc-note", soc, "%");
  const level = Math.max(0, Math.min(100, soc.value ?? 0)) + "%";
  const track = $("soc-track");
  if (track.style.getPropertyValue("--soc-level") !== level) track.style.setProperty("--soc-level", level);
  const strip = $("charge-strip-fill");
  strip.style.width = level;
  strip.dataset.fresh = String(socAvailable);
  if (socAvailable && !station.classList.contains("has-charge-reading")) {
    // Commit the initial level before enabling transitions between subsequent samples.
    strip.getBoundingClientRect();
    station.classList.add("has-charge-reading");
  }
  const capacity = overviewMetric(energyRemaining, now, offline, (value) => {
    const measured = numeric(value);
    return measured !== null && measured >= 0 ? measured : null;
  });
  const ratedBattery = overviewMetric("Bat.GetStatus.rated_capacity", now, offline);
  const ratedSystem = overviewMetric("ES.GetStatus.bat_cap", now, offline);
  const rated = ratedSystem.value > 0 && !ratedSystem.stale && (!(ratedBattery.value > 0) || ratedBattery.stale)
    ? ratedSystem : ratedBattery;
  const ringEnergy = $("soc-energy");
  let energyValue = null;
  let energyHint = l10n.t("Нет свежего показания энергии");
  let approximate = false;
  if (!capacity.stale && capacity.value !== null) {
    energyValue = capacity.value;
    energyHint = l10n.t("Остаток энергии по данным станции");
  } else if (socAvailable && soc.value >= 0 && soc.value <= 100 && rated.value > 0 && !rated.stale) {
    energyValue = rated.value * soc.value / 100;
    approximate = true;
    energyHint = l10n.t("Оценка по уровню заряда и номинальной ёмкости");
  }
  const energyText = (energyValue === null ? "—" : (approximate ? "≈ " : "") + ringEnergyFormat.format(energyValue / 1000)) + (" " + l10n.t("кВт·ч"));
  if (ringEnergy.textContent !== energyText) ringEnergy.textContent = energyText;
  ringEnergy.title = energyHint;
  const capacityNote = !rated.stale && rated.value > 0 ? (l10n.t("из") + " ") + numberFormat.format(rated.value / 1000) + (" " + l10n.t("кВт·ч")) : "";
  const capacityReading = approximate ? { ...soc, value: energyValue, approximate: true } : capacity;
  renderReading("capacity", "capacity-note", capacityReading, "кВт·ч", 1000,
    approximate ? l10n.t("По заряду и номиналу") + (capacityNote ? " · " + capacityNote : "") : capacityNote);
  const backup = overviewMetric(backupPower, now, offline);
  renderReading("backup", "backup-note", backup, "Вт");
  renderReading("overview-temperature", "overview-temperature-note",
    overviewMetric("Bat.GetStatus.bat_temp", now, offline), "°C");
  const grid = overviewMetric("ES.GetStatus.ongrid_power", now, offline);
  const chargingFromGrid = status === "charging" && !grid.stale && grid.value < 0;
  const exportingToGrid = status === "discharging" && !grid.stale && grid.value > 0;
  $("grid-wire").dataset.flow = chargingFromGrid ? "left" : exportingToGrid ? "right" : "";
  $("backup-wire").dataset.flow = status === "discharging" && !backup.stale && backup.value > 0 ? "left" : "";
  const direction = grid.value < 0 ? l10n.t("Из сети") : grid.value > 0 ? l10n.t("В сеть") : l10n.t("Нет обмена");
  renderReading("overview-grid", "overview-grid-note",
    { ...grid, value: grid.value === null ? null : Math.abs(grid.value) }, "Вт", 1, direction);
  const soh = overviewMetric("Bat.GetStatus.bat_soh", now, offline, (value) => {
    const percent = numeric(value);
    return percent !== null && percent >= 0 && percent <= 100 ? percent : null;
  });
  const useCycles = state.protocol === "modbus" && (soh.value === null || soh.stale);
  const cycles = overviewMetric("Bat.GetStatus.cycle_count", now, offline, (value) =>
    Number.isInteger(value) && value >= 0 && value < 65535 ? value : null);
  setOverviewReadingLabel("overview-soh", useCycles ? l10n.t("Циклы батареи") : l10n.t("Состояние батареи (SOH)"));
  renderReading("overview-soh", "overview-soh-note", useCycles ? cycles : soh, useCycles ? "" : "%", 1,
    useCycles ? l10n.t("Счётчик BMS") : l10n.t("По данным BMS"));

  const mode = overviewMetric(state.protocol === "modbus" ? "Modbus.GetWorkMode.user_work_mode" : "ES.GetMode.mode",
    now, offline, operatingMode);
  const inverter = overviewMetric("ES.GetStatus.inverter_state", now, offline, operatingMode);
  const useInverter = state.protocol === "modbus" && (mode.value === null ||
    (mode.stale && inverter.value !== null && !inverter.stale));
  const rs485 = overviewMetric("Modbus.GetWorkMode.rs485_control", now, offline, (value) => value === true ? 1 : null);
  const rs485Active = state.protocol === "modbus" && rs485.value === 1 && !rs485.stale;
  setOverviewReadingLabel("overview-mode", useInverter && !rs485Active ? l10n.t("Состояние инвертора") : l10n.t("Режим станции"));
  const modeReading = rs485Active ? { ...rs485, value: l10n.t("Управление RS485") } : useInverter ? inverter : mode;
  renderReading("overview-mode", "overview-mode-note", modeReading, "", 1,
    !useInverter && modeReading.value === l10n.t("Ручной") ? l10n.t("Мощность и расписание") : "");
}

function calendarDateValue(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map((part) => String(part).padStart(2, "0")).join("-");
}

function parseCalendarDate(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const [year, month, day] = value.split("-").map(Number);
  if (year < firstCalendarYear) return null;
  const date = new Date(year, month - 1, day);
  return calendarDateValue(date) === value ? date : null;
}

function calendarStart(date, mode) {
  return new Date(date.getFullYear(), mode === "year" ? 0 : date.getMonth(), mode === "day" ? date.getDate() : 1);
}

function shiftCalendarPeriod(date, mode, direction) {
  return new Date(
    date.getFullYear() + (mode === "year" ? direction : 0),
    date.getMonth() + (mode === "month" ? direction : 0),
    date.getDate() + (mode === "day" ? direction : 0),
  );
}

function historyNow() {
  return new Date(Date.now() + state.historyClockOffset);
}

function selectedCalendarPeriod(now = historyNow()) {
  const today = calendarStart(now, "day");
  const earliest = state.historyFirst === null
    ? state.historyBoundsLoaded ? today : new Date(firstCalendarYear, 0, 1)
    : calendarStart(new Date(state.historyFirst * 1000), "day");
  const first = earliest > today ? today : earliest;
  const chosen = parseCalendarDate(state.historyDate);
  let date = chosen && chosen < today ? chosen : today;
  if (date < first) date = first;
  const mode = state.historyPeriod;
  const start = calendarStart(date, mode);
  const end = shiftCalendarPeriod(start, mode, 1);
  return { today, first, start, end, current: start.getTime() === calendarStart(today, mode).getTime() };
}

function renderCalendarYears(years, currentYear, firstYear) {
  if (Number(years.options[0]?.value) === currentYear && Number(years.options[years.options.length - 1]?.value) === firstYear) return;
  const options = document.createDocumentFragment();
  for (let year = currentYear; year >= firstYear; year--) {
    options.append(new Option(String(year), String(year)));
  }
  years.replaceChildren(options);
}

function renderRanges() {
  const mode = state.historyPeriod;
  for (const button of $("history-period-modes").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", button.dataset.historyPeriod === mode);
  }
  $("history-rolling").hidden = mode !== "rolling";
  for (const button of $("ranges").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", Number(button.dataset.hours) === state.hours);
  }
  if (document.activeElement !== $("period")) $("period").value = state.hours;
  const calendar = $("history-calendar");
  calendar.hidden = !calendarModes.includes(mode);
  if (calendar.hidden) return;

  const { today, first, start, current } = selectedCalendarPeriod();
  const date = $("history-date");
  date.hidden = mode !== "day";
  date.min = calendarDateValue(first);
  date.max = calendarDateValue(today);
  if (date.value !== calendarDateValue(start)) date.value = calendarDateValue(start);
  $("history-month-fields").hidden = mode !== "month";
  $("history-year").hidden = mode !== "year";
  if (mode === "month") {
    const month = $("history-month");
    if (!month.options.length) {
      for (let index = 0; index < 12; index++) {
        month.add(new Option(calendarMonthFormat.format(new Date(2000, index, 1)), String(index)));
      }
    }
    const monthYear = $("history-month-year");
    renderCalendarYears(monthYear, today.getFullYear(), first.getFullYear());
    monthYear.value = start.getFullYear();
    const firstMonth = start.getFullYear() === first.getFullYear() ? first.getMonth() : 0;
    const lastMonth = start.getFullYear() === today.getFullYear() ? today.getMonth() : 11;
    for (const option of month.options) option.disabled = Number(option.value) < firstMonth || Number(option.value) > lastMonth;
    month.value = start.getMonth();
  } else if (mode === "year") {
    const year = $("history-year");
    renderCalendarYears(year, today.getFullYear(), first.getFullYear());
    year.value = start.getFullYear();
  }
  const previous = $("history-calendar-prev");
  const next = $("history-calendar-next");
  previous.disabled = start <= calendarStart(first, mode);
  next.disabled = current;
  [previous, next].forEach((button, index) => {
    button.title = calendarNames[mode][index];
    button.setAttribute("aria-label", button.title);
  });
}

function selectCalendarDate(date) {
  const mode = state.historyPeriod;
  const { today, first } = selectedCalendarPeriod();
  if (!date || date > today || calendarStart(date, mode) < calendarStart(first, mode)) {
    renderRanges();
    return;
  }
  const start = calendarStart(date, mode);
  state.historyDate = start.getTime() === calendarStart(today, mode).getTime() ? null : calendarDateValue(start);
  const active = document.activeElement;
  settingsChanged();
  if (active === $("history-calendar-next") && active.disabled) $("history-calendar-prev").focus({ preventScroll: true });
  if (active === $("history-calendar-prev") && active.disabled) $("history-calendar-next").focus({ preventScroll: true });
}

function normalizePickerSearch(value) {
  return value.toLocaleLowerCase(l10n.locale).replaceAll("ё", "е");
}

function renderPickerGroupFold({ toggle, body }, hide) {
  body.hidden = hide;
  toggle.setAttribute("aria-expanded", String(!hide));
}

function renderPickerFoldButtons() {
  const collapse = $("metric-collapse-all");
  const expand = $("metric-expand-all");
  const focused = document.activeElement;
  collapse.disabled = state.pickerGroups.every(({ body }) => body.hidden);
  expand.disabled = state.pickerGroups.every(({ body }) => !body.hidden);
  if (focused === collapse && collapse.disabled) {
    (expand.disabled ? $("chart-metric-search") : expand).focus({ preventScroll: true });
  }
  if (focused === expand && expand.disabled) {
    (collapse.disabled ? $("chart-metric-search") : collapse).focus({ preventScroll: true });
  }
}

function setPickerGroupsCollapsed(groups, hide) {
  const searching = state.pickerQuery !== "";
  const savedGroups = searching ? state.searchCollapsedGroups : state.expandedMetricGroups;
  const rememberGroup = searching ? hide : !hide;
  for (const widget of groups) {
    if (rememberGroup) savedGroups.add(widget.name);
    else savedGroups.delete(widget.name);
    renderPickerGroupFold(widget, hide);
  }
  if (!searching) saveSettings();
  renderPickerFoldButtons();
}

function createPickerGroup(name, metrics, matches, index) {
  const group = element("fieldset", "metric-option-group");
  group.dataset.metricGroup = name;
  const header = element("div", "metric-option-group-head");
  const toggle = element("button", "metric-group-toggle");
  const count = element("span", "metric-group-count");
  const select = element("button", "metric-group-select button button-quiet");
  const body = element("div", "metric-group-options");
  const keys = metrics.map(({ key }) => key);
  const widget = { group, name, toggle, count, select, keys, body };

  toggle.type = "button";
  select.type = "button";
  toggle.append(uiIcon("chevron-down"), element("span", "metric-group-name", l10n.t(name)), count);
  body.id = "metric-group-options-" + index;
  toggle.setAttribute("aria-controls", body.id);
  const hidden = state.pickerQuery ? state.searchCollapsedGroups.has(name) : !state.expandedMetricGroups.has(name);
  renderPickerGroupFold(widget, hidden);
  toggle.addEventListener("click", () => setPickerGroupsCollapsed([widget], !body.hidden));
  select.addEventListener("click", () => {
    const selected = new Set(state.keys);
    if (!keys.every((key) => selected.has(key))) {
      addSelectedMetrics(keys);
      return;
    }
    const categoryKeys = new Set(keys);
    state.keys = state.keys.filter((key) => !categoryKeys.has(key));
    settingsChanged();
  });
  header.append(toggle, select);
  group.append(element("legend", "visually-hidden", l10n.t(name)), header, body);

  const labelCounts = new Map();
  for (const { label } of metrics) labelCounts.set(label, (labelCounts.get(label) || 0) + 1);
  for (const { key, label, unit } of matches) {
    const option = element("label", "metric-option");
    option.title = key;
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.value = key;
    option.append(checkbox, element("span", "metric-option-name", label));
    if (unit) option.append(element("small", "metric-option-unit", l10n.t(unit)));
    if (labelCounts.get(label) > 1) {
      option.append(element("small", "metric-option-source", key.slice(0, key.lastIndexOf("."))));
    }
    body.append(option);
  }
  return widget;
}

function renderPickerOptions(list, metrics, terms) {
  const active = document.activeElement;
  const focusedGroup = active.closest(".metric-option-group")?.dataset.metricGroup;
  const fragment = document.createDocumentFragment();
  const groups = new Map();
  for (const metric of metrics) {
    if (!groups.has(metric.group)) groups.set(metric.group, []);
    groups.get(metric.group).push(metric);
  }

  const widgets = [];
  let focus;
  for (const [name, entries] of groups) {
    const matches = entries.filter(({ key, label, unit }) => {
      const haystack = normalizePickerSearch([key, label, l10n.t(name), unit, l10n.t(unit)].join(" "));
      return terms.every((term) => haystack.includes(term));
    });
    if (!matches.length) continue;
    const widget = createPickerGroup(name, entries, matches, widgets.length);
    widgets.push(widget);
    fragment.append(widget.group);
    if (name === focusedGroup) {
      if (active.matches("input")) focus = [...widget.group.querySelectorAll("input")].find((option) => option.value === active.value);
      else focus = active.matches(".metric-group-select") ? widget.select : widget.toggle;
    }
  }
  if (!widgets.length) {
    fragment.append(element("p", "metric-options-empty", metrics.length ? l10n.t("Показатели не найдены.") : l10n.t("Ожидаем список показателей…")));
  }
  list.replaceChildren(fragment);
  if (focusedGroup !== undefined) (focus || $("chart-metric-search")).focus({ preventScroll: true });
  return widgets;
}

function renderPicker() {
  const search = $("chart-metric-search");
  const list = $("metric-options");
  const query = normalizePickerSearch(search.value).trim().replace(/\s+/g, " ");
  if (query !== state.pickerQuery) {
    state.pickerQuery = query;
    state.searchCollapsedGroups.clear();
    list.scrollTop = 0;
  }
  const terms = query ? query.split(" ") : [];
  const metrics = Object.entries(state.metrics).map(([key, metric]) => ({
    key, label: metricLabel(key), group: metric.group || "Прочие", unit: metric.unit || "",
  }));
  const signature = JSON.stringify([terms, metrics]);
  if (signature !== state.pickSignature) {
    state.pickSignature = signature;
    state.pickerGroups = renderPickerOptions(list, metrics, terms);
    renderPickerFoldButtons();
  }
  const selected = new Set(state.keys);
  const options = [...list.querySelectorAll("input")];
  for (const option of options) option.checked = selected.has(option.value);
  const selectAll = $("metric-select-all");
  const clear = $("metric-clear");
  const focused = document.activeElement;
  for (const { name, count, select, keys } of state.pickerGroups) {
    const total = keys.reduce((sum, key) => sum + Number(selected.has(key)), 0);
    const selectedCount = total + "/" + keys.length;
    if (count.textContent !== selectedCount) count.textContent = selectedCount;
    const allSelected = total === keys.length;
    const action = allSelected ? l10n.t("Снять выбор") : l10n.t("Выбрать все");
    if (select.textContent !== action) {
      select.textContent = action;
      const category = l10n.t(name);
      select.setAttribute("aria-label", allSelected ? l10n.t("Снять выбор в категории «{category}»", { category })
        : l10n.t("Выбрать все в категории «{category}»", { category }));
      select.title = allSelected ? l10n.t("Снять выбор со всех показателей категории") : l10n.t("Добавить все показатели категории");
    }
  }
  const selectLabel = terms.length ? l10n.t("Выбрать найденные") : l10n.t("Выбрать все");
  if (selectAll.textContent !== selectLabel) selectAll.textContent = selectLabel;
  selectAll.disabled = options.every((option) => option.checked);
  clear.disabled = !selected.size;
  if (focused === selectAll && selectAll.disabled) (clear.disabled ? search : clear).focus({ preventScroll: true });
  if (focused === clear && clear.disabled) (selectAll.disabled ? search : selectAll).focus({ preventScroll: true });
  const count = $("metric-count");
  const values = { found: numberFormat.format(options.length), selected: numberFormat.format(selected.size), total: numberFormat.format(metrics.length) };
  const message = !metrics.length ? "" : terms.length
    ? l10n.t("Найдено {found} · выбрано {selected}", values)
    : l10n.t("Выбрано {selected} из {total}", values);
  if (count.textContent !== message) count.textContent = message;
}

function seriesSlot(key) {
  const chargeIndex = chargeKeys.indexOf(key);
  if (chargeIndex !== -1) return 6 + chargeIndex * palette.length;
  if (!state.seriesSlots.has(key)) {
    const used = new Set(state.seriesSlots.values());
    let slot = 0;
    while (used.has(slot) || slot % palette.length === 6) slot += 1;
    state.seriesSlots.set(key, slot);
  }
  return state.seriesSlots.get(key);
}

function seriesToken(slot) {
  return "--series-" + (slot % palette.length + 1);
}

function seriesColor(slot) {
  return palette[slot % palette.length];
}

function seriesPattern(slot) {
  return (slot % palette.length + Math.floor(slot / palette.length)) % linePatterns.length;
}

function seriesCssColor(slot) {
  return "var(" + seriesToken(slot) + ", " + seriesColor(slot) + ")";
}

function renderChips() {
  const container = $("series-chips");
  const focused = document.activeElement?.dataset.remove;
  const scrollTop = container.scrollTop;
  container.replaceChildren();
  for (const key of state.seriesSlots.keys()) {
    if (!state.keys.includes(key)) state.seriesSlots.delete(key);
  }
  state.keys.forEach((key) => {
    const button = element("button", "chip");
    button.type = "button";
    button.dataset.remove = key;
    button.style.setProperty("--series", seriesCssColor(seriesSlot(key)));
    button.setAttribute("aria-label", l10n.t("Убрать с графика: {label}", { label: metricLabel(key) }));
    button.title = key;
    button.append(element("span", "status-dot"), document.createTextNode(metricLabel(key)), element("span", "remove", "×"));
    container.append(button);
    if (focused === key) button.focus({ preventScroll: true });
  });
  container.scrollTop = scrollTop;
}

function renderMethods() {
  const list = $("methods-list");
  const signature = JSON.stringify(state.methods);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren();
  for (const [name, result] of Object.entries(state.methods)) {
    const item = element("li");
    item.dataset.state = result.state;
    const status = result.state === "ok" ? l10n.t("Ответ получен") : result.state === "waiting" ? l10n.t("Ожидание") : l10n.t(result.error || "Нет ответа");
    item.append(element("span", "status-dot"), element("code", "", name), element("span", "", status), timeElement(result.timestamp));
    list.append(item);
  }
}

function renderGroups() {
  const names = ["", ...new Set(Object.values(state.metrics).map((metric) => metric.group || "Прочие"))];
  const signature = JSON.stringify(names);
  const list = $("metric-groups");
  if (signature !== state.groupsSignature) {
    state.groupsSignature = signature;
    list.replaceChildren();
    for (const name of names) {
      const button = element("button", "", l10n.t(name || "Все"));
      button.type = "button";
      button.dataset.group = name;
      list.append(button);
    }
  }
  for (const button of list.children) button.setAttribute("aria-pressed", button.dataset.group === state.group);
}

function newMetricRow(key) {
  const tr = element("tr");
  const label = element("span");
  const name = element("td");
  const code = element("code", "metric-key");
  for (const part of key.split(/([._])/)) {
    code.append(part);
    if (part === "." || part === "_") code.append(element("wbr"));
  }
  name.append(label, code);
  const value = element("td", "metric-value");
  const date = element("td");
  const action = element("td");
  const button = element("button", "metric-on-chart");
  button.type = "button";
  button.dataset.key = key;
  action.append(button);
  tr.append(name, value, date, action);
  return { tr, label, value, date, button, timestamp: undefined };
}

function renderMetrics() {
  renderGroups();
  const table = $("metric-table");
  const entries = Object.entries(state.metrics);
  const count = entries.filter(([, metric]) => metric.value != null).length;
  $("telemetry-summary").textContent = entries.length
    ? l10n.t("С данными {count} из {total}", { count: numberFormat.format(count), total: numberFormat.format(entries.length) })
    : l10n.t("Ожидание параметров от сервера");
  const visible = entries.filter(([key, metric]) => {
    const groupMatches = !state.group || (metric.group || "Прочие") === state.group;
    const available = !state.availableOnly || metric.value != null;
    const searchMatches = !state.query || normalizePickerSearch(key + " " + metricLabel(key)).includes(state.query);
    return groupMatches && available && searchMatches;
  });

  for (const tr of table.querySelectorAll("[data-empty]")) tr.remove();
  const visibleKeys = new Set(visible.map(([key]) => key));
  for (const [key, row] of state.rows) {
    if (!visibleKeys.has(key)) row.tr.remove();
  }
  if (!visible.length) {
    const row = element("tr");
    row.dataset.empty = "true";
    const cell = element("td", "", entries.length ? l10n.t("Нет параметров по выбранным фильтрам.") : l10n.t("Ожидание данных сервера…"));
    cell.colSpan = 4;
    row.append(cell);
    table.replaceChildren(row);
    return;
  }
  if (table.firstElementChild && !table.firstElementChild.lastElementChild?.querySelector("button")) table.replaceChildren();
  visible.forEach(([key, metric], index) => {
    if (!state.rows.has(key)) state.rows.set(key, newMetricRow(key));
    const row = state.rows.get(key);
    const label = metricLabel(key);
    const value = metricValue(metric.value, metric, key);
    if (row.label.textContent !== label) row.label.textContent = label;
    if (row.value.textContent !== value) row.value.textContent = value;
    row.value.title = isOld(key) ? l10n.t("Последнее известное значение") : "";
    if (row.timestamp !== metric.timestamp) {
      row.timestamp = metric.timestamp;
      row.date.replaceChildren(timeElement(row.timestamp));
    }
    const selected = state.keys.includes(key);
    row.button.textContent = selected ? "✓" : "+";
    const action = selected ? l10n.t("Убрать с графика: {label}", { label }) : l10n.t("Добавить на график: {label}", { label });
    row.button.setAttribute("aria-label", action);
    row.button.setAttribute("aria-pressed", selected);
    row.button.title = action;
    if (table.children[index] !== row.tr) table.insertBefore(row.tr, table.children[index] || null);
  });
}

async function refreshLatest() {
  const pollRevision = state.pollRevision;
  try {
    const params = new URLSearchParams({ forecast: "1", ...state.forecastLimits });
    const response = await fetch("/api/latest?" + params, { cache: "no-store", signal: AbortSignal.timeout(8000) });
    if (response.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!response.ok) throw new Error("HTTP " + response.status);
    const result = await response.json();
    if (Number.isFinite(result.server_time)) state.historyClockOffset = result.server_time * 1000 - Date.now();
    const oldMetrics = Object.keys(state.metrics).length;
    state.metrics = result.metrics || {};
    state.methods = result.methods || {};
    state.protocol = result.protocol ?? "udp";
    state.forecast = result.battery_forecast ?? null;
    document.dispatchEvent(new CustomEvent("marstek:latest", { detail: result }));
    if (!state.pollSaving && pollRevision === state.pollRevision) setPollInterval(result.interval);
    const validKeys = state.keys.filter((key) => Object.hasOwn(state.metrics, key));
    const changedSelection = Object.keys(state.metrics).length && validKeys.length !== state.keys.length;
    if (changedSelection) {
      state.keys = validKeys.length ? validKeys : defaultKeys.filter((key) => Object.hasOwn(state.metrics, key));
      saveSettings();
    }
    preserveDashboardScroll(() => {
      renderOverview(result);
      renderPollSettings();
      renderMetrics();
      renderMethods();
      if (changedSelection || oldMetrics !== Object.keys(state.metrics).length) {
        renderChips();
        if (!changedSelection && state.history) renderHistoryContent();
      }
      renderPicker();
    });
    if (changedSelection) refreshHistory(true);
  } catch {
    state.forecast = null;
    preserveDashboardScroll(() => renderOverview({}, true));
  }
}

function addMetric(key) {
  if (!key || state.keys.includes(key)) return;
  state.keys.push(key);
  settingsChanged();
}

function addSelectedMetrics(keys) {
  state.keys = [...new Set([...state.keys, ...keys])];
  settingsChanged();
}

function removeMetric(key) {
  state.keys = state.keys.filter((item) => key !== item);
  settingsChanged();
}

function settingsChanged() {
  saveSettings();
  renderRanges();
  renderChips();
  renderPicker();
  renderMetrics();
  refreshHistory(true);
}

function historyQueryWindow(now) {
  const mode = state.historyPeriod;
  if (mode === "rolling") {
    return { key: "rolling:" + state.hours, params: { hours: state.hours }, hours: state.hours, current: true };
  }
  if (mode === "all") {
    return { key: "all", params: { scope: "all" }, hours: Infinity, current: true };
  }
  const { start, end, current } = selectedCalendarPeriod(now);
  const params = { start: Math.max(0, start.getTime() / 1000) };
  if (!current) params.end = end.getTime() / 1000;
  return { key: mode + ":" + params.start, params, hours: { day: 24, month: 720, year: 8784 }[mode], current };
}

async function refreshHistoryBounds() {
  const now = Date.now();
  if (state.historyFirst !== null || now - state.historyBoundsCheckedAt < 60000) return;
  state.historyBoundsCheckedAt = now;
  try {
    const response = await fetch("/api/history/bounds", { cache: "no-store", signal: AbortSignal.timeout(8000) });
    if (!response.ok) return;
    const { first } = await response.json();
    if ((!Number.isFinite(first) && first !== null) || (first === null && state.historyBoundsLoaded)) return;
    const date = historyNow();
    const previous = historyQueryWindow(date).key;
    state.historyBoundsLoaded = true;
    state.historyFirst = first;
    preserveDashboardScroll(renderRanges);
    if (historyQueryWindow(date).key !== previous) refreshHistory(true);
  } catch {
    // A later refresh retries if history is unavailable or empty.
  }
}

function chartInspectionActive() {
  const active = document.activeElement;
  if (state.touchChart || active?.closest(".state-scroll")) return true;
  return Boolean(active?.matches("canvas") && active.closest(".chart-plot")?.querySelector(".chart-tooltip:not([hidden])"));
}

async function refreshHistory(force = false) {
  if ($("history-body").hidden) {
    if (force) state.historyPending = true;
    return;
  }
  const now = Date.now();
  refreshHistoryBounds();
  const date = historyNow();
  if (calendarModes.includes(state.historyPeriod) && $("history-date").max !== calendarDateValue(date)) renderRanges();
  const selection = historyQueryWindow(date);
  const newPeriod = selection.key !== state.lastHistoryKey;
  const signature = JSON.stringify(state.keys.map((key) => [key, state.metrics[key]?.timestamp ?? null]));
  const elapsed = now - state.lastHistory;
  const longRange = selection.hours > 720;
  const minimum = longRange ? 300000 : selection.hours >= 168 ? 60000 : selection.hours >= 24 ? 15000 : 4000;
  if (!force && (
    state.request || !state.keys.length ||
    (state.lastHistory > 0 && !state.historyVisible) ||
    chartInspectionActive() || now - state.lastChartInteraction < 1800 ||
    (!selection.current && !state.historyOutdated && state.historyWindow?.key === selection.key) ||
    (!newPeriod && (elapsed < minimum || (signature === state.historySignature && elapsed < Math.min(60000, state.interval * 1000))))
  )) return;
  state.request?.abort();
  state.lastHistory = now;
  state.lastHistoryKey = selection.key;
  state.historySignature = signature;
  if (!state.keys.length) {
    state.request = null;
    state.history = null;
    state.historyWindow = null;
    state.historyOutdated = false;
    state.historyStatus = "";
    renderHistory();
    $("history-content").setAttribute("aria-busy", "false");
    return;
  }
  const controller = new AbortController();
  state.request = controller;
  // Keep chart responses manageable when the whole catalog is selected. CSV uses raw data.
  const points = Math.min(600, Math.max(2, Math.floor(12000 / state.keys.length)));
  const query = new URLSearchParams({ ...selection.params, points });
  state.keys.forEach((key) => query.append("metric", key));
  const container = $("history-content");
  if (force || state.historyWindow?.key !== selection.key) {
    state.historyOutdated = true;
    $("csv").disabled = true;
    state.historyStatus = longRange ? l10n.t("Загружаем историю за большой период…") : l10n.t("Загрузка истории…");
    if (container.querySelector(".chart")) {
      preserveDashboardScroll(() => { $("history-note").textContent = state.historyStatus; });
    } else {
      renderHistory();
    }
  }
  container.setAttribute("aria-busy", "true");
  try {
    const timeout = longRange ? 90000 : selection.hours >= 168 ? 45000 : 15000;
    const response = await fetch("/api/history?" + query, { cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(timeout)]) });
    if (!response.ok) throw new Error("HTTP " + response.status);
    const history = await response.json();
    if (state.request !== controller) return;
    if (!force && !state.historyOutdated && chartInspectionActive()) return;
    state.history = history;
    state.historyWindow = selection;
    state.historyOutdated = false;
    state.historyStatus = "";
    renderHistory();
  } catch {
    if (state.request !== controller) return;
    state.historyStatus = l10n.t("История недоступна. Повторим запрос автоматически.");
    if (container.querySelector(".chart")) {
      preserveDashboardScroll(() => { $("history-note").textContent = state.historyStatus; });
    } else {
      renderHistory();
    }
  } finally {
    if (state.request === controller) {
      state.request = null;
      container.setAttribute("aria-busy", "false");
    }
  }
}

function renderHistory() {
  preserveDashboardScroll(renderHistoryContent);
}

function renderHistoryContent() {
  state.chartCleanup.forEach((cleanup) => cleanup());
  state.chartCleanup = [];
  const container = $("history-content");
  const active = document.activeElement;
  const focusedCanvasBody = active?.matches("canvas") ? active.closest(".chart-body")?.id : null;
  const focusedControl = active?.dataset;
  const focusedKind = focusedControl?.chartFold === undefined ? "chartClose" : "chartFold";
  const focusedChart = focusedControl?.[focusedKind];
  const bodyOffsets = new Map();
  for (const box of container.querySelectorAll(".state-scroll")) {
    bodyOffsets.set(box.closest(".chart-body").id, { top: box.scrollTop, left: box.scrollLeft, focused: box === active });
  }
  const content = document.createDocumentFragment();
  const series = state.keys.map((key) => ({
    key,
    metric: state.metrics[key] || { unit: chargeKeys.includes(key) ? "%" : defaultKeys.includes(key) ? "Вт" : "" },
    slot: seriesSlot(key),
    points: state.history?.series?.[key] || [],
    buckets: state.history?.buckets?.[key] || [],
    gaps: state.history?.gaps?.[key] ?? null,
    sampled: state.history?.sampled?.includes(key) ?? false,
  }));
  const hasPoints = series.some((item) => item.points.length > 0);
  $("csv").disabled = state.historyOutdated || !hasPoints;
  $("csv").title = l10n.t("Скачать исходные точки за выбранный период");
  const sampled = series.some((item) => item.sampled);
  $("history-note").textContent = state.historyStatus || (!state.keys.length
    ? l10n.t("Добавь показатель из списка или таблицы параметров.")
    : l10n.t("Выбрано {count} · местное время", { count: numberFormat.format(state.keys.length) })
      + (sampled ? (" " + l10n.t("· Обзор по выборке, все замеры в CSV")) : ""));
  const powers = series.filter((item) => item.metric.unit === "Вт" && item.metric.kind !== "text");
  const charges = series.filter((item) => item.metric.unit === "%" && chargeKeys.includes(item.key));
  const canCombine = powers.length > 0 && charges.length > 0;
  const canAddCharge = powers.length > 0 && !charges.length && chargeKeys.some((key) => Object.hasOwn(state.metrics, key));
  const layoutControl = $("history-layout");
  layoutControl.hidden = !canCombine && !canAddCharge;
  $("history-layout-add").hidden = !canAddCharge;
  for (const button of layoutControl.querySelectorAll("[data-history-layout]")) {
    button.hidden = !canCombine;
    button.setAttribute("aria-pressed", String(button.dataset.historyLayout === state.historyLayout));
  }
  if (canCombine && active === $("history-layout-add")) {
    layoutControl.querySelector('[aria-pressed="true"]').focus({ preventScroll: true });
  }
  if (!state.history || !series.length) {
    container.replaceChildren(element("p", "empty-state", state.historyStatus || (state.keys.length ? l10n.t("За выбранный период пока нет данных.") : l10n.t("Выбери параметры для графика."))));
    return;
  }

  const numericGroups = new Map();
  const categorical = [];
  for (const item of series) {
    const kind = item.metric.kind;
    if (kind === "number" || (!kind && (item.metric.unit || item.points.some(([, value]) => numeric(value) !== null)))) {
      const unit = item.metric.unit || "";
      if (!numericGroups.has(unit)) numericGroups.set(unit, []);
      numericGroups.get(unit).push(item);
    } else {
      categorical.push(item);
    }
  }
  if (canCombine && state.historyLayout === "combined") {
    createChart(content, "Вт", [...powers, ...charges.map(chargeChartSeries)], true);
    numericGroups.delete("Вт");
    const otherPercentages = numericGroups.get("%")?.filter((item) => !chargeKeys.includes(item.key));
    if (otherPercentages?.length) numericGroups.set("%", otherPercentages);
    else numericGroups.delete("%");
  }
  for (const [unit, items] of numericGroups) createChart(content, unit, items);
  for (const item of categorical) createStateHistory(content, item);
  container.replaceChildren(content);
  if (focusedCanvasBody) {
    document.getElementById(focusedCanvasBody)?.querySelector("canvas")?.focus({ preventScroll: true });
  }
  for (const [id, offset] of bodyOffsets) {
    const box = document.getElementById(id)?.querySelector(".state-scroll");
    if (!box) continue;
    box.scrollTop = offset.top;
    box.scrollLeft = offset.left;
    if (offset.focused) box.focus({ preventScroll: true });
  }
  if (focusedChart !== undefined) {
    [...container.querySelectorAll(".chart-fold, .chart-close")]
      .find((button) => button.dataset[focusedKind] === focusedChart)?.focus({ preventScroll: true });
  }
}

function chartHeader(tag, title, identity, items, body, unit = "") {
  const header = element(tag, "chart-header");
  const heading = element("div", "chart-heading");
  const name = element("h3", "", title);
  heading.append(uiIcon(chartIcons[unit] || "file-text"), name);
  if (unit) heading.append(element("span", "chart-unit", l10n.t(unit)));

  const actions = element("div", "chart-actions");
  const fold = element("button", "fold-toggle chart-fold");
  fold.type = "button";
  fold.dataset.chartFold = identity;
  fold.dataset.foldLabel = l10n.t("график «{title}»", { title });
  body.id = "chart-body-" + encodeURIComponent(identity);
  fold.setAttribute("aria-controls", body.id);
  fold.append(uiIcon("chevron-down"));
  const key = "chart:" + identity;
  renderFold(fold, body, state.collapsed.has(key));
  fold.addEventListener("click", () => {
    const collapsed = !body.hidden;
    renderFold(fold, body, collapsed);
    rememberFold(key, collapsed);
    body.dispatchEvent(new Event("marstek:chart-fold"));
  });
  activateFoldFromHeader(header, fold);

  const close = element("button", "chart-close");
  close.type = "button";
  close.dataset.chartClose = identity;
  close.setAttribute("aria-label", l10n.t("Скрыть график «{title}»", { title }));
  close.title = l10n.t("Скрыть график");
  close.append(uiIcon("close"));
  close.addEventListener("click", () => {
    const container = $("history-content");
    const position = [...container.querySelectorAll(".chart-close")].indexOf(close);
    const hidden = new Set(items.map(({ key }) => key));
    state.keys = state.keys.filter((key) => !hidden.has(key));
    saveSettings();
    renderChips();
    renderPicker();
    renderMetrics();
    renderHistory();

    const remaining = container.querySelectorAll(".chart-close");
    const next = remaining[Math.min(position, remaining.length - 1)] || $("metric-picker").querySelector("summary");
    next.focus();
    $("announcement").textContent = l10n.t("График «{title}» скрыт.", { title });
  });
  actions.append(fold, close);
  header.append(heading, actions);
  return header;
}

function createStateHistory(container, item) {
  const section = element("section", "chart state-chart");
  const content = element("div", "chart-body");
  section.append(chartHeader("header", metricLabel(item.key), "metric:" + item.key, [item], content), content);
  if (!item.points.length) {
    content.append(element("p", "", l10n.t("За выбранный период данных нет.")));
  } else {
    const box = element("div", "state-scroll");
    box.tabIndex = 0;
    box.setAttribute("aria-label", (l10n.t("История:") + " ") + metricLabel(item.key));
    const table = element("table", "state-table");
    const head = element("thead");
    const labels = element("tr");
    for (const label of [l10n.t("Время"), l10n.t("Значение")]) {
      const cell = element("th", "", label);
      cell.scope = "col";
      labels.append(cell);
    }
    head.append(labels);
    const body = element("tbody");
    const changes = item.points.filter(([, value], index) => !index || JSON.stringify(value) !== JSON.stringify(item.points[index - 1][1]));
    for (const [timestamp, value] of changes.reverse()) {
      const row = element("tr");
      const when = element("td");
      when.append(timeElement(timestamp));
      row.append(when, element("td", "", metricValue(value, item.metric, item.key)));
      body.append(row);
    }
    table.append(head, body);
    box.append(table);
    content.append(box);
  }
  container.append(section);
}

function seriesGap(points) {
  let shortest = Infinity;
  for (let index = 1; index < points.length; index++) {
    const delta = points[index][0] - points[index - 1][0];
    if (delta > 0) shortest = Math.min(shortest, delta);
  }
  return Math.max(state.interval, Number.isFinite(shortest) ? shortest : 0) * 2.75;
}

function smoothTemperature(segment, index, cadence) {
  const [timestamp, value] = segment[index];
  if (index === 0 || index === segment.length - 1) return value;
  const nearby = segment.slice(Math.max(0, index - 2), index + 3)
    .filter(([time]) => Math.abs(time - timestamp) <= cadence)
    .map(([, temperature]) => temperature);
  // Reduce one-degree sensor flicker without averaging larger temperature changes.
  if (nearby.length < 3 || Math.max(...nearby) - Math.min(...nearby) > 1) return value;
  return nearby.reduce((sum, temperature) => sum + temperature, 0) / nearby.length;
}

function smoothChartPath(coordinates) {
  const path = new Path2D();
  const [[firstX, firstY]] = coordinates;
  path.moveTo(firstX, firstY);
  const slopes = coordinates.slice(1).map(([x, y], index) => {
    const [previousX, previousY] = coordinates[index];
    return x > previousX ? (y - previousY) / (x - previousX) : 0;
  });
  const tangents = coordinates.map((_, index) => {
    if (index === 0) return slopes[0];
    if (index === slopes.length) return slopes[index - 1];
    const before = slopes[index - 1], after = slopes[index];
    if (Math.sign(before) !== Math.sign(after)) return 0;
    return Math.sign(before) * Math.min(Math.abs(before), Math.abs(after));
  });
  for (let index = 1; index < coordinates.length; index++) {
    const [x, y] = coordinates[index];
    const [previousX, previousY] = coordinates[index - 1];
    const dx = (x - previousX) / 3;
    if (dx <= 0) {
      path.lineTo(x, y);
      continue;
    }
    // Each control point stays within the measured range of its interval.
    path.bezierCurveTo(previousX + dx, previousY + dx * tangents[index - 1],
      x - dx, y - dx * tangents[index], x, y);
  }
  return path;
}

function tickStep(range) {
  const target = range / 4;
  const power = 10 ** Math.floor(Math.log10(target));
  return [1, 2, 2.5, 5, 10].find((step) => step * power >= target) * power;
}

function nearestChartPoint(points, timestamp, tolerance = .25) {
  let low = 0;
  let high = points.length;
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if (points[middle][0] < timestamp) low = middle + 1;
    else high = middle;
  }
  const before = points[low - 1];
  const after = points[low];
  const nearest = before && (!after || timestamp - before[0] < after[0] - timestamp) ? before : after;
  return nearest && Math.abs(nearest[0] - timestamp) <= tolerance ? nearest : null;
}

function chartLegend(items) {
  const legend = element("ul", "chart-legend");
  legend.setAttribute("aria-label", l10n.t("Ряды и последние значения за период"));
  items.forEach((series) => {
    const item = element("li");
    const marker = element("span", "chart-swatch");
    marker.style.setProperty("--series", seriesCssColor(series.slot));
    marker.dataset.pattern = seriesPattern(series.slot);
    marker.setAttribute("aria-hidden", "true");
    const label = element("span", "chart-series-name", metricLabel(series.key));
    if (items.length === 1) label.classList.add("visually-hidden");
    const point = series.points.findLast(([, value]) => numeric(value) !== null);
    const value = element("strong", "chart-series-value", point ? metricValue(point[1], series.metric, series.key) : l10n.t("Нет данных"));
    if (point) value.title = (l10n.t("Последнее значение ·") + " ") + formatTime(point[0], fullDateFormat);
    const missed = state.showChartGaps && !series.sampled
      ? series.buckets.reduce((sum, bucket) => sum + bucket.missed, 0)
      : 0;
    item.append(marker, label, value);
    if (missed) {
      item.append(element("span", "chart-point-loss", (l10n.t("Пропуски:") + " ") + numberFormat.format(missed)));
    }
    legend.append(item);
  });
  return legend;
}

function drawGapMarkers(context, gaps, x, edge, color) {
  // Merge marks that overlap on screen so a run of failures reads as one outage.
  const strips = [];
  for (const [from, to] of gaps) {
    const left = Math.max(edge.left, x(from) - 1);
    const right = Math.min(edge.right, x(to) + 1);
    if (right < left) continue;
    const previous = strips[ strips.length - 1 ];
    if (previous && left <= previous[1] + 1) previous[1] = Math.max(previous[1], right);
    else strips.push([left, right]);
  }
  context.fillStyle = color;
  for (const [left, right] of strips) {
    context.fillRect(left, edge.bottom + 4, Math.max(1, right - left), 3);
  }
}

function chargeChartSeries(series) {
  const chargeValue = (raw) => {
    const value = numeric(raw);
    return value !== null && value >= 0 && value <= 100 ? value : null;
  };
  return {
    ...series,
    points: series.points.map(([timestamp, value]) => [timestamp, chargeValue(value)]),
    buckets: series.buckets.map((bucket) => ({ ...bucket, min: chargeValue(bucket.min), max: chargeValue(bucket.max) })),
  };
}

function chartAxis(items, unit) {
  let min = Infinity;
  let max = -Infinity;
  for (const series of items) {
    for (const [, raw] of series.points) {
      const value = numeric(raw);
      if (value === null) continue;
      min = Math.min(min, value);
      max = Math.max(max, value);
    }
  }
  if (min === Infinity) return null;
  const clampSoc = unit === "%" && min >= 0 && max <= 100;
  if (min === max) {
    const pad = Math.max(Math.abs(min) * .07, 1);
    min -= pad;
    max += pad;
  }
  if (unit === "Вт") {
    min = Math.min(min, 0);
    max = Math.max(max, 0);
  }
  const step = tickStep(max - min);
  min = Math.floor(min / step) * step;
  max = Math.ceil(max / step) * step;
  return clampSoc ? { min: Math.max(0, min), max: Math.min(100, max), step } : { min, max, step };
}

function createChart(container, unit, items, dual = false) {
  const figure = element("figure", dual ? "chart chart-dual" : "chart");
  const body = element("div", "chart-body");
  const shownGaps = state.showChartGaps
    ? items.flatMap((series) => series.gaps || []).sort((left, right) => left[0] - right[0])
    : [];
  const smoothReadings = items.map((series) => unit === "°C"
    && series.points.length >= 3 && series.buckets.every((bucket) => bucket.valid <= 1));
  const title = dual ? l10n.t("Мощность и заряд")
    : items.length === 1 ? metricLabel(items[0].key) : chartTitles[unit] || l10n.t("Сравнение показателей");
  const unitLabel = dual ? "Вт / %" : unit;
  figure.append(chartHeader("figcaption", title, "unit:" + unitLabel, items, body, unitLabel), body);
  body.append(chartLegend(items));
  container.append(figure);

  const leftScale = chartAxis(dual ? items.filter((item) => item.metric.unit === unit) : items, unit);
  const charge = dual ? items.filter((item) => item.metric.unit === "%") : [];
  const hasChargeReadings = charge.some(({ points }) => points.some(([, value]) => value !== null));
  if (!leftScale && !hasChargeReadings) {
    body.append(element("p", "empty-state chart-empty", l10n.t("Нет числовых значений за выбранный период.")));
    return;
  }
  const rightScale = dual ? { min: 0, max: 100, step: 20 } : null;
  if (dual) {
    const axisLabels = element("div", "chart-axis-labels");
    const chargeLabel = element("span", "chart-charge-axis", l10n.t("Заряд, %"));
    chargeLabel.style.color = seriesCssColor(charge[0].slot);
    axisLabels.append(element("span", "", l10n.t("Мощность, Вт")), chargeLabel);
    body.append(axisLabels);
  }
  const plot = element("div", "chart-plot");
  const canvas = element("canvas");
  canvas.tabIndex = 0;
  const axisHint = dual ? (" " + l10n.t("Слева мощность в ваттах, справа заряд в процентах.")) : "";
  canvas.setAttribute("aria-label", title + "." + axisHint + " " + items.map((series) => metricLabel(series.key)).join(", ") + l10n.t(". Коснись графика или выбери точку стрелками."));
  const crosshair = element("div", "chart-crosshair");
  crosshair.hidden = true;
  crosshair.setAttribute("aria-hidden", "true");
  const tooltip = element("div", "chart-tooltip");
  tooltip.hidden = true;
  plot.append(canvas, crosshair, tooltip);
  body.append(plot);
  if (smoothReadings.some(Boolean)) {
    body.append(element("p", "chart-render-note", l10n.t("Мелкие перепады сглажены. В подсказке — замеры.")));
  }
  if (shownGaps.length) {
    const description = items.length > 1 ? l10n.t("Пропуски в отдельных рядах") : l10n.t("Пропуски данных");
    body.append(element("p", "chart-gap-key", description));
  }
  const times = [...new Set(items.flatMap((series) => series.points.map((point) => point[0])))].sort((a, b) => a - b);
  const history = state.history;
  const start = history.start;
  const end = Math.max(start + 1, history.end);
  const context = canvas.getContext("2d");
  if (!context) return;
  const cadences = items.map((series) => seriesGap(series.points));
  const drawOrder = items.map((series, index) => ({ series, index }));
  if (dual) drawOrder.sort((a, b) => Number(b.series.metric.unit === "%") - Number(a.series.metric.unit === "%"));
  let cursor = null;
  let layout;

  function paint() {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) return;
    const ratio = window.devicePixelRatio || 1;
    const pixelsWide = Math.round(width * ratio);
    const pixelsHigh = Math.round(height * ratio);
    if (canvas.width !== pixelsWide || canvas.height !== pixelsHigh) {
      canvas.width = pixelsWide;
      canvas.height = pixelsHigh;
    }
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, height);
    const edge = { left: width < 430 ? 45 : 58, right: width - (dual ? 40 : 13), top: 12, bottom: height - 32 };
    const x = (timestamp) => edge.left + (timestamp - start) / (end - start) * (edge.right - edge.left);
    const y = (value, scale) => edge.bottom - (value - scale.min) / (scale.max - scale.min) * (edge.bottom - edge.top);
    layout = { width, edge, x };
    const styles = getComputedStyle(document.documentElement);
    const themeColor = (property, fallback) => styles.getPropertyValue(property).trim() || fallback;
    const grid = themeColor("--chart-grid", "#233346");
    const zero = themeColor("--chart-zero", "#3b5265");

    context.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    context.fillStyle = themeColor("--chart-text", "#9aadc0");
    context.textBaseline = "middle";
    context.textAlign = "right";
    const gridScale = leftScale || rightScale;
    for (let value = gridScale.min; value <= gridScale.max + gridScale.step / 100; value += gridScale.step) {
      const row = y(value, gridScale);
      const atZero = Math.abs(value) < gridScale.step / 100;
      context.strokeStyle = atZero && leftScale ? zero : grid;
      context.beginPath();
      context.moveTo(edge.left, row);
      context.lineTo(edge.right, row);
      context.stroke();
      if (leftScale) context.fillText(numberFormat.format(atZero ? 0 : value), edge.left - 8, row, edge.left - 10);
    }
    if (rightScale) {
      const color = themeColor(seriesToken(charge[0].slot), seriesColor(charge[0].slot));
      context.fillStyle = color;
      context.strokeStyle = color;
      context.textAlign = "left";
      for (let value = rightScale.min; value <= rightScale.max + rightScale.step / 100; value += rightScale.step) {
        const row = y(value, rightScale);
        context.beginPath();
        context.moveTo(edge.right, row);
        context.lineTo(edge.right + 4, row);
        context.stroke();
        context.fillText(numberFormat.format(value) + "%", edge.right + 7, row, 31);
      }
      context.fillStyle = themeColor("--chart-text", "#9aadc0");
    }
    const columns = width < 330 ? 2 : width < 540 ? 3 : 5;
    const span = end - start;
    const monthYear = width < 430 ? dateFormatMonthYearNarrow : dateFormatMonthYear;
    const labelFormat = span > 92 * 86400 ? monthYear : span > 28 * 3600 ? dateFormatShort : clockFormat;
    for (let index = 0; index <= columns; index++) {
      const timestamp = start + (end - start) * index / columns;
      const col = x(timestamp);
      context.strokeStyle = grid;
      context.beginPath();
      context.moveTo(col, edge.top);
      context.lineTo(col, edge.bottom);
      context.stroke();
      context.textAlign = index === 0 ? "left" : index === columns ? "right" : "center";
      context.fillText(formatTime(timestamp, labelFormat), col, height - 12);
    }
    if (shownGaps.length) drawGapMarkers(context, shownGaps, x, edge, themeColor("--chart-gap", "#ffc47d"));

    context.save();
    context.beginPath();
    context.rect(edge.left - 3, edge.top - 3, edge.right - edge.left + 6, edge.bottom - edge.top + 6);
    context.clip();
    drawOrder.forEach(({ series, index }) => {
      const scale = dual && series.metric.unit === "%" ? rightScale : leftScale;
      if (!scale) return;
      const color = themeColor(seriesToken(series.slot), seriesColor(series.slot));
      context.strokeStyle = color;
      context.fillStyle = color;
      context.lineWidth = 1.7;
      context.setLineDash(linePatterns[seriesPattern(series.slot)]);
      const segments = [];
      let segment = [];
      let previous = null;
      let gapIndex = 0;
      for (const [timestamp, raw] of series.points) {
        const value = numeric(raw);
        let broken = false;
        if (previous !== null) {
          if (series.gaps) {
            while (series.gaps[gapIndex]?.[1] <= previous) gapIndex += 1;
            broken = series.gaps[gapIndex]?.[0] < timestamp;
          } else {
            broken = timestamp - previous > cadences[index];
          }
        }
        if (value === null || broken) {
          if (segment.length) segments.push(segment);
          segment = [];
        }
        if (value !== null) segment.push([timestamp, value]);
        previous = value === null ? null : timestamp;
      }
      if (segment.length) segments.push(segment);
      for (const points of segments) {
        const coordinates = points.map(([timestamp, value], pointIndex) => [
          x(timestamp),
          y(smoothReadings[index] ? smoothTemperature(points, pointIndex, cadences[index]) : value, scale),
        ]);
        if (coordinates.length === 1) {
          const [[col, row]] = coordinates;
          context.beginPath();
          context.arc(col, row, 2.7, 0, 2 * Math.PI);
          context.fill();
          continue;
        }
        const path = smoothChartPath(coordinates);
        if (dual ? series === charge[0] : index === 0) {
          const gradient = context.createLinearGradient(0, edge.top, 0, edge.bottom);
          gradient.addColorStop(0, color);
          gradient.addColorStop(1, "transparent");
          context.fillStyle = gradient;
          const baseline = y(Math.max(scale.min, Math.min(scale.max, 0)), scale);
          const area = new Path2D(path);
          area.lineTo(coordinates.at(-1)[0], baseline);
          area.lineTo(coordinates[0][0], baseline);
          area.closePath();
          context.globalAlpha = dual ? .24 : .19;
          context.fill(area);
          context.globalAlpha = 1;
          context.fillStyle = color;
        }
        context.stroke(path);
      }
    });

    context.restore();
    if (cursor !== null) positionTooltip(times[cursor]);
  }

  function positionTooltip(timestamp) {
    const target = layout.x(timestamp);
    crosshair.style.left = target + "px";
    tooltip.style.left = Math.max(0, Math.min(layout.width - tooltip.offsetWidth, target + 7)) + "px";
  }

  function selectPoint(index, announce = false) {
    cursor = index;
    if (index === null || !layout) {
      if (state.touchChart === figure) state.touchChart = null;
      crosshair.hidden = true;
      tooltip.hidden = true;
      return;
    }
    const timestamp = times[index];
    tooltip.replaceChildren(timeElement(timestamp));
    const details = [];
    for (const series of items) {
      const point = nearestChartPoint(series.points, timestamp);
      const bucket = series.buckets.find(({ start, end }) => start <= timestamp && (timestamp < end || end === history.end));
      if (point || bucket) {
        const lines = [];
        if (point) lines.push([element("span", "chart-tooltip-reading", metricValue(point[1], series.metric, series.key))]);
        if (!series.sampled && bucket && bucket.valid + bucket.missed > 1 && bucket.min !== null && bucket.max !== null && bucket.min !== bucket.max) {
          lines.push([element("span", "chart-tooltip-reading", (l10n.t("мин.") + " ") + metricValue(bucket.min, series.metric)), ", ",
            element("span", "chart-tooltip-reading", (l10n.t("макс.") + " ") + metricValue(bucket.max, series.metric))]);
        }
        if (state.showChartGaps && !series.sampled && bucket?.missed) {
          lines.push([(l10n.t("нет значений:") + " ") + numberFormat.format(bucket.missed)]);
        }
        if (!lines.length) continue;
        const row = element("p", "", metricLabel(series.key));
        for (const line of lines) row.append(" · ", ...line);
        details.push(row.textContent);
        row.style.color = seriesCssColor(series.slot);
        tooltip.append(row);
      }
    }
    crosshair.hidden = false;
    tooltip.hidden = false;
    positionTooltip(timestamp);
    if (announce) $("announcement").textContent = [formatTime(timestamp), ...details].join(". ");
  }

  function pointAt(clientX) {
    const offset = clientX - canvas.getBoundingClientRect().left;
    let left = 0;
    let right = times.length - 1;
    while (left < right) {
      const middle = Math.floor((left + right) / 2);
      if (layout.x(times[middle]) < offset) left = middle + 1;
      else right = middle;
    }
    return left > 0 && offset - layout.x(times[left - 1]) <= layout.x(times[left]) - offset ? left - 1 : left;
  }

  canvas.addEventListener("pointermove", (event) => {
    if (!layout || event.pointerType === "touch") return;
    state.lastChartInteraction = Date.now();
    const nearest = pointAt(event.clientX);
    if (nearest !== cursor) selectPoint(nearest);
  });
  canvas.addEventListener("pointerleave", (event) => {
    if (event.pointerType !== "touch" && state.touchChart !== figure) selectPoint(null);
  });
  canvas.addEventListener("pointerup", (event) => {
    if (!layout || event.pointerType !== "touch") return;
    state.lastChartInteraction = Date.now();
    state.touchChart = figure;
    selectPoint(pointAt(event.clientX), true);
  });
  const dismissTouch = (event) => {
    if (state.touchChart === figure && !plot.contains(event.target)) selectPoint(null);
  };
  document.addEventListener("pointerdown", dismissTouch);
  canvas.addEventListener("blur", () => {
    if (state.touchChart !== figure) selectPoint(null);
  });
  canvas.addEventListener("keydown", (event) => {
    if (event.key === "Escape") selectPoint(null);
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = { Home: 0, End: times.length - 1, ArrowLeft: (cursor ?? times.length) - 1, ArrowRight: (cursor ?? -1) + 1 }[event.key];
    selectPoint(Math.max(0, Math.min(times.length - 1, next)), true);
  });

  const observer = new ResizeObserver(paint);
  body.addEventListener("marstek:chart-fold", () => {
    if (body.hidden) selectPoint(null);
    else paint();
  });
  observer.observe(canvas);
  document.addEventListener("marstek:theme", paint);
  state.chartCleanup.push(() => {
    if (state.touchChart === figure) state.touchChart = null;
    observer.disconnect();
    document.removeEventListener("marstek:theme", paint);
    document.removeEventListener("pointerdown", dismissTouch);
  });
  paint();
}

const dateFormatShort = new Intl.DateTimeFormat(l10n.locale, { day: "numeric", month: "short" });
const dateFormatMonthYear = new Intl.DateTimeFormat(l10n.locale, { month: "short", year: "numeric" });
const dateFormatMonthYearNarrow = new Intl.DateTimeFormat(l10n.locale, { month: "2-digit", year: "numeric" });

function exportHistory() {
  if (!state.history || !state.historyWindow || state.historyOutdated) return;
  const { start, end } = state.history;
  const { hours } = state.historyWindow.params;
  const query = new URLSearchParams(hours === undefined ? { start, end } : { hours, end });
  state.keys.forEach((key) => query.append("metric", key));
  const anchor = element("a");
  anchor.href = "/api/history.csv?" + query;
  anchor.download = "marstek-history-raw.csv";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
}

$("history-period-modes").addEventListener("click", (event) => {
  const button = event.target.closest("[data-history-period]");
  if (!button || button.dataset.historyPeriod === state.historyPeriod) return;
  state.historyPeriod = button.dataset.historyPeriod;
  settingsChanged();
});
$("history-calendar-prev").addEventListener("click", () => {
  selectCalendarDate(shiftCalendarPeriod(selectedCalendarPeriod().start, state.historyPeriod, -1));
});
$("history-calendar-next").addEventListener("click", () => {
  selectCalendarDate(shiftCalendarPeriod(selectedCalendarPeriod().start, state.historyPeriod, 1));
});
$("history-date").addEventListener("change", (event) => selectCalendarDate(parseCalendarDate(event.target.value)));
$("history-month-fields").addEventListener("change", () => {
  const { today, first } = selectedCalendarPeriod();
  const year = Number($("history-month-year").value);
  const firstMonth = year === first.getFullYear() ? first.getMonth() : 0;
  const lastMonth = year === today.getFullYear() ? today.getMonth() : 11;
  const month = Math.max(firstMonth, Math.min(Number($("history-month").value), lastMonth));
  selectCalendarDate(new Date(year, month, 1));
});
$("history-year").addEventListener("change", (event) => selectCalendarDate(new Date(Number(event.target.value), 0, 1)));
$("ranges").addEventListener("click", (event) => {
  const button = event.target.closest("[data-hours]");
  if (!button) return;
  state.hours = Number(button.dataset.hours);
  settingsChanged();
});
$("period-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const number = $("period").valueAsNumber;
  if (number >= 0.25 && number <= 8760) {
    state.hours = number;
    settingsChanged();
  }
});
$("chart-metric-search").addEventListener("input", renderPicker);
$("metric-collapse-all").addEventListener("click", () => setPickerGroupsCollapsed(state.pickerGroups, true));
$("metric-expand-all").addEventListener("click", () => setPickerGroupsCollapsed(state.pickerGroups, false));
$("metric-options").addEventListener("change", (event) => {
  const option = event.target;
  if (option.checked) addMetric(option.value);
  else removeMetric(option.value);
});
$("metric-select-all").addEventListener("click", () => {
  addSelectedMetrics([...$("metric-options").querySelectorAll("input")].map((option) => option.value));
});
$("metric-clear").addEventListener("click", () => {
  state.keys = [];
  settingsChanged();
});
$("series-chips").addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove]");
  if (button) {
    const container = event.currentTarget;
    const index = [...container.querySelectorAll("button")].indexOf(button);
    removeMetric(button.dataset.remove);
    const remaining = container.querySelectorAll("button");
    const next = remaining[Math.min(index, remaining.length - 1)] || $("metric-picker").querySelector("summary");
    next.focus({ preventScroll: true });
  }
});
$("metric-search").addEventListener("input", (event) => {
  state.query = normalizePickerSearch(event.target.value.trim());
  renderMetrics();
});
$("available-only").checked = state.availableOnly;
$("available-only").addEventListener("change", (event) => {
  state.availableOnly = event.target.checked;
  saveSettings();
  renderMetrics();
});
$("metric-groups").addEventListener("click", (event) => {
  const button = event.target.closest("[data-group]");
  if (!button) return;
  state.group = button.dataset.group;
  renderMetrics();
});
$("metric-table").addEventListener("click", (event) => {
  const button = event.target.closest("[data-key]");
  if (!button) return;
  const key = button.dataset.key;
  if (state.keys.includes(key)) removeMetric(key);
  else addMetric(key);
});
$("csv").addEventListener("click", exportHistory);

$("history-show-gaps").checked = state.showChartGaps;
$("history-show-gaps").addEventListener("change", (event) => {
  state.showChartGaps = event.target.checked;
  saveSettings();
  renderHistory();
});

$("history-layout").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.id === "history-layout-add") {
    const key = chargeKeys.find((item) => Object.hasOwn(state.metrics, item));
    if (!key) return;
    state.historyLayout = "combined";
    addMetric(key);
  } else if (button.dataset.historyLayout && button.dataset.historyLayout !== state.historyLayout) {
    state.historyLayout = button.dataset.historyLayout;
    saveSettings();
    renderHistory();
  }
});

$("poll-form").addEventListener("submit", savePollInterval);
$("poll-interval").addEventListener("input", () => {
  state.pollDraft = true;
  pollFeedback("");
  renderPollSettings();
});
$("poll-presets").addEventListener("click", (event) => {
  const button = event.target.closest("[data-interval]");
  if (!button || state.pollSaving) return;
  const input = $("poll-interval");
  input.value = button.dataset.interval;
  input.dispatchEvent(new Event("input"));
});

async function refreshLoop() {
  refreshTimer = null;
  const started = performance.now();
  if (!document.hidden) {
    await refreshLatest();
    refreshHistory();
  }
  const delay = document.hidden ? 4000 : Math.min(4000, state.interval * 1000);
  refreshTimer = setTimeout(refreshLoop, Math.max(100, delay - (performance.now() - started)));
}

document.addEventListener("marstek:forecast-limits", ({ detail }) => {
  const { reserve, target } = detail;
  if (reserve === state.forecastLimits.reserve && target === state.forecastLimits.target) return;
  state.forecastLimits = { reserve, target };
  renderBatteryForecast();
  if (refreshTimer !== null) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refreshLoop, 0);
  }
});

const renderDiagnosticTab = setupSectionNavigation(setupPanelFolds());
renderRanges();
renderChips();
renderPicker();
if (!state.keys.length) refreshHistory(true);
const historyObserver = new IntersectionObserver(([entry]) => {
  state.historyVisible = entry.isIntersecting;
  if (state.historyVisible) refreshHistory();
});
historyObserver.observe($("history"));
refreshLoop();
