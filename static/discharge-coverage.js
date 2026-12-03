"use strict";

(() => {
  const reasons = {
    covered: l10n.t("Вошло в расчёт"),
    gap: l10n.t("Нет данных"),
    grid: l10n.t("Питание от сети"),
    pv: l10n.t("Питание от солнца"),
    grid_pv: l10n.t("Сеть и солнце"),
    edges: l10n.t("Вне замеров"),
    no_data: l10n.t("Нет замеров"),
  };
  const clock = new Intl.DateTimeFormat(l10n.locale, { dateStyle: "short", timeStyle: "medium" });
  const time = new Intl.DateTimeFormat(l10n.locale, { timeStyle: "medium" });
  const number = new Intl.NumberFormat(l10n.locale, { maximumFractionDigits: 1 });
  const anchor = document.getElementById("discharge-observed");
  if (!anchor) return;

  function element(tag, className = "", text = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  const figure = element("figure", "discharge-cover");
  figure.hidden = true;
  const title = element("figcaption", "discharge-cover-title", l10n.t("Шкала замера"));
  const timeline = element("div", "discharge-cover-timeline");
  timeline.tabIndex = 0;
  timeline.setAttribute("role", "slider");
  timeline.setAttribute("aria-label", l10n.t("Шкала замера"));
  timeline.setAttribute("aria-valuemin", "1");
  timeline.setAttribute("aria-describedby", "discharge-cover-detail");
  const detail = element("p", "discharge-cover-meta");
  detail.id = "discharge-cover-detail";
  detail.setAttribute("aria-live", "polite");
  const legend = element("ul", "discharge-cover-legend");
  const retryNote = element("p", "discharge-cover-meta", l10n.t("Замеры, полученные после повтора запроса, уже входят в результат."));
  figure.append(title, timeline, detail, legend, retryNote);
  anchor.after(figure);

  let segments = [];
  let current = -1;
  let periodStart = null;
  let rangeClock = time;

  function durationText(seconds) {
    if (seconds < 1) return l10n.t("менее 1 с");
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

  function displayReasons({ retry = 0, covered = 0, ...excluded }) {
    return { covered: covered + retry, ...excluded };
  }

  function setDetail(index) {
    if (!segments.length) return;
    const next = Math.max(0, Math.min(segments.length - 1, index));
    timeline.children[current]?.removeAttribute("data-selected");
    current = next;
    timeline.children[current]?.setAttribute("data-selected", "");
    const [start, end, values] = segments[current];
    const selected = Object.keys(reasons)
      .filter((key) => values[key] > 0)
      .map((key) => reasons[key] + " " + durationText(values[key]));
    const date = rangeClock.formatRange(new Date(start * 1000), new Date(end * 1000));
    const description = [date, ...selected].join(" · ");
    if (detail.textContent !== description) detail.textContent = description;
    timeline.setAttribute("aria-valuenow", String(current + 1));
    timeline.setAttribute("aria-valuetext", description);
  }

  function render(report) {
    const coverage = report?.coverage;
    const duration = report?.end - report?.start;
    if (!coverage || duration <= 0) {
      figure.hidden = true;
      return;
    }
    const binned = coverage.timeline.resolution === "bucket";
    rangeClock = new Date(report.start * 1000).toDateString() === new Date(report.end * 1000).toDateString()
      ? time : clock;
    const intervals = binned ? coverage.timeline.buckets : coverage.timeline.segments
      .map(([start, end, reason]) => [start, end, { [reason]: end - start }]);
    segments = intervals.map(([start, end, values]) => [start, end, displayReasons(values)]);
    figure.hidden = segments.length === 0;
    if (figure.hidden) return;
    const pieces = document.createDocumentFragment();
    for (const [index, [start, end, values]] of segments.entries()) {
      const segment = element("span", "discharge-cover-segment");
      segment.dataset.coverageIndex = index;
      segment.style.flexBasis = (100 * (end - start) / duration) + "%";
      for (const key of Object.keys(reasons)) {
        if (!(values[key] > 0)) continue;
        const fill = element("span", "discharge-cover-fill");
        fill.dataset.reason = key;
        fill.style.flexGrow = values[key] / (end - start);
        segment.append(fill);
      }
      pieces.append(segment);
    }
    timeline.replaceChildren(pieces);
    timeline.setAttribute("aria-valuemax", String(segments.length));
    setDetail(periodStart === report.start ? current : 0);
    periodStart = report.start;

    const totals = displayReasons(coverage.seconds);
    retryNote.hidden = !(coverage.seconds.retry > 0);
    legend.replaceChildren();
    for (const [key, label] of Object.entries(reasons)) {
      const seconds = totals[key];
      if (!(seconds > 0) || (key === "edges" && seconds < 1)) continue;
      const entry = element("li", "discharge-cover-entry");
      const swatch = element("span", "discharge-cover-swatch");
      swatch.dataset.reason = key;
      swatch.setAttribute("aria-hidden", "true");
      entry.append(swatch, element("span", "", label), element("strong", "", durationText(seconds)));
      legend.append(entry);
    }
  }

  timeline.addEventListener("pointermove", (event) => {
    const target = event.target.closest("[data-coverage-index]");
    if (target && Number(target.dataset.coverageIndex) !== current) setDetail(Number(target.dataset.coverageIndex));
  });
  timeline.addEventListener("keydown", (event) => {
    const index = {
      ArrowLeft: current - 1, ArrowDown: current - 1,
      ArrowRight: current + 1, ArrowUp: current + 1,
      Home: 0, End: segments.length - 1,
    }[event.key];
    if (index === undefined) return;
    event.preventDefault();
    setDetail(index);
  });
  document.addEventListener("discharge:report", (event) => render(event.detail));
})();
