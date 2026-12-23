"""Current flow.google.com frontend RPC transport and response adapters."""

import hashlib
import inspect
import asyncio
import json
import math
import contextvars
import random
import re
import time
import uuid
from http.cookiejar import CookieJar
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urlparse, urljoin

from curl_cffi import CurlInfo, CurlOpt
from curl_cffi.requests import AsyncSession, Cookies
from curl_cffi.requests.cookies import CurlMorsel

from ..core.logger import debug_logger
from .browser_cookie_utils import serialize_cookie_header_for_url
from .flow_cookies import FlowCookieJar


class FlowFrontendMixin:
    """Frontend RPC helpers shared by project and media generation flows."""

    SVG_EDITOR_APPLET_ID = "73537abf-077c-4a0f-a2bc-780034e741db"
    SVG_EDITOR_APPLET_VERSION = "0028d773-d0a4-488d-a018-49255bda3c79"

    def get_updated_flow_cookies(self, original: Optional[str]) -> str:
        """Return the latest matching cookie snapshot in this async context."""
        storage = str(original or "").strip()
        context = getattr(self, "_flow_cookie_storage_ctx", None)
        snapshot = context.get() if context is not None else None
        if snapshot and storage in snapshot:
            return snapshot[1]
        return storage

    def _remember_flow_cookies(self, original: str, cookie_jar: FlowCookieJar) -> None:
        if not hasattr(self, "_flow_cookie_storage_ctx"):
            self._flow_cookie_storage_ctx = contextvars.ContextVar(
                "flow_cookie_storage", default=None
            )
        self._flow_cookie_storage_ctx.set((original, cookie_jar.export_storage()))

    BOOTSTRAP_CACHE_TTL_SECONDS = 300.0
    BOOTSTRAP_CACHE_MAX_ENTRIES = 256

    def _get_bootstrap_cache(self) -> Dict[tuple[str, str], Dict[str, Any]]:
        cache = getattr(self, "_frontend_bootstrap_cache", None)
        if cache is None:
            cache = {}
            self._frontend_bootstrap_cache = cache
        return cache

    STREAM_CHAT_RPC_PATH = (
        "/_/AiSandboxAngularFrontend/data/"
        "google.internal.labs.aisandbox.proto.flow.agent.v1."
        "FlowCreationAgentService/StreamChat"
    )

    @staticmethod
    def _build_flow_frontend_project_page_url(project_id: str) -> str:
        return f"https://flow.google.com/project/{project_id}"

    @staticmethod
    def _parse_flow_cookie_storage(raw: Optional[str]) -> str:
        return serialize_cookie_header_for_url(raw)

    async def _resolve_flow_frontend_cookie_storage(
        self,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
    ) -> str:
        cookie_storage = str(google_cookies or "").strip()
        if not cookie_storage and token_id is not None and self.db is not None:
            token = await self.db.get_token(int(token_id))
            cookie_storage = (
                str(getattr(token, "google_cookies", "") or "").strip()
                if token
                else ""
            )
        return cookie_storage

    @staticmethod
    def _parse_batchexecute_frames(response_text: str) -> List[List[Any]]:
        frames: List[List[Any]] = []
        for line in str(response_text or "").splitlines():
            line = line.strip()
            if not line.startswith("["):
                continue
            try:
                frame = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(frame, list):
                frames.append(frame)
        return frames

    @staticmethod
    def _extract_batchexecute_payload(
        frames: List[List[Any]],
        rpc_id: str,
    ) -> Optional[Any]:
        for frame in frames:
            for item in frame:
                if not isinstance(item, list) or len(item) < 3:
                    continue
                if item[0] != "wrb.fr" or item[1] != rpc_id:
                    continue
                try:
                    return json.loads(item[2])
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def _extract_frontend_rpc_error_code(value: Any) -> str:
        if isinstance(value, str):
            return value if value.startswith(("PUBLIC_ERROR_", "ERROR_")) else ""
        if isinstance(value, (list, tuple)):
            for item in value:
                code = FlowFrontendMixin._extract_frontend_rpc_error_code(item)
                if code:
                    return code
        return ""

    @classmethod
    def _raise_batchexecute_error(
        cls,
        frames: List[List[Any]],
        rpc_id: str,
    ) -> None:
        for frame in frames:
            for item in frame:
                if not isinstance(item, list) or len(item) < 3:
                    continue
                if item[0] == "er":
                    code = item[5] if len(item) > 5 and item[5] is not None else None
                    if code is None and len(item) > 6:
                        code = item[6]
                    code = code if code is not None else "unknown"
                    if str(code) == "401":
                        raise RuntimeError(
                            "Flow 登录认证失败：Google Cookie 已失效、不完整，或来自不同账号 "
                            f"(rpc={rpc_id}, code=401)"
                        )
                    raise RuntimeError(
                        f"Flow frontend RPC rejected: rpc={rpc_id}, code={code}"
                    )
                if item[0] != "wrb.fr" or item[1] != rpc_id:
                    continue
                error_detail = item[5] if len(item) > 5 else None
                error_code = cls._extract_frontend_rpc_error_code(error_detail)
                if error_code:
                    raise RuntimeError(
                        f"Flow frontend RPC rejected: rpc={rpc_id}, error={error_code}"
                    )
                if item[2] is None and error_detail is not None:
                    raise RuntimeError(
                        f"Flow frontend RPC rejected: rpc={rpc_id}, code={error_detail}"
                    )

    async def _resolve_flow_frontend_cookie_header(
        self,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        target_url: str = "https://flow.google.com/projects",
    ) -> str:
        cookie_storage = await self._resolve_flow_frontend_cookie_storage(
            google_cookies=google_cookies,
            token_id=token_id,
        )
        cookie_header = serialize_cookie_header_for_url(cookie_storage, target_url)
        if not cookie_header:
            raise RuntimeError(
                "Flow frontend generation requires Google session cookies"
            )
        return cookie_header

    IMAGE_THINKING_LEVEL_MAP = {
        "minimal": 1,
        "low": 2,
        "medium": 3,
        "med": 3,
        "high": 4,
    }

    IMAGE_NATIVE_RESOLUTION_MAP = {
        "1k": 1,
        "2k": 2,
    }

    @staticmethod
    def _map_frontend_image_aspect_ratio(aspect_ratio: str) -> int:
        mapping = {
            "IMAGE_ASPECT_RATIO_SQUARE": 1,
            "SQUARE": 1,
            "1:1": 1,
            "IMAGE_ASPECT_RATIO_PORTRAIT": 2,
            "PORTRAIT": 2,
            "9:16": 2,
            "IMAGE_ASPECT_RATIO_16_9": 3,
            "IMAGE_ASPECT_RATIO_LANDSCAPE": 3,
            "LANDSCAPE": 3,
            "16:9": 3,
            "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR": 4,
            "THREE-FOUR": 4,
            "THREE_FOUR": 4,
            "3:4": 4,
            "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE": 5,
            "FOUR-THREE": 5,
            "FOUR_THREE": 5,
            "4:3": 5,
            "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE": 6,
            "TWO-THREE": 6,
            "TWO_THREE": 6,
            "2:3": 6,
            "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO": 7,
            "THREE-TWO": 7,
            "THREE_TWO": 7,
            "3:2": 7,
            "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE": 8,
            "FOUR-FIVE": 8,
            "FOUR_FIVE": 8,
            "4:5": 8,
            "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR": 9,
            "FIVE-FOUR": 9,
            "FIVE_FOUR": 9,
            "5:4": 9,
            "IMAGE_ASPECT_RATIO_ULTRAWIDE": 10,
            "ULTRAWIDE": 10,
            "21:9": 10,
            "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR": 11,
            "ONE-FOUR": 11,
            "ONE_FOUR": 11,
            "1:4": 11,
            "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE": 12,
            "FOUR-ONE": 12,
            "FOUR_ONE": 12,
            "4:1": 12,
            "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT": 13,
            "ONE-EIGHT": 13,
            "ONE_EIGHT": 13,
            "1:8": 13,
            "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE": 14,
            "EIGHT-ONE": 14,
            "EIGHT_ONE": 14,
            "8:1": 14,
        }
        try:
            return mapping[str(aspect_ratio or "").strip().upper()]
        except KeyError as exc:
            raise ValueError(
                f"Unsupported Flow image aspect ratio: {aspect_ratio}"
            ) from exc

    @staticmethod
    def _encode_frontend_segment_box(box: Any) -> List[int]:
        if isinstance(box, dict):
            coords = [
                box.get("y1", box.get("ymin", box.get("top", 0))),
                box.get("x1", box.get("xmin", box.get("left", 0))),
                box.get("y2", box.get("ymax", box.get("bottom", 0))),
                box.get("x2", box.get("xmax", box.get("right", 0))),
            ]
        elif isinstance(box, (list, tuple)) and len(box) >= 4:
            coords = list(box[:4])
        else:
            raise ValueError(f"Invalid segment bounding box: {box!r}")
        encoded: List[int] = []
        for value in coords:
            num = float(value)
            # Accept either [0, 1] normalized floats or [0, 1000] integers.
            if 0.0 <= num <= 1.0 and not isinstance(value, int):
                num *= 1000.0
            encoded.append(max(0, min(1000, int(round(num)))))
        return encoded

    @classmethod
    def _encode_frontend_segment_edits(
        cls,
        segment_edits: Optional[List[Any]],
    ) -> Optional[List[Any]]:
        if not segment_edits:
            return None

        encoded_edits: List[Any] = []
        action_slot_map = {
            "prompt": 1,
            "remove": 2,
            "isolate": 3,
            "preserve": 4,
            "color": 5,
            "move": 6,
        }
        for edit in segment_edits:
            if isinstance(edit, list):
                encoded_edits.append(edit)
                continue
            if not isinstance(edit, dict):
                raise ValueError(f"Invalid segment edit payload: {edit!r}")

            raw_segments = edit.get("segments") or (
                [edit["segment"]] if isinstance(edit.get("segment"), (dict, list)) else []
            )
            encoded_segments: List[Any] = []
            for seg in raw_segments:
                if isinstance(seg, list):
                    encoded_segments.append(seg)
                    continue
                if not isinstance(seg, dict):
                    raise ValueError(f"Invalid segment item: {seg!r}")
                box_val = seg.get("box") if "box" in seg else seg
                encoded_box = cls._encode_frontend_segment_box(box_val)
                seg_entry: List[Any] = [encoded_box, str(seg.get("label") or "")]
                if seg.get("priority") is not None:
                    seg_entry.append(int(seg["priority"]))
                encoded_segments.append(seg_entry)

            action = str(edit.get("action") or edit.get("type") or "").strip().lower()
            if action not in action_slot_map:
                raise ValueError(f"Unsupported segment edit action: {action!r}")

            slot = action_slot_map[action]
            item: List[Any] = [encoded_segments] + [None] * slot
            if action == "prompt":
                prompt_text = str(edit.get("prompt") or "")
                item[slot] = [cls._frontend_prompt(prompt_text)]
            elif action in {"remove", "isolate", "preserve"}:
                item[slot] = []
            elif action == "color":
                item[slot] = [str(edit.get("color") or "")]
            elif action == "move":
                target_box_raw = edit.get("targetBox") or edit.get("target_box") or edit.get("box")
                target_box = cls._encode_frontend_segment_box(target_box_raw)
                rotation = float(edit.get("rotation") or 0.0)
                item[slot] = [target_box, rotation]

            encoded_edits.append(item)

        return encoded_edits or None

    @staticmethod
    def _frontend_project_context(
        project_id: str,
        recaptcha_token: str,
    ) -> List[Any]:
        return [
            None,
            22,
            None,
            None,
            None,
            project_id,
            None,
            None,
            None,
            None,
            [recaptcha_token, 1],
        ]

    @classmethod
    def _normalize_thinking_level(cls, thinking_level: Optional[str]) -> Optional[int]:
        if thinking_level is None:
            return None
        if isinstance(thinking_level, int):
            return thinking_level if thinking_level in {1, 2, 3, 4} else None
        key = str(thinking_level).strip().lower()
        return cls.IMAGE_THINKING_LEVEL_MAP.get(key)

    @classmethod
    def _normalize_native_resolution(cls, image_resolution: Optional[Any]) -> Optional[int]:
        if image_resolution is None:
            return None
        if isinstance(image_resolution, int):
            return image_resolution if image_resolution in {1, 2} else None
        key = str(image_resolution).strip().lower()
        if "2k" in key:
            return 2
        if "1k" in key:
            return 1
        return cls.IMAGE_NATIVE_RESOLUTION_MAP.get(key)

    @staticmethod
    def _normalize_image_count(image_count: Optional[Any]) -> int:
        if image_count is None:
            return 1
        try:
            parsed = int(image_count)
        except (TypeError, ValueError):
            return 1
        return max(1, min(4, parsed))

    def _build_frontend_image_generation_argument(
        self,
        *,
        project_id: str,
        prompt: str,
        model_name: str,
        aspect_ratio: str,
        recaptcha_token: str,
        session_id: str,
        image_inputs: Optional[List[Dict[str, Any]]] = None,
        thinking_level: Optional[Any] = None,
        segment_edits: Optional[List[Any]] = None,
        image_resolution: Optional[Any] = None,
        image_count: int = 1,
    ) -> List[Any]:
        formatted_refs: List[List[Any]] = []
        for image_input in image_inputs or []:
            if not isinstance(image_input, dict):
                continue
            media_id = str(
                image_input.get("name") or image_input.get("mediaId") or ""
            ).strip()
            if not media_id:
                continue
            raw_type = str(image_input.get("imageInputType") or "").strip().upper()
            explicit_type = image_input.get("inputType") or image_input.get("type")
            if explicit_type in (2, "2") or "SOURCE" in raw_type:
                input_type = 2
            else:
                input_type = 1
            formatted_refs.append([media_id, None, None, None, input_type])

        count = self._normalize_image_count(image_count)
        client_context = self._frontend_project_context(project_id, recaptcha_token)
        mapped_aspect_ratio = self._map_frontend_image_aspect_ratio(aspect_ratio)
        thinking_enum = self._normalize_thinking_level(thinking_level)
        if thinking_enum is None and formatted_refs:
            thinking_enum = 4
        encoded_segments = self._encode_frontend_segment_edits(segment_edits)
        resolution_enum = self._normalize_native_resolution(image_resolution)

        requests: List[List[Any]] = []
        for _ in range(count):
            seed = random.randint(1, 2147483647)
            request: List[Any] = [
                None,
                None,
                formatted_refs or None,
                seed,
                mapped_aspect_ratio,
                model_name,
                None,
                client_context,
                [[[prompt]]],
                None,
                None,
                None,
                session_id,
                str(uuid.uuid4()).upper(),
            ]

            if resolution_enum is not None:
                request.extend([thinking_enum, encoded_segments, None, resolution_enum])
            elif encoded_segments is not None:
                request.extend([thinking_enum, encoded_segments])
            elif thinking_enum is not None:
                request.append(thinking_enum)
            requests.append(request)

        return [
            None,
            requests,
            count,
            client_context,
            [session_id],
        ]

    @staticmethod
    def _map_frontend_video_aspect_ratio(aspect_ratio: str) -> int:
        normalized = str(aspect_ratio or "").strip().upper()
        if "PORTRAIT" in normalized:
            return 1
        if "SQUARE" in normalized:
            return 0
        return 2

    @staticmethod
    def _frontend_prompt(prompt: str) -> List[Any]:
        return [[[str(prompt or "")]]]

    @staticmethod
    def _frontend_generation_metadata(session_id: str) -> List[Any]:
        return [None, None, None, None, session_id, str(uuid.uuid4()).upper()]

    @staticmethod
    def _frontend_media_reference(media_id: str) -> List[Any]:
        return [None, str(media_id or "").strip()]

    # Flow expresses the source clip range of a video edit in 1/30 s units
    # (a 5.01 s upload is sent as 0..150 next to its [5, 10000000] duration).
    FRONTEND_VIDEO_SEGMENT_UNITS_PER_SECOND = 30

    @classmethod
    def _frontend_video_source_segment(
        cls,
        video_media_id: str,
        duration_seconds: float,
    ) -> List[Any]:
        """Source clip of a jIps6 video edit: [_, mediaId, start, end, _, [], duration]."""
        duration = float(duration_seconds or 0)
        if duration <= 0:
            raise ValueError("Video edit requires the source video duration")
        seconds = int(duration)
        nanos = int(round((duration - seconds) * 1_000_000_000))
        end_units = max(
            1, int(round(duration * cls.FRONTEND_VIDEO_SEGMENT_UNITS_PER_SECOND))
        )
        return [
            None,
            str(video_media_id or "").strip(),
            0,
            end_units,
            None,
            [],
            [seconds, nanos],
        ]

    @staticmethod
    def _frontend_video_resolution(resolution: Optional[str]) -> Optional[int]:
        normalized = str(resolution or "").strip().upper()
        if not normalized:
            return None
        if "4K" in normalized:
            return 4
        if "1080" in normalized:
            return 3
        if "720" in normalized:
            return 2
        if "360" in normalized:
            return 1
        return None

    @classmethod
    def _find_flow_content_url(cls, value: Any, media_kind: str) -> str:
        if isinstance(value, str):
            marker = f"/{media_kind}/"
            return value if value.startswith("https://") and marker in value else ""
        if isinstance(value, list):
            for item in value:
                url = cls._find_flow_content_url(item, media_kind)
                if url:
                    return url
        elif isinstance(value, dict):
            for item in value.values():
                url = cls._find_flow_content_url(item, media_kind)
                if url:
                    return url
        return ""

    @staticmethod
    def _is_uuid(value: Any) -> bool:
        return bool(
            isinstance(value, str)
            and re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                value,
                re.IGNORECASE,
            )
        )

    @classmethod
    def _find_uuid_value(
        cls,
        value: Any,
        excluded: Optional[set[str]] = None,
    ) -> str:
        excluded = {item.lower() for item in (excluded or set())}
        if isinstance(value, str):
            for candidate in re.findall(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                value,
                re.IGNORECASE,
            ):
                if candidate.lower() not in excluded:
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

    @staticmethod
    def _is_frontend_auth_error(exc: Exception) -> bool:
        message = str(exc or "")
        lowered = message.lower()
        return (
            "flow 登录认证失败" in lowered
            or "requires google session cookies" in lowered
            or "unauthenticated" in lowered
            or "session expired" in lowered
            or bool(re.search(r"\b401\b", lowered))
            or bool(
                re.search(
                    r"\bcode=(?:\[\s*16(?=\s*(?:[,\]\)]|$))|16\b(?!\.\d))",
                    lowered,
                )
            )
        )

    @classmethod
    def _normalize_frontend_image_media_id(cls, raw_id: Any) -> str:
        media_id = str(raw_id or "").strip()
        if not media_id:
            return ""
        if "/" in media_id:
            tail = media_id.rstrip("/").rsplit("/", 1)[-1]
            if cls._is_uuid(tail):
                return tail
        return media_id

    @classmethod
    def _frontend_image_entry_key(cls, media_id: str) -> str:
        return media_id.lower() if cls._is_uuid(media_id) else media_id

    @staticmethod
    def _build_get_media_kwargs(
        get_media: Any,
        *,
        google_cookies: Optional[str],
        token_id: Optional[int],
        project_id: Optional[str],
    ) -> Dict[str, Any]:
        candidate_kwargs = {
            "google_cookies": google_cookies,
            "token_id": token_id,
            "project_id": project_id,
        }
        try:
            params = inspect.signature(get_media).parameters
        except (TypeError, ValueError):
            return candidate_kwargs
        if any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in params.values()
        ):
            return candidate_kwargs
        return {
            key: value
            for key, value in candidate_kwargs.items()
            if key in params
        }

    @classmethod
    def _extract_frontend_image_entries(
        cls, payload: Any
    ) -> List[tuple[str, str]]:
        """Extract unique (media_id, inline_image_url) entries in payload order."""
        media_items = (
            payload[0]
            if isinstance(payload, list) and payload and isinstance(payload[0], list)
            else []
        )
        entries: List[tuple[str, str]] = []
        index_by_id: Dict[str, int] = {}
        for item in media_items:
            if not isinstance(item, list) or not item:
                continue
            media_id = cls._normalize_frontend_image_media_id(item[0])
            if not media_id:
                continue
            image_url = cls._find_flow_content_url(item, "image")
            key = cls._frontend_image_entry_key(media_id)
            if key in index_by_id:
                existing_idx = index_by_id[key]
                existing_id, existing_url = entries[existing_idx]
                if not existing_url and image_url:
                    entries[existing_idx] = (existing_id, image_url)
                continue
            index_by_id[key] = len(entries)
            entries.append((media_id, image_url))
        return entries

    @classmethod
    def _extract_resolved_image_url(cls, resolved: Any) -> str:
        """Extract an image download URL from a get_media (as29s) result."""
        if not isinstance(resolved, dict):
            return ""
        image = resolved.get("image")
        if isinstance(image, dict):
            generated_image = image.get("generatedImage")
            if isinstance(generated_image, dict):
                url = str(generated_image.get("fifeUrl") or "").strip()
                if url:
                    return url
            url = str(image.get("fifeUrl") or "").strip()
            if url:
                return url
        direct_url = str(resolved.get("fifeUrl") or "").strip()
        if direct_url:
            return direct_url
        return cls._find_flow_content_url(resolved, "image")

    @classmethod
    def _normalize_frontend_image_generation_response(
        cls, payload: Any
    ) -> Dict[str, Any]:
        media: List[Dict[str, Any]] = []
        for media_id, image_url in cls._extract_frontend_image_entries(payload):
            if media_id and image_url:
                media.append(
                    {
                        "name": media_id,
                        "image": {"generatedImage": {"fifeUrl": image_url}},
                    }
                )
        if not media:
            raise RuntimeError("Flow frontend image RPC returned no downloadable media")
        return {"media": media, "frontendRpc": "ogiZ0b"}

    async def _resolve_frontend_image_generation_response(
        self,
        payload: Any,
        *,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Normalize ogiZ0b output and resolve unresolved UUID items via as29s get_media.

        When Google returns capability URLs (e.g. lh3.googleusercontent.com/asb/...)
        instead of inline signed flow-content.google/image/... URLs, fetch the signed
        download URL for each unresolved UUID while preserving item order and skipping
        get_media calls for items that already resolved inline.
        """
        entries = self._extract_frontend_image_entries(payload)
        unresolved_ids = [
            media_id
            for media_id, image_url in entries
            if not image_url and self._is_uuid(media_id)
        ]

        get_media = getattr(self, "get_media", None)
        if not unresolved_ids or not callable(get_media):
            return self._normalize_frontend_image_generation_response(payload)

        get_media_kwargs = self._build_get_media_kwargs(
            get_media,
            google_cookies=google_cookies,
            token_id=token_id,
            project_id=project_id,
        )
        resolved_urls: Dict[str, str] = {}
        used_as29s = False
        last_get_media_error: Optional[Exception] = None
        for media_id in unresolved_ids:
            try:
                resolved = await get_media(
                    getattr(self, "FRONTEND_ACCESS_TOKEN", ""),
                    media_id,
                    **get_media_kwargs,
                )
            except Exception as exc:
                if self._is_frontend_auth_error(exc):
                    raise
                last_get_media_error = exc
                debug_logger.log_warning(
                    f"[FLOW_FRONTEND] as29s get_media fallback failed for {media_id}: {exc}"
                )
                continue
            image_url = self._extract_resolved_image_url(resolved)
            if image_url:
                resolved_urls[self._frontend_image_entry_key(media_id)] = image_url
                used_as29s = True

        media: List[Dict[str, Any]] = []
        for media_id, inline_url in entries:
            final_url = inline_url or resolved_urls.get(
                self._frontend_image_entry_key(media_id), ""
            )
            if final_url:
                media.append(
                    {
                        "name": media_id,
                        "image": {"generatedImage": {"fifeUrl": final_url}},
                    }
                )

        if not media:
            if last_get_media_error is not None:
                raise last_get_media_error
            raise RuntimeError("Flow frontend image RPC returned no downloadable media")

        return {
            "media": media,
            "frontendRpc": "ogiZ0b+as29s" if used_as29s else "ogiZ0b",
        }

    @staticmethod
    def _normalize_frontend_segments_response(payload: Any) -> Dict[str, Any]:
        """Normalize CsdYNb object segmentation response into structured segments."""
        raw_items = payload
        if isinstance(raw_items, list) and len(raw_items) == 1 and isinstance(raw_items[0], list):
            # Unwrap outer list if payload is [[seg1, seg2, ...]] rather than [seg1]
            first = raw_items[0]
            if (
                first
                and all(isinstance(item, list) for item in first)
                and (
                    len(first) > 1
                    or not first[0]
                    or isinstance(first[0][0], list)
                    or (len(first[0]) > 1 and isinstance(first[0][1], str))
                )
            ):
                raw_items = first

        segments: List[Dict[str, Any]] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, list) or not entry:
                    continue
                box = entry[0] if isinstance(entry[0], list) else []
                label = str(entry[1] or "").strip() if len(entry) > 1 and entry[1] is not None else ""
                priority = entry[2] if len(entry) > 2 else None
                segments.append(
                    {
                        "box": [
                            int(coord)
                            if isinstance(coord, (int, float))
                            and not isinstance(coord, bool)
                            and math.isfinite(coord)
                            else 0
                            for coord in box[:4]
                        ],
                        "label": label,
                        "priority": (
                            int(priority)
                            if isinstance(priority, (int, float))
                            and not isinstance(priority, bool)
                            and math.isfinite(priority)
                            else priority
                        ),
                    }
                )
        return {"segments": segments, "frontendRpc": "CsdYNb"}

    @classmethod
    def _normalize_frontend_layers_response(cls, payload: Any) -> Dict[str, Any]:
        """Normalize b7qELb decompose-image-layers response."""
        layers_raw = (
            payload[0]
            if isinstance(payload, list) and payload and isinstance(payload[0], list)
            else []
        )
        layers: List[Dict[str, Any]] = []
        for idx, item in enumerate(layers_raw):
            if not isinstance(item, list):
                continue
            name = str(item[0] or "").strip() if len(item) > 0 and item[0] is not None else f"layer-{idx + 1}"
            media_id = str(item[2] or "").strip() if len(item) > 2 and item[2] is not None else ""
            if not media_id:
                media_id = cls._find_uuid_value(item)
            url = cls._find_flow_content_url(item, "image")
            layers.append(
                {
                    "index": idx,
                    "is_background": idx == 0,
                    "name": name,
                    "mediaId": media_id or None,
                    "url": url or None,
                    "raw": item,
                }
            )
        return {"layers": layers, "frontendRpc": "b7qELb"}

    async def _resolve_frontend_layers_response(
        self,
        payload: Any,
        *,
        google_cookies: Optional[str] = None,
        token_id: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Normalize b7qELb layers and resolve missing/lh3 URLs via as29s get_media.

        Google Flow b7qELb typically returns layer entries with url=None where raw[0] (name)
        is the as29s-resolvable media UUID and raw[2] (mediaId) is a workflow ID. We prioritize
        layer["name"] and fall back to layer["mediaId"].
        """
        result = self._normalize_frontend_layers_response(payload)
        layers = result.get("layers") or []
        sem = asyncio.Semaphore(4)

        async def _resolve_layer(layer: Dict[str, Any]) -> bool:
            current_url = str(layer.get("url") or "").strip()
            if current_url and "lh3.googleusercontent.com" not in current_url.lower():
                return False

            candidates: List[str] = []
            for raw_id in (layer.get("name"), layer.get("mediaId")):
                norm = self._normalize_frontend_image_media_id(raw_id)
                if norm and self._find_uuid_value(norm) and norm not in candidates:
                    candidates.append(norm)

            for cand_id in candidates:
                async with sem:
                    try:
                        resolved = await self.get_media(
                            self.FRONTEND_ACCESS_TOKEN,
                            cand_id,
                            google_cookies=google_cookies,
                            token_id=token_id,
                            project_id=project_id,
                        )
                    except Exception as exc:
                        if self._is_frontend_auth_error(exc):
                            raise
                        debug_logger.log_warning(
                            f"[FLOW_FRONTEND] Failed to resolve layer {layer['index']}: {type(exc).__name__}"
                        )
                        continue
                image_url = self._extract_resolved_image_url(resolved)
                if image_url:
                    layer["url"] = image_url
                    return True
            return False

        outcomes = await asyncio.gather(*(_resolve_layer(layer) for layer in layers))
        if any(outcomes):
            result["frontendRpc"] = "b7qELb+as29s"
        return result

    @staticmethod
    def _find_svg_markup(value: Any) -> str:
        if isinstance(value, str):
            stripped = value.strip()
            if "<svg" in stripped.lower() and "</svg>" in stripped.lower():
                return stripped
            return ""
        if isinstance(value, list):
            for item in value:
                found = FlowFrontendMixin._find_svg_markup(item)
                if found:
                    return found
        elif isinstance(value, dict):
            for item in value.values():
                found = FlowFrontendMixin._find_svg_markup(item)
                if found:
                    return found
        return ""

    @classmethod
    def _normalize_frontend_svg_response(
        cls,
        payload: Any,
        *,
        fetch_mode: bool = False,
    ) -> Dict[str, Any]:
        """Normalize NY6MHc (generate SVG) or IeYTke (fetch SVG) response."""
        svg_text = ""
        media_id = ""
        raw_layers: Any = []

        if isinstance(payload, list):
            if fetch_mode:
                # _.AA: f1=mediaId, f3=svg, f4=layers
                if len(payload) > 0 and payload[0]:
                    media_id = str(payload[0]).strip()
                if len(payload) > 2 and isinstance(payload[2], str):
                    svg_text = payload[2]
                if len(payload) > 3 and isinstance(payload[3], list):
                    raw_layers = payload[3]
            else:
                # _.zA: f1=svg, f2=layers, f8=mediaId
                if len(payload) > 0 and isinstance(payload[0], str):
                    svg_text = payload[0]
                if len(payload) > 1 and isinstance(payload[1], list):
                    raw_layers = payload[1]
                if len(payload) > 7 and payload[7]:
                    media_id = str(payload[7]).strip()

        if not svg_text:
            svg_text = cls._find_svg_markup(payload)
        if not media_id:
            media_id = cls._find_uuid_value(payload)

        layers: List[Dict[str, Any]] = []
        for idx, item in enumerate(raw_layers or []):
            if not isinstance(item, list):
                continue
            layers.append(
                {
                    "index": idx,
                    "name": str(item[0] or "") if len(item) > 0 and item[0] is not None else "",
                    "mimeType": str(item[1] or "") if len(item) > 1 and item[1] is not None else "image/svg+xml",
                    "mediaId": str(item[3] or "") if len(item) > 3 and item[3] is not None else "",
                }
            )

        if not svg_text and not media_id and not layers:
            raise RuntimeError("Flow frontend SVG RPC returned no SVG content")

        return {
            "svg": svg_text,
            "mediaId": media_id or None,
            "layers": layers,
            "frontendRpc": "IeYTke" if fetch_mode else "NY6MHc",
        }

    def _build_frontend_svg_generation_argument(
        self,
        *,
        project_id: str,
        prompt: str,
        recaptcha_token: str,
        aspect_ratio: Optional[str] = None,
        source_media_id: Optional[str] = None,
        reference_media_ids: Optional[List[str]] = None,
    ) -> List[Any]:
        """Build NY6MHc (_.yA) request argument."""
        aspect_enum = (
            self._map_frontend_image_aspect_ratio(aspect_ratio)
            if aspect_ratio
            else None
        )
        client_context = self._frontend_project_context(project_id, recaptcha_token)
        formatted_refs: List[List[Any]] = []
        if source_media_id:
            formatted_refs.append([str(source_media_id).strip(), None, None, None, 2])
        for ref_id in reference_media_ids or []:
            cleaned = str(ref_id or "").strip()
            if cleaned:
                formatted_refs.append([cleaned, None, None, None, 1])

        applet_context: List[Any] = [
            None,
            None,
            [
                self.SVG_EDITOR_APPLET_ID,
                None,
                self.SVG_EDITOR_APPLET_VERSION,
            ],
        ]
        argument: List[Any] = [
            str(prompt or ""),
            aspect_enum,
            None,
            None,
            None,
            client_context,
            applet_context,
            None,
            None,
            None,
            formatted_refs,
        ]
        return argument

    def _build_frontend_video_generation_argument(
        self,
        *,
        project_id: str,
        prompt: str,
        model_key: str,
        aspect_ratio: str,
        recaptcha_token: str,
        session_id: str,
        mode: str = "text",
        reference_media_ids: Optional[List[str]] = None,
        start_media_id: Optional[str] = None,
        end_media_id: Optional[str] = None,
        video_media_id: Optional[str] = None,
        resolution: Optional[str] = None,
        output_spec: Optional[Any] = None,
        source_duration_seconds: Optional[float] = None,
    ) -> tuple[str, List[Any]]:
        prompt_value = self._frontend_prompt(prompt)
        prompt_message = [None, None, prompt_value]
        aspect_value = self._map_frontend_video_aspect_ratio(aspect_ratio)
        metadata = self._frontend_generation_metadata(session_id)
        resolution_value = self._frontend_video_resolution(resolution)
        normalized_mode = str(mode or "text").strip().lower()

        if normalized_mode == "references":
            references = [
                self._frontend_media_reference(media_id)
                for media_id in (reference_media_ids or [])
                if str(media_id or "").strip()
            ]
            rpc_id = "MZZa6b"
            request = [
                prompt_message,
                references,
                model_key,
                aspect_value,
                None,
                metadata,
                None,
                None,
                output_spec,
                None,
                None,
                resolution_value,
            ]
        elif normalized_mode == "start_end":
            rpc_id = "nprQif"
            request = [
                prompt_message,
                model_key,
                aspect_value,
                None,
                self._frontend_media_reference(start_media_id or ""),
                self._frontend_media_reference(end_media_id or ""),
                metadata,
                None,
                output_spec,
            ]
        elif normalized_mode == "start":
            rpc_id = "eb1hJf"
            request = [
                prompt_message,
                model_key,
                aspect_value,
                None,
                self._frontend_media_reference(start_media_id or ""),
                metadata,
                None,
                None,
                output_spec,
                resolution_value,
            ]
        elif normalized_mode == "extend":
            rpc_id = "fZytfe"
            request = [
                [None, str(video_media_id or "").strip()],
                prompt_message,
                model_key,
                aspect_value,
                None,
                metadata,
                None,
                output_spec,
            ]
        elif normalized_mode == "edit":
            # Omni video edit: a source clip ("ingredient") plus optional image
            # references, captured from flow.google.com (Dec 2026, jIps6).
            rpc_id = "jIps6"
            request = [
                self._frontend_video_source_segment(
                    video_media_id or "", source_duration_seconds or 0
                ),
                prompt_message,
                model_key,
                aspect_value,
                metadata,
            ]
            references = [
                self._frontend_media_reference(media_id)
                for media_id in (reference_media_ids or [])
                if str(media_id or "").strip()
            ]
            if references:
                request.extend([None, None, None, references])
        elif normalized_mode == "upsample":
            rpc_id = "p0UkFb"
            request = [
                [None, str(video_media_id or "").strip()],
                None,
                aspect_value,
                random.randint(1, 2147483647),
                metadata,
                None,
                resolution_value,
                output_spec,
            ]
            if model_key:
                request.extend([None] * (31 - len(request)))
                request.append(model_key)
        else:
            rpc_id = "YhhmEf"
            request = [
                prompt_message,
                model_key,
                aspect_value,
                None,
                metadata,
                None,
                output_spec,
                resolution_value,
            ]
        return rpc_id, [
            [request],
            self._frontend_project_context(project_id, recaptcha_token),
            [str(uuid.uuid4()).upper(), 2],
        ]

    @classmethod
    def _extract_frontend_video_records(
        cls,
        payload: Any,
        project_id: Optional[str] = None,
    ) -> List[List[Any]]:
        records: List[List[Any]] = []

        def walk(value: Any) -> None:
            if isinstance(value, list):
                if (
                    len(value) >= 3
                    and cls._is_uuid(value[0])
                    and (project_id is None or str(value[1] or "") == project_id)
                    and cls._is_uuid(value[2])
                ):
                    records.append(value)
                    return
                for item in value:
                    walk(item)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)

        walk(payload)
        unique: List[List[Any]] = []
        seen = set()
        for record in records:
            key = str(record[0])
            if key not in seen:
                seen.add(key)
                unique.append(record)
        return unique

    @classmethod
    def _normalize_frontend_video_submission(
        cls,
        payload: Any,
        *,
        project_id: str,
        aspect_ratio: str,
        model_key: str,
        rpc_id: str = "YhhmEf",
    ) -> Dict[str, Any]:
        records = cls._extract_frontend_video_records(payload, project_id)
        operations: List[Dict[str, Any]] = []
        for record in records:
            operation_id = str(record[0])
            media_name = (
                str(record[2])
                if len(record) > 2 and cls._is_uuid(record[2])
                else operation_id
            )
            operations.append(
                {
                    "operation": {"name": operation_id},
                    "name": operation_id,
                    "mediaName": media_name,
                    "projectId": project_id,
                    "status": "MEDIA_GENERATION_STATUS_ACTIVE",
                    "aspectRatio": aspect_ratio,
                    "modelKey": model_key,
                    "frontendRpc": rpc_id,
                }
            )
        video_url = cls._find_flow_content_url(payload, "video")
        if video_url:
            return {
                "direct_media": True,
                "video_url": video_url,
                "projectId": project_id,
                "frontendRpc": rpc_id,
            }
        if not operations:
            raise RuntimeError(
                "Flow frontend video RPC returned no generation operations"
            )
        return {
            "operations": operations,
            "projectId": project_id,
            "frontendRpc": rpc_id,
        }

    @classmethod
    def _normalize_frontend_video_status(
        cls,
        payload: Any,
        operations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        existing = {
            str(
                (operation or {}).get("name")
                or ((operation or {}).get("operation") or {}).get("name")
                or ""
            ): operation
            for operation in operations
            if isinstance(operation, dict)
        }
        records = cls._extract_frontend_video_records(payload)
        normalized: List[Dict[str, Any]] = []
        for record in records:
            operation_id = str(record[0])
            previous = existing.get(operation_id, {})
            previous_operation = (
                (previous.get("operation") or {}) if isinstance(previous, dict) else {}
            )
            media_name = (
                str(record[2])
                if len(record) > 2 and cls._is_uuid(record[2])
                else str((previous or {}).get("mediaName") or operation_id)
            )
            video_url = cls._find_flow_content_url(record, "video")
            error_code = cls._extract_frontend_rpc_error_code(record)
            status = "MEDIA_GENERATION_STATUS_SUCCESSFUL" if video_url else (
                "MEDIA_GENERATION_STATUS_FAILED"
                if error_code
                else "MEDIA_GENERATION_STATUS_ACTIVE"
            )
            metadata = dict(previous_operation.get("metadata") or {})
            video_info = (
                dict(metadata.get("video") or {})
                if isinstance(metadata.get("video"), dict)
                else {}
            )
            if video_url:
                video_info["fifeUrl"] = video_url
            video_info.setdefault("mediaName", media_name)
            video_info.setdefault("mediaGenerationId", operation_id)
            video_info.setdefault(
                "aspectRatio",
                previous.get("aspectRatio") if isinstance(previous, dict) else None,
            )
            video_info.setdefault(
                "model",
                previous.get("modelKey") if isinstance(previous, dict) else None,
            )
            metadata["video"] = video_info
            error_message = {
                "PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED": (
                    "提示词或参考素材触发了人物安全过滤"
                ),
                "PUBLIC_ERROR_UNSAFE_GENERATION": "提示词或参考素材触发了内容安全过滤",
            }.get(error_code, f"Flow 上游拒绝视频生成：{error_code}")
            operation_body = {"name": operation_id, "metadata": metadata}
            if error_code:
                operation_body["error"] = {
                    "code": error_code,
                    "message": error_message,
                }
            normalized.append(
                {
                    "operation": operation_body,
                    "name": operation_id,
                    "mediaName": media_name,
                    "projectId": (
                        str(record[1])
                        if record[1] is not None
                        else previous.get("projectId", "")
                    ),
                    "status": status,
                    "progress": 100 if video_url else 45,
                    "frontendRpc": "jwpduf",
                }
            )
        if not normalized:
            error_code = cls._extract_frontend_rpc_error_code(payload)
            if error_code:
                error_message = f"Flow 上游拒绝视频生成：{error_code}"
                for previous in operations:
                    operation_id = str(
                        (previous or {}).get("name")
                        or ((previous or {}).get("operation") or {}).get("name")
                        or ""
                    )
                    normalized.append(
                        {
                            **previous,
                            "operation": {
                                **((previous or {}).get("operation") or {}),
                                "name": operation_id,
                                "error": {
                                    "code": error_code,
                                    "message": error_message,
                                },
                            },
                            "status": "MEDIA_GENERATION_STATUS_FAILED",
                            "progress": 45,
                            "frontendRpc": "jwpduf",
                        }
                    )
        return {"operations": normalized or operations, "frontendRpc": "jwpduf"}

    @staticmethod
    def _update_flow_cookie_jar(cookie_jar: CookieJar, response: Any) -> None:
        # A full libcurl snapshot also honors deletions and redirect Set-Cookie.
        # The session's Python jar only merges cookies and can retain deleted ones.
        refreshed = Cookies()
        refreshed.update_cookies_from_curl(
            [
                CurlMorsel.from_curl_format(line)
                for line in response.infos[CurlInfo.COOKIELIST]
            ]
        )
        if isinstance(cookie_jar, FlowCookieJar):
            cookie_jar.replace_snapshot(refreshed.jar, response)
            return
        cookie_jar.clear()
        for cookie in refreshed.jar:
            cookie_jar.set_cookie(cookie)

    async def _load_flow_frontend_bootstrap(
        self,
        page_url: str,
        cookie_header: str,
        timeout: int,
        cookie_jar: Optional[CookieJar] = None,
    ) -> str:
        proxy_url = None
        if self.proxy_manager:
            if hasattr(self.proxy_manager, "get_request_proxy_url"):
                proxy_url = await self.proxy_manager.get_request_proxy_url()
            else:
                proxy_url = await self.proxy_manager.get_proxy_url()
        fingerprint = self.get_request_fingerprint() or {}
        if "proxy_url" in fingerprint:
            proxy_url = str(fingerprint.get("proxy_url") or "").strip() or None
        if isinstance(cookie_jar, FlowCookieJar):
            cookie_jar.add_runtime_cookies(fingerprint.get("session_cookies"), page_url)
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Cookie": cookie_header,
            "Referer": "https://flow.google.com/",
            "User-Agent": self._get_effective_request_user_agent(),
        }
        session_kwargs: Dict[str, Any] = {"trust_env": False}
        if cookie_jar is not None:
            session_kwargs.update(cookies=cookie_jar, curl_infos=[CurlInfo.COOKIELIST])
            headers.pop("Cookie", None)
        async with AsyncSession(**session_kwargs) as session:
            for _ in range(10):
                extra = (
                    cookie_jar.extra_cookie_header(page_url)
                    if isinstance(cookie_jar, FlowCookieJar) else ""
                )
                session.curl_options[CurlOpt.COOKIE] = extra
                response = await session.get(
                    page_url,
                    headers=headers,
                    proxy=proxy_url,
                    timeout=max(10, min(int(timeout or 30), 30)),
                    impersonate=self._resolve_runtime_impersonate(),
                    allow_redirects=not bool(extra),
                )
                if cookie_jar is not None:
                    self._update_flow_cookie_jar(cookie_jar, response)
                location = response.headers.get("location")
                if not extra or not (300 <= response.status_code < 400) or not location:
                    break
                page_url = urljoin(page_url, location)
                redirect = urlparse(page_url)
                if redirect.scheme != "https" or redirect.hostname != "flow.google.com":
                    raise RuntimeError("Flow 登录认证失败：登录态被重定向")
            else:
                raise RuntimeError("Flow frontend bootstrap exceeded redirect limit")
        response_host = str(urlparse(str(response.url)).hostname or "").lower()
        if response.status_code in {401, 403} or (
            response_host and response_host != "flow.google.com"
        ):
            raise RuntimeError(
                "Flow 登录认证失败：Google Cookie 已失效、不完整，或登录态被重定向 "
                f"(code={response.status_code})"
            )
        if response.status_code >= 400:
            raise RuntimeError(
                f"Flow frontend bootstrap failed: HTTP {response.status_code}"
            )
        return response.text

    async def _call_flow_frontend_rpc(
        self,
        rpc_id: str,
        argument: List[Any],
        cookie_header: str,
        timeout: int,
        project_id: Optional[str] = None,
        source_path: Optional[str] = None,
        cookie_storage: Optional[str] = None,
    ) -> Any:
        resolved_source_path = source_path or (
            f"/project/{project_id}" if project_id else "/projects"
        )
        page_url = f"https://flow.google.com{resolved_source_path}"
        bootstrap_cookie_header = (
            serialize_cookie_header_for_url(cookie_storage, page_url)
            if str(cookie_storage or "").strip()
            else cookie_header
        )
        if not bootstrap_cookie_header:
            raise RuntimeError("Flow frontend RPC requires Google session cookies")
        original_cookies = (
            cookie_storage if str(cookie_storage or "").strip() else cookie_header
        )
        cookie_jar = FlowCookieJar(self.get_updated_flow_cookies(original_cookies))
        cookie_digest = hashlib.sha256(original_cookies.encode("utf-8")).hexdigest()
        cache_key = (cookie_digest, resolved_source_path)
        bootstrap_cache = self._get_bootstrap_cache()
        now = time.monotonic()
        cached_entry = bootstrap_cache.get(cache_key)
        if (
            cached_entry is not None
            and (now - float(cached_entry.get("cached_at") or 0.0))
            < self.BOOTSTRAP_CACHE_TTL_SECONDS
        ):
            bootloader_id = cached_entry["bootloader_id"]
            frontend_session_id = cached_entry["frontend_session_id"]
            at_token = cached_entry.get("at_token") or ""
        else:
            bootstrap_text = await self._load_flow_frontend_bootstrap(
                page_url,
                bootstrap_cookie_header,
                timeout,
                cookie_jar=cookie_jar,
            )
            self._remember_flow_cookies(original_cookies, cookie_jar)
            bootloader_match = re.search(
                r"boq_labs-ai-sandbox-frontend_[A-Za-z0-9_.-]+",
                bootstrap_text,
            )
            session_match = re.search(r'"FdrFJe":"(-?[0-9]+)"', bootstrap_text)
            if not bootloader_match or not session_match:
                raise RuntimeError("Flow frontend bootstrap metadata is unavailable")
            bootloader_id = bootloader_match.group(0)
            frontend_session_id = session_match.group(1)
            at_token = self._extract_stream_chat_at_token(bootstrap_text) or ""
            if at_token:
                if len(bootstrap_cache) >= self.BOOTSTRAP_CACHE_MAX_ENTRIES:
                    oldest_key = min(
                        bootstrap_cache,
                        key=lambda k: float(bootstrap_cache[k].get("cached_at") or 0.0),
                    )
                    bootstrap_cache.pop(oldest_key, None)
                cached_entry = {
                    "bootloader_id": bootloader_id,
                    "frontend_session_id": frontend_session_id,
                    "at_token": at_token,
                    "cached_at": now,
                }
                bootstrap_cache[cache_key] = cached_entry
            else:
                bootstrap_cache.pop(cache_key, None)

        request_counter = random.randint(10_000, 90_000)
        url = (
            "https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute"
            f"?rpcids={quote(rpc_id, safe='')}"
            f"&source-path={quote(resolved_source_path, safe='')}"
            f"&bl={quote(bootloader_id, safe='')}"
            f"&f.sid={frontend_session_id}&hl=en"
            f"&_reqid={request_counter}&rt=c"
        )
        rpc_cookie_header = serialize_cookie_header_for_url(
            cookie_jar.export_storage(), url
        )
        if not rpc_cookie_header:
            raise RuntimeError("Flow frontend RPC requires Google session cookies")
        headers = {
            "Accept": "*/*",
            "Accept-Language": self._get_primary_accept_language(
                fallback="en-US,en;q=0.9"
            ),
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Cookie": rpc_cookie_header,
            "Origin": "https://flow.google.com",
            "Referer": "https://flow.google.com/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "x-same-domain": "1",
        }
        f_request = self._compact_json_dumps(
            [[[rpc_id, self._compact_json_dumps(argument), None, "generic"]]]
        )
        request_fields = {"f.req": f_request}
        if at_token:
            request_fields["at"] = at_token
        request_body = urlencode(request_fields)
        try:
            response_text = await self._make_text_request(
                method="POST",
                url=url,
                headers=headers,
                raw_body=request_body,
                timeout=timeout,
                apply_default_client_headers=False,
                return_error_response=True,
                redact_sensitive_logs=True,
                cookie_jar=cookie_jar,
            )
            xsrf_match = re.search(r'\["xsrf"\s*,\s*"((?:\\.|[^"\\])*)"', response_text)
            if xsrf_match:
                refreshed_at = json.loads('"' + xsrf_match.group(1) + '"')
                request_fields["at"] = refreshed_at
                if cache_key in bootstrap_cache:
                    bootstrap_cache[cache_key]["at_token"] = refreshed_at
                refreshed_cookie_header = serialize_cookie_header_for_url(
                    cookie_jar.export_storage(), url
                )
                if refreshed_cookie_header:
                    headers["Cookie"] = refreshed_cookie_header
                response_text = await self._make_text_request(
                    method="POST",
                    url=url,
                    headers=headers,
                    raw_body=urlencode(request_fields),
                    timeout=timeout,
                    apply_default_client_headers=False,
                    return_error_response=True,
                    redact_sensitive_logs=True,
                    cookie_jar=cookie_jar,
                )

            frames = self._parse_batchexecute_frames(response_text)
            self._raise_batchexecute_error(frames, rpc_id)
            payload = self._extract_batchexecute_payload(frames, rpc_id)
            if payload is None:
                raise RuntimeError(f"Flow frontend RPC returned no payload: rpc={rpc_id}")
        except Exception:
            bootstrap_cache.pop(cache_key, None)
            raise
        self._remember_flow_cookies(original_cookies, cookie_jar)
        return payload

    @staticmethod
    def _extract_stream_chat_at_token(bootstrap_text: str) -> str:
        """从 bootstrap HTML 提取 WIZ_global_data.SNlM0e（XSRF at token）。"""
        for pattern in (
            r'"SNlM0e"\s*:\s*"((?:\\.|[^"\\])+)"',
            r"SNlM0e['\"]?\s*[:=]\s*['\"]([A-Za-z0-9_:\-.]+)['\"]",
        ):
            match = re.search(pattern, bootstrap_text)
            if match:
                try:
                    return json.loads('"' + match.group(1) + '"')
                except ValueError:
                    return match.group(1)
        return ""

    def _build_stream_chat_request(
        self,
        *,
        project_id: str,
        prompt: str,
        recaptcha_token: str,
        session_id: str,
    ) -> str:
        """构造 StreamChat f.req（结构复刻自新版前端真实请求）。

        outer = [null, "<inner json>"]
        inner = [session_id, [[[[prompt]]]],
                 ["projects/<pid>", null, [token, 1], null, null, 3]]
        """
        inner = [
            str(session_id),
            [[[[str(prompt)]]]],
            [f"projects/{project_id}", None, [recaptcha_token, 1], None, None, 1],
        ]
        return self._compact_json_dumps(
            [None, self._compact_json_dumps(inner)]
        )

    @classmethod
    def _extract_stream_chat_media_ids(cls, payloads: Any) -> List[str]:
        """从 StreamChat 响应帧中提取 generate_image 结果的 media_id。

        batchexecute 帧形如 ["wrb.fr", null, "<inner json>"]，业务数据在
        内层 JSON 字符串里，需要先 json.loads 再递归查找
        ["media_id", [null, null, "<uuid>"]] 模式。
        """
        found: List[str] = []

        def walk(value: Any) -> None:
            if isinstance(value, list):
                if (
                    len(value) == 2
                    and value[0] == "media_id"
                    and isinstance(value[1], list)
                    and len(value[1]) > 2
                    and cls._is_uuid(value[1][2])
                ):
                    found.append(value[1][2])
                    return
                for item in value:
                    walk(item)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)

        for payload in payloads if isinstance(payloads, list) else [payloads]:
            if isinstance(payload, list):
                for item in payload:
                    if (
                        isinstance(item, list)
                        and len(item) >= 3
                        and item[0] == "wrb.fr"
                        and isinstance(item[2], str)
                    ):
                        try:
                            walk(json.loads(item[2]))
                        except (TypeError, ValueError):
                            continue
            walk(payload)
        return list(dict.fromkeys(found))

    async def _call_flow_stream_chat(
        self,
        *,
        project_id: str,
        prompt: str,
        recaptcha_token: str,
        session_id: str,
        cookie_header: str,
        timeout: int,
        cookie_storage: Optional[str] = None,
    ) -> Dict[str, Any]:
        """新版 Flow 图片生成入口：FlowCreationAgentService/StreamChat。"""
        page_url = f"https://flow.google.com/project/{project_id}"
        bootstrap_cookie_header = (
            serialize_cookie_header_for_url(cookie_storage, page_url)
            if str(cookie_storage or "").strip()
            else cookie_header
        )
        if not bootstrap_cookie_header:
            raise RuntimeError("Flow StreamChat requires Google session cookies")
        original_cookies = (
            cookie_storage if str(cookie_storage or "").strip() else cookie_header
        )
        cookie_jar = FlowCookieJar(self.get_updated_flow_cookies(original_cookies))
        bootstrap_text = await self._load_flow_frontend_bootstrap(
            page_url,
            bootstrap_cookie_header,
            timeout,
            cookie_jar=cookie_jar,
        )
        self._remember_flow_cookies(original_cookies, cookie_jar)
        bootloader_match = re.search(
            r"boq_labs-ai-sandbox-frontend_[A-Za-z0-9_.-]+",
            bootstrap_text,
        )
        session_match = re.search(r'"FdrFJe":"(-?[0-9]+)"', bootstrap_text)
        if not bootloader_match or not session_match:
            raise RuntimeError("Flow frontend bootstrap metadata is unavailable")
        at_token = self._extract_stream_chat_at_token(bootstrap_text)
        if not at_token:
            raise RuntimeError("Flow frontend bootstrap XSRF token is unavailable")

        url = (
            f"https://flow.google.com{self.STREAM_CHAT_RPC_PATH}"
            f"?bl={quote(bootloader_match.group(0), safe='')}"
            f"&f.sid={session_match.group(1)}&hl=en"
            f"&_reqid={random.randint(100000, 999999)}&rt=c"
        )
        rpc_cookie_header = serialize_cookie_header_for_url(
            cookie_jar.export_storage(), url
        )
        if not rpc_cookie_header:
            raise RuntimeError("Flow StreamChat requires Google session cookies")
        headers = {
            "Accept": "*/*",
            "Accept-Language": self._get_primary_accept_language(
                fallback="en-US,en;q=0.9"
            ),
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Cookie": rpc_cookie_header,
            "Origin": "https://flow.google.com",
            "Referer": "https://flow.google.com/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "x-client-deadline-ms": "600000",
            "x-same-domain": "1",
        }
        f_request = self._build_stream_chat_request(
            project_id=project_id,
            prompt=prompt,
            recaptcha_token=recaptcha_token,
            session_id=session_id,
        )
        request_body = (
            "f.req="
            + quote(f_request, safe="")
            + "&at="
            + quote(at_token, safe="")
        )
        response_text = await self._make_text_request(
            method="POST",
            url=url,
            headers=headers,
            raw_body=request_body,
            timeout=timeout,
            apply_default_client_headers=False,
            return_error_response=True,
            redact_sensitive_logs=True,
            cookie_jar=cookie_jar,
        )
        frames = self._parse_batchexecute_frames(response_text)
        error_match = re.search(r"PUBLIC_ERROR_[A-Z_]+", response_text)
        if error_match:
            raise RuntimeError(
                f"Flow StreamChat rejected: error={error_match.group(0)}"
            )
        media_ids = self._extract_stream_chat_media_ids(frames)
        if not media_ids:
            debug_logger.log_warning(
                "[StreamChat] response contained no media id "
                f"(response_chars={len(response_text)}, frames={len(frames)})"
            )
        media_urls = list(
            dict.fromkeys(
                url
                for url in re.findall(
                    r"https://flow-content\.google/(?:image|video)/[^\"\\\s]+",
                    response_text,
                )
            )
        )
        self._remember_flow_cookies(original_cookies, cookie_jar)
        return {
            "frames": frames,
            "mediaIds": media_ids,
            "mediaUrls": media_urls,
            "rawLength": len(response_text),
            "responseText": response_text,
        }

    @classmethod
    def _extract_flow_project_id(cls, payload: Any) -> str:
        if isinstance(payload, str) and cls._is_uuid(payload):
            return payload
        if isinstance(payload, list):
            for item in payload:
                project_id = cls._extract_flow_project_id(item)
                if project_id:
                    return project_id
        return ""
