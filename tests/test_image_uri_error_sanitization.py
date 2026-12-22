import base64
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from src.api import routes


class TestImageUriErrorSanitization(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_raw_base64_uri_is_truncated_in_error_detail(self):
        raw_payload = "A" * 100_000
        with self.assertRaises(HTTPException) as ctx:
            await routes._load_image_bytes_from_uri(raw_payload)

        self.assertEqual(ctx.exception.status_code, 400)
        detail = str(ctx.exception.detail)
        self.assertLess(len(detail), 260)
        self.assertIn("truncated, 100000 chars total", detail)

    async def test_failed_http_url_redacts_query_and_userinfo(self):
        secret_url = (
            "https://alice:super-secret-pass@cdn.example.com:8443/media/img.png"
            "?X-Amz-Signature=deadbeef9999&token=my-secret-token#frag"
        )
        with patch.object(routes, "retrieve_image_data", AsyncMock(return_value=None)):
            with self.assertRaises(HTTPException) as ctx:
                await routes._load_image_bytes_from_uri(secret_url)

        self.assertEqual(ctx.exception.status_code, 400)
        detail = str(ctx.exception.detail)
        self.assertIn("https://cdn.example.com:8443/media/img.png?<redacted>", detail)
        self.assertNotIn("super-secret-pass", detail)
        self.assertNotIn("alice", detail)
        self.assertNotIn("deadbeef9999", detail)
        self.assertNotIn("my-secret-token", detail)
        self.assertNotIn("#frag", detail)

    async def test_control_characters_are_stripped_from_error_detail(self):
        malicious_uri = "ftp://example.com/a\r\nInjected-Header: evil\x00\x1b[31m"
        with self.assertRaises(HTTPException) as ctx:
            await routes._load_image_bytes_from_uri(malicious_uri)

        self.assertEqual(ctx.exception.status_code, 400)
        detail = str(ctx.exception.detail)
        self.assertNotIn("\r", detail)
        self.assertNotIn("\n", detail)
        self.assertNotIn("\x00", detail)
        self.assertNotIn("\x1b", detail)

    async def test_empty_uri_and_valid_data_url_unchanged(self):
        with self.assertRaises(HTTPException) as ctx:
            await routes._load_image_bytes_from_uri("")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail, "Image URI cannot be empty")

        payload = b"\x89PNG\r\n\x1a\nfake"
        data_url = f"data:image/png;base64,{base64.b64encode(payload).decode('ascii')}"
        loaded = await routes._load_image_bytes_from_uri(data_url)
        self.assertEqual(loaded, payload)

    async def test_malformed_ipv6_urls_return_400_and_redact_secrets(self):
        cases = [
            "https://[::1",
            "https://[invalid-ipv6/foo",
            "https://alice:super-secret@[invalid-ipv6/foo?token=topsecret#frag",
        ]
        with patch.object(routes, "retrieve_image_data", AsyncMock(return_value=None)):
            for uri in cases:
                with self.subTest(uri=uri):
                    with self.assertRaises(HTTPException) as ctx:
                        await routes._load_image_bytes_from_uri(uri)
                    self.assertEqual(ctx.exception.status_code, 400)
                    detail = str(ctx.exception.detail)
                    self.assertNotIn("alice", detail)
                    self.assertNotIn("super-secret", detail)
                    self.assertNotIn("topsecret", detail)
                    self.assertNotIn("#frag", detail)

        self.assertEqual(
            routes._format_untrusted_uri_for_error(
                "https://alice:super-secret@[invalid-ipv6/foo?token=topsecret#frag"
            ),
            "https://[invalid-ipv6/foo?<redacted>",
        )

    async def test_non_http_schemes_redact_userinfo_query_and_fragment(self):
        ftp_uri = "ftp://alice:secret@example.com/file?token=secret#frag"
        with self.assertRaises(HTTPException) as ctx:
            await routes._load_image_bytes_from_uri(ftp_uri)
        self.assertEqual(ctx.exception.status_code, 400)
        ftp_detail = str(ctx.exception.detail)
        self.assertIn("ftp://example.com/file?<redacted>", ftp_detail)
        self.assertNotIn("alice", ftp_detail)
        self.assertNotIn("secret", ftp_detail)
        self.assertNotIn("#frag", ftp_detail)

        custom_tmp_uri = "custom://alice:secret@example.com/tmp/img.png?sig=secret#frag"
        with patch.object(routes, "retrieve_image_data", AsyncMock(return_value=None)):
            with self.assertRaises(HTTPException) as ctx:
                await routes._load_image_bytes_from_uri(custom_tmp_uri)
        self.assertEqual(ctx.exception.status_code, 400)
        custom_detail = str(ctx.exception.detail)
        self.assertIn("custom://example.com/tmp/img.png?<redacted>", custom_detail)
        self.assertNotIn("alice", custom_detail)
        self.assertNotIn("secret", custom_detail)
        self.assertNotIn("#frag", custom_detail)


if __name__ == "__main__":
    unittest.main()
