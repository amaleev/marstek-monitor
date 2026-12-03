"use strict";

(() => {
  const setup = document.getElementById("device-setup");
  const form = document.getElementById("device-setup-form");
  const fields = document.getElementById("device-setup-fields");
  const host = document.getElementById("device-host");
  const port = document.getElementById("device-port");
  const portLabel = document.getElementById("device-port-label");
  const udpHelp = document.getElementById("device-help-udp");
  const modbusHelp = document.getElementById("device-help-modbus");
  const endpoint = document.getElementById("device-endpoint");
  const feedback = document.getElementById("device-setup-feedback");
  const retry = document.getElementById("device-setup-retry");
  let busy = false;

  function setFeedback(message, state = "") {
    feedback.textContent = message;
    feedback.dataset.state = state;
  }

  function populate(config) {
    const modbus = config.protocol === "modbus";
    setup.dataset.configured = String(config.configured === true);
    host.value = config.host ?? "";
    port.value = config.port;
    portLabel.textContent = modbus ? l10n.t("TCP-порт") : l10n.t("UDP-порт");
    udpHelp.hidden = modbus;
    modbusHelp.hidden = !modbus;
    const protocolLabel = modbus ? " · Modbus TCP" : "";
    endpoint.textContent = config.configured && config.host
      ? `${config.host}:${config.port}${protocolLabel}` : l10n.t("Требуется настройка");
  }

  async function request(url, options, fallback) {
    const response = await fetch(url, { ...options, signal: AbortSignal.timeout(15000) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error ? l10n.t(data.error) : fallback);
    return data;
  }

  function showError(error, fallback) {
    if (error.name === "TimeoutError") {
      setFeedback(l10n.t("Не дождались ответа. Попробуй ещё раз."), "error");
    } else {
      setFeedback(error instanceof TypeError ? fallback : error.message || fallback, "error");
    }
  }

  async function load() {
    retry.hidden = true;
    setFeedback(l10n.t("Загружаем настройки подключения…"));
    try {
      const config = await request("/api/device", { cache: "no-store" }, l10n.t("Не удалось загрузить настройки подключения."));
      if (typeof config.configured !== "boolean" || !Number.isInteger(config.port)) {
        throw new Error(l10n.t("Не удалось загрузить настройки подключения."));
      }
      populate(config);
      fields.disabled = false;
      setFeedback("");
      if (!config.configured) {
        setup.parentElement.prepend(setup);
        setup.open = true;
      }
    } catch (error) {
      endpoint.textContent = l10n.t("Недоступно");
      showError(error, l10n.t("Не удалось загрузить настройки подключения."));
      retry.hidden = false;
    }
  }

  function validate() {
    const value = host.value.trim();
    const octets = value.split(".");
    const validHost = octets.length === 4 && octets.every(octet => /^(0|[1-9]\d{0,2})$/.test(octet) && Number(octet) <= 255);
    host.setCustomValidity(validHost || !value ? "" : l10n.t("Введи IPv4-адрес вида 192.168.1.10."));
    if (!form.reportValidity()) return null;
    return { host: value, port: port.valueAsNumber };
  }

  async function submit(check) {
    if (busy) return;
    const config = validate();
    if (!config) return;
    const focused = document.activeElement;
    busy = true;
    fields.disabled = true;
    setFeedback(check ? l10n.t("Проверяем связь со станцией…") : l10n.t("Сохраняем подключение…"));
    const fallback = check ? l10n.t("Не удалось проверить связь со станцией.") : l10n.t("Не удалось сохранить подключение.");
    try {
      const data = await request(check ? "/api/device/check" : "/api/device", {
        method: check ? "POST" : "PUT",
        headers: writeHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(config),
      }, fallback);
      if (check) {
        if (data.ok !== true) throw new Error(fallback);
        const soc = Number.isFinite(data.soc) ? (" " + l10n.t("Заряд {soc}%.", { soc: new Intl.NumberFormat(l10n.locale).format(data.soc) })) : "";
        setFeedback(l10n.t("Станция ответила.") + soc, "ok");
      } else {
        if (data.configured !== true || !data.host || !Number.isInteger(data.port)) throw new Error(fallback);
        populate(data);
        setFeedback(l10n.t("Настройки сохранены. Ожидаем данные станции."), "ok");
      }
    } catch (error) {
      showError(error, fallback);
    } finally {
      busy = false;
      fields.disabled = false;
      if (fields.contains(focused) && document.activeElement === document.body) {
        focused.focus({ preventScroll: true });
      }
    }
  }

  form.addEventListener("input", () => {
    host.setCustomValidity("");
    setFeedback("");
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    submit(false);
  });
  document.getElementById("device-check-button").addEventListener("click", () => submit(true));
  retry.addEventListener("click", load);
  if (window.location.hash === "#device-setup") setup.open = true;
  load();
})();
