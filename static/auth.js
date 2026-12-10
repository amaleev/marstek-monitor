"use strict";

(() => {
  const find = (id) => document.getElementById(id);
  const views = [...document.querySelectorAll("[data-auth-view]")];
  const message = find("auth-message");
  const loginForm = find("login-form");
  const setupForm = find("setup-form");
  const stationForm = find("station-form");
  const totpStart = find("totp-start");
  const totpConfirm = find("totp-confirm");
  const totpDisable = find("totp-disable");
  const controlAccess = find("control");
  const controlIssue = find("control-issue");
  const controlMessage = find("control-message");
  const sessionForm = find("session-form");
  const sessionDuration = sessionForm.elements.session_ttl;
  const sessionMessage = find("session-message");
  const passwordForm = find("password-form");
  let account = null;
  let station = null;
  let recoveryCodes = [];
  let busy = false;

  function feedback(text = "", error = false, target = message) {
    target.textContent = text;
    target.dataset.state = error ? "error" : "ok";
  }

  function showView(name) {
    for (const view of views) {
      view.hidden = view.dataset.authView !== name;
      if (!view.hidden) view.querySelector("h1").focus({ preventScroll: true });
    }
    feedback();
  }

  async function request(endpoint, payload, method = "POST") {
    const headers = { Accept: "application/json" };
    const options = { cache: "no-store", credentials: "same-origin", headers, signal: AbortSignal.timeout(15000) };
    if (payload !== undefined) {
      options.method = method;
      options.body = JSON.stringify(payload);
      headers["Content-Type"] = "application/json";
      if (account?.csrf_token) headers["X-Marstek-CSRF"] = account.csrf_token;
    }
    const response = await fetch(endpoint, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw Object.assign(new Error(l10n.t(data.error || "Сервер не выполнил запрос.")), { status: response.status, code: data.code });
    }
    return data;
  }

  async function run(container, action, report = feedback) {
    if (busy) return;
    busy = true;
    const enabled = [...container.querySelectorAll("button:not(:disabled)")];
    for (const button of enabled) button.disabled = true;
    container.setAttribute("aria-busy", "true");
    report();
    try {
      await action();
    } catch (error) {
      if (error.code === "login_required" && account?.authenticated) {
        location.replace("/login");
        return;
      }
      report(error.name === "TimeoutError" ? l10n.t("Сервер не ответил вовремя.") : error.message, true);
    } finally {
      busy = false;
      container.removeAttribute("aria-busy");
      for (const button of enabled) button.disabled = false;
    }
  }

  function bind(form, action, report) {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      run(form, () => action(Object.fromEntries(new FormData(form))), report);
    });
  }

  function updateAccount({ authenticated, username, totp_enabled, csrf_token, role, control_available, control_remembered, session_ttl }) {
    account = authenticated
      ? { authenticated, username, totp_enabled, csrf_token, role, control_available, control_remembered, session_ttl }
      : null;
  }

  function loginCode(required) {
    const input = loginForm.elements.code;
    find("login-code-field").hidden = !required;
    input.disabled = !required;
    input.required = required;
    if (required) input.focus();
  }

  bind(loginForm, async ({ username, password, code }) => {
    try {
      await request("/api/auth/login", { username: username.trim(), password, code: code?.trim() || undefined });
      loginForm.reset();
      location.replace("/");
    } catch (error) {
      if (error.code !== "totp_required") throw error;
      loginCode(true);
      feedback(l10n.t("Введи код из приложения-аутентификатора или резервный код."));
    }
  });

  function protectionStep() {
    history.replaceState(null, "", "#protection");
    showView("protection");
  }

  async function stationStep() {
    history.replaceState(null, "", "#station");
    showView("station");
    station = await request("/api/device");
    if (station.host) stationForm.elements.host.value = station.host;
    if (Number.isInteger(station.port)) stationForm.elements.port.value = station.port;
    const protocol = station.protocol === "modbus" ? "Modbus TCP" : l10n.t("Local API по UDP");
    find("station-hint").textContent = protocol + (" " + l10n.t("· Укажи адрес и порт, доступные серверу монитора."));
    find("station-skip").textContent = station.configured ? l10n.t("Продолжить с текущим подключением") : l10n.t("Настроить позже");
  }

  bind(setupForm, async ({ setup_key, username, password, confirm_password }) => {
    if (password !== confirm_password) {
      setupForm.elements.confirm_password.focus();
      throw new Error(l10n.t("Пароли различаются."));
    }
    updateAccount(await request("/api/auth/setup", { setup_key: setup_key?.trim(), username: username.trim(), password }));
    setupForm.reset();
    await stationStep();
  });

  function stationAddress() {
    return { host: stationForm.elements.host.value.trim(), port: stationForm.elements.port.valueAsNumber };
  }

  find("station-skip").addEventListener("click", protectionStep);
  find("station-check").addEventListener("click", () => {
    if (!stationForm.reportValidity()) return;
    run(stationForm, async () => {
      await request("/api/device/check", stationAddress());
      feedback(l10n.t("Станция ответила."));
    });
  });

  bind(stationForm, async () => {
    const address = stationAddress();
    if (address.host !== station?.host || address.port !== station?.port) {
      await request("/api/device", address, "PUT");
    }
    protectionStep();
  });

  function clearPairing() {
    totpConfirm.reset();
    totpConfirm.hidden = true;
    find("totp-secret").value = "";
    const link = find("authenticator-link");
    link.removeAttribute("href");
    link.hidden = true;
  }

  function showAccount() {
    showView("account");
    find("account-username").textContent = account?.role === "admin"
      ? account.username + (" " + l10n.t("· Администратор"))
      : account?.username || "";
    const enabled = Boolean(account?.totp_enabled);
    const state = find("totp-state");
    state.textContent = enabled ? l10n.t("Включена") : l10n.t("Отключена");
    state.dataset.enabled = String(enabled);
    totpStart.hidden = enabled;
    totpDisable.hidden = !enabled;
    const field = find("password-code-field");
    field.hidden = !enabled;
    field.querySelector("input").disabled = !enabled;
    field.querySelector("input").required = enabled;
    sessionDuration.value = account.session_ttl ?? "43200";
    feedback("", false, sessionMessage);
    clearPairing();
    showControlAccess();
  }

  function showControlAccess() {
    const admin = account?.role === "admin";
    const available = Boolean(account?.control_available);
    const granted = Boolean(account?.control_remembered);
    const codeRequired = Boolean(account?.totp_enabled);
    controlAccess.hidden = !admin;
    controlIssue.hidden = !available || granted;
    if (controlIssue.hidden) controlIssue.reset();
    find("control-unavailable").hidden = available;
    find("control-granted").hidden = !available || !granted;
    find("control-code-field").hidden = !codeRequired;
    controlIssue.elements.code.disabled = !codeRequired;
    controlIssue.elements.code.required = codeRequired;
  }

  function controlFeedback(text = "", error = false) {
    feedback(text, error, controlMessage);
  }

  bind(controlIssue, async ({ password, code }) => {
    updateAccount(await request("/api/auth/control/issue", { password, code: code?.trim() || undefined }));
    showControlAccess();
    if (account?.control_remembered) find("control-diagnostics").focus();
  }, controlFeedback);

  find("control-forget").addEventListener("click", () => {
    run(controlAccess, async () => {
      await request("/api/auth/control", { forget: true });
      account.control_remembered = false;
      showControlAccess();
      updateAccount(await request("/api/auth/status"));
      showControlAccess();
      if (!controlIssue.hidden) controlIssue.elements.password.focus();
    }, controlFeedback);
  });

  function showRecovery(codes) {
    recoveryCodes = codes;
    const list = find("recovery-codes");
    const items = codes.map((code) => {
      const item = document.createElement("li");
      item.textContent = code;
      return item;
    });
    list.replaceChildren(...items);
    find("recovery-block").hidden = !codes.length;
  }

  bind(totpStart, async ({ password }) => {
    const data = await request("/api/auth/totp/start", { password });
    totpStart.reset();
    totpStart.hidden = true;
    totpConfirm.hidden = false;
    find("totp-secret").value = data.secret;
    if (typeof data.uri === "string" && data.uri.startsWith("otpauth://totp/")) {
      const link = find("authenticator-link");
      link.href = data.uri;
      link.hidden = false;
    }
    totpConfirm.elements.code.focus();
  });

  find("cancel-totp").addEventListener("click", () => {
    clearPairing();
    totpStart.hidden = false;
    totpStart.elements.password.focus();
    feedback();
  });

  bind(totpConfirm, async ({ code }) => {
    try {
      const data = await request("/api/auth/totp/confirm", { code: code.trim() });
      updateAccount(data);
      showAccount();
      showRecovery(data.recovery_codes || []);
      feedback(l10n.t("Двухфакторная защита включена."));
    } catch (error) {
      if (error.code === "totp_enrollment_expired") {
        clearPairing();
        totpStart.hidden = false;
        totpStart.elements.password.focus();
      }
      throw error;
    }
  });

  bind(totpDisable, async ({ password, code }) => {
    updateAccount(await request("/api/auth/totp/disable", { password, code: code.trim() }));
    totpDisable.reset();
    showRecovery([]);
    showAccount();
    feedback(l10n.t("Двухфакторная защита отключена."));
  });

  find("recovery-download").addEventListener("click", () => {
    if (!recoveryCodes.length) return;
    const contents = [l10n.t("Резервные коды Marstek"), "", ...recoveryCodes, ""].join("\n");
    const url = URL.createObjectURL(new Blob([contents], { type: "text/plain;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "marstek-recovery-codes.txt";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });

  bind(sessionForm, async ({ session_ttl }) => {
    sessionDuration.disabled = true;
    try {
      updateAccount(await request("/api/auth/session", { session_ttl: Number(session_ttl) }));
      sessionDuration.value = account.session_ttl;
      feedback(l10n.t("Срок сессии сохранён."), false, sessionMessage);
    } finally {
      sessionDuration.disabled = false;
    }
  }, (text, error) => feedback(text, error, sessionMessage));

  bind(passwordForm, async ({ current_password, new_password, code }) => {
    updateAccount(await request("/api/auth/password", { current_password, new_password, code: code?.trim() || undefined }));
    showControlAccess();
    passwordForm.reset();
    find("password-details").open = false;
    feedback(l10n.t("Пароль сохранён."));
  });

  find("auth-logout").addEventListener("click", () => {
    run(find("auth-main"), async () => {
      await request("/api/auth/logout", {});
      showRecovery([]);
      clearPairing();
      location.replace("/login");
    });
  });

  async function load() {
    showView("loading");
    find("auth-retry").hidden = true;
    controlIssue.reset();
    controlFeedback();
    try {
      const status = await request("/api/auth/status");
      updateAccount(status);
      if (status.setup_required) {
        const keyRequired = status.setup_key_required !== false;
        const key = setupForm.elements.setup_key;
        find("setup-key-hint").hidden = !keyRequired;
        find("setup-key-field").hidden = !keyRequired;
        key.disabled = !keyRequired;
        key.required = keyRequired;
        showView("setup");
      } else if (!status.authenticated) {
        if (location.pathname === "/account") location.replace("/login");
        else showView("login");
      } else {
        if (location.pathname === "/account") {
          showAccount();
          if (location.hash === "#control" && !controlAccess.hidden) controlAccess.scrollIntoView({ block: "start" });
        } else if (location.hash === "#station") await stationStep();
        else if (location.hash === "#protection") protectionStep();
        else location.replace("/");
      }
    } catch (error) {
      if (find("station-form").closest("section").hidden) {
        find("auth-retry").hidden = false;
      }
      feedback(error.message, true);
    }
  }

  find("auth-retry").addEventListener("click", load);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      clearPairing();
      showRecovery([]);
      load();
    }
  });
  load();
})();
