"""HTTP cookies, request authorization and account endpoints."""

import hashlib
import hmac
from ipaddress import IPv4Address
import math
import threading
import time
from collections import OrderedDict
from http.cookies import CookieError, SimpleCookie

from auth import AuthError, allows_control


COOKIE_NAME = "marstek_session"
PERSISTENT_COOKIE_AGE = 400 * 86_400
HTML = "text/html; charset=utf-8"
PUBLIC_PATHS = frozenset({
    "/api/health", "/auth.css", "/auth.js", "/theme.js",
    "/style.css", "/icons.svg", "/favicon.png",
    "/language-catalog.js", "/i18n.js", "/language-picker.js", "/language-picker.css",
})


def csrf_token(session):
    return hmac.digest(session.encode(), b"marstek-csrf-v1", "sha256").hex()


class AuthRateLimit:
    """Limit credential checks per address with bounded memory."""

    def __init__(self):
        self.attempts = OrderedDict()
        self.lock = threading.Lock()

    def check(self, address):
        now = time.monotonic()
        with self.lock:
            beginning, count = self.attempts.get(address, (now, 0))
            if now - beginning >= 60:
                beginning, count = now, 0
            if count >= 12:
                raise AuthError(429, "Слишком много попыток. Повтори через минуту.", "rate_limited")
            self.attempts[address] = beginning, count + 1
            self.attempts.move_to_end(address)
            if len(self.attempts) > 2048:
                self.attempts.popitem(last=False)


