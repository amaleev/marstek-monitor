"""Single administrator, revocable web sessions and optional TOTP."""

import argparse
import base64
import getpass
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode


SESSION_TTL = 12 * 60 * 60
SESSION_TTL_OPTIONS = frozenset({0, SESSION_TTL, 86_400, 7 * 86_400, 30 * 86_400, 90 * 86_400})
TOTP_PERIOD = 30
ENROLLMENT_TTL = 10 * 60
SCRYPT_N = 2**16
_KDF_SLOT = threading.BoundedSemaphore(1)
_TOKEN = re.compile(r"[a-zA-Z0-9_-]{43}")
_USERNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}")
_CONTROL_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_ISSUED_CONTROL = re.compile(r"issued:([0-9a-f]{64}):[0-9a-f]{64}")


class AuthError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _invalid_credentials():
    return AuthError(401, "Проверь логин, пароль и код подтверждения.", "invalid_credentials")


def _digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def allows_control(stored, authority_fingerprint):
    """A remembered or issued credential is valid under its original control key."""
    if not isinstance(authority_fingerprint, str) or not _CONTROL_FINGERPRINT.fullmatch(authority_fingerprint):
        return False
    if not isinstance(stored, str):
        return False
    issued = _ISSUED_CONTROL.fullmatch(stored)
    if issued:
        return hmac.compare_digest(issued.group(1), authority_fingerprint)
    return bool(_CONTROL_FINGERPRINT.fullmatch(stored) and hmac.compare_digest(stored, authority_fingerprint))


def _password_bytes(password):
    if not isinstance(password, str) or not 1 <= len(password) <= 128:
        return None
    try:
        return password.encode("utf-8")
    except UnicodeError:
        return None


def _new_password(password):
    encoded = _password_bytes(password)
    if encoded is None or len(password) < 12:
        raise AuthError(400, "Пароль должен содержать от 12 до 128 символов.", "invalid_password")
    salt = secrets.token_bytes(16)
    return salt, _password_hash(encoded, salt)


def _password_hash(password, salt):
    if not _KDF_SLOT.acquire(timeout=3):
        raise AuthError(503, "Проверка входа занята. Попробуй ещё раз.", "auth_busy")
    try:
        return hashlib.scrypt(password, salt=salt, n=SCRYPT_N, r=8, p=2, maxmem=96 * 1024**2)
    finally:
        _KDF_SLOT.release()


def _check_password(account, password):
    encoded = _password_bytes(password)
    if encoded is None:
        raise _invalid_credentials()
    # Spend the same amount of work for an unknown username.
    salt = account["salt"] if account else b"\0" * 16
    expected = account["password_hash"] if account else b"\0" * 64
    if not hmac.compare_digest(_password_hash(encoded, salt), expected) or account is None:
        raise _invalid_credentials()


