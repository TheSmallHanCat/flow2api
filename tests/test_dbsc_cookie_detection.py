from http.cookiejar import Cookie, CookieJar
import json
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from curl_cffi import CurlInfo
from curl_cffi.requests import Cookies
from curl_cffi.requests.cookies import CurlMorsel

from src.core.database import Database
from src.core.models import Token
from src.services.browser_cookie_utils import (
    DBSC_BOUND_SESSION_COOKIE_NAMES,
    build_dbsc_cookie_digest,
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
SECRET_3PSIDTS_OLD = "secret-3psidts-old-do-not-log"
SECRET_3PSIDTS_NEW = "secret-3psidts-new-do-not-log"
SECRET_SIDCC_OLD = "secret-sidcc-old-do-not-log"
SECRET_SIDCC_NEW = "secret-sidcc-new-do-not-log"
SECRET_1PSIDCC_OLD = "secret-1psidcc-old-do-not-log"
SECRET_1PSIDCC_NEW = "secret-1psidcc-new-do-not-log"
ALL_SECRETS = (
    SECRET_1PSIDRTS,
    SECRET_3PSIDRTS,
    SECRET_1PSIDTS_OLD,
    SECRET_1PSIDTS_NEW,
    SECRET_3PSIDTS_OLD,
    SECRET_3PSIDTS_NEW,
    SECRET_SIDCC_OLD,
    SECRET_SIDCC_NEW,
    SECRET_1PSIDCC_OLD,
    SECRET_1PSIDCC_NEW,
)


def _make_cookie_list(
    *,
    include_dbsc: bool = False,
    psidts: str = SECRET_1PSIDTS_OLD,
    psidts3: str = "",
    sidcc: str = SECRET_SIDCC_OLD,
    psidcc: str = SECRET_1PSIDCC_OLD,
):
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
    if psidts3:
        items.append(
            {
                "name": "__Secure-3PSIDTS",
                "value": psidts3,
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

    def test_case_sensitivity_excludes_lowercase_dbsc_names(self):
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                f"OSID=a; __secure-1psidrts={SECRET_1PSIDRTS}; __secure-3psidrts={SECRET_3PSIDRTS}"
            ),
            [],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                json.dumps(
                    [
                        {
                            "name": "__secure-1psidrts",
                            "value": SECRET_1PSIDRTS,
                            "domain": ".google.com",
                        },
                        {
                            "name": "__Secure-1PSIDRTS",
                            "value": SECRET_1PSIDRTS,
                            "domain": ".google.com",
                        },
                    ]
                )
            ),
            ["__Secure-1PSIDRTS"],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                {"__secure-1psidrts": SECRET_1PSIDRTS}
            ),
            [],
        )

    def test_partitioned_dbsc_cookies_are_excluded_across_all_input_types(self):
        partitioned_json = json.dumps(
            [
                {
                    "name": "__Secure-1PSIDRTS",
                    "value": SECRET_1PSIDRTS,
                    "domain": ".google.com",
                    "partitionKey": {"topLevelSite": "https://other.example"},
                },
                {
                    "name": "__Secure-3PSIDRTS",
                    "value": SECRET_3PSIDRTS,
                    "domain": ".google.com",
                    "partitioned": True,
                },
            ]
        )
        self.assertEqual(detect_dbsc_bound_session_cookies(partitioned_json), [])
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                {"cookies": json.loads(partitioned_json)}
            ),
            [],
        )
        self.assertEqual(
            detect_dbsc_bound_session_cookies(
                {
                    "name": "__Secure-1PSIDRTS",
                    "value": SECRET_1PSIDRTS,
                    "partitionKey": "https://other.example",
                }
            ),
            [],
        )

        # Partitioned Cookie inside a CookieJar (both nonstandard attr and attribute)
        jar = CookieJar()
        part_cookie_rest = Cookie(
            version=0,
            name="__Secure-1PSIDRTS",
            value=SECRET_1PSIDRTS,
            port=None,
            port_specified=False,
            domain=".google.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={"Partitioned": None},
        )
        part_cookie_attr = Cookie(
            version=0,
            name="__Secure-3PSIDRTS",
            value=SECRET_3PSIDRTS,
            port=None,
            port_specified=False,
            domain=".google.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
        )
        part_cookie_attr.partitionKey = {"topLevelSite": "https://other.example"}
        jar.set_cookie(part_cookie_rest)
        jar.set_cookie(part_cookie_attr)
        self.assertEqual(detect_dbsc_bound_session_cookies(jar), [])

        # Generic iterable with partitioned cookie objects and dicts
        iterable = (
            item
            for item in (
                types.SimpleNamespace(
                    name="__Secure-1PSIDRTS",
                    value=SECRET_1PSIDRTS,
                    partitioned=True,
                ),
                {
                    "name": "__Secure-3PSIDRTS",
                    "value": SECRET_3PSIDRTS,
                    "partitionKeyOpaque": True,
                },
            )
        )
        self.assertEqual(detect_dbsc_bound_session_cookies(iterable), [])

    def test_detects_dbsc_cookies_in_curl_cffi_cookies_and_generic_iterables(self):
        jar = _cookie_jar(json.dumps(_make_cookie_list(include_dbsc=True)))

        # Real curl_cffi.requests.Cookies container (.jar attribute)
        curl_cookies = Cookies(jar)
        self.assertEqual(
            detect_dbsc_bound_session_cookies(curl_cookies),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )

        # Custom .jar wrapper
        jar_wrapper = types.SimpleNamespace(jar=jar)
        self.assertEqual(
            detect_dbsc_bound_session_cookies(jar_wrapper),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )

        # Generic custom iterable yielding Cookie objects, dicts, and (name, value) pairs
        class CustomCookieIterable:
            def __iter__(self):
                yield ("__Secure-3PSIDRTS", SECRET_3PSIDRTS)
                yield types.SimpleNamespace(
                    name="__Secure-1PSIDRTS", value=SECRET_1PSIDRTS
                )
                yield ("__Secure-1PSIDRTS", "")  # empty ignored

        self.assertEqual(
            detect_dbsc_bound_session_cookies(CustomCookieIterable()),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )

        # Generator yielding (name, value) pairs
        gen = (pair for pair in [("OSID", "flow"), ("__Secure-1PSIDRTS", SECRET_1PSIDRTS)])
        self.assertEqual(
            detect_dbsc_bound_session_cookies(gen),
            ["__Secure-1PSIDRTS"],
        )

    def test_expired_dbsc_cookie_tombstones_are_ignored(self):
        past_ts = int(time.time()) - 3600
        future_ts = int(time.time()) + 3600

        # JSON cookie list with expired expires / expirationDate tombstones
        expired_list = [
            {
                "name": "__Secure-1PSIDRTS",
                "value": SECRET_1PSIDRTS,
                "domain": ".google.com",
                "expires": past_ts,
            },
            {
                "name": "__Secure-3PSIDRTS",
                "value": SECRET_3PSIDRTS,
                "domain": ".google.com",
                "expirationDate": past_ts,
            },
        ]
        self.assertEqual(detect_dbsc_bound_session_cookies(json.dumps(expired_list)), [])
        self.assertEqual(build_dbsc_cookie_digest(json.dumps(expired_list)), "")
        self.assertEqual(
            detect_dbsc_bound_session_cookies({"cookies": expired_list}), []
        )
        self.assertEqual(detect_dbsc_bound_session_cookies(expired_list[0]), [])

        # Mixed expired + active DBSC cookie keeps only active one
        mixed = [
            expired_list[0],
            {
                "name": "__Secure-3PSIDRTS",
                "value": SECRET_3PSIDRTS,
                "domain": ".google.com",
                "expirationDate": future_ts,
            },
        ]
        self.assertEqual(
            detect_dbsc_bound_session_cookies(json.dumps(mixed)),
            ["__Secure-3PSIDRTS"],
        )
        self.assertTrue(bool(build_dbsc_cookie_digest(json.dumps(mixed))))

        # Session cookie mappings with expires=0 or -1 still count as active (matching _cookie_mapping_matches_url)
        session_mappings = [
            {
                "name": "__Secure-1PSIDRTS",
                "value": SECRET_1PSIDRTS,
                "domain": ".google.com",
                "expires": -1,
            },
            {
                "name": "__Secure-3PSIDRTS",
                "value": SECRET_3PSIDRTS,
                "domain": ".google.com",
                "expirationDate": 0,
            },
        ]
        self.assertEqual(
            detect_dbsc_bound_session_cookies(session_mappings),
            ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"],
        )

        # CookieJar containing expired Cookie tombstones (epoch 0 and past timestamp)
        jar = CookieJar()
        for cname, cval, cexp in (
            ("__Secure-1PSIDRTS", SECRET_1PSIDRTS, 0),
            ("__Secure-3PSIDRTS", SECRET_3PSIDRTS, past_ts),
        ):
            jar.set_cookie(
                Cookie(
                    version=0,
                    name=cname,
                    value=cval,
                    port=None,
                    port_specified=False,
                    domain=".google.com",
                    domain_specified=True,
                    domain_initial_dot=True,
                    path="/",
                    path_specified=True,
                    secure=True,
                    expires=cexp,
                    discard=False,
                    comment=None,
                    comment_url=None,
                    rest={},
                )
            )
        self.assertEqual(detect_dbsc_bound_session_cookies(jar), [])
        self.assertEqual(build_dbsc_cookie_digest(jar), "")
        self.assertEqual(detect_dbsc_bound_session_cookies(list(jar)), [])

        # Generic iterable with expired object
        expired_iter = (
            item
            for item in (
                types.SimpleNamespace(
                    name="__Secure-1PSIDRTS",
                    value=SECRET_1PSIDRTS,
                    expires=past_ts,
                ),
                types.SimpleNamespace(
                    name="__Secure-3PSIDRTS",
                    value=SECRET_3PSIDRTS,
                    expirationDate=past_ts,
                ),
            )
        )
        self.assertEqual(detect_dbsc_bound_session_cookies(expired_iter), [])


class ProtocolLoginDbscDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def _run_login(
        self,
        *,
        input_cookies: str,
        post_response=None,
        post_side_effect=None,
        get_cookies: str,
        post_session_cookies: str = "",
        emit_dbsc_warning: bool = True,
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
        session.cookies = Cookies(_cookie_jar(input_cookies))
        if post_side_effect is not None:
            session.post = AsyncMock(side_effect=post_side_effect)
        else:
            async def _post(*args, **kwargs):
                if post_session_cookies:
                    session.cookies = Cookies(_cookie_jar(post_session_cookies))
                return post_response

            session.post = AsyncMock(side_effect=_post)
        session.get = AsyncMock(return_value=get_response)

        with (
            patch("src.services.protocol_login.AsyncSession", return_value=session),
            patch("src.services.protocol_login.debug_logger.log_warning") as log_warning,
        ):
            result = await ProtocolLogin().login(
                input_cookies,
                email=EMAIL,
                emit_dbsc_warning=emit_dbsc_warning,
            )
        warnings = [call.args[0] for call in log_warning.call_args_list]
        return result, warnings

    def _assert_no_secrets_logged(self, messages, result=None):
        parts = list(messages)
        if isinstance(result, dict):
            if "dbsc_cookies" in result:
                parts.append(json.dumps(result["dbsc_cookies"]))
            if "dbsc_warning" in result:
                parts.append(str(result["dbsc_warning"]))
        combined = "\n".join(parts)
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
        self._assert_no_secrets_logged(warnings, result=result)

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
        self._assert_no_secrets_logged(warnings, result=result)

    async def test_warns_when_only_3psidts_is_present_and_unrotated(self):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                psidts3=SECRET_3PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                psidts3=SECRET_3PSIDTS_OLD,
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
        self.assertIn("dbsc_warning", result)
        self.assertIn("__Secure-3PSIDTS", result["dbsc_warning"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("__Secure-3PSIDTS", warnings[0])
        self._assert_no_secrets_logged(warnings, result=result)

    async def test_warns_when_psidts_is_cleared_while_sidcc_rotates(self):
        before = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                psidts3=SECRET_3PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                psidts3="",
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
        self.assertIn("dbsc_warning", result)
        self.assertIn("__Secure-1PSIDTS", result["dbsc_warning"])
        self.assertIn("__Secure-3PSIDTS", result["dbsc_warning"])
        self.assertEqual(len(warnings), 1)
        self._assert_no_secrets_logged(warnings, result=result)

    async def test_fallback_no_false_positive_and_no_duplicate_when_rts_present(self):
        # POST 200 without COOKIELIST + GET with unchanged SIDCC -> NO warning
        before_clean = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        result, warnings = await self._run_login(
            input_cookies=before_clean,
            post_response=types.SimpleNamespace(status_code=200),
            get_cookies=before_clean,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_warning", result)
        self.assertEqual(warnings, [])

        # RTS already present + POST 200 without COOKIELIST + GET SIDCC rotated -> single warning only
        before_rts = json.dumps(
            _make_cookie_list(
                include_dbsc=True,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after_rts_sidcc_changed = json.dumps(
            _make_cookie_list(
                include_dbsc=True,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        result_fb, warnings_fb = await self._run_login(
            input_cookies=before_rts,
            post_response=types.SimpleNamespace(status_code=200),
            get_cookies=after_rts_sidcc_changed,
        )
        self.assertTrue(result_fb["success"])
        self.assertEqual(
            result_fb["dbsc_cookies"], ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"]
        )
        self.assertIn("dbsc_warning", result_fb)
        self.assertEqual(len(warnings_fb), 1)
        self.assertIn("__Secure-1PSIDRTS", warnings_fb[0])
        self._assert_no_secrets_logged(warnings_fb, result=result_fb)

        # RTS already present + POST 200 WITH COOKIELIST and SIDCC rotated -> single warning only
        result_post, warnings_post = await self._run_login(
            input_cookies=before_rts,
            post_response=types.SimpleNamespace(
                status_code=200,
                infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(after_rts_sidcc_changed)},
            ),
            get_cookies=after_rts_sidcc_changed,
        )
        self.assertTrue(result_post["success"])
        self.assertEqual(len(warnings_post), 1)
        self.assertIn("__Secure-1PSIDRTS", warnings_post[0])
        self._assert_no_secrets_logged(warnings_post, result=result_post)

    async def test_projects_get_rotation_without_rotate_cookielist_does_not_false_positive(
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
        after_projects = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        # RotateCookies returns 200 without COOKIELIST and leaves session.cookies unchanged;
        # only the subsequent GET /projects rotates SIDCC. Must NOT false-positive.
        post_resp = types.SimpleNamespace(status_code=200)
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=post_resp,
            get_cookies=after_projects,
        )
        self.assertTrue(result["success"])
        self.assertNotIn("dbsc_warning", result)
        self.assertEqual(warnings, [])

    async def test_warns_when_rotate_without_cookielist_updates_session_cookies_jar(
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
        after_rotate = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        # RotateCookies returns 200 without COOKIELIST, but updates session.cookies immediately
        # after POST (before /projects GET).
        post_resp = types.SimpleNamespace(status_code=200)
        result, warnings = await self._run_login(
            input_cookies=before,
            post_response=post_resp,
            post_session_cookies=after_rotate,
            get_cookies=after_rotate,
        )
        self.assertTrue(result["success"])
        self.assertIn("dbsc_warning", result)
        self.assertEqual(len(warnings), 1)
        self.assertIn("__Secure-1PSIDTS", warnings[0])
        self.assertIn("SIDCC", warnings[0])
        self.assertIn("DBSC", warnings[0])
        self._assert_no_secrets_logged(warnings, result=result)

    async def test_emit_dbsc_warning_false_suppresses_protocol_login_log_but_returns_fields(
        self,
    ):
        raw = json.dumps(_make_cookie_list(include_dbsc=True))
        post_resp = types.SimpleNamespace(
            status_code=200,
            infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(raw)},
        )
        result, warnings = await self._run_login(
            input_cookies=raw,
            post_response=post_resp,
            get_cookies=raw,
            emit_dbsc_warning=False,
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            result["dbsc_cookies"], ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"]
        )
        self.assertIn("dbsc_warning", result)
        self.assertEqual(warnings, [])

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

        # __Secure-3PSIDTS rotating cleanly should also produce no warning
        before_3p = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                psidts3=SECRET_3PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after_3p = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts="",
                psidts3=SECRET_3PSIDTS_NEW,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_NEW,
            )
        )
        result_3p, warnings_3p = await self._run_login(
            input_cookies=before_3p,
            post_response=types.SimpleNamespace(
                status_code=200,
                infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(after_3p)},
            ),
            get_cookies=after_3p,
        )
        self.assertTrue(result_3p["success"])
        self.assertNotIn("dbsc_warning", result_3p)
        self.assertEqual(warnings_3p, [])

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

    async def test_add_and_update_token_warn_on_cookie_header_string_input(self):
        header_cookies = (
            f"Cookie: OSID=flow-osid-val; SID=google-sid-val; "
            f"__Secure-1PSID=google-1psid-val; __Secure-1PSIDRTS={SECRET_1PSIDRTS}"
        )
        with (
            patch("src.services.token_manager.config") as mock_config,
            patch("src.services.token_manager.debug_logger.log_warning") as log_warning,
        ):
            mock_config.personal_project_pool_size = 1
            token = await self.manager.add_token(
                st="",
                google_cookies=header_cookies,
                login_account=EMAIL,
            )

        self.assertIsNotNone(token.id)
        add_warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[ADD_TOKEN]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "DBSC" in msg
                for msg in add_warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(add_warnings))

        updated_header = (
            f"Cookie: OSID=flow-osid-val; SID=google-sid-val; "
            f"__Secure-3PSIDRTS={SECRET_3PSIDRTS}"
        )
        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            await self.manager.update_token(token.id, google_cookies=updated_header)

        update_warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[UPDATE_TOKEN]" in msg
                and "__Secure-3PSIDRTS" in msg
                and "DBSC" in msg
                for msg in update_warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(update_warnings))

    async def test_persist_rotated_cookies_warns_when_dbsc_cookies_appear(self):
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
        self.flow.get_updated_flow_cookies.side_effect = lambda _orig: dbsc_cookies

        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            persisted = await self.manager.persist_rotated_cookies(token)

        self.assertEqual(persisted, dbsc_cookies)
        saved = await self.db.get_token(token_id)
        self.assertEqual(saved.google_cookies, dbsc_cookies)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[COOKIE_PERSIST]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "__Secure-3PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(warnings))

    async def test_do_refresh_at_warns_when_rotated_cookies_contain_dbsc(self):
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
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "flow-frontend-cookie",
                "expires": "2026-12-01T00:00:00Z",
                "google_cookies": dbsc_cookies,
                "credits": 10,
                "userPaygateTier": "PAYGATE_TIER_ONE",
            }
        )

        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            ok = await self.manager._do_refresh_at(token_id, token.st, token)

        self.assertTrue(ok)
        saved = await self.db.get_token(token_id)
        self.assertEqual(saved.google_cookies, dbsc_cookies)
        warnings = [call.args[0] for call in log_warning.call_args_list]
        self.assertTrue(
            any(
                "[AT_REFRESH]" in msg
                and "__Secure-1PSIDRTS" in msg
                and "__Secure-3PSIDRTS" in msg
                and "DBSC" in msg
                for msg in warnings
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(warnings))

    async def test_dbsc_warning_dedupes_identical_cookies_and_re_warns_on_change(self):
        dbsc_cookies = json.dumps(_make_cookie_list(include_dbsc=True))
        clean_cookies = json.dumps(_make_cookie_list(include_dbsc=False))
        updated_dbsc_cookies = json.dumps(
            [
                (
                    {**c, "value": "rotated-rts-value"}
                    if c["name"] == "__Secure-1PSIDRTS"
                    else c
                )
                for c in _make_cookie_list(include_dbsc=True)
            ]
        )
        with patch("src.services.token_manager.debug_logger.log_warning") as log_warning:
            self.manager._warn_if_dbsc_cookies(
                dbsc_cookies, context="COOKIE_PERSIST", token_id=7, email=EMAIL
            )
            self.manager._warn_if_dbsc_cookies(
                dbsc_cookies, context="COOKIE_PERSIST", token_id=7, email=EMAIL
            )
            self.assertEqual(log_warning.call_count, 1)

            # Replacing with clean cookies clears the cached digest.
            self.manager._warn_if_dbsc_cookies(
                clean_cookies, context="COOKIE_PERSIST", token_id=7, email=EMAIL
            )
            self.assertEqual(log_warning.call_count, 1)

            # Re-introducing DBSC cookies or rotating their value logs again.
            self.manager._warn_if_dbsc_cookies(
                dbsc_cookies, context="COOKIE_PERSIST", token_id=7, email=EMAIL
            )
            self.assertEqual(log_warning.call_count, 2)
            self.manager._warn_if_dbsc_cookies(
                updated_dbsc_cookies, context="COOKIE_PERSIST", token_id=7, email=EMAIL
            )
            self.assertEqual(log_warning.call_count, 3)

    async def test_protocol_refresh_dedupes_dbsc_and_heuristic_warnings_without_protocol_login_spam(
        self,
    ):
        dbsc_cookies = json.dumps(_make_cookie_list(include_dbsc=True))
        token_id = await self.db.add_token(
            Token(
                st="frontend-init",
                at="flow-frontend-cookie",
                email=EMAIL,
                google_cookies=dbsc_cookies,
                login_account=EMAIL,
            )
        )

        def _make_session(post_cookies: str, get_cookies: str):
            session = MagicMock()
            session.__aenter__.return_value = session
            session.curl_options = {}
            session.cookies = Cookies(_cookie_jar(post_cookies))
            session.post = AsyncMock(
                return_value=types.SimpleNamespace(
                    status_code=200,
                    infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(post_cookies)},
                )
            )
            session.get = AsyncMock(
                return_value=types.SimpleNamespace(
                    text=PAGE,
                    url="https://flow.google.com/projects",
                    status_code=200,
                    headers={},
                    infos={CurlInfo.COOKIELIST: _jar_to_curl_lines(get_cookies)},
                )
            )
            return session

        # Periodic protocol refreshes on identical DBSC cookies emit ZERO [PROTOCOL_LOGIN]
        # logs and only ONE deduplicated [COOKIE_REFRESH] warning.
        with (
            patch(
                "src.services.protocol_login.AsyncSession",
                side_effect=lambda **kwargs: _make_session(dbsc_cookies, dbsc_cookies),
            ),
            patch("src.services.protocol_login.debug_logger.log_warning") as pl_warn,
            patch("src.services.token_manager.debug_logger.log_warning") as tm_warn,
        ):
            token1 = await self.db.get_token(token_id)
            st1 = await self.manager._try_protocol_refresh_st(token_id, token1)
            self.assertIsNotNone(st1)

            token2 = await self.db.get_token(token_id)
            st2 = await self.manager._try_protocol_refresh_st(token_id, token2)
            self.assertIsNotNone(st2)

        self.assertEqual(pl_warn.call_count, 0)
        tm_messages = [call.args[0] for call in tm_warn.call_args_list]
        self.assertEqual(len(tm_messages), 1)
        self.assertIn("[COOKIE_REFRESH]", tm_messages[0])
        self.assertIn("__Secure-1PSIDRTS", tm_messages[0])
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(tm_messages))

        # detect_account_identity also suppresses [PROTOCOL_LOGIN] log spam
        with (
            patch(
                "src.services.protocol_login.AsyncSession",
                side_effect=lambda **kwargs: _make_session(dbsc_cookies, dbsc_cookies),
            ),
            patch("src.services.protocol_login.debug_logger.log_warning") as pl_warn,
        ):
            identity = await self.manager.detect_account_identity(dbsc_cookies)
        self.assertEqual(identity["email"], EMAIL)
        self.assertEqual(pl_warn.call_count, 0)

        # Heuristic-only RotateCookies warning (no *PSIDRTS cookies) is also emitted
        # via TokenManager and deduplicated per token + warning state.
        before_heur = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_OLD,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after_heur = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_OLD,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        after_clean = json.dumps(
            _make_cookie_list(
                include_dbsc=False,
                psidts=SECRET_1PSIDTS_NEW,
                sidcc=SECRET_SIDCC_NEW,
                psidcc=SECRET_1PSIDCC_OLD,
            )
        )
        heur_token_id = await self.db.add_token(
            Token(
                st="frontend-heur",
                at="flow-frontend-cookie",
                email="heur@example.com",
                google_cookies=before_heur,
                login_account="heur@example.com",
            )
        )
        heur_page = 'boq_labs-ai-sandbox-frontend_ "oPEP7c":"heur@example.com"'

        def _make_heur_session(post_cookies: str, get_cookies: str):
            session = _make_session(post_cookies, get_cookies)
            session.get.return_value.text = heur_page
            return session

        with (
            patch(
                "src.services.protocol_login.AsyncSession",
                side_effect=[
                    _make_heur_session(after_heur, before_heur),
                    _make_heur_session(after_heur, before_heur),
                    _make_heur_session(after_clean, before_heur),
                    _make_heur_session(after_heur, before_heur),
                ],
            ),
            patch("src.services.protocol_login.debug_logger.log_warning") as pl_warn,
            patch("src.services.token_manager.debug_logger.log_warning") as tm_warn,
        ):
            # 1st refresh: heuristic triggers -> logged once
            t = await self.db.get_token(heur_token_id)
            self.assertIsNotNone(
                await self.manager._try_protocol_refresh_st(heur_token_id, t)
            )
            self.assertEqual(tm_warn.call_count, 1)

            # Intervening cookie-only check does not clear heuristic dedup state
            self.manager._warn_if_dbsc_cookies(
                before_heur,
                context="COOKIE_PERSIST",
                token_id=heur_token_id,
                email="heur@example.com",
            )
            self.assertEqual(tm_warn.call_count, 1)

            # 2nd refresh with identical heuristic warning -> deduplicated (no new log)
            t = await self.db.get_token(heur_token_id)
            self.assertIsNotNone(
                await self.manager._try_protocol_refresh_st(heur_token_id, t)
            )
            self.assertEqual(tm_warn.call_count, 1)

            # 3rd refresh rotates PSIDTS cleanly -> clears heuristic state
            t = await self.db.get_token(heur_token_id)
            self.assertIsNotNone(
                await self.manager._try_protocol_refresh_st(heur_token_id, t)
            )
            self.assertEqual(tm_warn.call_count, 1)

            # 4th refresh heuristic triggers again -> state changed, logs once again
            t = await self.db.get_token(heur_token_id)
            self.assertIsNotNone(
                await self.manager._try_protocol_refresh_st(heur_token_id, t)
            )
            self.assertEqual(tm_warn.call_count, 2)

        self.assertEqual(pl_warn.call_count, 0)
        heur_messages = [call.args[0] for call in tm_warn.call_args_list]
        self.assertTrue(
            all(
                "[COOKIE_REFRESH]" in msg
                and "__Secure-1PSIDTS" in msg
                and "SIDCC" in msg
                for msg in heur_messages
            )
        )
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, "\n".join(heur_messages))


if __name__ == "__main__":
    unittest.main()
