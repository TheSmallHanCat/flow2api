from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.core import auth


class TestConstantTimeAuth(unittest.TestCase):
    def test_verify_api_key_matches_and_rejects_empty_or_mismatch(self):
        with patch.object(auth, "config", SimpleNamespace(api_key="secret-api-key-123")):
            self.assertTrue(auth.AuthManager.verify_api_key("secret-api-key-123"))
            self.assertFalse(auth.AuthManager.verify_api_key("secret-api-key-124"))
            self.assertFalse(auth.AuthManager.verify_api_key(""))
            self.assertFalse(auth.AuthManager.verify_api_key(None))  # type: ignore[arg-type]

        with patch.object(auth, "config", SimpleNamespace(api_key="")):
            self.assertFalse(auth.AuthManager.verify_api_key(""))

    def test_verify_admin_uses_constant_time_comparison_without_short_circuit(self):
        calls = []
        real_compare = auth.hmac.compare_digest

        def spy_compare(a, b):
            calls.append((a, b))
            return real_compare(a, b)

        fake_cfg = SimpleNamespace(admin_username="admin", admin_password="super-secret")
        with (
            patch.object(auth, "config", fake_cfg),
            patch.object(auth.hmac, "compare_digest", side_effect=spy_compare),
        ):
            self.assertTrue(auth.AuthManager.verify_admin("admin", "super-secret"))
            self.assertEqual(len(calls), 2)

            calls.clear()
            # Even when username does not match, password comparison still runs
            self.assertFalse(auth.AuthManager.verify_admin("wrong", "super-secret"))
            self.assertEqual(len(calls), 2)

            calls.clear()
            self.assertFalse(auth.AuthManager.verify_admin("admin", "wrong"))
            self.assertEqual(len(calls), 2)

    def test_verify_handles_unicode_credentials(self):
        fake_cfg = SimpleNamespace(admin_username="관리자", admin_password="비밀번호🔑")
        with patch.object(auth, "config", fake_cfg):
            self.assertTrue(auth.AuthManager.verify_admin("관리자", "비밀번호🔑"))
            self.assertFalse(auth.AuthManager.verify_admin("관리자", "비밀번호"))

    def test_verify_admin_rejects_empty_provided_or_expected_credentials(self):
        with patch.object(
            auth, "config", SimpleNamespace(admin_username="admin", admin_password="secret")
        ):
            self.assertFalse(auth.AuthManager.verify_admin("", "secret"))
            self.assertFalse(auth.AuthManager.verify_admin("admin", ""))
            self.assertFalse(auth.AuthManager.verify_admin("", ""))
            self.assertFalse(auth.AuthManager.verify_admin(None, "secret"))  # type: ignore[arg-type]
            self.assertFalse(auth.AuthManager.verify_admin("admin", None))  # type: ignore[arg-type]

        with patch.object(
            auth, "config", SimpleNamespace(admin_username="admin", admin_password="")
        ):
            self.assertFalse(auth.AuthManager.verify_admin("admin", ""))

        with patch.object(
            auth, "config", SimpleNamespace(admin_username="", admin_password="secret")
        ):
            self.assertFalse(auth.AuthManager.verify_admin("", "secret"))

        with patch.object(
            auth, "config", SimpleNamespace(admin_username="", admin_password="")
        ):
            self.assertFalse(auth.AuthManager.verify_admin("", ""))

        with patch.object(
            auth, "config", SimpleNamespace(admin_username=None, admin_password=None)
        ):
            self.assertFalse(auth.AuthManager.verify_admin("admin", "secret"))


if __name__ == "__main__":
    unittest.main()