def totp_code(secret, step):
    """Return the six-digit RFC 6238 code for a nonnegative time step."""
    key = base64.b32decode(secret)
    digest = hmac.digest(key, step.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    return f"{value % 1_000_000:06d}"


def _totp_step(secret, code, now, after=-1):
    if not isinstance(code, str) or re.fullmatch(r"[0-9]{6}", code) is None:
        return None
    current = int(now) // TOTP_PERIOD
    for step in (current, current - 1, current + 1):
        if step > after and hmac.compare_digest(code, totp_code(secret, step)):
            return step
    return None


def _recovery_digest(code):
    if not isinstance(code, str) or len(code) > 30:
        return None
    compact = code.strip().replace("-", "").upper()
    if re.fullmatch(r"[0-9A-F]{20}", compact):
        return _digest(compact)
    return None


class AuthStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.setup_key_path = self.path.with_name("setup-key")
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS auth_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    username TEXT NOT NULL,
                    salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    totp_secret TEXT,
                    totp_last_step INTEGER NOT NULL DEFAULT -1
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    expires REAL NOT NULL,
                    control_fingerprint TEXT,
                    pending_secret TEXT,
                    pending_until REAL
                );
                CREATE TABLE IF NOT EXISTS auth_recovery (
                    code_hash TEXT PRIMARY KEY
                );
            """)
        with self._connection(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(auth_account)")}
            if "session_ttl" not in columns:
                db.execute(f"ALTER TABLE auth_account ADD COLUMN session_ttl INTEGER NOT NULL DEFAULT {SESSION_TTL}")

    @contextmanager
    def _connection(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _account(db):
        return db.execute("SELECT * FROM auth_account WHERE id = 1").fetchone()

    @staticmethod
    def _session_account(db, digest, now):
        return db.execute("""
            SELECT auth_account.*, s.expires AS session_expires, s.control_fingerprint, s.pending_secret, s.pending_until
            FROM auth_sessions AS s CROSS JOIN auth_account
            WHERE s.token_hash = ? AND (s.expires = 0 OR s.expires > ?) AND auth_account.id = 1
        """, (digest, now)).fetchone()

    @staticmethod
    def _required_session(db, digest, now):
        row = AuthStore._session_account(db, digest, now)
        if row is None:
            raise AuthError(401, "Войди в приложение.", "login_required")
        return row

    @staticmethod
    def _same_credentials(previous, current):
        return current is not None and all(previous[key] == current[key]
            for key in ("salt", "password_hash", "totp_secret"))

    @staticmethod
    def _view(row):
        return {"username": row["username"], "totp_enabled": row["totp_secret"] is not None,
                "control_fingerprint": row["control_fingerprint"], "session_ttl": row["session_ttl"],
                "session_expires": row["session_expires"]}

    @staticmethod
    def _session_digest(token):
        return _digest(token) if isinstance(token, str) and _TOKEN.fullmatch(token) else None

    def _new_session(self, db, now):
        token = secrets.token_urlsafe(32)
        digest = self._session_digest(token)
        db.execute("DELETE FROM auth_sessions WHERE expires != 0 AND expires <= ?", (now,))
        db.execute("""
            DELETE FROM auth_sessions WHERE token_hash IN (
                SELECT token_hash FROM auth_sessions ORDER BY rowid DESC LIMIT -1 OFFSET 63
            )
        """)
        ttl = self._account(db)["session_ttl"]
        db.execute("INSERT INTO auth_sessions(token_hash, expires) VALUES (?, ?)", (digest, now + ttl if ttl else 0))
        return token, self._view(self._required_session(db, digest, now))

    def setup_required(self):
        with self._connection() as db:
            return self._account(db) is None

    def setup_key(self):
        if not self.setup_required():
            return None
        destination = self.setup_key_path
        if not destination.exists():
            # Publish a complete 0600 file atomically across app/CLI processes.
            descriptor, name = tempfile.mkstemp(prefix=".setup-key-", dir=destination.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                    handle.write(secrets.token_urlsafe(32) + "\n")
                try:
                    os.link(name, destination)
                except FileExistsError:
                    pass
            finally:
                os.unlink(name)
        descriptor = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="ascii") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & 0o077:
                raise AuthError(503, "Файл ключа установки должен быть доступен только владельцу.", "setup_key_invalid")
            key = handle.read(48).strip()
        if not _TOKEN.fullmatch(key):
            raise AuthError(503, "Файл ключа установки повреждён.", "setup_key_invalid")
        return key

    def verify_setup_key(self, key):
        if not isinstance(key, str) or not _TOKEN.fullmatch(key):
            return False
        expected = self.setup_key()
        return expected is not None and hmac.compare_digest(expected, key)

    def setup(self, key, username, password, *, trusted_peer=False):
        if not trusted_peer and not self.verify_setup_key(key):
            raise AuthError(403, "Ключ установки недействителен.", "invalid_setup_key")
        if not isinstance(username, str) or not _USERNAME.fullmatch(username):
            raise AuthError(400, "Логин должен содержать 3–32 латинские буквы, цифры или символы . _ -.", "invalid_username")
        salt, password_hash = _new_password(password)
        with self._connection(write=True) as db:
            if self._account(db) is not None:
                raise AuthError(409, "Первичная настройка уже выполнена.", "setup_complete")
            db.execute("""
                INSERT INTO auth_account (id, username, salt, password_hash) VALUES (1, ?, ?, ?)
            """, (username, salt, password_hash))
            return self._new_session(db, time.time())

    def session(self, token):
        digest = self._session_digest(token)
        if digest is None:
            return None
        with self._connection() as db:
            row = self._session_account(db, digest, time.time())
        return self._view(row) if row is not None else None

    def set_session_ttl(self, token, ttl):
        if type(ttl) is not int or ttl not in SESSION_TTL_OPTIONS:
            raise AuthError(400, "Выбери допустимый срок сессии.", "invalid_session_ttl")
        digest = self._session_digest(token)
        with self._connection(write=True) as db:
            now = time.time()
            self._required_session(db, digest, now)
            db.execute("UPDATE auth_account SET session_ttl = ? WHERE id = 1", (ttl,))
            db.execute("UPDATE auth_sessions SET expires = ? WHERE token_hash = ?", (now + ttl if ttl else 0, digest))
            return self._view(self._required_session(db, digest, now))

    @staticmethod
    def _consume_second_factor(db, account, code, now):
        secret = account["totp_secret"]
        if secret is None:
            return
        if code in (None, ""):
            raise AuthError(401, "Введи код из приложения-аутентификатора или резервный код.", "totp_required")
        step = _totp_step(secret, code, now, account["totp_last_step"])
        if step is not None:
            db.execute("UPDATE auth_account SET totp_last_step = ? WHERE id = 1", (step,))
            return
        digest = _recovery_digest(code)
        if digest is None or db.execute("DELETE FROM auth_recovery WHERE code_hash = ?", (digest,)).rowcount != 1:
            raise _invalid_credentials()

    def login(self, username, password, code=None):
        with self._connection() as db:
            account = self._account(db)
        if not isinstance(username, str) or not _USERNAME.fullmatch(username) or account is None or (
            username.casefold() != account["username"].casefold()
        ):
            account = None
        _check_password(account, password)
        with self._connection(write=True) as db:
            current = self._account(db)
            if not self._same_credentials(account, current):
                raise _invalid_credentials()
            now = time.time()
            self._consume_second_factor(db, current, code, now)
            return self._new_session(db, now)

    def logout(self, token):
        digest = self._session_digest(token)
        if digest is not None:
            with self._connection(write=True) as db:
                db.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest,))

    def remember_control(self, token, fingerprint):
        if fingerprint is not None and (not isinstance(fingerprint, str) or not _CONTROL_FINGERPRINT.fullmatch(fingerprint)):
            raise ValueError("Invalid control fingerprint")
        digest = self._session_digest(token)
        with self._connection(write=True) as db:
            self._required_session(db, digest, time.time())
            db.execute("UPDATE auth_sessions SET control_fingerprint = ? WHERE token_hash = ?", (fingerprint, digest))

    def _authenticated_password(self, digest, password):
        with self._connection() as db:
            account = self._required_session(db, digest, time.time())
        _check_password(account, password)
        return account

    def issue_control_key(self, token, password, code, authority_fingerprint):
        if not isinstance(authority_fingerprint, str) or not _CONTROL_FINGERPRINT.fullmatch(authority_fingerprint):
            raise AuthError(403, "Управление станцией отключено.", "control_unavailable")
        digest = self._session_digest(token)
        previous = self._authenticated_password(digest, password)
        with self._connection(write=True) as db:
            now = time.time()
            account = self._required_session(db, digest, now)
            if not self._same_credentials(previous, account):
                raise _invalid_credentials()
            self._consume_second_factor(db, account, code, now)
            fingerprint = f"issued:{authority_fingerprint}:{_digest(secrets.token_urlsafe(32))}"
            db.execute("UPDATE auth_sessions SET control_fingerprint = ? WHERE token_hash = ?", (fingerprint, digest))
            return self._view(self._required_session(db, digest, now))

    def totp_start(self, token, password):
        digest = self._session_digest(token)
        previous = self._authenticated_password(digest, password)
        with self._connection(write=True) as db:
            now = time.time()
            account = self._required_session(db, digest, now)
            if not self._same_credentials(previous, account):
                raise _invalid_credentials()
            if account["totp_secret"] is not None:
                raise AuthError(409, "Двухфакторная защита уже включена.", "totp_enabled")
            secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
            db.execute("""
                UPDATE auth_sessions SET pending_secret = ?, pending_until = ? WHERE token_hash = ?
            """, (secret, now + ENROLLMENT_TTL, digest))
        issuer = "Marstek Monitor"
        label = quote(f"{issuer}:{account['username']}", safe=":")
        params = urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": TOTP_PERIOD})
        return {"secret": secret, "uri": f"otpauth://totp/{label}?{params}"}

    def totp_confirm(self, token, code):
        digest = self._session_digest(token)
        with self._connection(write=True) as db:
            now = time.time()
            account = self._required_session(db, digest, now)
            secret = account["pending_secret"]
            if account["totp_secret"] is not None or not secret or account["pending_until"] <= now:
                raise AuthError(409, "Начни подключение TOTP заново.", "totp_enrollment_expired")
            step = _totp_step(secret, code, now)
            if step is None:
                raise AuthError(400, "Код подтверждения неверен.", "invalid_totp")
            db.execute("""
                UPDATE auth_account SET totp_secret = ?, totp_last_step = ? WHERE id = 1
            """, (secret, step))
            db.execute("DELETE FROM auth_recovery")
            codes = []
            for _ in range(10):
                raw = secrets.token_hex(10).upper()
                codes.append("-".join(raw[index:index + 4] for index in range(0, len(raw), 4)))
                db.execute("INSERT INTO auth_recovery VALUES (?)", (_digest(raw),))
            self._refresh_other_sessions(db, digest)
            return codes

    @staticmethod
    def _refresh_other_sessions(db, digest):
        db.execute("DELETE FROM auth_sessions WHERE token_hash != ?", (digest,))
        db.execute("""
            UPDATE auth_sessions SET pending_secret = NULL, pending_until = NULL, control_fingerprint = NULL
            WHERE token_hash = ?
        """, (digest,))

    def totp_disable(self, token, password, code=None):
        digest = self._session_digest(token)
        previous = self._authenticated_password(digest, password)
        with self._connection(write=True) as db:
            now = time.time()
            account = self._required_session(db, digest, now)
            if not self._same_credentials(previous, account):
                raise _invalid_credentials()
            self._consume_second_factor(db, account, code, now)
            db.execute("UPDATE auth_account SET totp_secret = NULL, totp_last_step = -1 WHERE id = 1")
            db.execute("DELETE FROM auth_recovery")
            self._refresh_other_sessions(db, digest)
            return self._view(self._required_session(db, digest, now))

    def change_password(self, token, current_password, new_password, code=None):
        digest = self._session_digest(token)
        previous = self._authenticated_password(digest, current_password)
        salt, password_hash = _new_password(new_password)
        with self._connection(write=True) as db:
            now = time.time()
            account = self._required_session(db, digest, now)
            if not self._same_credentials(previous, account):
                raise _invalid_credentials()
            self._consume_second_factor(db, account, code, now)
            db.execute("UPDATE auth_account SET salt = ?, password_hash = ? WHERE id = 1", (salt, password_hash))
            db.execute("DELETE FROM auth_sessions")
            return self._new_session(db, now)

    def recover_password(self, password):
        """Host operator recovery. All sessions and the lost second factor are revoked."""
        salt, password_hash = _new_password(password)
        with self._connection(write=True) as db:
            changed = db.execute("""
                UPDATE auth_account SET salt = ?, password_hash = ?, totp_secret = NULL, totp_last_step = -1
                WHERE id = 1
            """, (salt, password_hash))
            if changed.rowcount != 1:
                raise AuthError(409, "Аккаунт ещё не создан.", "setup_required")
            db.execute("DELETE FROM auth_recovery")
            db.execute("DELETE FROM auth_sessions")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup-key", "reset-password"))
    args = parser.parse_args()
    store = AuthStore(os.environ.get("MARSTEK_DB", "/data/telemetry.sqlite3"))
    try:
        if args.command == "setup-key":
            key = store.setup_key()
            if key is None:
                parser.exit(1, "Первичная настройка уже выполнена.\n")
            print(key)
        else:
            if not sys.stdin.isatty():
                parser.exit(1, "Запусти сброс пароля в интерактивном терминале.\n")
            password = getpass.getpass("Новый пароль: ")
            if password != getpass.getpass("Повтори новый пароль: "):
                parser.exit(1, "Пароли не совпадают.\n")
            store.recover_password(password)
            print("Пароль изменён. Сессии отозваны, TOTP отключён.")
    except AuthError as error:
        parser.exit(1, error.message + "\n")


if __name__ == "__main__":
    main()
