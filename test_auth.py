import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import auth
from auth import AuthError, AuthStore, SESSION_TTL, totp_code


class AuthStoreTest(unittest.TestCase):
    password = "correct horse battery 2026"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "telemetry.sqlite3"
        cheap_kdf = patch("auth.SCRYPT_N", 2**10)
        cheap_kdf.start()
        self.addCleanup(cheap_kdf.stop)
        clock = patch("auth.time.time", return_value=1_800_000_000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.store = AuthStore(self.path)
        self.key = self.store.setup_key()

    def setup_account(self):
        return self.store.setup(self.key, "admin", self.password)[0]

    def test_setup_is_private_one_time_and_preserves_telemetry(self):
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE existing_telemetry (power INTEGER)")
            db.execute("INSERT INTO existing_telemetry VALUES (109)")
        self.assertTrue(self.store.setup_required())
        self.assertEqual((self.path.parent / "setup-key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(AuthStore(self.path).setup_key(), self.key)
        with self.assertRaises(AuthError):
            self.store.setup("wrong", "admin", self.password)
        token = self.setup_account()
        self.assertFalse(self.store.setup_required())
        self.assertIsNone(self.store.setup_key())
        self.assertFalse(self.store.verify_setup_key(self.key))
        with self.assertRaises(AuthError):
            self.store.setup(self.key, "other", self.password)
        self.assertEqual(self.store.session(token)["username"], "admin")
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT power FROM existing_telemetry").fetchone(), (109,))

    def test_session_persists_but_only_hashes_and_expires(self):
        token = self.setup_account()
        restarted = AuthStore(self.path)
        self.assertEqual(restarted.session(token)["control_fingerprint"], None)
        restarted.remember_control(token, "9" * 64)
        self.assertEqual(self.store.session(token)["control_fingerprint"], "9" * 64)
        token2, _ = self.store.login("ADMIN", self.password)
        self.assertIsNone(self.store.session(token2)["control_fingerprint"])
        with sqlite3.connect(self.path) as db:
            dump = "\n".join(db.iterdump())
        self.assertNotIn(token, dump)
        self.assertNotIn(self.password, dump)
        self.store.logout(token2)
        self.assertIsNone(self.store.session(token2))
        self.clock.return_value += SESSION_TTL
        self.assertIsNone(self.store.session(token))

    def test_account_session_lifetime_rearms_current_and_future_sessions(self):
        current = self.setup_account()
        other, _ = self.store.login("admin", self.password)
        self.assertEqual(self.store.session(current).get("session_ttl"), SESSION_TTL)

        week = 7 * 86_400
        self.store.set_session_ttl(current, week)
        reopened = AuthStore(self.path)
        later, _ = reopened.login("admin", self.password)
        self.clock.return_value += SESSION_TTL
        self.assertIsNone(reopened.session(other))
        for token in (current, later):
            self.assertEqual(reopened.session(token)["session_ttl"], week)
        self.clock.return_value += week - SESSION_TTL
        self.assertIsNone(reopened.session(current))
        self.assertIsNone(reopened.session(later))

    def test_existing_database_keeps_its_account_and_session_after_upgrade(self):
        current = self.setup_account()
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE auth_account DROP COLUMN session_ttl")
        upgraded = AuthStore(self.path)
        self.assertEqual(upgraded.session(current)["session_ttl"], SESSION_TTL)
        self.assertEqual(upgraded.login("admin", self.password)[1]["username"], "admin")
        self.clock.return_value += SESSION_TTL
        self.assertIsNone(upgraded.session(current))

    def test_session_until_logout_can_be_reverted_or_revoked(self):
        current = self.setup_account()
        self.assertEqual(self.store.session(current).get("session_ttl"), SESSION_TTL)
        self.store.set_session_ttl(current, 0)
        later, _ = self.store.login("admin", self.password)
        self.clock.return_value += 500 * 86_400
        for token in (current, later):
            self.assertEqual(self.store.session(token)["session_ttl"], 0)
        self.store.logout(later)
        self.assertIsNone(self.store.session(later))
        self.store.set_session_ttl(current, SESSION_TTL)
        self.clock.return_value += SESSION_TTL
        self.assertIsNone(self.store.session(current))

    def test_admin_can_issue_control_for_one_session_and_one_authority(self):
        token = self.setup_account()
        other, _ = self.store.login("admin", self.password)
        authority = "f" * 64
        with self.assertRaises(AuthError):
            self.store.issue_control_key(token, "wrong", None, authority)
        self.assertIsNone(self.store.session(token)["control_fingerprint"])

        with patch("auth.secrets.token_urlsafe", return_value="issued-secret-used-only-by-test"):
            view = self.store.issue_control_key(token, self.password, None, authority)
        fingerprint = view["control_fingerprint"]
        self.assertTrue(auth.allows_control(fingerprint, authority))
        self.assertFalse(auth.allows_control(fingerprint, "8" * 64))
        self.assertFalse(auth.allows_control(fingerprint, None))
        self.assertFalse(auth.allows_control(f"issued:{authority}:bad-digest", authority))
        self.assertTrue(auth.allows_control(authority, authority))
        self.assertIsNone(self.store.session(other)["control_fingerprint"])
        self.assertEqual(AuthStore(self.path).session(token)["control_fingerprint"], fingerprint)
        self.assertNotIn("issued-secret-used-only-by-test", fingerprint)
        self.store.remember_control(token, None)
        self.assertIsNone(self.store.session(token)["control_fingerprint"])

    def test_control_key_issuance_consumes_fresh_totp_or_recovery(self):
        token = self.setup_account()
        authority = "a" * 64
        secret = self.store.totp_start(token, self.password)["secret"]
        enrollment_code = totp_code(secret, self.clock.return_value // 30)
        recovery = self.store.totp_confirm(token, enrollment_code)
        for code in (None, enrollment_code):
            with self.assertRaises(AuthError):
                self.store.issue_control_key(token, self.password, code, authority)
        self.assertIsNone(self.store.session(token)["control_fingerprint"])

        self.clock.return_value += 30
        code = totp_code(secret, self.clock.return_value // 30)
        fingerprint = self.store.issue_control_key(token, self.password, code, authority)["control_fingerprint"]
        with self.assertRaises(AuthError):
            self.store.issue_control_key(token, self.password, code, authority)
        recovered = self.store.issue_control_key(token, self.password, recovery[0], authority)
        self.assertTrue(auth.allows_control(recovered["control_fingerprint"], authority))
        self.assertNotEqual(fingerprint, recovered["control_fingerprint"])
        with self.assertRaises(AuthError):
            self.store.issue_control_key(token, self.password, recovery[0], authority)

    def test_totp_replay_and_recovery_codes(self):
        token = self.setup_account()
        other, _ = self.store.login("admin", self.password)
        enrollment = self.store.totp_start(token, self.password)
        self.assertTrue(enrollment["uri"].startswith("otpauth://totp/"))
        secret = enrollment["secret"]
        code = totp_code(secret, self.clock.return_value // 30)
        recovery = self.store.totp_confirm(token, code)
        self.assertEqual(len(set(recovery)), 10)
        self.assertIsNone(self.store.session(other))
        with self.assertRaises(AuthError) as missing:
            self.store.login("admin", self.password)
        self.assertEqual(missing.exception.code, "totp_required")
        with self.assertRaises(AuthError):
            self.store.login("admin", self.password, code)
        self.clock.return_value += 30
        code = totp_code(secret, self.clock.return_value // 30)
        self.assertTrue(self.store.login("admin", self.password, code)[1]["totp_enabled"])
        with self.assertRaises(AuthError):
            self.store.login("admin", self.password, code)
        self.assertTrue(self.store.login("admin", self.password, recovery[0])[1]["totp_enabled"])
        with self.assertRaises(AuthError):
            self.store.login("admin", self.password, recovery[0])
        self.assertFalse(self.store.totp_disable(token, self.password, recovery[1])["totp_enabled"])

    def test_two_logins_cannot_share_one_totp(self):
        token = self.setup_account()
        secret = self.store.totp_start(token, self.password)["secret"]
        self.store.totp_confirm(token, totp_code(secret, self.clock.return_value // 30))
        self.clock.return_value += 30
        code = totp_code(secret, self.clock.return_value // 30)

        def attempt():
            try:
                self.store.login("admin", self.password, code)
                return True
            except AuthError:
                return False

        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(sum(executor.map(lambda _: attempt(), range(2))), 1)

    def test_two_requests_cannot_create_two_administrators(self):
        def attempt(username):
            try:
                return AuthStore(self.path).setup(self.key, username, self.password)[1]
            except AuthError:
                return None

        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(attempt, ("administrator", "other")))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertFalse(self.store.setup_required())

    def test_host_recovery_revokes_sessions_and_disables_lost_totp(self):
        token = self.setup_account()
        pending = self.store.totp_start(token, self.password)
        self.store.totp_confirm(token, totp_code(pending["secret"], self.clock.return_value // 30))
        new_password = "replacement password after recovery"
        self.store.recover_password(new_password)
        self.assertIsNone(self.store.session(token))
        with self.assertRaises(AuthError):
            self.store.login("admin", self.password)
        self.assertFalse(self.store.login("admin", new_password)[1]["totp_enabled"])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM auth_recovery").fetchone(), (0,))

    def test_enrollment_secret_expires(self):
        token = self.setup_account()
        pending = self.store.totp_start(token, self.password)
        self.clock.return_value += 600
        with self.assertRaises(AuthError) as expired:
            self.store.totp_confirm(token, totp_code(pending["secret"], self.clock.return_value // 30))
        self.assertEqual(expired.exception.code, "totp_enrollment_expired")
        self.assertFalse(self.store.session(token)["totp_enabled"])

    def test_password_change_rotates_sessions_and_checks_credentials(self):
        token = self.setup_account()
        other, _ = self.store.login("admin", self.password)
        new_password = "new password from secret manager"
        with self.assertRaises(AuthError):
            self.store.change_password(token, "wrong", new_password)
        new_token, view = self.store.change_password(token, self.password, new_password)
        self.assertEqual(view["username"], "admin")
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.session(other))
        self.assertIsNotNone(self.store.session(new_token))
        with self.assertRaises(AuthError):
            self.store.login("admin", self.password)
        self.assertEqual(self.store.login("admin", new_password)[1]["username"], "admin")

    def test_totp_rfc6238_known_value(self):
        self.assertEqual(totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 59 // 30), "287082")
