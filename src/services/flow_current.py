"""Current flow.google.com RPC implementation.

The public Flow web application exposes protobuf messages through Google
batchexecute.  This mixin overrides every runtime path that previously called
the retired Labs tRPC and AI Sandbox REST endpoints.
"""

import asyncio
import asyncio
import base64
from collections import OrderedDict
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from ..core.logger import debug_logger
from .browser_cookie_utils import validate_flow_cookie_storage
from .flow_cookies import FlowCookieJar

FLOW_VIDEO_UPLOAD_URL = "https://flow.google.com/upload/v1/flow/upload/video/{project_id}"
# Flow media status codes seen on as29s/jwpduf records: 1 = processing, 3 = ready.
FLOW_MEDIA_STATUS_READY = 3
FLOW_VIDEO_UPLOAD_READY_TIMEOUT_SECONDS = 180
FLOW_VIDEO_UPLOAD_POLL_INTERVAL_SECONDS = 2.0

# 视频提交被 PUBLIC_ERROR_UNUSUAL_ACTIVITY 拒绝时，同账号最多再重试的次数；
# 之后交给上层切换账号（同账号同 IP 立刻重试大概率仍被风控）。
UNUSUAL_ACTIVITY_SAME_TOKEN_RETRIES = 1

def _safe_updated_flow_cookies(owner, original) -> str:
    """读取 Cookie 最新快照，缺失实现时安全降级。

    旧版/自定义 flow_frontend 覆盖可能没有 get_updated_flow_cookies，
    直接调用会抛 AttributeError（历史报错：
    'FlowClient' object has no attribute 'get_updated_flow_cookies'）。
    """
    getter = getattr(owner, "get_updated_flow_cookies", None)
    if getter is None:
        return str(original or "").strip()
    try:
        return getter(original)
    except Exception:
        return str(original or "").strip()


def is_content_policy_error(error: Any) -> bool:
    """Content/safety policy refusal from Flow — client-side 400, not a token fault."""
    text = str(error or "").lower()
    return any(
        marker in text
        for marker in (
            "public_error_unsafe_generation",
            "public_error_prominent_people_filter_failed",
            "public_error_minor_detected",
            "public_error_child_safety",
            "public_error_sexual_content",
            "public_error_violence",
            "public_error_hate_speech",
            "content_policy_violation",
        )
    )


class ImageResultError(RuntimeError):
    """Flow accepted the image request, but its result could not be processed."""

    outcome_unknown = True


