import time
import unittest
from unittest.mock import patch

from src.api import admin


class AdminStatelessSessionTests(unittest.TestCase):
    def setUp(self):
        admin.active_admin_tokens.clear()
        admin.revoked_admin_tokens.clear()

    def tearDown(self):
        admin.active_admin_tokens.clear()
        admin.revoked_admin_tokens.clear()

    def test_signed_token_validates_on_another_replica_with_empty_memory(self):
        token = admin._issue_admin_session_token()
        # Simulate another pod that never saw /api/login (active_admin_tokens is empty)
        admin.active_admin_tokens.clear()
        self.assertTrue(admin.is_admin_session_token_valid(token))

    def test_tampered_and_expired_tokens_are_rejected(self):
        token = admin._issue_admin_session_token()
        tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
        self.assertFalse(admin.is_admin_session_token_valid(tampered))

        with patch.object(admin.time, "time", return_value=int(time.time()) + admin.ADMIN_SESSION_TTL_SECONDS + 10):
            self.assertFalse(admin.is_admin_session_token_valid(token))

    def test_password_change_invalidates_existing_tokens(self):
        token = admin._issue_admin_session_token()
        self.assertTrue(admin.is_admin_session_token_valid(token))

        with patch.object(admin.config, "_config", {"global": {"admin_username": "admin", "admin_password": "new-secret-password"}}):
            self.assertFalse(admin.is_admin_session_token_valid(token))

    def test_revoked_token_is_rejected(self):
        token = admin._issue_admin_session_token()
        admin.revoked_admin_tokens.add(token)
        self.assertFalse(admin.is_admin_session_token_valid(token))


if __name__ == "__main__":
    unittest.main()
