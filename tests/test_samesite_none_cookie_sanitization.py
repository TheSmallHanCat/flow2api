"""Regression tests for stripping invalid non-secure SameSite=None cookies."""

import json
import typing
import unittest

from src.services.browser_cookie_utils import (
    _is_secure_cookie_for_samesite_none,
    build_browser_cookie_targets,
    merge_browser_cookie_payloads,
    parse_browser_cookie_payload,
)


class SameSiteNoneCookieSanitizationTests(unittest.TestCase):
    def test_strips_invalid_non_secure_samesite_none_and_preserves_valid_cookies(self):
        raw_cookies = json.dumps(
            [
                {
                    "name": "SID",
                    "value": "sid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": False,
                    "httpOnly": False,
                    "sameSite": "None",
                },
                {
                    "name": "HSID",
                    "value": "hsid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": False,
                    "httpOnly": True,
                    "sameSite": "no_restriction",
                },
                {
                    "name": "APISID",
                    "value": "apisid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "sameSite": "None",
                },
                {
                    "name": "HTTPS_URL_SECURE_FALSE",
                    "value": "https-overrides-false",
                    "url": "https://labs.google/",
                    "secure": False,
                    "sameSite": "None",
                },
                {
                    "name": "HTTP_URL",
                    "value": "http-val",
                    "url": "http://labs.google/",
                    "sameSite": "None",
                },
                {
                    "name": "HTTP_URL_SECURE_TRUE",
                    "value": "http-overrides-true",
                    "url": "http://labs.google/",
                    "secure": True,
                    "sameSite": "None",
                },
                {
                    "name": "SEARCH_SAMESITE",
                    "value": "strict-val",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": False,
                    "sameSite": "Strict",
                },
                {
                    "name": "NID",
                    "value": "nid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "None",
                },
                {
                    "name": "__Secure-3PSID",
                    "value": "3psid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "sameSite": "None",
                },
                {
                    "name": "OSID",
                    "value": "osid-val",
                    "url": "https://labs.google/",
                    "sameSite": "None",
                },
            ]
        )

        parsed = {c["name"]: c for c in parse_browser_cookie_payload(raw_cookies)}
        self.assertNotIn("sameSite", parsed["SID"])
        self.assertNotIn("sameSite", parsed["HSID"])
        self.assertNotIn("sameSite", parsed["APISID"])
        self.assertNotIn("sameSite", parsed["HTTP_URL"])
        self.assertNotIn("sameSite", parsed["HTTP_URL_SECURE_TRUE"])

        self.assertEqual(parsed["HTTPS_URL_SECURE_FALSE"]["sameSite"], "None")
        self.assertEqual(parsed["SEARCH_SAMESITE"]["sameSite"], "Strict")
        self.assertEqual(parsed["NID"]["sameSite"], "None")
        self.assertEqual(parsed["__Secure-3PSID"]["sameSite"], "None")
        self.assertTrue(parsed["__Secure-3PSID"]["secure"])
        self.assertEqual(parsed["OSID"]["sameSite"], "None")

        targets = {c["name"]: c for c in build_browser_cookie_targets(raw_cookies)}
        self.assertNotIn("sameSite", targets["SID"])
        self.assertNotIn("sameSite", targets["HSID"])
        self.assertNotIn("sameSite", targets["APISID"])
        self.assertNotIn("sameSite", targets["HTTP_URL"])
        self.assertNotIn("sameSite", targets["HTTP_URL_SECURE_TRUE"])
        self.assertEqual(targets["HTTPS_URL_SECURE_FALSE"]["sameSite"], "None")
        self.assertEqual(targets["NID"]["sameSite"], "None")
        self.assertEqual(targets["OSID"]["sameSite"], "None")

    def test_is_secure_cookie_helper_type_hints_resolve(self):
        hints = typing.get_type_hints(_is_secure_cookie_for_samesite_none)
        self.assertIn("cookie", hints)
        self.assertIs(hints["return"], bool)

    def test_merge_browser_cookie_payloads_does_not_preserve_invalid_samesite_none(self):
        existing = json.dumps(
            [
                {
                    "name": "SID",
                    "value": "sid-old",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": False,
                    "sameSite": "no_restriction",
                },
                {
                    "name": "NID",
                    "value": "nid-val",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "None",
                },
            ]
        )
        updated = [
            {
                "name": "SID",
                "value": "sid-new",
                "domain": ".google.com",
                "path": "/",
                "secure": False,
                "sameSite": "None",
            }
        ]
        merged = {
            c["name"]: c
            for c in json.loads(merge_browser_cookie_payloads(existing, updated))
        }
        self.assertEqual(merged["SID"]["value"], "sid-new")
        self.assertNotIn("sameSite", merged["SID"])
        self.assertEqual(merged["NID"]["sameSite"], "None")


if __name__ == "__main__":
    unittest.main()
