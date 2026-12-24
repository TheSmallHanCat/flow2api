"""Regression tests for capping headed browser viewport pool to XVFB_SCREEN bounds."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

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


class TestBrowserViewportCapping(unittest.TestCase):
    def test_headed_xvfb_screen_caps_candidate_resolutions(self):
        with patch.dict(os.environ, {"XVFB_SCREEN": "1440x900x24"}, clear=False):
            os.environ.pop("FLOW2API_BROWSER_MAX_VIEWPORT", None)
            with patch(
                "src.services.browser_captcha.config._config",
                {"captcha": {"browser_headless": False}},
            ):
                candidates = TokenBrowser._resolve_candidate_resolutions()
                self.assertTrue(candidates)
                for w, h in candidates:
                    self.assertLessEqual(w, 1440)
                    self.assertLessEqual(h, 900)
                self.assertNotIn((2736, 1824), candidates)
                self.assertNotIn((3840, 2160), candidates)

                with tempfile.TemporaryDirectory() as tmpdir:
                    tb = TokenBrowser(token_id=0, user_data_dir=tmpdir)
                    for _ in range(30):
                        tb._refresh_browser_profile()
                        self.assertLessEqual(tb._profile_viewport["width"], 1440)
                        self.assertLessEqual(tb._profile_viewport["height"], 900)
                        self.assertGreaterEqual(tb._profile_viewport["height"], 600)

    def test_headless_mode_ignores_xvfb_screen(self):
        with patch.dict(os.environ, {"XVFB_SCREEN": "1440x900x24"}, clear=False):
            os.environ.pop("FLOW2API_BROWSER_MAX_VIEWPORT", None)
            with patch(
                "src.services.browser_captcha.config._config",
                {"captcha": {"browser_headless": True}},
            ):
                candidates = TokenBrowser._resolve_candidate_resolutions()
                self.assertEqual(candidates, list(TokenBrowser.RESOLUTIONS))

    def test_explicit_max_viewport_override_and_unlimited(self):
        with patch.dict(
            os.environ,
            {
                "XVFB_SCREEN": "1440x900x24",
                "FLOW2API_BROWSER_MAX_VIEWPORT": "1920x1080",
            },
            clear=False,
        ):
            candidates = TokenBrowser._resolve_candidate_resolutions()
            self.assertIn((1920, 1080), candidates)
            self.assertNotIn((2736, 1824), candidates)

        with patch.dict(
            os.environ,
            {
                "XVFB_SCREEN": "1440x900x24",
                "FLOW2API_BROWSER_MAX_VIEWPORT": "unlimited",
            },
            clear=False,
        ):
            candidates = TokenBrowser._resolve_candidate_resolutions()
            self.assertEqual(candidates, list(TokenBrowser.RESOLUTIONS))

        with patch.dict(
            os.environ,
            {"FLOW2API_BROWSER_MAX_VIEWPORT": "640x480"},
            clear=False,
        ):
            candidates = TokenBrowser._resolve_candidate_resolutions()
            self.assertEqual(candidates, [(640, 480)])
            with tempfile.TemporaryDirectory() as tmpdir:
                tb = TokenBrowser(token_id=0, user_data_dir=tmpdir)
                tb._refresh_browser_profile()
                self.assertEqual(tb._profile_viewport["width"], 640)
                self.assertLessEqual(tb._profile_viewport["height"], 480)
                patch_cfg = tb._build_browser_environment_patch_config()
                self.assertLessEqual(
                    patch_cfg["screen"]["availHeight"],
                    patch_cfg["screen"]["height"],
                )

    def test_invalid_explicit_max_viewport_warns_and_falls_back_to_xvfb(self):
        for invalid_value in ("1440x", "320x240", "not-a-size"):
            with patch.dict(
                os.environ,
                {
                    "XVFB_SCREEN": "1440x900x24",
                    "FLOW2API_BROWSER_MAX_VIEWPORT": invalid_value,
                },
                clear=False,
            ):
                with (
                    patch(
                        "src.services.browser_captcha.config._config",
                        {"captcha": {"browser_headless": False}},
                    ),
                    patch(
                        "src.services.browser_captcha.debug_logger.log_warning"
                    ) as mock_warn,
                ):
                    bounds = TokenBrowser._resolve_max_viewport_bounds()
                    self.assertEqual(bounds, (1440, 900))
                    mock_warn.assert_called_once()
                    self.assertIn(invalid_value, mock_warn.call_args[0][0])

    def test_screen_avail_height_never_exceeds_height(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tb = TokenBrowser(token_id=0, user_data_dir=tmpdir)
            tb._profile_viewport = {"width": 640, "height": 480}
            small_cfg = tb._build_browser_environment_patch_config()
            self.assertEqual(small_cfg["screen"]["height"], 480)
            self.assertEqual(small_cfg["screen"]["availHeight"], 440)
            self.assertLessEqual(
                small_cfg["screen"]["availHeight"], small_cfg["screen"]["height"]
            )

            tb._profile_viewport = {"width": 1280, "height": 720}
            standard_cfg = tb._build_browser_environment_patch_config()
            self.assertEqual(standard_cfg["screen"]["height"], 720)
            self.assertEqual(standard_cfg["screen"]["availHeight"], 680)

    def test_headed_entrypoint_exports_xvfb_screen_with_lf_endings(self):
        entrypoint = Path(__file__).resolve().parents[1] / "docker" / "entrypoint.headed.sh"
        raw = entrypoint.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        text = raw.decode("utf-8")
        self.assertIn('export XVFB_SCREEN="${XVFB_SCREEN_VALUE}"', text)
        syntax_check = subprocess.run(
            ["sh", "-n", str(entrypoint)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax_check.returncode, 0, syntax_check.stderr)


if __name__ == "__main__":
    unittest.main()
