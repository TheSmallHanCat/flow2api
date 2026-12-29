"""Regression tests for rotating browser fingerprint profiles on proxy/account switch."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

# Avoid Chromium download/install side effects while importing this module for
# pure unit tests.
_previous_docker_container = os.environ.get("DOCKER_CONTAINER")
_previous_allow_headed = os.environ.get("ALLOW_DOCKER_HEADED_CAPTCHA")
os.environ["DOCKER_CONTAINER"] = "1"
os.environ.pop("ALLOW_DOCKER_HEADED_CAPTCHA", None)
try:
    from src.services.browser_captcha import TokenBrowser
finally:
    if _previous_docker_container is None:
        os.environ.pop("DOCKER_CONTAINER", None)
    else:
        os.environ["DOCKER_CONTAINER"] = _previous_docker_container
    if _previous_allow_headed is not None:
        os.environ["ALLOW_DOCKER_HEADED_CAPTCHA"] = _previous_allow_headed


class TestBrowserProfileRotationOnSwitch(unittest.IsolatedAsyncioTestCase):
    async def test_shared_browser_rotates_profile_on_proxy_or_token_change(self):
        cases = (
            (
                "proxy_change",
                "http://slot-a@proxy.example:3128",
                "http://slot-b@proxy.example:3128",
                1,
                1,
                "proxy_changed",
            ),
            (
                "token_change",
                "http://slot-a@proxy.example:3128",
                "http://slot-a@proxy.example:3128",
                1,
                2,
                "token_binding_changed:1->2",
            ),
        )

        for case, setup_proxy, req_proxy, setup_token, req_token, expected_reason in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                tb = TokenBrowser(0, tmpdir, db=None)
                tb._shared_playwright = object()
                tb._shared_browser = SimpleNamespace(is_connected=lambda: True)
                tb._shared_context = object()
                tb._shared_proxy_url = setup_proxy
                tb._shared_bound_token_id = setup_token

                recycle_calls = []

                async def fake_recycle(reason="unknown", rotate_profile=True):
                    recycle_calls.append((reason, rotate_profile))
                    tb._shared_playwright = None
                    tb._shared_browser = None
                    tb._shared_context = None
                    tb._shared_proxy_url = None
                    tb._shared_bound_token_id = None

                async def fake_create(token_proxy_url=None, manage_slot_pid=True):
                    return object(), SimpleNamespace(is_connected=lambda: True), object()

                tb._recycle_browser_locked = fake_recycle
                tb._create_browser = fake_create
                tb._ensure_shared_keepalive_page = AsyncMock(return_value=None)
                tb._ensure_shared_token_binding = AsyncMock(return_value=True)

                await tb._get_or_create_shared_browser(
                    token_proxy_url=req_proxy,
                    token_id=req_token,
                )
                self.assertEqual(recycle_calls, [(expected_reason, True)])


if __name__ == "__main__":
    unittest.main()
