import json
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from curl_cffi import CurlInfo
from curl_cffi.requests.cookies import CurlMorsel

from src.core.database import Database
from src.core.models import Token
from src.services.browser_cookie_utils import (
    DBSC_BOUND_SESSION_COOKIE_NAMES,
    detect_dbsc_bound_session_cookies,
)
from src.services.protocol_login import ProtocolLogin, _cookie_jar
from src.services.token_manager import TokenManager

EMAIL = "account@example.com"
PAGE = 'boq_labs-ai-sandbox-frontend_ "oPEP7c":"account@example.com"'

SECRET_1PSIDRTS = "secret-1psidrts-do-not-log-111"
SECRET_3PSIDRTS = "secret-3psidrts-do-not-log-333"
SECRET_1PSIDTS_OLD = "secret-1psidts-old-do-not-log"
SECRET_1PSIDTS_NEW = "secret-1psidts-new-do-not-log"
SECRET_SIDCC_OLD = "secret-sidcc-old-do-not-log"
SECRET_SIDCC_NEW = "secret-sidcc-new-do-not-log"
SECRET_1PSIDCC_OLD = "secret-1psidcc-old-do-not-log"
SECRET_1PSIDCC_NEW = "secret-1psidcc-new-do-not-log"
ALL_SECRETS = (
    SECRET_1PSIDRTS,
    SECRET_3PSIDRTS,
    SECRET_1PSIDTS_OLD,
    SECRET_1PSIDTS_NEW,
    SECRET_SIDCC_OLD,
    SECRET_SIDCC_NEW,
    SECRET_1PSIDCC_OLD,
    SECRET_1PSIDCC_NEW,
)


def _make_cookie_list(*, include_dbsc: bool = False, psidts: str = SECRET_1PSIDTS_OLD, sidcc: str = SECRET_SIDCC_OLD, psidcc: str = SECRET_1PSIDCC_OLD):
    items = [
        {
            "name": "OSID",
            "value": "flow-osid-val",
            "domain": "flow.google.com",
            "hostOnly": True,
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
        {
            "name": "SID",
            "value": "google-sid-val",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
        },
        {
            "name": "__Secure-1PSID",
            "value": "google-1psid-val",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
    ]
    if psidts:
        items.append(
            {
                "name": "__Secure-1PSIDTS",
                "value": psidts,
                "domain": ".google.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
            }
        )
    if sidcc:
        items.append(
            {
                "name": "SIDCC",
                "value": sidcc,
                "domain": ".google.com",
                "path": "/",
                "secure": False,
            }
        )
    if psidcc:
        items.append(
            {
                "name": "__Secure-1PSIDCC",
                "value": psidcc,
                "domain": ".google.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
            }
        )
    if include_dbsc:
        items.extend(
            [
                {
                    "name": "__Secure-3PSIDRTS",
                    "value": SECRET_3PSIDRTS,
                    "domain": ".google.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                },
                {
                    "name": "__Secure-1PSIDRTS",
                    "value": SECRET_1PSIDRTS,
                    "domain": ".google.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                },
            ]
        )
    return items


def _jar_to_curl_lines(raw_cookies: str):
    jar = _cookie_jar(raw_cookies)
    return [
        (
            ("#HttpOnly_" if c.has_nonstandard_attr("HttpOnly") else "")
            + CurlMorsel.from_cookiejar_cookie(c).to_curl_format()
        ).encode()
        for c in jar
    ]


class DetectDbscCookieUtilsTests(unittest.TestCase):
    def test_constant_contains_expected_dbsc_cookie_names(self):
        self.assertEqual(
            DBSC_BOUND_SESSION_COOKIE_NAMES,
            frozenset({"__Secure-1PSIDRTS", "__Secure-3PSIDRTS"}),
        )

    def test_empty_and_invalid_inputs_return_empty(self):
        for raw in (
            None,
            "",
            "   ",
            "{invalid json",
            "[not valid",
            "no-equals-here",
            12345,
            [],
            {},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(detect_dbsc_bound_session_cookies(raw), [])

    def test_non_dbsc_cookies_return_empty(self):
        raw_json = json.dumps(_make_cookie_list(include_dbsc=False))
        self.assertEqual(detect_dbsc_bound_session_cookies(raw_json), [])
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                "OSID=flow; SID=sid; __Secure-1PSIDTS=ts; SIDCC=cc; __Secure-1PSIDCC=1cc"
            ),
            [],
        )

    def test_detects_dbsc_cookies_in_json_list_and_envelope_sorted_unique(self):
        items = _make_cookie_list(include_dbsc=True)
        items.append(dict(items[-1]))  # duplicate __Secure-1PSIDRTS
        self.assertEqual(
            detect_dbsc_bound_session_cookies(json.dumps(items)),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies({"cookies": items}),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )

    def test_detects_dbsc_cookies_in_cookie_header_and_multiline_text(self):
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                f"Cookie: OSID=a; __Secure-3PSIDRTS={SECRET_3PSIDRTS}; "
                f"__Secure-1PSIDRTS={SECRET_1PSIDRTS}; __Secure-1PSIDRTS={SECRET_1PSIDRTS}"
            ),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                f"OSID=a\n__Secure-1PSIDRTS={SECRET_1PSIDRTS}"
            ),
            ["__Secure-1PSIDRTS"],
        )
        # Empty/cleared DBSC cookie should not trigger
        self.assertEqual(
            detect_dbsc_bound_session_cookies("OSID=a; __Secure-1PSIDRTS=; SID=b"),
            [],
        )

    def test_detects_dbsc_cookies_in_name_value_map_and_cookie_jar(self):
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                json.dumps({"OSID": "a", "__Secure-1PSIDRTS": SECRET_1PSIDRTS})
            ),
            ["__Secure-1PSIDRTS"],
        )
        jar = _cookie_jar(json.dumps(_make_cookie_list(include_dbsc=True)))
        self.assertEqual(
            detect_dbsc_bound_session_cookies(jar),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies(list(jar)),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )


class ProtocolLoginDbscDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def _run_login(
        self,
        *,
        input_cookies: str,
        post_response=None,
        post_side_effect=None,
        get_cookies: str,
    ):
        get_response = types.SimpleNamespace(
            text=PAGE,
            url="https://flow.google.com/projects",
            status_code=200,
            headers={},
            infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(get_cookies)},
        )
        session = MagicMock()
        session.__aenter__.return_value = session
        session.curl_options = {}
        if post_side_effect is not None:
            session.post = AsyncMock(side_effect=post_side_effect)
        else:
            session.post = AsyncMock(return_value=post_response)
        session.get = AsyncMock(return_value=get_response)

        with (
            patch("src.services.protocol_login.AsyncSession", return_value=session),
            patch("src.services.protocol_login.debug_logger.log_warning") as log_warning,
        ):
            result = await ProtocolLogin().login(input_cookies, email=EMAIL)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        return result, warnings

    def _assert_no_secrets_logged(self, messages):
        combined = "\n".join(messages)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, combined)

    async def test_warns_when_dbsc_psidrts_cookies_are_present(self):
        raw = json.dumps(_make_cookie_list(include_dbsc=True))
        post_resp = types.SimpleNamespace(
            status_code=200,
            infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(raw)},
        )
        result, warnings = await self._run_login(
            input_cookies=raw,
            post_response=post_resp,
            get_cookies=raw,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["email"], EMAIL)
        self.assertEqual(
            result["dbsc_cookies"], ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"]
        )
        self.assertIn("dbsc_warning", result)
        self.assertTrue(
            any(
                "__Secure-1PSIDRTS" in msg
                and "__Secure-3PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        self._assert_no_secrets_logged(warnings)

    async def test_warns_when_rotate_updates_sidcc_without_rotating_psidts_via_post_infos(
        self,
    ):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        post_resp = types.SimpleNamespace(
            status_code=200,
            infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(after)},
        )
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=post_resp,
            get_cookies=after,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_cookies", result)
        self.assertIn("dbsc_warning", result)
        unrotated_warnings = [
            msg
            for msg in warnings
            if "__Secure-1PSIDTS" in msg and "SIDCC" in msg and "DBSC" in msg
        ]
        # Logged once via post_resp COOKIELIST, not duplicated after session.get
        self.assertEqual(len(unrotated_warnings), 1)
        self.assertIn("__Secure-1PSIDCC", unrotated_warnings[0])
        self._assert_no_secrets_logged(warnings)

    async def test_warns_when_rotate_updates_sidcc_without_rotating_psidts_via_get_infos(
        self,
    ):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        # RotateCookies mock returns 200 without infos; session.get provides COOKIELIST
        post_resp = types.SimpleNamespace(status_code=200)
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=post_resp,
            get_cookies=after,
        )
        self.assertTrue(result["success"])
        self.assertIn("dbsc_warning", result)
        self.assertTrue(
            any(
                "__Secure-1PSIDTS" in msg and "SIDCC" in msg and "DBSC" in msg
                for msg in warnings
            )
        )
        self._assert_no_secrets_logged(warnings)

    async def test_no_warning_when_rotate_rotates_psidts_normally(self):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_NEW,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        post_resp = types.SimpleNamespace(
            status_code=200,
            infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(after)},
        )
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=post_resp,
            get_cookies=after,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_cookies", result)
        self.assertNotIn("dbsc_warning", result)
        self.assertEqual(warnings, [])

    async def test_no_warning_when_rotate_returns_error_or_no_sidcc_change(self):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after_sidcc_changed = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        for status_code in (400, 403, 500):
            with self.subTest(status_code=status_code):
                result, warnings = await self._run_login(
                    input_cookies=before,
                    post_response=types.SimpleNamespace(status_code=status_code),
                    get_cookies=after_sidcc_changed,
                )
                self.assertTrue(result["success"])
                self.assertNotIn("dbsc_warning", result)
                self.assertFalse(any("DBSC" in msg for msg in warnings))

        # HTTP 200 without any SIDCC change should not trigger a false warning
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=types.SimpleNamespace(
                status_code=200,
                infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(before)},
            ),
            get_cookies=before,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_warning", result)
        self.assertEqual(warnings, [])

        # Missing __Secure-1PSIDTS before rotation should not trigger a false warning
        no_psidts_before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        no_psidts_after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        result, warnings = await self._run_login(
            input_cookies=no_psidts_before,
            post_response=types.SimpleNamespace(
                status_code=200,
                infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(no_psidts_after)},
            ),
            get_cookies=no_psidts_after,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_warning", result)
        self.assertEqual(warnings, [])


class TokenManagerDbscWarningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(db_path=self.temp.name + "/flow.db")
        await self.db.init_db()
        self.flow = MagicMock()
        self.flow.FRONTEND_ACCESS_TOKEN = "flow-frontend-cookie"
        self.flow.proxy_manager = None
        self.flow.get_request_fingerprint.return_value = None
        self.flow.get_updated_flow_cookies.side_effect = lambda original: original
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "flow-frontend-cookie",
                "expires": "2026-12-01T00:00:00Z",
                "user": {"email": EMAIL, "name": "account"},
                "credits": 10,
                "userPaygateTier": "PAYGATE_TIER_ONE",
            }
        )
        self.flow.get_credits = AsyncMock(
            return_value={"credits": 10, "userPaygateTier": "PAYGATE_TIER_ONE"}
        )
        self.flow.create_project = AsyncMock(return_value="project-1")
        self.manager = TokenManager(self.db, self.flow)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_add_token_warns_on_dbsc_cookies_without_failing_or_leaking_values(
        self,
    ):
        dbsc_cookies = json.dumps(_make_cookie_list(include_dbsc=True))
        with (
            patch("src.services.token_manager.config") as mock_config,
            patch("src.services.token_manager.debug_logger.log_warning") as log_warning,
        ):
            mock_config.personal_project_pool_size = 1
            token = await self.manager.add_token(
                st="",
                google_cookies=dbsc_cookies,
                login_account=EMAIL,
            )

        self.assertIsNotNone(token.id)
        self.assertEqual(token.email, EMAIL)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[ADD_TOKEN]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "__Secure-3PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(warnings))

    async def test_add_token_does_not_warn_on_non_dbsc_cookies(self):
        clean_cookies = json.dumps(_make_cookie_list(include_dbsc=False))
        with (
            patch("src.services.token_manager.config") as mock_config,
            patch("src.services.token_manager.debug_logger.log_warning") as log_warning,
        ):
            mock_config.personal_project_pool_size = 1
            token = await self.manager.add_token(
                st="",
                google_cookies=clean_cookies,
                login_account=EMAIL,
            )

        self.assertIsNotNone(token.id)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertFalse(any("DBSC" in msg for msg in warnings))

    async def test_update_token_warns_on_dbsc_cookies_without_failing_or_leaking_values(
        self,
    ):
        clean_cookies = json.dumps(_make_cookie_list(include_dbsc=False))
        dbsc_cookies = json.dumps(_make_cookie_list(include_dbsc=True))
        token_id = await self.db.add_token(
            Token(
                st="frontend-init",
                at="flow-frontend-cookie",
                email=EMAIL,
                google_cookies=clean_cookies,
                login_account=EMAIL,
            )
        )
        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            await self.manager.update_token(token_id, google_cookies=dbsc_cookies)

        saved = await self.db.get_token(token_id)
        self.assertEqual(saved.google_cookies, dbsc_cookies)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[UPDATE_TOKEN]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(warnings))

    async def test_save_refreshed_cookies_warns_on_dbsc_cookies_without_leaking_values(
        self,
    ):
        clean_cookies = json.dumps(_make_cookie_list(include_dbsc=False))
        dbsc_cookies = json.dumps(_make_cookie_list(include_dbsc=True))
        token_id = await self.db.add_token(
            Token(
                st="frontend-init",
                at="flow-frontend-cookie",
                email=EMAIL,
                google_cookies=clean_cookies,
                login_account=EMAIL,
            )
        )
        token = await self.db.get_token(token_id)
        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            new_st = await self.manager._save_refreshed_cookies(
                token_id,
                token,
                {"google_cookies": dbsc_cookies, "email": EMAIL},
            )

        self.assertTrue(new_st.startswith("frontend-"))
        saved = await self.db.get_token(token_id)
        self.assertEqual(saved.google_cookies, dbsc_cookies)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[COOKIE_REFRESH]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(warnings))


if __name__ == "__main__":
    unittest.main()
