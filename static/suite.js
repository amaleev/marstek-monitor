"use strict";

(() => {
  const root = document.getElementById("suite");
  if (!root) return;
  const prefKey = "marstek.suite.preferences";
  const tabs = {
    overview: l10n.t("Сводка"),
    cells: l10n.t("Ячейки"),
    packs: l10n.t("Модули"),
    solar: l10n.t("Солнце"),
    energy: l10n.t("Энергия"),
    control: l10n.t("Управление"),
    system: l10n.t("Система"),
  };
  const palettes = {
    default: "Marstek",
    teal: l10n.t("Лагуна"),
    amber: l10n.t("Янтарь"),
    violet: l10n.t("Ирис"),
    coral: l10n.t("Коралл"),
    blue: l10n.t("Лёд"),
    green: l10n.t("Папоротник"),
  };
  const workModes = { manual: l10n.t("Ручной"), anti_feed: l10n.t("Без экспорта"), ai: l10n.t("Автоматический") };
  const M = {
    soc: ["Bat.GetStatus.soc", "ES.GetStatus.bat_soc"],
    rated: ["Bat.GetStatus.rated_capacity", "ES.GetStatus.bat_cap"],
    dc: ["ES.GetStatus.bat_power"],
    backup: ["ES.GetStatus.offgrid_power"],
    grid: ["ES.GetStatus.ongrid_power"],
    voltage: ["Modbus.GetElectrical.battery_voltage"],
    current: ["Modbus.GetElectrical.battery_current"],
    acVoltage: ["Modbus.GetElectrical.grid_voltage"],
    frequency: ["Modbus.GetElectrical.grid_frequency"],
    backupVoltage: ["Modbus.GetElectrical.backup_voltage"],
    maxTemp: ["Bat.GetStatus.bat_temp", "Modbus.GetDiagnostics.battery_max_temperature"],
    minTemp: ["Bat.GetStatus.min_cell_temperature", "Modbus.GetDiagnostics.battery_min_temperature"],
    cycles: ["Bat.GetStatus.cycle_count"],
    soh: ["Bat.GetStatus.bat_soh"],
    mode: ["ES.GetStatus.inverter_state"],
    model: ["Marstek.GetDevice.device"],
  };
  const defaults = () => ({ palette: "default", precision: 0, scale: 100, width: 100, opening: "last",
    last: "overview", reserve: 12, target: 100, hidden: [] });

  function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function choose(value, options, fallback) {
    return options.includes(value) ? value : fallback;
  }
  function bounded(value, low, high, fallback) {
    return Number.isInteger(value) && value >= low && value <= high ? value : fallback;
  }
  function normalized(raw) {
    const base = defaults();
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return base;
    const keys = Object.keys(tabs);
    const reserve = bounded(raw.reserve, 0, 99, base.reserve);
    return {
      palette: choose(raw.palette, Object.keys(palettes), base.palette),
      precision: bounded(raw.precision, 0, 1, base.precision),
      scale: bounded(raw.scale, 90, 130, base.scale),
      width: bounded(raw.width, 70, 100, base.width),
      opening: choose(raw.opening, ["last", ...keys], base.opening),
      last: choose(raw.last, keys, base.last),
      reserve,
      target: bounded(raw.target, reserve + 1, 100, base.target),
      hidden: Array.isArray(raw.hidden) ? keys.filter(key => key !== "overview" && raw.hidden.includes(key)) : [],
    };
  }
  function readPrefs() {
    try { return normalized(JSON.parse(localStorage.getItem(prefKey))); } catch { return defaults(); }
  }
  function persist() {
    try { localStorage.setItem(prefKey, JSON.stringify(prefs)); } catch { /* The current page still retains preferences. */ }
  }

  let prefs = readPrefs();
  let selected = prefs.opening === "last" ? prefs.last : prefs.opening;
  let awaitingSolar = selected === "solar" && !prefs.hidden.includes("solar");
  let latest = null;
  let summary = null;
  let energyHistory = null;
  let summarySequence = 0;
  let lastSummary = 0;
  let lastEnergySummary = 0;
  let controls = null;
  let controlBusy = false;
  let token = "";
  let visible = false;
  const body = root.querySelector("#suite-body");
  const tablist = root.querySelector("#suite-tabs");
  const panels = root.querySelector("#suite-panels");
  const settings = root.querySelector("#suite-settings");
  const source = root.querySelector("#suite-source");
  const settingsButton = root.querySelector("#suite-settings-toggle");
  const instances = {};
  const supported = key => key !== "solar" || solarMetrics().length > 0;
  const available = key => supported(key) && !prefs.hidden.includes(key);

  function metric(...keys) {
    for (const key of keys.flat()) {
      const sample = latest?.metrics?.[key];
      if (sample?.value !== null && sample?.value !== undefined) return sample.value;
    }
    return null;
  }
  function format(value, unit = "", digits = 0) {
    if (typeof value === "number" && Number.isFinite(value)) {
      const number = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: digits + prefs.precision }).format(value);
      return unit ? number + "\u00a0" + l10n.t(unit) : number;
    }
    if (typeof value === "boolean") return value ? l10n.t("Да") : l10n.t("Нет");
    return typeof value === "string" && value ? value : "—";
  }
  function kwh(value) {
    return format(Number.isFinite(value) ? value / 1000 : null, "кВт·ч", 2);
  }
  function valueFor(pair) {
    return format(metric(pair[1]), pair[2], pair[3]);
  }
  function card(label, value, note = "", cls = "") {
    const el = node("div", "suite-stat " + cls);
    el.append(node("span", "suite-label", label), node("strong", "suite-reading", value));
    if (note) el.append(node("small", "", note));
    return el;
  }
  function stats(...children) {
    const list = node("div", "suite-stats");
    list.append(...children);
    return list;
  }
  function block(title, ...children) {
    const el = node("section", "suite-block");
    el.append(node("h3", "", title), ...children);
    return el;
  }
  function rows(items) {
    const list = node("dl", "suite-data");
    for (const [title, value] of items) {
      const row = node("div", "suite-data-row");
      row.append(node("dt", "", title), node("dd", "", value));
      list.append(row);
    }
    return list;
  }
  function empty(text) {
    return node("p", "suite-empty", text);
  }
  function progress(label, value) {
    if (!Number.isFinite(value)) return empty(l10n.t("Ожидание заряда"));
    const el = node("div", "suite-progress");
    el.setAttribute("role", "meter");
    el.setAttribute("aria-label", label);
    el.setAttribute("aria-valuenow", String(value));
    el.setAttribute("aria-valuemin", "0");
    el.setAttribute("aria-valuemax", "100");
    el.style.setProperty("--suite-value", Math.min(100, Math.max(0, value)) + "%");
    el.append(node("span"));
    return el;
  }
  function newestTimestamp() {
    return latest?.metrics?.["ES.GetStatus.bat_soc"]?.timestamp || latest?.metrics?.[M.soc[0]]?.timestamp;
  }
  function overviewData() {
    const soc = metric(M.soc);
    const rated = metric(M.rated);
    const stored = Number.isFinite(soc) && Number.isFinite(rated) ? rated * soc / 100 : null;
    const reserveWh = Number.isFinite(rated) ? rated * prefs.reserve / 100 : null;
    return {
      stored_wh: stored,
      usable_wh: stored === null ? null : Math.max(0, stored - reserveWh),
      energy_to_target_wh: stored === null ? null : Math.max(0, rated * prefs.target / 100 - stored),
      ...summary,
    };
  }
  function cellData() {
    const cells = [];
    for (const [key, sample] of Object.entries(latest?.metrics || {})) {
      const match = /^Modbus\.GetCells\.(?:pack_(\d+)_)?cell_(\d+)_voltage$/.exec(key);
      if (!match || !Number.isFinite(sample?.value) || sample.value <= 0) continue;
      cells.push({ pack: Number(match[1] || 1), number: Number(match[2]), v: sample.value });
    }
    return cells.sort((left, right) => left.pack - right.pack || left.number - right.number);
  }
  function extrema(cells) {
    if (!cells.length) return {};
    const low = cells.reduce((a, b) => a.v <= b.v ? a : b);
    const high = cells.reduce((a, b) => a.v >= b.v ? a : b);
    return { low, high, diff: Math.round((high.v - low.v) * 1000) };
  }
  function solarMetrics() {
    return Object.entries(latest?.metrics || {}).filter(([key, sample]) => (
      /^Modbus\.GetSolar\./.test(key) && sample?.value !== null && sample?.value !== undefined
    ));
  }
  function timeEstimate(hours, energy, power, charging) {
    if (energy === 0) return charging ? l10n.t("Цель достигнута") : l10n.t("Достигнут резерв");
    if (!Number.isFinite(power)) return l10n.t("Нет данных о мощности");
    // The summary uses the same deadband to detect active charge/discharge.
    if (Math.abs(power) <= 10) return charging ? l10n.t("Ожидание зарядки") : l10n.t("Ожидание разрядки");
    if (charging && power < 0) return l10n.t("Батарея разряжается");
    if (!charging && power > 0) return l10n.t("Батарея заряжается");
    return Number.isFinite(hours) ? format(hours, "ч", 1) : l10n.t("Недостаточно данных");
  }
  function makeOverview() {
    const soc = metric(M.soc);
    const data = overviewData();
    const power = metric(M.dc);
    const floor = format(prefs.reserve, "%");
    const target = format(prefs.target, "%");
    const battery = node("div", "suite-battery");
    const lead = node("div", "suite-battery-lead");
    lead.append(card(l10n.t("Заряд батареи"), format(soc, "%", 1), metric(M.mode) || ""),
      card(l10n.t("Мощность батареи"), format(power, "Вт"), power > 0 ? l10n.t("Заряд") : power < 0 ? l10n.t("Разряд") : "", power < 0 ? "suite-discharge" : ""));
    battery.append(lead, progress(l10n.t("Заряд батареи"), soc), rows([
      [l10n.t("Накоплено"), kwh(data.stored_wh)],
      [(l10n.t("Доступно до") + " ") + floor, kwh(data.usable_wh)],
      [(l10n.t("Нужно для заряда до") + " ") + target, kwh(data.energy_to_target_wh)],
      [(l10n.t("Время до расчётного порога") + " ") + floor, timeEstimate(data.hours_to_floor, data.usable_wh, power, false)],
      [(l10n.t("Время до цели заряда") + " ") + target, timeEstimate(data.hours_to_target, data.energy_to_target_wh, power, true)],
      [l10n.t("Оценка ресурса по циклам"), format(data.modeled_health_percent, "%", 2)],
    ]), node("p", "suite-note", l10n.t("Время рассчитано при текущей мощности. Порог задаётся в настройках расчёта.")));
    const electrical = [
      [l10n.t("Мощность сети"), M.grid, "Вт"], [l10n.t("Нагрузка BACKUP"), M.backup, "Вт"],
      [l10n.t("Напряжение батареи"), M.voltage, "В", 2], [l10n.t("Ток батареи"), M.current, "А", 1],
      [l10n.t("Напряжение сети"), M.acVoltage, "В", 1], [l10n.t("Частота сети"), M.frequency, "Гц", 1],
      [l10n.t("Напряжение BACKUP"), M.backupVoltage, "В", 1],
    ];
    const grid = node("div", "suite-grid suite-overview");
    grid.append(block(l10n.t("Батарея"), battery), block(l10n.t("Электрические параметры"), rows(electrical.map(pair => [pair[0], valueFor(pair)]))));
    return [grid, stats(
      card(l10n.t("Заряд сегодня"), kwh(energyValue("daily_charge"))),
      card(l10n.t("Разряд сегодня"), measuredEnergy(periodDischarge(energyHistory?.daily)), l10n.t("По замерам мощности")),
      card(l10n.t("Разброс ячеек"), format(extrema(cellData()).diff, "мВ")),
      card(l10n.t("Макс. температура"), format(metric(M.maxTemp), "°C", 1)),
      card(l10n.t("Циклы BMS"), format(metric(M.cycles))),
      card(l10n.t("КПД преобразования"), format(data.conversion_efficiency_percent, "%", 1),
        Number.isFinite(data.conversion_efficiency_percent) ? l10n.t("По текущей мощности AC и DC") : l10n.t("Нужны согласованные показания AC и DC")),
    )];
  }
  function rangeBar(value, minimum, maximum) {
    const el = node("span", "suite-range-track");
    const fill = node("span");
    const width = maximum - minimum;
    fill.style.setProperty("--suite-range-start", width > 0 ? ((value - minimum) / width) * 100 + "%" : "50%");
    el.append(fill);
    return el;
  }
  function makeCells() {
    const cells = cellData();
    const global = extrema(cells);
    const packNos = [...new Set(cells.map(cell => cell.pack))];
    const groups = [];
    if (!cells.length) return [empty(l10n.t("Нет напряжений ячеек. Дождись показаний Modbus."))];
    const parent = node("div", "suite-grid suite-cell-groups");
    for (const pack of packNos) {
      const members = cells.filter(sample => sample.pack === pack);
      const group = extrema(members);
      groups.push(group);
      const list = node("ol", "suite-cells");
      const minimum = Math.floor(global.low.v * 1000) / 1000 - 0.002;
      const maximum = Math.ceil(global.high.v * 1000) / 1000 + 0.002;
      for (const cell of members) {
        const row = node("li", "suite-cell");
        row.dataset.extreme = cell.v === global.high.v ? "high" : cell.v === global.low.v ? "low" : "";
        row.append(node("span", "", (l10n.t("Ячейка") + " ") + cell.number), rangeBar(cell.v, minimum, maximum),
          node("strong", "", format(cell.v, "В", 3)));
        list.append(row);
      }
      const legend = node("p", "suite-axis");
      legend.append(node("span", "", format(minimum, "В", 3)), node("span", "", format(maximum, "В", 3)));
      parent.append(block(l10n.t("Модуль {pack} · {diff}", { pack, diff: format(group.diff, "мВ") }), legend, list));
    }
    const temperatures = [metric(M.minTemp), metric(M.maxTemp)];
    const temperatureSpread = temperatures.every(Number.isFinite) ? temperatures[1] - temperatures[0] : null;
    const average = groups.reduce((sum, group) => sum + group.diff, 0) / groups.length;
    return [stats(
      card(l10n.t("Максимум"), format(global.high.v, "В", 3), l10n.t("Модуль {pack} · ячейка {number}", { pack: global.high.pack, number: global.high.number })),
      card(l10n.t("Минимум"), format(global.low.v, "В", 3), l10n.t("Модуль {pack} · ячейка {number}", { pack: global.low.pack, number: global.low.number })),
      card(l10n.t("Общий разброс"), format(global.diff, "мВ")),
      ...(groups.length > 1 ? [card(l10n.t("Средний разброс модуля"), format(average, "мВ", 1))] : []),
      card(l10n.t("Разброс температуры"), format(temperatureSpread, "°C", 1)),
      card(l10n.t("Ячеек ответило"), format(cells.length)),
    ), parent, node("p", "suite-note",
      l10n.t("Разброс — разница между самым высоким и самым низким напряжением из одного опроса. Для сравнения в динамике смотри значения при близком заряде и токе."))];
  }
  function makePacks() {
    const cells = cellData();
    const packNos = [...new Set(cells.map(cell => cell.pack))];
    if (!packNos.length && Number.isFinite(metric(M.soc))) packNos.push(1);
    if (!packNos.length) return [empty(l10n.t("Ожидание данных батарейного модуля."))];
    const nodes = node("div", "suite-grid");
    for (const pack of packNos) {
      const cellsOfPack = cells.filter(cell => cell.pack === pack);
      const { low, high, diff } = extrema(cellsOfPack);
      const sole = packNos.length === 1;
      const prefix = `Modbus.GetPacks.pack_${pack}_`;
      const soc = sole ? metric(M.soc) : metric(prefix + "soc");
      const rated = sole ? metric(M.rated) : metric(prefix + "rated_capacity");
      nodes.append(block(sole ? l10n.t("Встроенный модуль") : (l10n.t("Модуль") + " ") + pack,
        card(l10n.t("Заряд"), format(soc, "%", 1)), progress((l10n.t("Заряд модуля") + " ") + pack, soc),
        rows([
          [l10n.t("Номинальная ёмкость"), kwh(rated)],
          [l10n.t("Накоплено · оценка"), kwh(Number.isFinite(rated) && Number.isFinite(soc) ? rated * soc / 100 : null)],
          [l10n.t("Число циклов BMS"), format(sole ? metric(M.cycles) : metric(prefix + "cycle_count"))],
          [l10n.t("Напряжения ячеек"), low ? format(low.v, "", 3) + "–" + format(high.v, "В", 3) : "—"],
          [l10n.t("Разброс ячеек"), format(diff, "мВ")],
          [l10n.t("Макс. температура"), format(sole ? metric(M.maxTemp) : metric(prefix + "max_temperature"), "°C", 1)],
          [l10n.t("Мин. температура"), format(sole ? metric(M.minTemp) : metric(prefix + "min_temperature"), "°C", 1)],
          [l10n.t("Состояние MOSFET"), format(sole ? metric("Bat.GetStatus.mos_status") : metric(prefix + "mos_status"))],
        ])));
    }
    return [stats(card(l10n.t("Модулей ответило"), format(packNos.length)), card(l10n.t("Заряд станции"), format(metric(M.soc), "%", 1)),
      card(l10n.t("Всего ячеек с данными"), format(cells.length))), nodes];
  }
  function energyValue(name) {
    return metric("Modbus.GetEnergy." + name + "_energy");
  }
  function periodDischarge({ backup_wh: backup, grid_wh: grid } = {}) {
    return Number.isFinite(backup) && Number.isFinite(grid) ? backup + grid : null;
  }
  function measuredEnergy(value) {
    if (value > 0 && value < 0.1) return "<" + format(0.1, "Вт·ч", 1);
    if (value > 0 && value < 10) return format(value, "Вт·ч", 1);
    return kwh(value);
  }
  function makeEnergy() {
    const data = overviewData();
    const el = node("div", "suite-energy-grid");
    for (const [title, period] of [[l10n.t("Сегодня"), "daily"], [l10n.t("Месяц"), "monthly"], [l10n.t("За всё время"), "total"]]) {
      const charge = energyValue(period + "_charge");
      const { backup_wh: backup, grid_wh: grid } = energyHistory?.[period] ?? {};
      const discharge = periodDischarge(energyHistory?.[period]);
      const dischargeLabel = backup > 0 && grid === 0 ? l10n.t("Разряд через BACKUP")
        : grid > 0 && backup === 0 ? l10n.t("Разряд в сеть") : l10n.t("Разряд");
      const scale = Math.max(charge ?? 0, discharge ?? 0);
      const lines = node("div", "suite-energy-bars");
      for (const [label, value, display] of [
        [l10n.t("Заряд по счётчику"), charge, kwh(charge)],
        [dischargeLabel, discharge, measuredEnergy(discharge)],
      ]) {
        const line = node("div", "suite-energy-line");
        line.append(rows([[label, display]]));
        if (Number.isFinite(value) && scale > 0) line.append(progress(label + (" " + l10n.t("относительно большей энергии")), value / scale * 100));
        lines.append(line);
      }
      if (backup > 0 && grid > 0) {
        lines.append(rows([[l10n.t("Через BACKUP"), measuredEnergy(backup)], [l10n.t("В сеть"), measuredEnergy(grid)]]));
      }
      el.append(block(title, lines));
    }
    const first = energyHistory?.first_at;
    const note = Number.isFinite(first)
      ? (l10n.t("Разряд по замерам мощности с") + " ") + new Intl.DateTimeFormat(l10n.locale, { dateStyle: "medium" }).format(first * 1000) + (" " + l10n.t("Пропуски исключены."))
      : l10n.t("Разряд рассчитывается по замерам мощности.");
    const monthlyRatio = energyHistory?.monthly_ratio_percent;
    const equivalentCycles = energyHistory?.equivalent_cycles;
    const monthlyNote = Number.isFinite(monthlyRatio) ? l10n.t("По замерам заряда от сети и энергии на выходах")
      : energyHistory?.monthly?.charge_wh === 0 ? l10n.t("В истории месяца нет заряда от сети") : l10n.t("Нет сопоставимых замеров за месяц");
    const cyclesNote = Number.isFinite(equivalentCycles) ? l10n.t("Разряд батареи / номинальная ёмкость")
      : Number.isFinite(energyHistory?.total?.battery_discharge_wh) ? l10n.t("Нужна номинальная ёмкость") : l10n.t("Нужны замеры мощности батареи");
    return [el, node("p", "suite-note", note),
      stats(card(l10n.t("Разряд / заряд за месяц"), format(monthlyRatio, "%", 1), monthlyNote),
        card(l10n.t("Эквивалентные циклы"), format(equivalentCycles, "", 2), cyclesNote),
        card(l10n.t("Циклы BMS"), format(metric(M.cycles)))),
      block(l10n.t("Энергия и ресурс"), rows([
        [l10n.t("Накоплено"), kwh(data.stored_wh)],
        [l10n.t("Номинальная ёмкость"), kwh(metric(M.rated))],
        [(l10n.t("Доступно до") + " ") + format(prefs.reserve, "%"), kwh(data.usable_wh)],
        [(l10n.t("Нужно для заряда до") + " ") + format(prefs.target, "%"), kwh(data.energy_to_target_wh)],
        [l10n.t("Осталось циклов по модели"), format(Number.isFinite(data.design_cycles) && Number.isFinite(metric(M.cycles))
          ? Math.max(0, data.design_cycles - metric(M.cycles)) : null)],
        [l10n.t("Оценка ресурса по циклам"), format(data.modeled_health_percent, "%", 2)],
      ]))];
  }
  function makeSystem() {
    const workMode = workModes[metric("Modbus.GetWorkMode.user_work_mode")];
    const rs485 = metric("Modbus.GetWorkMode.rs485_control");
    const electrical = rows([
      [l10n.t("Модель"), format(metric(M.model))],
      [l10n.t("Прошивка EMS"), format(metric("Marstek.GetDevice.ver"))],
      [l10n.t("Прошивка инвертора"), format(metric("Marstek.GetDevice.inverter_version"))],
      [l10n.t("Прошивка BMS"), format(metric("Marstek.GetDevice.bms_version"))],
      ...(workMode ? [[l10n.t("Режим станции"), workMode]] : []),
      [l10n.t("Режим инвертора"), l10n.t(format(metric(M.mode)))],
      ...(typeof rs485 === "boolean" ? [[l10n.t("Управление RS485"), format(rs485)]] : []),
      [l10n.t("Протокол"), latest?.protocol === "modbus" ? "Modbus TCP" : latest?.protocol ? "Local API" : "—"],
      [l10n.t("Интервал опроса"), format(latest?.interval, "с")],
      [l10n.t("Адрес подключения"), latest?.host && latest?.port ? latest.host + ":" + latest.port : "—"],
    ]);
    const data = overviewData();
    const soh = metric(M.soh);
    const battery = rows([
      [l10n.t("Циклы BMS"), format(metric(M.cycles))],
      [l10n.t("Расчётный ресурс по циклам"), format(data.modeled_health_percent, "%", 2)],
      [l10n.t("SOH от BMS"), Number.isFinite(soh) && soh >= 0 && soh <= 100 ? format(soh, "%", 1)
        : latest?.protocol === "modbus" ? l10n.t("Станция не передаёт SOH по Modbus") : l10n.t("Нет показаний SOH")],
      [l10n.t("Циклов в модели ресурса"), format(data.design_cycles)],
      [l10n.t("Номинальная ёмкость"), kwh(metric(M.rated))],
    ]);
    function diagnosticRows(methods, fields = null) {
      return Object.entries(latest?.metrics || {})
        .filter(([key, sample]) => {
          const [protocol, method, field] = key.split(".");
          return protocol === "Modbus" && methods.includes(method) && (fields === null || fields.includes(field))
            && sample.value !== null && sample.value !== undefined;
        })
        .map(([key, sample]) => [
          l10n.t(sample.label || key.split(".").at(-1)),
          key.endsWith("_details") && typeof sample.value === "string"
            ? sample.value.split("; ").map((item) => l10n.t(item)).join("; ")
            : typeof sample.value === "string" && /_(?:state|status)$/.test(key)
              ? l10n.t(sample.value) : format(sample.value, sample.unit, 2),
        ]);
    }
    const system = diagnosticRows(["GetSystem", "GetSettings"]);
    const faults = diagnosticRows(["GetFaults", "GetBMS"]);
    const rawFaults = ["fault_status", "fault_low", "fault_secondary"]
      .map(key => metric("Modbus.GetFaults." + key));
    const alarm = metric("Modbus.GetFaults.alarm_status");
    const alertCount = [alarm === null ? null : alarm & ~1, ...rawFaults].filter(code => Number.isFinite(code) && code !== 0).length;
    const notices = [];
    if (alertCount) notices.push(card(l10n.t("Активные коды станции"), format(alertCount), l10n.t("Расшифровка и исходные значения ниже"), "suite-alert"));
    if (metric("Modbus.GetFaults.grid_waiting") === true) {
      const voltage = metric(M.acVoltage);
      const details = [l10n.t("Разрешение на подключение к сети не получено.")];
      if (Number.isFinite(voltage)) details.push((l10n.t("На входе") + " ") + format(voltage, "В", 1) + ".");
      if (metric(M.backup) > 0) details.push(l10n.t("BACKUP питает нагрузку."));
      notices.push(card(l10n.t("Вход сети"), l10n.t("Инвертор ожидает сеть"), details.join(" ")));
    }
    const temperatures = diagnosticRows(["GetElectrical"], ["inverter_temperature_ch12", "inverter_temperature_ch5"]);
    const el = node("div", "suite-grid suite-overview");
    el.append(block(l10n.t("Станция и связь"), electrical), block(l10n.t("Батарея и ресурс"), battery));
    return [...(notices.length ? [stats(...notices)] : []), el,
      block(l10n.t("Защита, предупреждения и датчики"), faults.length || temperatures.length ? rows([...faults, ...temperatures]) : empty(l10n.t("Нет показаний регистров диагностики."))),
      ...(system.length ? [block(l10n.t("Сетевые параметры и самопроверка"), rows(system))] : [])];
  }
  function makeSolar() {
    return [block(l10n.t("Солнечные входы"), rows(solarMetrics().map(([key, sample]) => [
      l10n.t(sample.label || key.split(".").at(-1)), format(sample.value, sample.unit, 2),
    ])))];
  }
  const renders = {overview: makeOverview, cells: makeCells, packs: makePacks, energy: makeEnergy,
    system: makeSystem, solar: makeSolar};
  function paint() {
    if (selected === "control") return;
    const render = () => instances[selected].panel.replaceChildren(...renders[selected]());
    if (visible) preserveDashboardScroll(render);
    else render();
  }

  async function refreshSummary(force = false) {
    const useEnergy = selected === "energy" || selected === "overview";
    const now = Date.now();
    if (!visible || (!force && now - (useEnergy ? lastEnergySummary : lastSummary) < 10_000)) return;
    lastSummary = now;
    if (useEnergy) lastEnergySummary = now;
    const sequence = ++summarySequence;
    const params = new URLSearchParams({ reserve: prefs.reserve, target: prefs.target });
    if (useEnergy) {
      params.set("energy", "1");
      params.set("timezone", new Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
    }
    try {
      const response = await fetch("/api/suite/summary?" + params, { signal: AbortSignal.timeout(5500) });
      if (!response.ok) return;
      const data = await response.json();
      if (sequence === summarySequence) {
        summary = data;
        if (useEnergy) energyHistory = data.energy_history ?? null;
        paint();
      }
    } catch { /* Live metrics still supply the overview when this request fails. */ }
  }

  function applyPrefs() {
    root.dataset.palette = prefs.palette;
    root.style.setProperty("--suite-scale", String(prefs.scale / 100));
    root.style.setProperty("--suite-width", prefs.width + "%");
  }
  function button(label, handler, cls = "button") {
    const el = node("button", cls, label);
    el.type = "button";
    el.addEventListener("click", handler);
    return el;
  }
  function field(label, input) {
    const el = node("label", "suite-field");
    input.setAttribute("aria-label", label);
    el.append(node("span", "", label), input);
    return el;
  }
  function select(options, current) {
    const el = node("select", "suite-input");
    for (const [value, label] of Object.entries(options)) {
      const option = node("option", "", label);
      option.value = value;
      el.append(option);
    }
    el.value = String(current);
    return el;
  }
  function input(type, value, minimum, maximum) {
    const el = node("input", "suite-input");
    el.type = type;
    if (minimum !== undefined) el.min = String(minimum);
    if (maximum !== undefined) el.max = String(maximum);
    if (value !== undefined && value !== null) el.value = String(value);
    return el;
  }
  function themeChoice() {
    return document.querySelector("#theme-options [aria-pressed=true]")?.dataset.themeOption || "system";
  }
  function changeTheme(value) {
    const focused = document.activeElement;
    document.querySelector(`#theme-options [data-theme-option="${value}"]`)?.click();
    focused?.focus({ preventScroll: true });
  }
  function publishForecastLimits() {
    const { reserve, target } = prefs;
    document.dispatchEvent(new CustomEvent("marstek:forecast-limits", { detail: { reserve, target } }));
  }
  function updatePref(key, value, redraw = false) {
    const changedEstimate = key === "reserve" || key === "target";
    const focusedPalette = document.activeElement?.dataset.palette;
    prefs = normalized({ ...prefs, [key]: value });
    persist();
    applyPrefs();
    if (changedEstimate) {
      publishForecastLimits();
      summary = null;
      refreshSummary(true);
    }
    updateTabs();
    if (redraw) {
      renderSettings();
      if (Object.hasOwn(palettes, focusedPalette)) settings.querySelector(`.suite-swatch[data-palette="${focusedPalette}"]`)?.focus();
    }
  }
  function renderSettings() {
    const style = node("div", "suite-settings-grid");
    const options = node("div", "suite-swatches");
    for (const [key, label] of Object.entries(palettes)) {
      const choice = button(label, () => updatePref("palette", key, true), "suite-swatch");
      choice.dataset.palette = key;
      choice.setAttribute("aria-pressed", String(key === prefs.palette));
      options.append(choice);
    }
    const theme = select({ system: l10n.t("Как в системе"), dark: l10n.t("Тёмная"), light: l10n.t("Светлая") }, themeChoice());
    theme.addEventListener("change", () => changeTheme(theme.value));
    const precision = select({0: l10n.t("Обычная"),1: l10n.t("На один знак больше")}, prefs.precision);
    precision.addEventListener("change", () => updatePref("precision", Number(precision.value)));
    const opening = select({last:l10n.t("Последняя открытая"), ...tabs}, prefs.opening);
    for (const option of opening.options) option.disabled = option.value !== "last" && !available(option.value);
    opening.addEventListener("change", () => updatePref("opening", opening.value));
    function rangeField(key, label, min, max) {
      const range = input("range", prefs[key], min, max);
      range.step = "5";
      const output = node("span", "suite-small", prefs[key] + "%");
      const labelNode = field(label, range);
      labelNode.firstChild.append(output);
      range.addEventListener("input", () => {
        output.textContent = range.value + "%";
        updatePref(key, Number(range.value));
      });
      return labelNode;
    }
    function percent(key, label, min, max) {
      const number = input("number", prefs[key], min, max);
      number.inputMode = "numeric";
      number.addEventListener("change", () => {
        updatePref(key, number.valueAsNumber);
        number.value = prefs[key];
      });
      return field(label, number);
    }
    const switches = node("div", "suite-checkboxes");
    for (const [key, label] of Object.entries(tabs)) {
      const toggle = input("checkbox");
      toggle.checked = available(key);
      toggle.disabled = key === "overview" || !supported(key);
      toggle.addEventListener("change", () => {
        updatePref("hidden", toggle.checked ? prefs.hidden.filter(name => name !== key) : [...prefs.hidden, key]);
        if (prefs.hidden.includes(prefs.opening)) updatePref("opening", "last");
        for (const option of opening.options) option.disabled = option.value !== "last" && !available(option.value);
        opening.value = prefs.opening;
      });
      const row = node("label", "suite-checkbox");
      row.append(toggle, node("span", "", label + (!supported(key) ? (" " + l10n.t("· нет входов")) : "")));
      switches.append(row);
    }
    const actions = node("div", "suite-actions");
    const info = node("p", "suite-note");
    info.setAttribute("role", "status");
    const upload = input("file");
    upload.accept = "application/json,.json";
    upload.hidden = true;
    function replacePreferences(data, message) {
      prefs = normalized(data);
      publishForecastLimits();
      summary = null;
      selected = prefs.opening === "last" ? prefs.last : prefs.opening;
      awaitingSolar = selected === "solar" && !available("solar") && !prefs.hidden.includes("solar");
      persist();
      applyPrefs();
      updateTabs();
      renderSettings();
      refreshSummary(true);
      settings.querySelector("[role=status]").textContent = message;
    }
    upload.addEventListener("change", async () => {
      const file = upload.files[0];
      if (!file) return;
      try {
        if (file.size > 64_000) throw new Error(l10n.t("Файл слишком большой."));
        const data = JSON.parse(await file.text());
        if (data?.format !== "marstek-suite-settings" || data.version !== 1) throw new Error(l10n.t("Неподдерживаемый файл настроек."));
        if (["system","light","dark"].includes(data.theme)) changeTheme(data.theme);
        replacePreferences(data.preferences, l10n.t("Настройки загружены."));
      } catch (error) { info.textContent = error.message; }
      upload.value = "";
    });
    const download = button(l10n.t("Экспорт"), () => {
      const payload = { format: "marstek-suite-settings", version: 1, theme: themeChoice(), preferences: prefs };
      const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], {type: "application/json"}));
      const link = node("a");
      link.href = url;
      link.download = "marstek-suite-settings.json";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    actions.append(download, button(l10n.t("Импорт"), () => upload.click()), upload,
      button(l10n.t("Сбросить вид"), () => { changeTheme("system"); replacePreferences(defaults(), l10n.t("Восстановлены настройки вида.")); }));
    const appearanceFields = node("div", "suite-settings-fields");
    appearanceFields.append(field(l10n.t("Тема"), theme), field(l10n.t("Точность"), precision));
    const forecastFields = node("div", "suite-settings-fields");
    forecastFields.append(percent("reserve", l10n.t("Резерв для прогноза, %"), 0, 99),
      percent("target", l10n.t("Цель для прогноза, %"), 1, 100));
    style.append(block(l10n.t("Оформление"), options, appearanceFields,
      rangeField("scale", l10n.t("Масштаб"), 90, 130), rangeField("width", l10n.t("Ширина"), 70, 100)),
      block(l10n.t("Вкладки и прогноз"), field(l10n.t("Вкладка при открытии"), opening), switches, forecastFields,
        node("p", "suite-note", l10n.t("Резерв и цель используются в прогнозе. Настройки батареи доступны во вкладке «Управление»."))));
    const footer = node("div", "suite-settings-footer");
    footer.append(actions, info);
    settings.replaceChildren(style, footer);
  }

  const controlGroups = [
    [l10n.t("Мощность"), [
      ["set_charge_power", l10n.t("Мощность зарядки, Вт"), "number", 0, 2500],
      ["set_discharge_power", l10n.t("Мощность разрядки, Вт"), "number", 0, 2500],
    ]],
    [l10n.t("Ограничения"), [
      ["max_charge_power", l10n.t("Макс. мощность зарядки, Вт"), "number", 50, 2500],
      ["max_discharge_power", l10n.t("Макс. мощность разрядки, Вт"), "number", 50, 2500],
      ["charge_to_soc", l10n.t("Довести заряд до, %"), "number", 13, 100],
    ]],
    [l10n.t("Режим работы"), [
      ["user_work_mode", l10n.t("Режим станции"), "select", workModes],
      ["force_mode", l10n.t("Принудительный режим"), "select", {standby: l10n.t("Ожидание"), charge: l10n.t("Зарядка"), discharge: l10n.t("Разрядка")}],
      ["backup_function", l10n.t("Выход BACKUP"), "boolean"],
      ["rs485_control_mode", l10n.t("Управление по Modbus"), "boolean"],
    ]],
  ];
  const dayKeys = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
  const weekdayFormat = new Intl.DateTimeFormat(l10n.locale, { weekday: "short", timeZone: "UTC" });
  const dayLabels = Object.fromEntries(dayKeys.map((key, index) => {
    const label = weekdayFormat.format(new Date(Date.UTC(2024, 0, index + 1)));
    return [key, label[0].toLocaleUpperCase(l10n.locale) + label.slice(1)];
  }));

  async function requestControl(payload) {
    const options = { cache: "no-store", signal: AbortSignal.timeout(15_000) };
    if (payload) {
      options.method = "POST";
      options.headers = writeHeaders({ "Content-Type": "application/json", ...(token && { Authorization: "Bearer " + token }) });
      options.body = JSON.stringify(payload);
    }
    let response = await fetch("/api/suite/control", options);
    if (!payload && response.status === 503) {
      await new Promise(resolve => setTimeout(resolve, 1200));
      response = await fetch("/api/suite/control", { ...options, signal: AbortSignal.timeout(15_000) });
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error ? l10n.t(data.error) : l10n.t("Контроллер недоступен. HTTP {status}", { status: response.status }));
    return data;
  }
  const controlStatus = node("p", "suite-note");
  controlStatus.setAttribute("role", "status");
  function showControlMessage(message, state = "") {
    controlStatus.textContent = message;
    controlStatus.dataset.state = state;
  }
  async function loadControls(quiet = false) {
    if (controlBusy) return;
    controlBusy = true;
    if (!quiet) showControlMessage(l10n.t("Читаем настройки станции…"));
    renderControl();
    try {
      controls = await requestControl();
      showControlMessage("");
    } catch (error) {
      showControlMessage(error.message, "error");
    } finally {
      controlBusy = false;
      renderControl();
    }
  }
  async function applyControl(payload, submit) {
    if (controlBusy || !(token || controls?.remembered) || !controls?.enabled || controls.revision == null) return;
    controlBusy = true;
    submit.disabled = true;
    showControlMessage(l10n.t("Отправляем команду станции…"));
    try {
      const result = await requestControl({ ...payload, revision: controls.revision });
      if (result.action === "restart" && result.acknowledged === true) {
        controls = { ...controls, revision: null };
        renderControl();
        showControlMessage(l10n.t("Команда принята. Дождись станции и перечитай настройки."), "ok");
        return;
      }
      controls = await requestControl();
      renderControl();
      showControlMessage(result.notice || l10n.t("Применено. Состояние станции перечитано."), "ok");
    } catch (error) {
      showControlMessage(error.message, "error");
    } finally {
      controlBusy = false;
      submit.disabled = false;
      updateWriteState();
    }
  }
  function updateWriteState() {
    const disabled = controlBusy || !(token || controls?.remembered) || !controls?.enabled || controls?.revision == null;
    for (const element of instances.control.panel.querySelectorAll("[data-control-write]")) {
      element.disabled = disabled || element.hasAttribute("data-unavailable");
    }
  }
  function submitButton(label) {
    const el = node("button", "button", label);
    el.type = "submit";
    el.dataset.controlWrite = "";
    return el;
  }
  function controlSetting([key, label, type, minOrChoices, max]) {
    const saved = controls.settings[key];
    const form = node("form", "suite-control-row");
    const element = type === "select" ? select(minOrChoices, saved)
      : type === "boolean" ? select({true: l10n.t("Вкл."), false: l10n.t("Выкл.")}, saved)
      : input("number", saved, minOrChoices, max);
    if (key === "charge_to_soc" && !(saved >= minOrChoices && saved <= max)) element.value = "";
    if (type === "number") element.inputMode = "numeric";
    element.required = true;
    element.disabled = saved === null || saved === undefined;
    // A command register may acknowledge as zero before receiving a requested SOC.
    if (key === "charge_to_soc" && saved === 0) element.disabled = false;
    const submit = submitButton(key === "charge_to_soc" ? l10n.t("Начать") : l10n.t("Применить"));
    if (element.disabled) submit.dataset.unavailable = "";
    form.append(field(label, element), submit);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const value = type === "number" ? element.valueAsNumber : type === "boolean" ? element.value === "true" : element.value;
      const command = { setting: key, value };
      if (key === "backup_function" && value === false) {
        if (!window.confirm(l10n.t("Отключить резервный выход BACKUP? Подключённая нагрузка может потерять питание."))) return;
        command.confirm = "BACKUP";
      }
      if (key === "charge_to_soc") {
        if (!window.confirm((l10n.t("Запустить зарядку или разрядку до") + " ") + value + "%?")) return;
        command.confirm = "SOC";
      }
      if (key === "user_work_mode" && controls.settings.rs485_control_mode === true) {
        if (!window.confirm(l10n.t("Изменить режим работы станции сейчас?"))) return;
        command.confirm = "MODE";
      }
      applyControl(command, submit);
    });
    return form;
  }
  function scheduleEditor(record) {
    const form = node("form", "suite-schedule");
    const header = node("div", "suite-schedule-head");
    const toggle = input("checkbox");
    toggle.checked = Boolean(record.enabled);
    const label = node("label", "suite-checkbox");
    label.append(toggle, node("span", "", l10n.t("Включён")));
    header.append(node("h4", "", (l10n.t("Интервал") + " ") + record.slot), label);
    const start = input("time", record.start);
    const end = input("time", record.end);
    const power = input("number", record.power, -2500, 2500);
    power.inputMode = "numeric";
    start.required = end.required = power.required = true;
    const fields = node("div", "suite-schedule-fields");
    fields.append(field(l10n.t("Начало"), start), field(l10n.t("Конец"), end), field(l10n.t("Мощность, Вт"), power));
    const dayGroup = node("fieldset", "suite-days");
    dayGroup.append(node("legend", "visually-hidden", l10n.t("Дни недели")));
    const days = {};
    for (const [day, text] of Object.entries(dayLabels)) {
      const check = input("checkbox");
      const bit = 1 << dayKeys.indexOf(day);
      check.checked = Array.isArray(record.days) ? record.days.includes(day)
        : Number.isInteger(record.days) && Boolean(record.days & bit);
      const choice = node("label", "suite-checkbox");
      choice.append(check, node("span", "", text));
      days[day] = check;
      dayGroup.append(choice);
    }
    const submit = submitButton(l10n.t("Сохранить"));
    if (record.supported === false) {
      for (const element of [toggle, start, end, power, ...Object.values(days)]) element.disabled = true;
      submit.dataset.unavailable = "";
    }
    form.append(header, fields, dayGroup, submit);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const selectedDays = dayKeys.filter(day => days[day].checked);
      if (toggle.checked && (!selectedDays.length || start.value >= end.value)) {
        showControlMessage(l10n.t("Для активного интервала выбери дни и время окончания позже начала."), "error");
        return;
      }
      applyControl({schedule: {
        slot: record.slot, enabled: toggle.checked, days: selectedDays, start: start.value, end: end.value,
        power: power.valueAsNumber,
      }}, submit);
    });
    return form;
  }
  async function rememberControl(forget = false) {
    if (controlBusy || (!forget && !token)) return;
    controlBusy = true;
    updateWriteState();
    renderControl();
    try {
      const response = await fetch("/api/auth/control", {
        method: "POST",
        headers: writeHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(forget ? { forget: true } : { key: token }),
        signal: AbortSignal.timeout(8000),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(l10n.t(data.error || "Не удалось изменить доступ."));
      controls = { ...controls, remembered: data.remembered };
      token = "";
      showControlMessage(forget ? l10n.t("Доступ удалён из сессии.") : l10n.t("Управление запомнено до выхода или конца сессии."), "ok");
    } catch (error) {
      showControlMessage(error.message, "error");
    } finally {
      controlBusy = false;
      renderControl();
    }
  }

  function renderControl() {
    const panel = instances.control.panel;
    const access = node("div", "suite-control-header");
    const refresh = button(l10n.t("Перечитать"), () => loadControls());
    refresh.disabled = controlBusy;
    access.append(refresh);
    if (controls?.enabled && controls.remembered) {
      const forget = button(l10n.t("Забыть доступ"), () => rememberControl(true));
      forget.disabled = controlBusy;
      access.append(node("span", "suite-note", l10n.t("Управление запомнено")), forget);
    } else if (controls?.enabled) {
      const password = input("password", token);
      password.autocomplete = "off";
      access.append(field(l10n.t("Ключ управления"), password));
      if (typeof controls.remembered === "boolean") {
        const issue = node("a", "button suite-control-link", l10n.t("Выдать ключ в аккаунте"));
        issue.href = "/account#control";
        const remember = button(l10n.t("Запомнить в браузере"), () => rememberControl());
        remember.disabled = controlBusy || !token;
        password.addEventListener("input", () => { remember.disabled = controlBusy || !password.value; });
        access.append(remember, issue);
      }
      password.addEventListener("input", () => { token = password.value; updateWriteState(); });
    } else if (controls) {
      access.append(empty(l10n.t("Запись в станцию отключена в настройках сервера.")));
    }
    panel.replaceChildren(access, controlStatus);
    if (controls?.settings) {
      const grid = node("div", "suite-control-grid");
      for (const [title, fields] of controlGroups) grid.append(block(title, ...fields.map(controlSetting)));
      panel.append(grid);
    }
    const slots = Array.isArray(controls?.schedules) ? controls.schedules : [];
    if (slots.length) {
      const scheduleGrid = node("div", "suite-control-grid");
      scheduleGrid.append(...slots.map(scheduleEditor));
      panel.append(block(l10n.t("Расписание станции"), node("p", "suite-note",
        l10n.t("Время станции. Положительная мощность задаёт разрядку, отрицательная — зарядку. −1 Вт включает управление по счётчику CT.")), scheduleGrid));
    }
    if (controls?.enabled && controls.restart_supported !== false) {
      const restart = node("form", "suite-restart");
      restart.append(node("span", "", l10n.t("На время перезапуска питание BACKUP может прерваться.")),
        submitButton(l10n.t("Перезапустить станцию")));
      restart.addEventListener("submit", event => {
        event.preventDefault();
        if (window.confirm(l10n.t("Перезапустить станцию? Убедись, что отключение BACKUP допустимо."))) {
          applyControl({action:"restart",confirm:"RESTART"}, restart.querySelector("button"));
        }
      });
      panel.append(block(l10n.t("Станция"), restart));
    }
    updateWriteState();
  }
  function keepSelectedTabVisible() {
    if (!tablist.clientWidth || tablist.scrollWidth <= tablist.clientWidth) return;
    const strip = tablist.getBoundingClientRect();
    const tab = instances[selected].button.getBoundingClientRect();
    if (tab.left < strip.left) tablist.scrollLeft += tab.left - strip.left;
    else if (tab.right > strip.right) tablist.scrollLeft += tab.right - strip.right;
  }
  function updateTabs(render = paint) {
    if (!available(selected)) selected = "overview";
    renderDiagnosticTab(selected, () => {
      for (const [key, {button: target, panel}] of Object.entries(instances)) {
        const active = key === selected;
        target.hidden = !available(key);
        target.tabIndex = active ? 0 : -1;
        target.setAttribute("aria-selected", String(active));
        panel.hidden = !active;
      }
      render?.();
      keepSelectedTabVisible();
    }, awaitingSolar ? "solar" : selected);
  }
  function openTab(key, moveFocus = false) {
    if (!available(key)) return;
    const changed = selected !== key;
    awaitingSolar = false;
    selected = key;
    prefs.last = key;
    persist();
    updateTabs(selected === "control" ? renderControl : paint);
    if (selected === "control" && !controls) loadControls();
    if (selected === "energy" && changed) refreshSummary(true);
    if (moveFocus) instances[key].button.focus({ preventScroll: true });
  }
  for (const [key, label] of Object.entries(tabs)) {
    const target = button(label, () => openTab(key), "suite-tab");
    target.id = "suite-tab-" + key;
    target.setAttribute("role", "tab");
    target.setAttribute("aria-controls", "suite-panel-" + key);
    const panel = node("div", "suite-panel");
    panel.id = "suite-panel-" + key;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", target.id);
    panel.tabIndex = 0;
    tablist.append(target);
    panels.append(panel);
    instances[key] = {button: target, panel};
  }
  tablist.addEventListener("keydown", event => {
    const keys = Object.keys(tabs).filter(available);
    const index = keys.indexOf(selected);
    const moves = {ArrowLeft:(index+keys.length-1)%keys.length, ArrowRight:(index+1)%keys.length, Home:0, End:keys.length-1};
    if (!Object.hasOwn(moves,event.key)) return;
    event.preventDefault();
    openTab(keys[moves[event.key]], true);
  });
  settingsButton.addEventListener("click", () => {
    settings.hidden = !settings.hidden;
    settingsButton.setAttribute("aria-expanded", String(!settings.hidden));
    if (!settings.hidden) renderSettings();
  });
  root.addEventListener("keydown", event => {
    if (event.key !== "Escape" || settings.hidden || !settings.contains(document.activeElement)) return;
    settings.hidden = true;
    settingsButton.setAttribute("aria-expanded", "false");
    settingsButton.focus();
  });

  function received(data) {
    if (!data?.metrics) return;
    const wasSolar = supported("solar");
    latest = data;
    const timestamp = newestTimestamp();
    const protocol = latest.protocol === "modbus" ? "Modbus TCP" : "Local API";
    const age = (latest.server_time || Date.now() / 1000) - timestamp;
    const stale = timestamp && (latest.methods?.["ES.GetStatus"]?.state !== "ok" || age > Math.max(35, 3.8 * (latest.interval || 10)));
    source.dataset.stale = String(Boolean(stale));
    source.textContent = timestamp ? protocol + (stale ? (" " + l10n.t("· Последние данные") + " ") : " · ") + new Intl.DateTimeFormat(l10n.locale, {timeStyle:"medium"}).format(timestamp * 1000)
      : l10n.t("Ожидание показаний станции");
    const reopenSolar = awaitingSolar && available("solar");
    if (reopenSolar) {
      awaitingSolar = false;
      selected = "solar";
    }
    const tabsChanged = reopenSolar || wasSolar !== supported("solar");
    if (tabsChanged) {
      updateTabs(visible ? paint : null);
      if (!settings.hidden) renderSettings();
    }
    if (visible) {
      if (!tabsChanged) paint();
      if (selected !== "control") refreshSummary();
    }
  }
  document.addEventListener("marstek:latest", event => received(event.detail));
  async function firstRead() {
    try {
      const response = await fetch("/api/latest", { signal: AbortSignal.timeout(5500) });
      if (response.ok && !latest) received(await response.json());
    } catch { /* The main collector refresh loop will deliver the next response. */ }
  }
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    if (!visible) return;
    keepSelectedTabVisible();
    if (!latest) firstRead();
    if (selected === "control" && !controls && !controlBusy) loadControls(true);
    else {
      paint();
      refreshSummary();
    }
  }, {rootMargin:"80px"}).observe(body);
  applyPrefs();
  updateTabs();
  publishForecastLimits();
})();