class CurrentFlowClientMixin:
    FRONTEND_ACCESS_TOKEN = "flow-frontend-cookie"
    CURRENT_IMAGE_MODELS = frozenset(
        {
            "BELUGA",
            "BELUGA_THINKING_MED",
            "BELUGA_VERTEX",
            "HARBOR_SEAL",
            "GEM_PIX_2",
            "GEM_PIX_VERTEX",
            "GEM_PIX_2_VERTEX",
            "GEM_PIX_PRO_VERTEX",
            "GEM_PIX_2_LITE_VERTEX",
            "PAPER_VOLCANO_VERTEX",
        }
    )

    def _get_runtime_config(self):
        raise NotImplementedError

    async def _frontend_cookie(
        self,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> str:
        return await self._resolve_flow_frontend_cookie_header(
            google_cookies=google_cookies,
            token_id=token_id,
        )

    @staticmethod
    def _normalize_media_name(media_name: str) -> str:
        normalized = str(media_name or "").strip().rstrip("/")
        if "/" in normalized:
            normalized = normalized.rsplit("/", 1)[-1]
        return normalized

    @classmethod
    def _find_uuid_value(
        cls,
        value: Any,
        excluded: Optional[set[str]] = None,
    ) -> str:
        excluded = excluded or set()
        if isinstance(value, str):
            for candidate in re.findall(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                value,
                re.IGNORECASE,
            ):
                if candidate.lower() not in {item.lower() for item in excluded}:
                    return candidate
            return ""
        if isinstance(value, list):
            for item in value:
                candidate = cls._find_uuid_value(item, excluded)
                if candidate:
                    return candidate
        elif isinstance(value, dict):
            for item in value.values():
                candidate = cls._find_uuid_value(item, excluded)
                if candidate:
                    return candidate
        return ""

    @classmethod
    def _find_media_url(cls, payload: Any) -> str:
        return cls._find_flow_content_url(
            payload, "video"
        ) or cls._find_flow_content_url(payload, "image")

    @classmethod
    def _find_encoded_media(cls, payload: Any) -> str:
        if isinstance(payload, str):
            if payload.startswith("https://"):
                return ""
            if len(payload) >= 512 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", payload):
                return payload
            return ""
        if isinstance(payload, list):
            for item in payload:
                encoded = cls._find_encoded_media(item)
                if encoded:
                    return encoded
        elif isinstance(payload, dict):
            for item in payload.values():
                encoded = cls._find_encoded_media(item)
                if encoded:
                    return encoded
        return ""

    async def _current_rpc(
        self,
        *,
        rpc_id: str,
        argument: List[Any],
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
        source_path: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> Any:
        cookie_storage = await self._resolve_flow_frontend_cookie_storage(
            google_cookies=google_cookies,
            token_id=token_id,
        )
        return await self._call_flow_frontend_rpc(
            rpc_id=rpc_id,
            argument=argument,
            cookie_header="",
            timeout=timeout or self._get_control_plane_timeout(),
            project_id=project_id,
            source_path=source_path,
            cookie_storage=cookie_storage,
        )

    async def st_to_at(
        self,
        st: str = "",
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> dict:
        if str(google_cookies or "").strip():
            validate_flow_cookie_storage(google_cookies)
        google_cookies = await self._resolve_flow_frontend_cookie_storage(
            google_cookies=google_cookies, token_id=token_id
        )
        credits = await self.get_credits(
            self.FRONTEND_ACCESS_TOKEN,
            google_cookies=google_cookies,
            token_id=token_id,
        )
        expires = datetime.now(timezone.utc) + timedelta(minutes=55)
        return {
            "access_token": self.FRONTEND_ACCESS_TOKEN,
            "expires": expires.isoformat().replace("+00:00", "Z"),
            "user": {},
            "credits": credits.get("credits", 0),
            "userPaygateTier": credits.get("userPaygateTier"),
            "google_cookies": _safe_updated_flow_cookies(self, google_cookies),
        }

    async def create_project(
        self,
        st: str,
        title: str,
        google_cookies: Optional[str] = None,
    ) -> str:
        payload = await self._current_rpc(
            rpc_id="jHPbke",
            argument=["projects/*", [None, [title]], [None, 22]],
            google_cookies=google_cookies,
            timeout=max(self._get_control_plane_timeout(), 20),
        )
        project_id = self._extract_flow_project_id(payload)
        if not project_id:
            raise RuntimeError("Flow frontend createProject response missing projectId")
        return project_id

    async def delete_project(
        self,
        st: str,
        project_id: str,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> None:
        await self._current_rpc(
            rpc_id="QI2zvc",
            argument=[project_id],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
        )

    async def get_credits(
        self,
        at: str = "",
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> dict:
        payload = await self._current_rpc(
            rpc_id="nzlxg",
            argument=[],
            google_cookies=google_cookies,
            token_id=token_id,
        )
        values = payload if isinstance(payload, list) else []
        credits = next(
            (
                int(value)
                for value in values
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            ),
            0,
        )
        return {
            "credits": credits,
            "userPaygateTier": (
                "PAYGATE_TIER_ONE" if credits > 0 else "PAYGATE_TIER_NOT_PAID"
            ),
            "frontendRpc": "nzlxg",
        }

    async def get_media(
        self,
        at: str,
        media_name: str,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        *,
        max_attempts: int = 3,
        retry_delays: tuple = (1.5, 3.0),
    ) -> dict:
        normalized_name = self._normalize_media_name(media_name)
        normalized_operation = self._normalize_media_name(operation_id or "")
        attempts = max(1, int(max_attempts))
        payload = None
        last_exc: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                payload = await self._current_rpc(
                    rpc_id="as29s",
                    argument=[normalized_operation or normalized_name],
                    google_cookies=google_cookies,
                    token_id=token_id,
                    project_id=project_id,
                    source_path=(
                        f"/project/{project_id}/edit/{normalized_name}"
                        if project_id
                        else None
                    ),
                )
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if self._is_frontend_auth_error(exc):
                    raise
                msg = str(exc).upper()
                is_transient_not_found = (
                    "NOT_FOUND" in msg or "CODE=[5]" in msg or "CODE=5" in msg
                )
                if not is_transient_not_found or attempt + 1 >= attempts:
                    raise
                delay = (
                    float(retry_delays[min(attempt, len(retry_delays) - 1)])
                    if retry_delays
                    else 1.0
                )
                await asyncio.sleep(max(0.0, delay))
        if last_exc is not None:
            raise last_exc
        media_url = self._find_media_url(payload)
        project_id = (
            str(payload[1] or "")
            if isinstance(payload, list) and len(payload) > 1
            else ""
        )
        return {
            "name": normalized_name,
            "projectId": project_id,
            "video": {
                "fifeUrl": media_url,
                "generatedVideo": {"fifeUrl": media_url},
            },
            "image": {"generatedImage": {"fifeUrl": media_url}},
            "frontendRpc": "as29s",
        }

    async def get_media_url_redirect(
        self,
        st: str,
        media_name: str,
        media_url_type: str = "MEDIA_URL_TYPE_FULL_MEDIA",
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> Optional[str]:
        media = await self.get_media(
            self.FRONTEND_ACCESS_TOKEN,
            media_name,
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
        )
        return str((media.get("video") or {}).get("fifeUrl") or "").strip() or None

    async def delete_media(
        self,
        st: str,
        media_names: List[str],
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> None:
        names = [self._normalize_media_name(name) for name in media_names if name]
        if not names:
            return
        await self._current_rpc(
            rpc_id="cz8Z4b",
            argument=[names, None, project_id],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
        )

    async def upload_image(
        self,
        at: str,
        image_bytes: bytes,
        aspect_ratio: str = "IMAGE_ASPECT_RATIO_LANDSCAPE",
        project_id: Optional[str] = None,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> str:
        normalized_project_id = str(project_id or "").strip()
        if not normalized_project_id:
            raise ValueError("Flow frontend image upload requires project_id")
        mime_type = self._detect_image_mime_type(image_bytes)
        extension = "png" if "png" in mime_type else "jpg"
        filename = f"flow2api_{uuid.uuid4().hex[:12]}.{extension}"
        recaptcha_token, browser_id = await self._get_recaptcha_token(
            normalized_project_id,
            action="UPLOAD_IMAGE",
            token_id=token_id,
            website_url=self._build_flow_frontend_project_page_url(
                normalized_project_id
            ),
        )
        if not recaptcha_token:
            raise RuntimeError("Failed to obtain reCAPTCHA token for image upload")
        try:
            context = self._frontend_project_context(
                normalized_project_id,
                recaptcha_token,
            )
            payload = await self._current_rpc(
                rpc_id="maseQ",
                argument=[
                    context,
                    base64.b64encode(image_bytes).decode("ascii"),
                    mime_type,
                    1,
                    None,
                    None,
                    None,
                    None,
                    filename,
                    None,
                    str(uuid.uuid4()).upper(),
                    str(uuid.uuid4()).upper(),
                ],
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=normalized_project_id,
                timeout=max(self._get_control_plane_timeout(), 90),
            )
            media_url = self._find_flow_content_url(payload, "image")
            media_id = ""
            if media_url:
                match = re.search(r"/image/([0-9a-f-]{36})", media_url, re.I)
                media_id = match.group(1) if match else ""
            media_id = media_id or self._find_uuid_value(
                payload,
                excluded={normalized_project_id},
            )
            if not media_id:
                raise RuntimeError("Flow frontend upload response missing mediaId")
            return media_id
        finally:
            await self._notify_browser_captcha_request_finished(browser_id)

    # ========== Video upload (Omni video edit source) ==========

    @staticmethod
    def _flow_video_upload_headers(command: str, extra: Dict[str, str]) -> Dict[str, str]:
        """Headers of flow.google.com's resumable video upload (cookie-authenticated)."""
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": "https://flow.google.com",
            "Referer": "https://flow.google.com/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "X-Goog-Upload-Command": command,
        }
        headers.update(extra)
        return headers

    @staticmethod
    def _parse_flow_duration_seconds(value: Any) -> Optional[float]:
        """Parse Flow durations given as "5s"/"5.01s" or [seconds, nanos]."""
        if isinstance(value, str):
            match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)s\s*", value)
            return float(match.group(1)) if match else None
        if isinstance(value, list) and value and isinstance(value[0], (int, float)):
            nanos = value[1] if len(value) > 1 and isinstance(value[1], (int, float)) else 0
            return float(value[0]) + float(nanos) / 1_000_000_000
        return None

    @classmethod
    def _parse_flow_video_upload_response(cls, text: str) -> Dict[str, Any]:
        """Parse the finalize response of a resumable video upload."""
        try:
            body = json.loads(text)
        except (TypeError, ValueError) as error:
            raise RuntimeError("Flow video upload returned a non-JSON response") from error
        media = body.get("media") if isinstance(body, dict) else None
        media = media if isinstance(media, dict) else {}
        media_id = str(body.get("mediaId") or media.get("name") or "").strip()
        if not media_id:
            raise RuntimeError("Flow video upload response missing mediaId")
        dimensions = ((media.get("video") or {}).get("dimensions") or {})
        return {
            "mediaId": media_id,
            "width": dimensions.get("width"),
            "height": dimensions.get("height"),
            "durationSeconds": cls._parse_flow_duration_seconds(dimensions.get("length")),
        }

    @classmethod
    def _parse_flow_media_status(cls, payload: Any) -> Tuple[Optional[int], Optional[float]]:
        """Status code and video duration from an as29s media record.

        Record layout: [mediaId, projectId, workflowId, _, _, metadata, _, video]
        with metadata[8] = [status] and video[1] = [width, height, [sec, nanos]].
        """
        record = payload
        if isinstance(record, list) and record and isinstance(record[0], list):
            record = record[0]
        if not isinstance(record, list):
            return None, None
        metadata = record[5] if len(record) > 5 and isinstance(record[5], list) else []
        status_box = metadata[8] if len(metadata) > 8 else None
        status = (
            status_box[0]
            if isinstance(status_box, list) and status_box and isinstance(status_box[0], int)
            else None
        )
        video = record[7] if len(record) > 7 and isinstance(record[7], list) else []
        dims = video[1] if len(video) > 1 and isinstance(video[1], list) else []
        duration = cls._parse_flow_duration_seconds(dims[2]) if len(dims) > 2 else None
        return status, duration

    async def _wait_for_uploaded_video(
        self,
        media_id: str,
        project_id: str,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Optional[float]:
        """Poll as29s until Flow finishes processing an upload; return its duration."""
        deadline = time.monotonic() + FLOW_VIDEO_UPLOAD_READY_TIMEOUT_SECONDS
        last_status: Optional[int] = None
        while time.monotonic() < deadline:
            payload = await self._current_rpc(
                rpc_id="as29s",
                argument=[media_id, None, [1]],
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
            )
            last_status, duration = self._parse_flow_media_status(payload)
            if last_status == FLOW_MEDIA_STATUS_READY:
                return duration
            await asyncio.sleep(FLOW_VIDEO_UPLOAD_POLL_INTERVAL_SECONDS)
        raise RuntimeError(
            f"Flow video upload {media_id} not ready after "
            f"{FLOW_VIDEO_UPLOAD_READY_TIMEOUT_SECONDS}s (status={last_status})"
        )

    async def upload_video(
        self,
        at: str,
        video_bytes: bytes,
        project_id: Optional[str] = None,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Upload a video into a Flow project; return {mediaId, durationSeconds, ...}.

        Uses flow.google.com's resumable upload (start, then "upload, finalize")
        with the account's Google cookies, then waits until Flow has processed it.
        """
        normalized_project_id = str(project_id or "").strip()
        if not normalized_project_id:
            raise ValueError("Flow video upload requires project_id")
        if not video_bytes:
            raise ValueError("Flow video upload requires video bytes")
        cookie_storage = await self._resolve_flow_frontend_cookie_storage(
            google_cookies=google_cookies,
            token_id=token_id,
        )
        cookie_jar = FlowCookieJar(self.get_updated_flow_cookies(cookie_storage))
        start_url = FLOW_VIDEO_UPLOAD_URL.format(project_id=normalized_project_id)
        name = file_name or f"flow2api_{uuid.uuid4().hex[:12]}.mp4"
        timeout = max(self._get_control_plane_timeout(), 300)

        start_headers: Dict[str, str] = {}
        await self._make_text_request(
            method="POST",
            url=start_url,
            headers=self._flow_video_upload_headers(
                "start",
                {
                    "X-Goog-Upload-Protocol": "resumable",
                    "X-Goog-Upload-Header-Content-Length": str(len(video_bytes)),
                    "slug": name,
                },
            ),
            raw_body=b"",
            timeout=timeout,
            apply_default_client_headers=False,
            redact_sensitive_logs=True,
            cookie_jar=cookie_jar,
            response_headers_out=start_headers,
        )
        upload_url = start_headers.get("x-goog-upload-url", "").strip()
        if not upload_url.startswith("https://flow.google.com/upload/"):
            raise RuntimeError("Flow video upload start returned no upload URL")

        finalize_text = await self._make_text_request(
            method="POST",
            url=upload_url,
            headers=self._flow_video_upload_headers(
                "upload, finalize",
                {"X-Goog-Upload-Offset": "0", "slug": name},
            ),
            raw_body=video_bytes,
            timeout=timeout,
            apply_default_client_headers=False,
            redact_sensitive_logs=True,
            cookie_jar=cookie_jar,
        )
        self._remember_flow_cookies(cookie_storage, cookie_jar)
        uploaded = self._parse_flow_video_upload_response(finalize_text)
        ready_duration = await self._wait_for_uploaded_video(
            uploaded["mediaId"],
            normalized_project_id,
            token_id=token_id,
            google_cookies=google_cookies,
        )
        if ready_duration:
            uploaded["durationSeconds"] = ready_duration
        if not uploaded.get("durationSeconds"):
            raise RuntimeError("Flow video upload did not report the video duration")
        debug_logger.log_info(
            f"[VIDEO UPLOAD] {uploaded['mediaId']} ready, "
            f"{uploaded['durationSeconds']:.2f}s"
        )
        return uploaded

    async def generate_image(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_name: str,
        aspect_ratio: str,
        image_inputs: Optional[List[Dict]] = None,
        token_id: Optional[int] = None,
        token_image_concurrency: Optional[int] = None,
        progress_callback: Optional[Callable[[str, int], Awaitable[None]]] = None,
        google_cookies: Optional[str] = None,
        thinking_level: Optional[Any] = None,
        segment_edits: Optional[List[Any]] = None,
        image_resolution: Optional[Any] = None,
        image_count: int = 1,
    ) -> tuple[dict, str, Dict[str, Any]]:
        # Older internal callers may still use the retired Nano Banana 2 key.
        # Update it before submission; never retry an unavailable current model
        # with a retired upstream field.
        if model_name == "NARWHAL":
            model_name = "BELUGA"
        if model_name not in self.CURRENT_IMAGE_MODELS:
            raise ValueError(f"Unsupported Flow image model: {model_name}")
        await self._frontend_cookie(google_cookies, token_id)
        max_retries = max(1, int(self._get_runtime_config().flow_max_retries or 1))
        trace: Dict[str, Any] = {"max_retries": max_retries, "generation_attempts": []}
        last_error: Optional[Exception] = None
        cookie_storage = await self._resolve_flow_frontend_cookie_storage(
            google_cookies=google_cookies,
            token_id=token_id,
        )
        if not str(cookie_storage or "").strip():
            raise RuntimeError("Flow frontend generation requires Google session cookies")
        for retry_attempt in range(max_retries):
            started_at = time.time()
            browser_id = None
            submission_accepted = False
            attempt = {
                "attempt": retry_attempt + 1, "recaptcha_ok": False,
                "image_model_name": model_name,
            }
            try:
                if progress_callback:
                    await progress_callback("solving_image_captcha", 38)
                # The selected captcha provider supplies a token; the main
                # client always submits explicit model and generation parameters.
                token, browser_id = await self._get_recaptcha_token(
                    project_id,
                    action="IMAGE_GENERATION",
                    token_id=token_id,
                    website_url=self._build_flow_frontend_project_page_url(project_id),
                )
                attempt["recaptcha_ok"] = bool(token)
                if not token:
                    raise RuntimeError("Failed to obtain reCAPTCHA token")
                if progress_callback:
                    await progress_callback("submitting_image", 48)
                session_id = str(uuid.uuid4()).upper()
                payload = await self._current_rpc(
                    rpc_id="ogiZ0b",
                    argument=self._build_frontend_image_generation_argument(
                        project_id=project_id,
                        prompt=prompt,
                        model_name=model_name,
                        aspect_ratio=aspect_ratio,
                        recaptcha_token=token,
                        session_id=session_id,
                        image_inputs=image_inputs,
                        thinking_level=thinking_level,
                        segment_edits=segment_edits,
                        image_resolution=image_resolution,
                        image_count=image_count,
                    ),
                    google_cookies=google_cookies,
                    token_id=token_id,
                    project_id=project_id,
                    timeout=max(
                        self._get_runtime_config().flow_image_request_timeout, 90
                    ),
                )
                submission_accepted = True
                result = await self._resolve_frontend_image_generation_response(
                    payload,
                    google_cookies=cookie_storage,
                    token_id=token_id,
                    project_id=project_id,
                )
                attempt["success"] = True
                attempt["duration_ms"] = int((time.time() - started_at) * 1000)
                trace["generation_attempts"].append(attempt)
                trace["final_success_attempt"] = retry_attempt + 1
                return result, session_id, trace
            except Exception as error:
                last_error = error
                attempt["success"] = False
                attempt["error"] = str(error)[:240]
                attempt["duration_ms"] = int((time.time() - started_at) * 1000)
                trace["generation_attempts"].append(attempt)
                if is_content_policy_error(error):
                    raise
                if submission_accepted:
                    # Propagate acceptance to the handler's native 2K fallback too.
                    raise ImageResultError(str(error)) from error
                if getattr(error, "outcome_unknown", False) or getattr(
                    error, "submission_uncertain", False
                ):
                    raise
                retry_handler = getattr(
                    self, "_handle_retryable_generation_error", None
                )
                if retry_handler is not None:
                    should_retry = await retry_handler(
                        error,
                        retry_attempt,
                        max_retries,
                        browser_id,
                        project_id,
                        "Personal image generation",
                    )
                    if not should_retry:
                        raise
                if retry_attempt >= max_retries - 1:
                    raise
            finally:
                if isinstance(browser_id, str) and ":lease-" in browser_id:
                    await self._notify_browser_captcha_request_finished(
                        browser_id, success=submission_accepted,
                    )
                else:
                    await self._notify_browser_captcha_request_finished(browser_id)
        raise last_error or RuntimeError("Flow frontend image generation failed")

    async def _poll_async_image_media(
        self,
        *,
        project_id: str,
        media_id: str,
        operation_id: Optional[str] = None,
        timeout: int = 300,
        poll_interval: int = 3,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> str:
        deadline = time.monotonic() + max(int(timeout or 90), 10)
        lookup_id = self._normalize_media_name(operation_id or media_id)
        while time.monotonic() < deadline:
            media_payload = await self.get_media(
                self.FRONTEND_ACCESS_TOKEN,
                media_id,
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
                operation_id=lookup_id if lookup_id != self._normalize_media_name(media_id) else None,
            )
            media_url = str(
                ((media_payload.get("image") or {}).get("generatedImage") or {}).get("fifeUrl")
                or ((media_payload.get("video") or {}).get("fifeUrl"))
                or ""
            ).strip()
            if media_url:
                return media_url
            await asyncio.sleep(poll_interval)
        raise RuntimeError(f"Flow async image operation timed out: {lookup_id}")

    async def upsample_image(
        self,
        at: str,
        project_id: str,
        media_id: str,
        target_resolution: str = "UPSAMPLE_IMAGE_RESOLUTION_4K",
        user_paygate_tier: str = "PAYGATE_TIER_NOT_PAID",
        session_id: Optional[str] = None,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> str:
        # Each protected RPC uses the selected provider and its own action token.
        token, browser_id = await self._get_recaptcha_token(
            project_id,
            action="IMAGE_GENERATION",
            token_id=token_id,
            website_url=self._build_flow_frontend_project_page_url(project_id),
        )
        if not token:
            raise RuntimeError("Failed to obtain reCAPTCHA token for image upsample")
        try:
            # Enum values from Flow frontend qVb:
            # 1 = 2K, 2 = 4K, 3 = 8K (UPSAMPLE_IMAGE_RESOLUTION_E).
            normalized_res = str(target_resolution or "").strip().upper()
            if "8K" in normalized_res or normalized_res.endswith("_E"):
                resolution = 3
            elif "4K" in normalized_res:
                resolution = 2
            else:
                resolution = 1

            timeout = max(
                int(self._get_runtime_config().upsample_timeout or 300), 90
            )
            normalized_media = self._normalize_media_name(media_id)
            argument = [
                normalized_media,
                resolution,
                self._frontend_project_context(project_id, token),
            ]

            if resolution == 3:
                payload = await self._current_rpc(
                    rpc_id="LcEY2c",
                    argument=argument,
                    google_cookies=google_cookies,
                    token_id=token_id,
                    project_id=project_id,
                    timeout=timeout,
                )
                direct = self._find_media_url(payload) or self._find_encoded_media(payload)
                if direct:
                    return direct
                op_id = self._find_uuid_value(payload, excluded={project_id})
                return await self._poll_async_image_media(
                    project_id=project_id,
                    media_id=normalized_media,
                    operation_id=op_id or normalized_media,
                    timeout=timeout,
                    token_id=token_id,
                    google_cookies=google_cookies,
                )

            payload = await self._current_rpc(
                rpc_id="SPrCad",
                argument=argument,
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
                timeout=timeout,
            )
            return self._find_media_url(payload) or self._find_encoded_media(payload)
        finally:
            await self._notify_browser_captcha_request_finished(browser_id)

    def _ensure_media_origin_cache(self) -> None:
        if not hasattr(self, "_media_origin_lru"):
            self._media_origin_lru: OrderedDict[str, dict] = OrderedDict()

    async def record_media_origin(
        self,
        media_id: Optional[str],
        token_id: Optional[int],
        project_id: Optional[str] = None,
        source: str = "unknown",
    ) -> None:
        """Record Flow media_id ownership in both an in-memory LRU and SQLite."""
        cleaned = self._normalize_media_name(media_id or "")
        if not cleaned or token_id is None:
            return
        self._ensure_media_origin_cache()
        entry = {
            "media_id": cleaned,
            "token_id": int(token_id),
            "project_id": str(project_id or "").strip() or None,
            "source": str(source or "unknown"),
            "created_at": int(time.time()),
        }
        self._media_origin_lru[cleaned] = entry
        self._media_origin_lru.move_to_end(cleaned)
        while len(self._media_origin_lru) > 2048:
            self._media_origin_lru.popitem(last=False)
        db = getattr(self, "db", None)
        if db is not None and hasattr(db, "save_media_origin"):
            try:
                await db.save_media_origin(
                    cleaned, int(token_id), entry["project_id"], source=source
                )
            except Exception as exc:
                debug_logger.log_warning(
                    f"[MEDIA_ORIGIN] save failed for {cleaned}: {exc}"
                )

    async def lookup_media_origin(self, media_id: Optional[str]) -> Optional[dict]:
        """Look up owning token_id and project_id for a Flow media_id."""
        cleaned = self._normalize_media_name(media_id or "")
        if not cleaned:
            return None
        self._ensure_media_origin_cache()
        cached = self._media_origin_lru.get(cleaned)
        if cached is not None:
            self._media_origin_lru.move_to_end(cleaned)
            return dict(cached)
        db = getattr(self, "db", None)
        if db is not None and hasattr(db, "get_media_origin"):
            try:
                row = await db.get_media_origin(cleaned)
                if row:
                    self._media_origin_lru[cleaned] = dict(row)
                    self._media_origin_lru.move_to_end(cleaned)
                    while len(self._media_origin_lru) > 2048:
                        self._media_origin_lru.popitem(last=False)
                    return dict(row)
            except Exception as exc:
                debug_logger.log_warning(
                    f"[MEDIA_ORIGIN] lookup failed for {cleaned}: {exc}"
                )
        return None

    async def crop_image(
        self,
        at: str,
        project_id: str,
        media_id: str,
        top: float,
        left: float,
        bottom: float,
        right: float,
        *,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run Flow sAVZzc normalized image crop with bounds [top, left, bottom, right] in [0, 1]."""
        t, l_v, b, r_v = float(top), float(left), float(bottom), float(right)
        if not (0.0 <= t < b <= 1.0 and 0.0 <= l_v < r_v <= 1.0):
            raise ValueError(
                "Invalid crop bounds: require 0 <= top < bottom <= 1 and 0 <= left < right <= 1"
            )
        normalized_media = self._normalize_media_name(media_id)
        payload = await self._current_rpc(
            rpc_id="sAVZzc",
            argument=[
                1,
                normalized_media,
                None,
                [t, l_v, b, r_v],
                None,
                None,
                str(uuid.uuid4()),
            ],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
            timeout=max(
                int(self._get_runtime_config().flow_image_request_timeout or 90), 60
            ),
        )
        new_media_id = ""
        if isinstance(payload, list) and payload:
            first = payload[0]
            if isinstance(first, list) and first and isinstance(first[0], str):
                new_media_id = self._normalize_media_name(first[0])
        if not new_media_id:
            new_media_id = self._find_uuid_value(
                payload, excluded={normalized_media, str(project_id or "").strip()}
            )
        if not new_media_id:
            raise RuntimeError("Flow sAVZzc crop response missing new mediaId")

        resolved_url = ""
        try:
            media_info = await self.get_media(
                self.FRONTEND_ACCESS_TOKEN,
                new_media_id,
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
            )
            resolved_url = str(
                ((media_info.get("image") or {}).get("generatedImage") or {}).get(
                    "fifeUrl"
                )
                or ""
            ).strip()
        except Exception as exc:
            debug_logger.log_warning(
                f"[FLOW_CURRENT] sAVZzc as29s lookup failed for {new_media_id}: {exc}"
            )
        if token_id is not None:
            await self.record_media_origin(
                new_media_id, token_id, project_id, source="crop"
            )
        return {
            "mediaId": new_media_id,
            "sourceMediaId": normalized_media,
            "url": resolved_url or None,
            "bounds": {"top": t, "left": l_v, "bottom": b, "right": r_v},
            "frontendRpc": "sAVZzc+as29s" if resolved_url else "sAVZzc",
        }

    async def download_lh3_with_cookies(
        self,
        url: str,
        *,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> Optional[bytes]:
        """Download a cookie-gated lh3.googleusercontent.com image at full resolution (=s0)."""
        from curl_cffi.requests import AsyncSession

        cleaned_url = str(url or "").strip()
        if not cleaned_url:
            return None
        if "lh3.googleusercontent.com" in cleaned_url.lower():
            cleaned_url = re.sub(r"=[ws]\d+[^/?#]*$", "=s0", cleaned_url)
            if "=" not in cleaned_url.rsplit("/", 1)[-1]:
                cleaned_url = cleaned_url + "=s0"
        cookie_header = await self._resolve_flow_frontend_cookie_header(
            google_cookies=google_cookies,
            token_id=token_id,
        )
        proxy_url = None
        pm = getattr(self, "proxy_manager", None)
        if pm is not None and hasattr(pm, "get_proxy_url"):
            try:
                proxy_url = await pm.get_proxy_url()
            except Exception:
                proxy_url = None
        headers = {
            "Cookie": cookie_header,
            "Referer": "https://flow.google.com/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        async with AsyncSession(impersonate="chrome120", verify=False) as session:
            resp = await session.get(
                cleaned_url,
                headers=headers,
                proxies={"http": proxy_url, "https": proxy_url} if proxy_url else None,
                timeout=60,
            )
            if resp.status_code == 200 and resp.content:
                return resp.content
        return None

    async def segment_image(
        self,
        at: str,
        project_id: str,
        media_id: str,
        *,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run CsdYNb object segmentation on a Flow media asset."""
        normalized_media = self._normalize_media_name(media_id)
        payload = await self._current_rpc(
            rpc_id="CsdYNb",
            argument=[normalized_media],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
            timeout=max(
                int(self._get_runtime_config().flow_image_request_timeout or 90), 60
            ),
        )
        return self._normalize_frontend_segments_response(payload)

    async def decompose_image_layers(
        self,
        at: str,
        project_id: str,
        media_id: str,
        prompt: Optional[str] = None,
        *,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run b7qELb decompose-image-layers on a Flow media asset."""
        token, browser_id = await self._get_recaptcha_token(
            project_id,
            action="IMAGE_GENERATION",
            token_id=token_id,
            website_url=self._build_flow_frontend_project_page_url(project_id),
        )
        if not token:
            raise RuntimeError("Failed to obtain reCAPTCHA token for decompose layers")
        try:
            payload = await self._current_rpc(
                rpc_id="b7qELb",
                argument=[
                    self._normalize_media_name(media_id),
                    prompt or None,
                    self._frontend_project_context(project_id, token),
                ],
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
                timeout=max(
                    int(self._get_runtime_config().flow_image_request_timeout or 120),
                    90,
                ),
            )
            return self._normalize_frontend_layers_response(payload)
        finally:
            await self._notify_browser_captcha_request_finished(browser_id)

    async def generate_svg_layers(
        self,
        at: str,
        project_id: str,
        prompt: str,
        *,
        aspect_ratio: Optional[str] = None,
        source_media_id: Optional[str] = None,
        reference_media_ids: Optional[List[str]] = None,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run NY6MHc layered SVG generation."""
        token, browser_id = await self._get_recaptcha_token(
            project_id,
            action="IMAGE_GENERATION",
            token_id=token_id,
            website_url=self._build_flow_frontend_project_page_url(project_id),
        )
        if not token:
            raise RuntimeError("Failed to obtain reCAPTCHA token for SVG generation")
        try:
            payload = await self._current_rpc(
                rpc_id="NY6MHc",
                argument=self._build_frontend_svg_generation_argument(
                    project_id=project_id,
                    prompt=prompt,
                    recaptcha_token=token,
                    aspect_ratio=aspect_ratio,
                    source_media_id=source_media_id,
                    reference_media_ids=reference_media_ids,
                ),
                google_cookies=google_cookies,
                token_id=token_id,
                project_id=project_id,
                timeout=max(
                    int(self._get_runtime_config().flow_image_request_timeout or 120),
                    90,
                ),
            )
            return self._normalize_frontend_svg_response(payload, fetch_mode=False)
        finally:
            await self._notify_browser_captcha_request_finished(browser_id)

    async def get_svg_layers(
        self,
        at: str,
        project_id: str,
        media_id: str,
        *,
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run IeYTke to retrieve an existing layered SVG."""
        payload = await self._current_rpc(
            rpc_id="IeYTke",
            argument=[self._normalize_media_name(media_id)],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
            timeout=max(
                int(self._get_runtime_config().flow_image_request_timeout or 60), 60
            ),
        )
        return self._normalize_frontend_svg_response(payload, fetch_mode=True)

    async def _current_generate_video(
        self,
        *,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        mode: str,
        token_id: Optional[int],
        token_video_concurrency: Optional[int],
        google_cookies: Optional[str],
        reference_media_ids: Optional[List[str]] = None,
        start_media_id: Optional[str] = None,
        end_media_id: Optional[str] = None,
        video_media_id: Optional[str] = None,
        resolution: Optional[str] = None,
        source_duration_seconds: Optional[float] = None,
    ) -> dict:
        await self._frontend_cookie(google_cookies, token_id)
        max_retries = max(1, int(self._get_runtime_config().flow_max_retries or 1))
        model_keys = [str(model_key or "").strip()]
        # Flow currently exposes both relaxed and standard short-duration keys.
        # Some Pro accounts return code=[5] for the relaxed key; retry the exact
        # same duration/mode without the suffix before repeating the same request.
        if "_relaxed" in model_keys[0]:
            model_keys.append(model_keys[0].replace("_relaxed", ""))
        attempt_budget = max(max_retries, len(model_keys))
        fallback_model_key: Optional[str] = None
        unusual_activity_hits = 0
        last_error: Optional[Exception] = None
        for retry_attempt in range(attempt_budget):
            browser_id = None
            request_model_key = fallback_model_key or model_keys[0]
            try:
                token, browser_id = await self._get_recaptcha_token(
                    project_id,
                    action="VIDEO_GENERATION",
                    token_id=token_id,
                    website_url=self._build_flow_frontend_project_page_url(project_id),
                )
                if not token:
                    raise RuntimeError("Failed to obtain reCAPTCHA token")
                rpc_id, argument = self._build_frontend_video_generation_argument(
                    project_id=project_id,
                    prompt=prompt,
                    model_key=request_model_key,
                    aspect_ratio=aspect_ratio,
                    recaptcha_token=token,
                    # Protocol requests use an independent session id instead of
                    # a native StreamChat session.
                    session_id=str(uuid.uuid4()).upper(),
                    mode=mode,
                    reference_media_ids=reference_media_ids,
                    start_media_id=start_media_id,
                    end_media_id=end_media_id,
                    video_media_id=video_media_id,
                    resolution=resolution,
                    source_duration_seconds=source_duration_seconds,
                )
                payload = await self._current_rpc(
                    rpc_id=rpc_id,
                    argument=argument,
                    google_cookies=google_cookies,
                    token_id=token_id,
                    project_id=project_id,
                    timeout=max(self._get_video_submit_timeout(), 90),
                )
                return self._normalize_frontend_video_submission(
                    payload,
                    project_id=project_id,
                    aspect_ratio=aspect_ratio,
                    model_key=request_model_key,
                    rpc_id=rpc_id,
                )
            except Exception as error:
                last_error = error
                # MODEL_ACCESS_DENIED 为账号权限拒绝，重试不会改变结果
                if "MODEL_ACCESS_DENIED" in str(error):
                    raise
                error_text = str(error).lower()
                is_missing_model = bool(
                    re.search(r"code\s*=\s*\[?5\]?", error_text)
                    or "not_found" in error_text
                    or "not found" in error_text
                )
                if is_missing_model and request_model_key != model_keys[-1]:
                    fallback_model_key = model_keys[-1]
                    debug_logger.log_warning(
                        "[VIDEO] Flow 未找到 relaxed 模型 key，回退同一时长标准 key: "
                        f"{request_model_key} -> {model_keys[-1]}"
                    )
                    continue
                retry_handler = getattr(
                    self, "_handle_retryable_generation_error", None
                )
                if retry_handler is None:
                    if retry_attempt >= max_retries - 1:
                        raise
                    continue
                if "public_error_unusual_activity" in error_text:
                    unusual_activity_hits += 1
                if (
                    retry_attempt >= max_retries - 1
                    or unusual_activity_hits > UNUSUAL_ACTIVITY_SAME_TOKEN_RETRIES
                ):
                    # 不再同号重试，但仍需通知打码服务自愈（清缓存/重建浏览器）
                    await self._notify_browser_captcha_error(
                        browser_id=getattr(error, "browser_ref", None) or browser_id,
                        project_id=project_id,
                        error_reason=self._get_retry_reason(str(error))
                        or str(error)[:120],
                        error_message=str(error),
                    )
                    raise
                should_retry = await retry_handler(
                    error,
                    retry_attempt,
                    max_retries,
                    browser_id,
                    project_id,
                    "[VIDEO] ",
                )
                if not should_retry:
                    raise
            finally:
                await self._notify_browser_captcha_request_finished(browser_id)
        raise last_error or RuntimeError("Flow frontend video generation failed")

    async def generate_video_text(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        use_v2_model_config: bool = False,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="text",
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_video_reference_images(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        reference_images: List[Dict],
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        media_ids = [
            str(item.get("mediaId") or item.get("name") or "").strip()
            for item in reference_images or []
            if isinstance(item, dict)
        ]
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="references",
            reference_media_ids=media_ids,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_video_start_end(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        start_media_id: str,
        end_media_id: str,
        use_v2_model_config: bool = False,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="start_end",
            start_media_id=start_media_id,
            end_media_id=end_media_id,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_video_start_image(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        start_media_id: str,
        use_v2_model_config: bool = False,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="start",
            start_media_id=start_media_id,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_video_extend(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        video_media_id: str,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="extend",
            video_media_id=video_media_id,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_video_edit(
        self,
        at: str,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        video_media_id: str,
        video_duration_seconds: float,
        reference_media_ids: Optional[List[str]] = None,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        """Omni video edit: restyle an uploaded clip, optionally with image references."""
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="edit",
            video_media_id=video_media_id,
            reference_media_ids=reference_media_ids,
            source_duration_seconds=video_duration_seconds,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def generate_omni_reference_video(
        self,
        at: str,
        st: str,
        project_id: str,
        prompt: str,
        aspect_ratio: str,
        reference_media_ids: List[str],
        model_usage_key: str = "macaron_cookie_r2v_10s",
        model_display_name: str = "Omni 1.2 Flash",
        duration: int = 10,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self._current_generate_video(
            project_id=project_id,
            prompt=prompt,
            model_key=model_usage_key,
            aspect_ratio=aspect_ratio,
            mode="references",
            reference_media_ids=reference_media_ids,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def upsample_video(
        self,
        at: str,
        project_id: str,
        video_media_id: str,
        aspect_ratio: str,
        resolution: str,
        model_key: str,
        user_paygate_tier: str = "PAYGATE_TIER_ONE",
        token_id: Optional[int] = None,
        token_video_concurrency: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        return await self._current_generate_video(
            project_id=project_id,
            prompt="",
            model_key=model_key,
            aspect_ratio=aspect_ratio,
            mode="upsample",
            video_media_id=video_media_id,
            resolution=resolution,
            token_id=token_id,
            token_video_concurrency=token_video_concurrency,
            google_cookies=google_cookies,
        )

    async def check_video_status(
        self,
        at: str,
        operations: List[Dict],
        token_id: Optional[int] = None,
        google_cookies: Optional[str] = None,
    ) -> dict:
        operation_ids: List[str] = []
        for operation in operations or []:
            operation_id = str(
                (operation or {}).get("name")
                or ((operation or {}).get("operation") or {}).get("name")
                or ""
            ).strip()
            if operation_id and operation_id not in operation_ids:
                operation_ids.append(operation_id)
        if not operation_ids:
            raise ValueError("视频状态查询缺少 Flow frontend operation ID")
        first_operation = operations[0] if operations else {}
        project_id = str((first_operation or {}).get("projectId") or "").strip()
        payload = await self._current_rpc(
            rpc_id="jwpduf",
            argument=[None, None, [[operation_id] for operation_id in operation_ids]],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id or None,
            timeout=max(self._get_video_poll_timeout(), 30),
        )
        normalized = self._normalize_frontend_video_status(payload, operations)
        checked_operations = normalized.get("operations") or []
        for operation in checked_operations:
            if "SUCCESSFUL" in str(operation.get("status") or ""):
                continue
            operation_body = operation.get("operation") or {}
            metadata = operation_body.get("metadata") or {}
            video_info = (
                metadata.get("video") if isinstance(metadata.get("video"), dict) else {}
            )
            media_name = str(
                operation.get("mediaName")
                or video_info.get("mediaName")
                or operation.get("name")
                or operation_body.get("name")
                or ""
            ).strip()
            if not media_name:
                continue
            try:
                operation_id = str(
                    operation.get("name") or operation_body.get("name") or ""
                ).strip()
                media = await self.get_media(
                    at,
                    media_name,
                    google_cookies=google_cookies,
                    token_id=token_id,
                    project_id=project_id or None,
                    operation_id=operation_id or None,
                )
            except Exception as media_error:
                debug_logger.log_warning(
                    f"[VIDEO POLL] media fallback failed for {media_name}: {media_error}"
                )
                continue
            video_url = str((media.get("video") or {}).get("fifeUrl") or "").strip()
            if "/video/" not in video_url:
                continue
            video_info = dict(video_info or {})
            video_info["fifeUrl"] = video_url
            video_info.setdefault("mediaName", media_name)
            metadata = dict(metadata)
            metadata["video"] = video_info
            operation_body = dict(operation_body)
            operation_body["metadata"] = metadata
            operation["operation"] = operation_body
            operation["status"] = "MEDIA_GENERATION_STATUS_SUCCESSFUL"
            operation["progress"] = 100
        return normalized

    async def run_concatenation(
        self,
        at: str,
        original_media_id: str,
        extend_media_id: str,
        **_: Any,
    ) -> dict:
        raise RuntimeError(
            "Current Flow frontend does not expose a media concatenation RPC"
        )

    async def poll_concatenation_status(
        self,
        at: str,
        operation_name: str,
        timeout: int = 300,
        poll_interval: int = 3,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> dict:
        raise RuntimeError(
            "Current Flow frontend does not expose a media concatenation RPC"
        )

    async def get_flow_creation_agent_session(
        self,
        at: str,
        project_id: str,
        *,
        account_id: Optional[str] = None,
        allow_global_fallback: bool = True,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> Optional[str]:
        payload = await self._current_rpc(
            rpc_id="mrlkwd",
            argument=[project_id],
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
        )
        return self._find_uuid_value(payload, excluded={project_id}) or None

    async def get_flow_creation_agent_session_detail(
        self,
        at: str,
        agent_session_id: str,
        *,
        account_id: Optional[str] = None,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload = await self._current_rpc(
            rpc_id="GN0Bre",
            argument=[agent_session_id],
            google_cookies=google_cookies,
            token_id=token_id,
        )
        return {"session": payload, "frontendRpc": "GN0Bre"}

    async def create_flow_entity(self, *args: Any, **kwargs: Any) -> str:
        raise RuntimeError(
            "Flow entities are submitted through the current reference-media RPC"
        )

    async def copy_project_media_to_character_slot(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        raise RuntimeError(
            "Character media is submitted through the current reference-media RPC"
        )

    async def stream_flow_creation_agent(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        raise RuntimeError(
            "Direct AI Sandbox agent streaming is retired; use current generation RPCs"
        )

    async def _warmup_flow_video_frontend_context(
        self, *args: Any, **kwargs: Any
    ) -> None:
        return None

    async def _labs_trpc_get_with_st(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("The retired Labs tRPC transport is disabled")

    async def _labs_trpc_post_with_st(
        self, *args: Any, **kwargs: Any
    ) -> Dict[str, Any]:
        raise RuntimeError("The retired Labs tRPC transport is disabled")

    async def _aisandbox_request(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("The retired AI Sandbox REST transport is disabled")