class AuthHTTPMixin:
    def read_session(self):
        self.browser_token = ""
        self.browser_account = None
        if self.server.auth is None:
            return
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return
        if COOKIE_NAME in cookie:
            self.browser_token = cookie[COOKIE_NAME].value
            self.browser_account = self.server.auth.session(self.browser_token)

    def account_status(self):
        if self.browser_account is None:
            status = {"authenticated": False, "setup_required": self.server.auth.setup_required()}
            if status["setup_required"] and self.trusted_setup_peer():
                status["setup_key_required"] = False
            return status
        return {
            "authenticated": True, "setup_required": False,
            "username": self.browser_account["username"],
            "role": "admin",
            "totp_enabled": self.browser_account["totp_enabled"],
            "session_ttl": self.browser_account["session_ttl"],
            "csrf_token": csrf_token(self.browser_token),
            "control_available": bool(self.control_fingerprint()),
            "control_remembered": self.remembered_control(),
        }

    def trusted_setup_peer(self):
        settings = self.server.settings
        network = getattr(settings, "setup_trusted_network", None)
        if network is None or IPv4Address(self.client_address[0]) not in network:
            return False
        port = self.server.server_port
        host = self.headers.get("Host")
        # Only the VPN listener's authority can use the keyless path.
        return host == f"{settings.web_host}:{port}" or (port == 80 and host == settings.web_host)

    def cookie_header(self, token, age):
        attributes = [f"{COOKIE_NAME}={token}", "Path=/", f"Max-Age={age}", "HttpOnly", "SameSite=Strict"]
        if self.server.settings.secure_cookie:
            attributes.append("Secure")
        return "; ".join(attributes)

    def send_login_redirect(self):
        self.send_body(303, b"", HTML, headers={"Location": "/login"})

    def auth_read(self, path):
        """Return true if authorization or the account handler completed the request."""
        if self.server.auth is None:
            return False
        if path in PUBLIC_PATHS:
            return False
        self.read_session()
        if self.browser_account and not self.browser_account["session_expires"] and path in {"/", "/account"}:
            self.response_cookie = self.cookie_header(self.browser_token, PERSISTENT_COOKIE_AGE)
        if path == "/api/auth/status":
            self.send_json(200, self.account_status())
            return True
        if path == "/login" or (path == "/account" and self.browser_account):
            self.send_body(200, self.auth_static_page(), HTML)
            return True
        if path == "/api/ready" or self.browser_account:
            return False
        if path.startswith("/api/"):
            self.send_json(401, {"error": "Войди в Marstek Monitor.", "code": "login_required"})
        else:
            self.send_login_redirect()
        return True

    def authorize_write(self):
        if self.server.auth is None:
            return True
        self.read_session()
        if self.browser_account is None:
            self.send_json(401, {"error": "Войди в Marstek Monitor.", "code": "login_required"})
            return False
        supplied = self.headers.get("X-Marstek-CSRF", "").encode()
        if not self.same_origin() or not hmac.compare_digest(supplied, csrf_token(self.browser_token).encode()):
            self.send_json(403, {"error": "Запрос доступен с открытой страницы монитора."})
            return False
        return True

    def control_fingerprint(self):
        token = self.server.settings.control_token
        return hashlib.sha256(token.encode()).hexdigest() if token and self.server.settings.protocol == "modbus" else ""

    def remembered_control(self):
        view = getattr(self, "browser_account", None) or {}
        return allows_control(view.get("control_fingerprint"), self.control_fingerprint())

    def auth_post(self, path):
        if self.server.auth is None or not path.startswith("/api/auth/"):
            return False
        actions = {
            "/api/auth/setup": "setup", "/api/auth/login": "login", "/api/auth/logout": "logout",
            "/api/auth/control": "control", "/api/auth/control/issue": "control_issue",
            "/api/auth/totp/start": "totp_start",
            "/api/auth/totp/confirm": "totp_confirm", "/api/auth/totp/disable": "totp_disable",
            "/api/auth/password": "password",
            "/api/auth/session": "session",
        }
        action = actions.get(path)
        if action is None:
            self.send_json(404, {"error": "Страница не найдена."})
        elif action in {"setup", "login"} or self.authorize_write():
            self.handle_json_write(lambda data: self.auth_action(action, data),
                                   201 if action == "setup" else 200, 4096)
        return True

    def accept_session(self, token, view):
        self.browser_token = token
        self.browser_account = view
        expires = view["session_expires"]
        age = max(0, math.ceil(expires - time.time())) if expires else PERSISTENT_COOKIE_AGE
        self.response_cookie = self.cookie_header(token, age)
        return self.account_status()

    def auth_action(self, action, data):
        if not isinstance(data, dict):
            raise ValueError("Ожидается объект JSON.")
        store = self.server.auth
        if action not in {"logout", "session"} and not (action == "control" and data.get("forget") is True):
            self.server.auth_rate.check(self.client_address[0])
        if action == "setup":
            return self.accept_session(*store.setup(data.get("setup_key"), data.get("username"), data.get("password"),
                                                    trusted_peer=self.trusted_setup_peer()))
        if action == "login":
            return self.accept_session(*store.login(data.get("username"), data.get("password"), data.get("code")))
        token = self.browser_token
        if action == "logout":
            store.logout(token)
            self.response_cookie = self.cookie_header("", 0)
            return {"authenticated": False}
        if action == "session":
            return self.accept_session(token, store.set_session_ttl(token, data.get("session_ttl")))
        if action == "control_issue":
            authority = self.control_fingerprint()
            if not authority:
                raise AuthError(403, "Управление станцией отключено на сервере.", "control_disabled")
            self.browser_account = store.issue_control_key(token, data.get("password"), data.get("code"), authority)
            return self.account_status()
        if action == "control":
            if data.get("forget") is True:
                store.remember_control(token, None)
                return {"remembered": False}
            key = data.get("key")
            expected = self.server.settings.control_token
            if not expected or not isinstance(key, str) or not hmac.compare_digest(key.encode(), expected.encode()):
                raise AuthError(403, "Неверный ключ управления.")
            store.remember_control(token, self.control_fingerprint())
            return {"remembered": True}
        if action == "totp_start":
            return store.totp_start(token, data.get("password"))
        if action == "totp_confirm":
            recovery_codes = store.totp_confirm(token, data.get("code"))
            self.browser_account = store.session(token)
            return {**self.account_status(), "recovery_codes": recovery_codes}
        if action == "totp_disable":
            self.browser_account = store.totp_disable(token, data.get("password"), data.get("code"))
            return self.account_status()
        return self.accept_session(*store.change_password(token, data.get("current_password"),
                                                          data.get("new_password"), data.get("code")))
