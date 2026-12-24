import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.services.protocol_login import ProtocolLogin


class TestRotateCookiesRetry(unittest.IsolatedAsyncioTestCase):
    async def test_transient_timeout_retries_once_and_succeeds(self):
        service = ProtocolLogin()
        service._ROTATE_RETRY_DELAY_SECONDS = 0.0

        calls = 0

        async def _fake_post(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Failed to perform, curl: (28) Connection timed out")
            return SimpleNamespace(status_code=200)

        fake_jar = [
            SimpleNamespace(
                name="__Secure-1PSID",
                value="v1",
                domain=".google.com",
                domain_specified=True,
            )
        ]
        fake_session = SimpleNamespace(post=_fake_post, cookies=fake_jar)
        await service._try_rotate_google_cookies(fake_session, fake_jar)
        self.assertEqual(calls, 2)

    async def test_transient_error_stops_after_max_attempts(self):
        service = ProtocolLogin()
        service._ROTATE_RETRY_DELAY_SECONDS = 0.0

        calls = 0

        async def _fake_post(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("curl: (28) Operation timed out")

        fake_jar = [
            SimpleNamespace(
                name="__Secure-1PSID",
                value="v1",
                domain=".google.com",
                domain_specified=True,
            )
        ]
        fake_session = SimpleNamespace(post=_fake_post, cookies=fake_jar)
        await service._try_rotate_google_cookies(fake_session, fake_jar)
        self.assertEqual(calls, 2)

    async def test_non_transient_error_does_not_retry(self):
        service = ProtocolLogin()
        service._ROTATE_RETRY_DELAY_SECONDS = 0.0

        calls = 0

        async def _fake_post(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise ValueError("malformed cookie header")

        fake_jar = [
            SimpleNamespace(
                name="__Secure-1PSID",
                value="v1",
                domain=".google.com",
                domain_specified=True,
            )
        ]
        fake_session = SimpleNamespace(post=_fake_post, cookies=fake_jar)
        await service._try_rotate_google_cookies(fake_session, fake_jar)
        self.assertEqual(calls, 1)

    async def test_bare_timeout_and_connection_errors_retry_once(self):
        for exc_cls in (TimeoutError, ConnectionResetError):
            service = ProtocolLogin()
            service._ROTATE_RETRY_DELAY_SECONDS = 0.0

            calls = 0

            async def _fake_post(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise exc_cls()
                return SimpleNamespace(status_code=200)

            fake_jar = [
                SimpleNamespace(
                    name="__Secure-1PSID",
                    value="v1",
                    domain=".google.com",
                    domain_specified=True,
                )
            ]
            fake_session = SimpleNamespace(post=_fake_post, cookies=fake_jar)
            await service._try_rotate_google_cookies(fake_session, fake_jar)
            self.assertEqual(calls, 2, f"Expected retry for {exc_cls.__name__}")

    async def test_eof_matching_is_scoped_to_network_markers(self):
        self.assertFalse(
            ProtocolLogin._is_transient_rotate_error(
                ValueError("unexpected token before eof")
            )
        )
        self.assertTrue(
            ProtocolLogin._is_transient_rotate_error(
                RuntimeError("SSL_ERROR_EOF while reading")
            )
        )
        self.assertTrue(
            ProtocolLogin._is_transient_rotate_error(
                RuntimeError("EOF occurred in violation of protocol")
            )
        )
        self.assertTrue(
            ProtocolLogin._is_transient_rotate_error(
                RuntimeError("curl: (35) unexpected EOF while reading")
            )
        )

    async def test_retry_sleeps_with_configured_delay(self):
        service = ProtocolLogin()
        service._ROTATE_RETRY_DELAY_SECONDS = 1.25

        calls = 0

        async def _fake_post(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError()
            return SimpleNamespace(status_code=200)

        fake_jar = [
            SimpleNamespace(
                name="__Secure-1PSID",
                value="v1",
                domain=".google.com",
                domain_specified=True,
            )
        ]
        fake_session = SimpleNamespace(post=_fake_post, cookies=fake_jar)
        with patch(
            "src.services.protocol_login.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            await service._try_rotate_google_cookies(fake_session, fake_jar)
        self.assertEqual(calls, 2)
        mock_sleep.assert_awaited_once_with(1.25)


if __name__ == "__main__":
    unittest.main()
