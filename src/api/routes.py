"""API routes for OpenAI-compatible and Gemini generateContent endpoints."""

from contextlib import aclosing, asynccontextmanager, nullcontext
import contextvars
from dataclasses import dataclass
import inspect
import math
import os
from typing import Any, Dict, List, Optional, Tuple
import asyncio
import base64
import json
import mimetypes
import re
import time
from urllib.parse import urlparse

try:
    import anyio
except ImportError:  # pragma: no cover - optional fallback outside Starlette runtime
    anyio = None

from curl_cffi.requests import AsyncSession
from pydantic import BaseModel
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..core.auth import AuthManager, verify_api_key_flexible
from ..core.logger import debug_logger
from ..core.model_resolver import (
    ASPECT_RATIO_MAP,
    extract_generation_extras,
    get_base_model_aliases,
    resolve_model_name,
)
from ..core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
)
from ..services.image_tools import (
    ImageDecodeError,
    LayerDownloadError,
    download_and_package_layers,
    enrich_segments_result,
)
from ..services.generation_handler import (
    MODEL_CONFIG,
    GenerationHandler,
    source_video_validation_error,
)
from ..services.browser_captcha_extension import ExtensionCaptchaService

router = APIRouter()

MARKDOWN_IMAGE_RE = re.compile(r"!\[.*?\]\((.*?)\)")
HTML_VIDEO_RE = re.compile(r"<video[^>]+src=['\"](.*?)['\"]", re.IGNORECASE)
DATA_URL_RE = re.compile(r"^data:(?P<mime>[^;]+);base64,(?P<data>.+)$", re.DOTALL)
MEDIA_PROMPT_TOOL_BLOCK_RE = re.compile(
    r"<tools>.*?</tools>", re.IGNORECASE | re.DOTALL
)
MEDIA_SYSTEM_INSTRUCTION_MARKERS = (
    "<tools>",
    "</tools>",
    "function calling ai model",
    "function signatures",
    '"$schema"',
    '"additionalproperties"',
)
MEDIA_PROMPT_PREAMBLE_PATTERNS = (
    re.compile(r"^you are a function calling ai model\.?$", re.IGNORECASE),
    re.compile(
        r"^you are provided with function signatures within .* xml tags\.?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^you may call one or more functions to assist with the user query\.?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^don't make assumptions about what values to plug into functions\.?$",
        re.IGNORECASE,
    ),
    re.compile(r"^here are the available tools:.*$", re.IGNORECASE),
)
GEMINI_STATUS_MAP = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    409: "ABORTED",
    410: "FAILED_PRECONDITION",
    429: "RESOURCE_EXHAUSTED",
    499: "CANCELLED",
    500: "INTERNAL",
    502: "UNAVAILABLE",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}

# Dependency injection will be set up in main.py
generation_handler: GenerationHandler = None
_MODEL_CATALOG_CACHE: Dict[str, Any] = {"signature": None}
_SHARED_MEDIA_SESSION: Optional[AsyncSession] = None
_SHARED_MEDIA_SESSION_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _parse_positive_float_env_chain(names: Tuple[str, ...], default: float) -> float:
    for name in names:
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            continue
        try:
            value = float(raw.strip())
        except ValueError:
            continue
        if math.isfinite(value) and value > 0:
            return value
    return default


# SSE keepalive heartbeat interval (seconds)
_DEFAULT_SSE_KEEPALIVE_INTERVAL_SECONDS = _parse_positive_float_env(
    "FLOW2API_SSE_KEEPALIVE_SECONDS", 15.0
)
SSE_KEEPALIVE_INTERVAL_SECONDS = _DEFAULT_SSE_KEEPALIVE_INTERVAL_SECONDS

# Client disconnect poll interval (seconds), shared by streaming and non-streaming routes
_DISCONNECT_CHECK_ENV_NAMES = (
    "FLOW2API_DISCONNECT_CHECK_SECONDS",
    "FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS",
)
_DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS = _parse_positive_float_env_chain(
    _DISCONNECT_CHECK_ENV_NAMES, 1.0
)
DISCONNECT_CHECK_INTERVAL_SECONDS = _DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS
NON_STREAM_DISCONNECT_CHECK_INTERVAL_SECONDS = (
    _DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS
)

_CLEANUP_SHIELD_TIMEOUT_SECONDS = 5.0


def _shield_cancel_scope():
    if anyio is not None:
        return anyio.CancelScope(shield=True)
    return nullcontext()


async def _run_shielded_cleanup(
    coro,
    timeout: Optional[float] = _CLEANUP_SHIELD_TIMEOUT_SECONDS,
):
    """Run async cleanup shielded from an active cancelled anyio.CancelScope."""
    with _shield_cancel_scope():
        if timeout is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout)


def _ignore_unretrieved_task_exception(fut: asyncio.Future) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


async def _cancel_and_await_task(
    task: Optional[asyncio.Task],
    timeout: float = _CLEANUP_SHIELD_TIMEOUT_SECONDS,
) -> None:
    """Cancel a task and await its cleanup under a bounded cancel shield without swallowing caller cancellation."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    current = asyncio.current_task()
    cancelling_before = current.cancelling() if current is not None else 0
    with _shield_cancel_scope():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.CancelledError:
            cancelling_now = current.cancelling() if current is not None else 0
            if task.cancelled() and cancelling_now <= cancelling_before:
                return
            raise
        except asyncio.TimeoutError:
            if not task.done():
                task.add_done_callback(_ignore_unretrieved_task_exception)
            return
        except (StopAsyncIteration, Exception):
            return


def _get_sse_keepalive_interval() -> float:
    if SSE_KEEPALIVE_INTERVAL_SECONDS != _DEFAULT_SSE_KEEPALIVE_INTERVAL_SECONDS:
        value = float(SSE_KEEPALIVE_INTERVAL_SECONDS)
        return value if math.isfinite(value) and value > 0 else 15.0
    return _parse_positive_float_env(
        "FLOW2API_SSE_KEEPALIVE_SECONDS", _DEFAULT_SSE_KEEPALIVE_INTERVAL_SECONDS
    )


def _get_disconnect_check_interval() -> float:
    if DISCONNECT_CHECK_INTERVAL_SECONDS != _DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS:
        value = float(DISCONNECT_CHECK_INTERVAL_SECONDS)
        return value if math.isfinite(value) and value > 0 else 1.0
    if (
        NON_STREAM_DISCONNECT_CHECK_INTERVAL_SECONDS
        != _DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS
    ):
        value = float(NON_STREAM_DISCONNECT_CHECK_INTERVAL_SECONDS)
        return value if math.isfinite(value) and value > 0 else 1.0
    return _parse_positive_float_env_chain(
        _DISCONNECT_CHECK_ENV_NAMES,
        _DEFAULT_DISCONNECT_CHECK_INTERVAL_SECONDS,
    )


def _get_non_stream_disconnect_check_interval() -> float:
    return _get_disconnect_check_interval()


class _ClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that eagerly closes body_iterator outside Starlette's cancel scope."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                try:
                    await _run_shielded_cleanup(aclose())
                except Exception:
                    pass


def _get_shared_media_session() -> AsyncSession:
    global _SHARED_MEDIA_SESSION, _SHARED_MEDIA_SESSION_LOOP
    loop = asyncio.get_running_loop()
    if _SHARED_MEDIA_SESSION is None or _SHARED_MEDIA_SESSION_LOOP is not loop:
        _SHARED_MEDIA_SESSION = AsyncSession()
        _SHARED_MEDIA_SESSION_LOOP = loop
    return _SHARED_MEDIA_SESSION


async def close_http_sessions() -> None:
    global _SHARED_MEDIA_SESSION, _SHARED_MEDIA_SESSION_LOOP
    session = _SHARED_MEDIA_SESSION
    loop = _SHARED_MEDIA_SESSION_LOOP
    _SHARED_MEDIA_SESSION = None
    _SHARED_MEDIA_SESSION_LOOP = None
    if session is None:
        return
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if current_loop is not None and loop is current_loop:
        try:
            await session.close()
        except Exception:
            pass


def _ensure_model_catalog_cache() -> Dict[str, Any]:
    signature = (
        len(MODEL_CONFIG),
        sum(
            1
            for cfg in MODEL_CONFIG.values()
            if cfg.get("listed", True) and not cfg.get("deprecated", False)
        ),
        sum(1 for cfg in MODEL_CONFIG.values() if cfg.get("deprecated", False)),
    )
    if _MODEL_CATALOG_CACHE.get("signature") == signature:
        return _MODEL_CATALOG_CACHE

    openai_catalog: List[Dict[str, str]] = []
    gemini_catalog: Dict[str, str] = {}
    for model_id, model_config in MODEL_CONFIG.items():
        if not model_config.get("listed", True) or model_config.get("deprecated", False):
            continue
        description = _build_model_description(model_config)
        openai_catalog.append({"id": model_id, "description": description})
        gemini_catalog.setdefault(model_id, description)

    openai_payload = {
        "object": "list",
        "data": [
            {
                "id": item["id"],
                "object": "model",
                "owned_by": "flow2api",
                "description": item["description"],
                **(
                    {"capabilities": {"max_image_variants": 4}}
                    if (MODEL_CONFIG.get(item["id"]) or {}).get("type") == "image"
                    else {}
                ),
            }
            for item in openai_catalog
        ],
    }
    gemini_payload = {
        "models": [
            _build_gemini_model_resource(model_id, description)
            for model_id, description in gemini_catalog.items()
        ]
    }
    aliases_payload = {
        "object": "list",
        "data": [
            {
                "id": alias_id,
                "object": "model",
                "owned_by": "flow2api",
                "description": description,
                "is_alias": True,
            }
            for alias_id, description in get_base_model_aliases().items()
        ],
    }
    _MODEL_CATALOG_CACHE.clear()
    _MODEL_CATALOG_CACHE.update(
        {
            "signature": signature,
            "openai_catalog": openai_catalog,
            "gemini_catalog": gemini_catalog,
            "openai_bytes": json.dumps(
                openai_payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8"),
            "gemini_bytes": json.dumps(
                gemini_payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8"),
            "aliases_bytes": json.dumps(
                aliases_payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8"),
        }
    )
    return _MODEL_CATALOG_CACHE


@dataclass
class NormalizedGenerationRequest:
    """Internal request shape shared by OpenAI and Gemini entrypoints."""

    model: str
    prompt: str
    images: List[bytes]
    messages: Optional[List[ChatMessage]] = None
    video_media_id: Optional[str] = None
    thinking_level: Optional[str] = None
    segment_edits: Optional[List[Any]] = None
    aspect_ratio_override: Optional[str] = None
    image_count: Optional[int] = None
    separate_image_choices: bool = False
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    source_videos: Optional[List[bytes]] = None


def set_generation_handler(handler: GenerationHandler):
    """Set generation handler instance."""
    global generation_handler
    generation_handler = handler


def _ensure_generation_handler() -> GenerationHandler:
    if generation_handler is None:
        raise HTTPException(
            status_code=500, detail="Generation handler not initialized"
        )
    return generation_handler


def _build_model_description(model_config: Dict[str, Any]) -> str:
    """Build a human-readable description for model listing endpoints."""
    display_name = str(model_config.get("display_name") or "").strip()
    if display_name:
        return display_name
    description = f"{model_config['type'].capitalize()} generation"
    if model_config["type"] == "image":
        description += f" - {model_config['model_name']}"
    elif model_config.get("model_key"):
        description += f" - {model_config['model_key']}"
    elif model_config.get("model_name"):
        description += f" - {model_config['model_name']}"
    return description


def _get_openai_model_catalog() -> List[Dict[str, str]]:
    """Collect OpenAI-compatible model list entries."""
    return list(_ensure_model_catalog_cache()["openai_catalog"])


def _get_gemini_model_catalog() -> Dict[str, str]:
    """Collect Gemini-compatible model metadata for /models endpoints."""
    return dict(_ensure_model_catalog_cache()["gemini_catalog"])


def _build_gemini_model_resource(model_id: str, description: str) -> Dict[str, Any]:
    """Build a Gemini-compatible model resource payload."""
    resource: Dict[str, Any] = {
        "name": f"models/{model_id}",
        "displayName": model_id,
        "description": description,
        "version": "flow2api",
        "inputTokenLimit": 0,
        "outputTokenLimit": 0,
        "supportedGenerationMethods": [
            "generateContent",
            "streamGenerateContent",
        ],
    }
    if (MODEL_CONFIG.get(model_id) or {}).get("type") == "image":
        resource["maxCandidateCount"] = 4
    return resource


def _decode_data_url(data_url: str) -> tuple[str, bytes]:
    match = DATA_URL_RE.match(data_url)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid data URL")
    return match.group("mime"), base64.b64decode(match.group("data"))


def _detect_image_mime_type(image_bytes: bytes, fallback: str = "image/png") -> str:
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"GIF87a") or image_bytes.startswith(b"GIF89a"):
        return "image/gif"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return fallback


def _guess_mime_type(uri: str, fallback: str) -> str:
    guessed, _ = mimetypes.guess_type(urlparse(uri).path)
    return guessed or fallback


async def retrieve_image_data(url: str) -> Optional[bytes]:
    """Read image bytes from local /tmp cache or remote URL."""
    file_cache = getattr(generation_handler, "file_cache", None)
    try:
        if "/tmp/" in url and file_cache:
            path = urlparse(url).path
            filename = path.split("/tmp/")[-1]
            local_file_path = file_cache.cache_dir / filename

            if local_file_path.exists() and local_file_path.is_file():
                data = await asyncio.to_thread(local_file_path.read_bytes)
                if data:
                    return data
    except Exception as exc:
        debug_logger.log_warning(f"[CONTEXT] 本地缓存读取失败: {str(exc)}")

    proxy_url = None
    try:
        if file_cache and hasattr(file_cache, "_resolve_download_proxy"):
            proxy_url = await file_cache._resolve_download_proxy("image")
    except Exception as exc:
        debug_logger.log_warning(f"[CONTEXT] 图片下载代理解析失败: {str(exc)}")

    try:
        session = _get_shared_media_session()
        response = await session.get(
            url,
            timeout=60,
            proxies={"http": proxy_url, "https": proxy_url} if proxy_url else None,
            headers={
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
                "Referer": "https://flow.google.com/",
            },
            impersonate="chrome120",
            verify=False,
        )
        if response.status_code == 200 and response.content:
            return response.content
        debug_logger.log_warning(
            f"[CONTEXT] 图片下载失败，状态码: {response.status_code}"
        )
    except Exception as exc:
        debug_logger.log_error(f"[CONTEXT] 图片下载异常: {str(exc)}")

    return None


def _redact_uri_fallback(cleaned: str) -> str:
    """Conservatively redact userinfo, query, and fragment when urlparse fails."""
    scheme, rest = cleaned.split("://", 1)
    no_fragment = rest.split("#", 1)[0]
    has_query = "?" in no_fragment
    before_query = no_fragment.split("?", 1)[0]
    if "/" in before_query:
        authority, path = before_query.split("/", 1)
        path = f"/{path}"
    else:
        authority, path = before_query, ""
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    rebuilt = f"{scheme}://{authority}{path}"
    if has_query:
        rebuilt = f"{rebuilt}?<redacted>"
    return rebuilt


def _format_untrusted_uri_for_error(uri: str, max_len: int = 160) -> str:
    """Sanitize and bound untrusted URI strings before echoing them in HTTP 400 details."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(uri)).strip()
    lowered = cleaned.lower()
    if "://" in cleaned and not lowered.startswith("data:"):
        try:
            parsed = urlparse(cleaned)
            host = parsed.hostname or ""
        except ValueError:
            cleaned = _redact_uri_fallback(cleaned)
        else:
            if parsed.scheme:
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                try:
                    port = parsed.port
                except ValueError:
                    port = None
                netloc = f"{host}:{port}" if port is not None else host
                rebuilt = f"{parsed.scheme}://{netloc}{parsed.path}"
                if parsed.query:
                    rebuilt = f"{rebuilt}?<redacted>"
                cleaned = rebuilt
            else:
                cleaned = _redact_uri_fallback(cleaned)

    if len(cleaned) > max_len:
        return f"{cleaned[:max_len]}... (truncated, {len(uri)} chars total)"
    return cleaned


async def _load_image_bytes_from_uri(uri: str) -> bytes:
    if not uri:
        raise HTTPException(status_code=400, detail="Image URI cannot be empty")

    if uri.startswith("data:image"):
        _, image_bytes = _decode_data_url(uri)
        return image_bytes

    if uri.startswith("http://") or uri.startswith("https://") or "/tmp/" in uri:
        image_bytes = await retrieve_image_data(uri)
        if image_bytes:
            return image_bytes
        safe_uri = _format_untrusted_uri_for_error(uri)
        raise HTTPException(status_code=400, detail=f"Failed to load image from {safe_uri}")

    safe_uri = _format_untrusted_uri_for_error(uri)
    raise HTTPException(status_code=400, detail=f"Unsupported image URI: {safe_uri}")


def _coerce_gemini_contents(raw_contents: Optional[List[Any]]) -> List[GeminiContent]:
    contents: List[GeminiContent] = []
    for item in raw_contents or []:
        if isinstance(item, GeminiContent):
            contents.append(item)
        else:
            contents.append(GeminiContent.model_validate(item))
    return contents


def _extract_text_from_gemini_content(content: Optional[GeminiContent]) -> str:
    if content is None:
        return ""
    text_parts = [part.text.strip() for part in content.parts if part.text]
    return "\n".join(part for part in text_parts if part).strip()


def _should_ignore_media_system_instruction(system_instruction: str) -> bool:
    """Drop agent/tool scaffolding before sending media prompts upstream."""
    if not system_instruction:
        return False

    normalized = system_instruction.lower()
    if len(system_instruction) > 1200:
        return True

    return any(marker in normalized for marker in MEDIA_SYSTEM_INSTRUCTION_MARKERS)


def _sanitize_media_prompt(prompt: str) -> str:
    """Strip agent/tool scaffolding that image/video models cannot use."""
    if not prompt:
        return ""

    sanitized = MEDIA_PROMPT_TOOL_BLOCK_RE.sub(" ", prompt.strip())
    cleaned_lines: List[str] = []
    for raw_line in sanitized.splitlines():
        line = raw_line.strip()
        if not line:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if any(pattern.fullmatch(line) for pattern in MEDIA_PROMPT_PREAMBLE_PATTERNS):
            continue
        cleaned_lines.append(line)

    sanitized = "\n".join(cleaned_lines).strip()
    sanitized = re.sub(r"\n{3,}", "\n\n", sanitized)
    return sanitized.strip()


async def _extract_prompt_and_images_from_openai_messages(
    messages: List[ChatMessage],
) -> tuple[str, List[bytes], Optional[str]]:
    """Extract prompt, images, and optional video_media_id from messages.

    Returns:
        (prompt, images, video_media_id)
        video_media_id is set when an image_url starts with "extend://"
    """
    last_message = messages[-1]
    content = last_message.content
    prompt_parts: List[str] = []
    images: List[bytes] = []
    video_media_id: Optional[str] = None

    if isinstance(content, str):
        prompt_parts.append(content)
    elif isinstance(content, list):
        for item in content:
            item_type = item.get("type")
            if item_type == "text":
                text = item.get("text", "").strip()
                if text:
                    prompt_parts.append(text)
            elif item_type == "image_url":
                image_url = item.get("image_url", {}).get("url", "")
                # extend://MEDIA_ID 用于视频续写
                if image_url.startswith("extend://"):
                    video_media_id = image_url[len("extend://"):]
                else:
                    images.append(await _load_image_bytes_from_uri(image_url))

    prompt = "\n".join(part for part in prompt_parts if part).strip()
    return prompt, images, video_media_id


async def _append_openai_reference_images(
    model: str,
    messages: List[ChatMessage],
    images: List[bytes],
) -> List[bytes]:
    model_config = MODEL_CONFIG.get(model)
    if not model_config or model_config["type"] != "image" or len(messages) <= 1:
        return images

    debug_logger.log_info(f"[CONTEXT] 开始查找历史参考图，消息数量: {len(messages)}")

    for msg in reversed(messages[:-1]):
        if msg.role == "assistant" and isinstance(msg.content, str):
            matches = MARKDOWN_IMAGE_RE.findall(msg.content)
            if not matches:
                continue

            for image_url in reversed(matches):
                if not image_url.startswith("http") and "/tmp/" not in image_url:
                    continue
                try:
                    downloaded_bytes = await retrieve_image_data(image_url)
                    if downloaded_bytes:
                        images.insert(0, downloaded_bytes)
                        debug_logger.log_info(
                            f"[CONTEXT] ✅ 添加历史参考图: {image_url}"
                        )
                        return images
                    debug_logger.log_warning(
                        f"[CONTEXT] 图片下载失败或为空，尝试下一个: {image_url}"
                    )
                except Exception as exc:
                    debug_logger.log_error(f"[CONTEXT] 处理参考图时出错: {str(exc)}")
    return images


async def _extract_prompt_and_images_from_gemini_contents(
    contents: List[GeminiContent],
) -> tuple[str, List[bytes]]:
    if not contents:
        raise HTTPException(status_code=400, detail="contents cannot be empty")

    target_content = next(
        (
            content
            for content in reversed(contents)
            if (content.role or "user") == "user"
        ),
        contents[-1],
    )

    prompt_parts: List[str] = []
    images: List[bytes] = []

    for part in target_content.parts:
        if part.text:
            text = part.text.strip()
            if text:
                prompt_parts.append(text)
        elif part.inlineData is not None:
            mime_type = part.inlineData.mimeType.lower()
            if mime_type.startswith("video/"):
                continue  # collected by _extract_source_videos_from_gemini_contents
            if not mime_type.startswith("image/"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported inlineData mime type: {part.inlineData.mimeType}",
                )
            images.append(base64.b64decode(part.inlineData.data))
        elif part.fileData is not None:
            file_uri = (part.fileData.fileUri or "").strip()
            if file_uri.startswith("extend://"):
                continue
            mime_type = (part.fileData.mimeType or "").lower()
            if mime_type and not mime_type.startswith("image/"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported fileData mime type: {part.fileData.mimeType}",
                )
            images.append(await _load_image_bytes_from_uri(part.fileData.fileUri))

    prompt = "\n".join(part for part in prompt_parts if part).strip()
    return prompt, images


def _extract_source_videos_from_gemini_contents(
    contents: List[GeminiContent],
) -> List[bytes]:
    """Inline video parts of the last user turn: the source clip of an Omni video edit."""
    if not contents:
        return []
    target_content = next(
        (
            content
            for content in reversed(contents)
            if (content.role or "user") == "user"
        ),
        contents[-1],
    )
    videos = []
    for part in target_content.parts:
        data = part.inlineData
        if not data or not data.mimeType.lower().startswith("video/"):
            continue
        try:
            video = base64.b64decode(data.data, validate=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="源视频的 Base64 编码无效。") from exc
        if not video:
            raise HTTPException(status_code=400, detail="源视频不能为空。")
        videos.append(video)
    return videos


def _validate_source_videos(model: str, source_videos: List[bytes]) -> None:
    error = source_video_validation_error(MODEL_CONFIG.get(model) or {}, len(source_videos))
    if error:
        raise HTTPException(status_code=400, detail=error)


def _extract_gemini_video_media_id(
    request: GeminiGenerateContentRequest,
    contents: List[GeminiContent],
) -> Optional[str]:
    """Extract optional source video media ID for extend requests in Gemini format."""
    for content in reversed(contents or []):
        for part in getattr(content, "parts", None) or []:
            file_data = getattr(part, "fileData", None)
            file_uri = str(getattr(file_data, "fileUri", "") or "").strip()
            if file_uri.startswith("extend://"):
                return file_uri[len("extend://"):].strip() or None

    def _read_media_id(container: Any) -> Optional[str]:
        if container is None:
            return None
        if isinstance(container, dict):
            video_cfg = container.get("videoConfig") or container.get("video_config")
            sources = (video_cfg, container)
        else:
            video_cfg = getattr(container, "videoConfig", None) or getattr(
                container, "video_config", None
            )
            extra_c = getattr(container, "__pydantic_extra__", None) or {}
            if video_cfg is None and isinstance(extra_c, dict):
                video_cfg = extra_c.get("videoConfig") or extra_c.get("video_config")
            sources = (video_cfg, container, extra_c)

        for src in sources:
            if not src:
                continue
            for key in ("videoMediaId", "video_media_id", "mediaGenerationId"):
                val = (
                    src.get(key)
                    if isinstance(src, dict)
                    else getattr(src, key, None)
                )
                if val:
                    return str(val).strip() or None
        return None

    gen_cfg = getattr(request, "generationConfig", None)
    found = _read_media_id(gen_cfg)
    if found:
        return found

    extra = getattr(request, "__pydantic_extra__", None) or {}
    if isinstance(extra, dict):
        gen_raw = extra.get("generationConfig")
        if not isinstance(gen_raw, dict):
            extra_body = extra.get("extra_body") or extra.get("extraBody")
            if isinstance(extra_body, dict):
                gen_raw = extra_body.get("generationConfig")
        found = _read_media_id(gen_raw) or _read_media_id(extra)
        if found:
            return found
    return None


def _resolve_request_model(
    model: str, request: Any, images: Optional[List[bytes]] = None
) -> str:
    resolved_model = resolve_model_name(
        model=model, request=request, model_config=MODEL_CONFIG, images=images
    )
    if resolved_model != model:
        debug_logger.log_info(f"[ROUTE] 模型名已转换: {model} → {resolved_model}")
    return resolved_model


def _get_request_base_url(request: Request) -> Optional[str]:
    """根据实际请求头推导对外可访问的基础地址。"""
    forwarded_proto = (
        (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    )
    forwarded_host = (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    )
    host = (forwarded_host or request.headers.get("host") or "").strip()

    if not host:
        return None

    proto = forwarded_proto or request.url.scheme or "http"
    return f"{proto}://{host}"


def _request_generation_extras(request: Any) -> Dict[str, Any]:
    try:
        return extract_generation_extras(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _normalize_openai_request(
    request: ChatCompletionRequest,
) -> NormalizedGenerationRequest:
    extras = _request_generation_extras(request)
    if request.messages:
        (
            prompt,
            images,
            video_media_id,
        ) = await _extract_prompt_and_images_from_openai_messages(request.messages)
        if request.image and not images:
            images.append(await _load_image_bytes_from_uri(request.image))
        model = _resolve_request_model(request.model, request, images=images)
        initial_image_count = len(images)
        images = await _append_openai_reference_images(model, request.messages, images)
        if len(images) != initial_image_count:
            model = _resolve_request_model(request.model, request, images=images)
        return NormalizedGenerationRequest(
            model=model,
            prompt=prompt,
            images=images,
            messages=request.messages,
            video_media_id=video_media_id,
            thinking_level=extras.get("thinking_level"),
            segment_edits=extras.get("segment_edits"),
            aspect_ratio_override=extras.get("aspect_ratio"),
            image_count=extras.get("image_count"),
            separate_image_choices=extras["separate_image_choices"],
            project_id=extras.get("project_id"),
            project_name=extras.get("project_name"),
        )

    if request.contents:
        gemini_request = GeminiGenerateContentRequest(
            contents=_coerce_gemini_contents(request.contents),
            generationConfig=request.generationConfig,
        )
        normalized = await _normalize_gemini_request(request.model, gemini_request)
        normalized.messages = request.messages
        if extras.get("image_count") is not None:
            normalized.image_count = extras["image_count"]
            normalized.separate_image_choices = extras["separate_image_choices"]
        if normalized.project_id is None and extras.get("project_id") is not None:
            normalized.project_id = extras.get("project_id")
        if normalized.project_name is None and extras.get("project_name") is not None:
            normalized.project_name = extras.get("project_name")
        return normalized

    raise HTTPException(status_code=400, detail="Messages or contents cannot be empty")


async def _normalize_gemini_request(
    model: str,
    request: GeminiGenerateContentRequest,
) -> NormalizedGenerationRequest:
    extras = _request_generation_extras(request)
    prompt, images = await _extract_prompt_and_images_from_gemini_contents(
        request.contents
    )
    video_media_id = _extract_gemini_video_media_id(request, request.contents)
    source_videos = _extract_source_videos_from_gemini_contents(request.contents)
    resolved_model = _resolve_request_model(model, request, images=images)
    _validate_source_videos(resolved_model, source_videos)
    system_instruction = _extract_text_from_gemini_content(request.systemInstruction)
    model_config = MODEL_CONFIG.get(resolved_model)
    media_model = bool(
        model_config and model_config.get("type") in {"image", "video", "svg"}
    )

    if media_model:
        prompt = _sanitize_media_prompt(prompt)

    if system_instruction:
        if media_model and _should_ignore_media_system_instruction(system_instruction):
            debug_logger.log_warning(
                f"[GEMINI] 忽略媒体模型的 systemInstruction: model={resolved_model}, len={len(system_instruction)}"
            )
        else:
            if media_model:
                system_instruction = _sanitize_media_prompt(system_instruction)
            prompt = f"{system_instruction}\n\n{prompt}".strip()

    return NormalizedGenerationRequest(
        model=resolved_model,
        prompt=prompt,
        images=images,
        video_media_id=video_media_id,
        thinking_level=extras.get("thinking_level"),
        segment_edits=extras.get("segment_edits"),
        aspect_ratio_override=extras.get("aspect_ratio"),
        image_count=extras.get("image_count"),
        separate_image_choices=extras["separate_image_choices"],
        project_id=extras.get("project_id"),
        project_name=extras.get("project_name"),
        source_videos=source_videos or None,
    )


def _allow_empty_prompt(normalized: NormalizedGenerationRequest) -> bool:
    if normalized.model in {"gemini-flow-segments", "gemini-flow-layers"}:
        return True
    if normalized.segment_edits and normalized.images:
        return True
    return False


def _has_disconnect_checker(raw_request: Optional[Request]) -> bool:
    return raw_request is not None and callable(
        getattr(raw_request, "is_disconnected", None)
    )


async def _is_request_disconnected(raw_request: Optional[Request]) -> bool:
    """Safely check if an ASGI client disconnected without tripping on test mocks."""
    if raw_request is None:
        return False
    checker = getattr(raw_request, "is_disconnected", None)
    if not callable(checker):
        return False
    try:
        res = checker()
        if inspect.isawaitable(res):
            res = await res
        return res is True
    except Exception:
        return False


async def _collect_non_stream_result(
    model: str,
    prompt: str,
    images: List[bytes],
    base_url_override: Optional[str] = None,
    video_media_id: Optional[str] = None,
    thinking_level: Optional[str] = None,
    segment_edits: Optional[List[Any]] = None,
    aspect_ratio_override: Optional[str] = None,
    image_count: Optional[int] = None,
    project_id_override: Optional[str] = None,
    project_name_override: Optional[str] = None,
    source_videos: Optional[List[bytes]] = None,
    raw_request: Optional[Request] = None,
) -> str:
    handler = _ensure_generation_handler()
    result = None
    extra_kwargs: Dict[str, Any] = {}
    if source_videos:
        extra_kwargs["source_videos"] = source_videos
    if thinking_level is not None:
        extra_kwargs["thinking_level"] = thinking_level
    if segment_edits is not None:
        extra_kwargs["segment_edits"] = segment_edits
    if aspect_ratio_override is not None:
        extra_kwargs["aspect_ratio_override"] = aspect_ratio_override
    if image_count is not None:
        extra_kwargs["image_count"] = image_count
    if project_id_override is not None:
        extra_kwargs["project_id_override"] = project_id_override
    if project_name_override is not None:
        extra_kwargs["project_name_override"] = project_name_override

    watch_disconnect = _has_disconnect_checker(raw_request)
    if watch_disconnect and await _is_request_disconnected(raw_request):
        raise HTTPException(status_code=499, detail="Client disconnected")

    gen = handler.handle_generation(
        model=model,
        prompt=prompt,
        images=images if images else None,
        stream=False,
        base_url_override=base_url_override,
        video_media_id=video_media_id,
        **extra_kwargs,
    )

    if not watch_disconnect:
        if hasattr(gen, "aclose"):
            async with aclosing(gen):
                async for chunk in gen:
                    result = chunk
        else:
            async for chunk in gen:
                result = chunk
    else:
        poll_interval = _get_disconnect_check_interval()

        async def _consume() -> Optional[str]:
            last_chunk: Optional[str] = None
            try:
                async for chunk in gen:
                    last_chunk = chunk
            finally:
                aclose = getattr(gen, "aclose", None)
                if callable(aclose):
                    try:
                        await _run_shielded_cleanup(aclose())
                    except Exception:
                        pass
            return last_chunk

        consumer: asyncio.Task = asyncio.create_task(_consume())
        consumer_cancelled = False
        try:
            while not consumer.done():
                done, _ = await asyncio.wait({consumer}, timeout=poll_interval)
                if done:
                    break
                if await _is_request_disconnected(raw_request):
                    consumer_cancelled = True
                    await _cancel_and_await_task(consumer)
                    raise HTTPException(status_code=499, detail="Client disconnected")
            result = consumer.result()
        finally:
            if not consumer.done():
                if not consumer_cancelled:
                    consumer_cancelled = True
                    await _cancel_and_await_task(consumer)
                else:
                    consumer.add_done_callback(_ignore_unretrieved_task_exception)

    if result is None:
        raise HTTPException(status_code=500, detail="Generation failed: No response")

    return result


def _parse_handler_result(result: str) -> Dict[str, Any]:
    try:
        return json.loads(result)
    except json.JSONDecodeError:
        return {"result": result}


def _get_error_status_code(payload: Dict[str, Any]) -> int:
    error = payload.get("error")
    if isinstance(error, dict):
        status_code = error.get("status_code")
        if isinstance(status_code, int):
            return status_code
        if isinstance(status_code, str) and status_code.isdigit():
            return int(status_code)
        return 400
    return 200


def _build_openai_json_response(payload: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(content=payload, status_code=_get_error_status_code(payload))


def _build_gemini_error_payload(status_code: int, message: str) -> Dict[str, Any]:
    return {
        "error": {
            "code": status_code,
            "message": message,
            "status": GEMINI_STATUS_MAP.get(status_code, "UNKNOWN"),
        }
    }


def _get_deprecated_model_error(model: str) -> Optional[str]:
    cfg = MODEL_CONFIG.get(model)
    if cfg and cfg.get("deprecated"):
        replacement = cfg.get("replacement") or "omni-1.2-flash"
        return (
            f"Model '{model}' has been deprecated by Google Flow "
            f"(DEPRECATED_MODEL_KEY). Use '{replacement}' instead."
        )
    return None


def _deprecated_model_response(model: str, *, gemini: bool) -> Optional[JSONResponse]:
    message = _get_deprecated_model_error(model)
    if not message:
        return None
    content = _build_gemini_error_payload(410, message) if gemini else {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "code": "model_deprecated",
        }
    }
    return JSONResponse(status_code=410, content=content)


def _build_gemini_error_response_from_handler(payload: Dict[str, Any]) -> JSONResponse:
    error = payload.get("error", {})
    status_code = _get_error_status_code(payload)
    message = error.get("message", "Generation failed")
    return JSONResponse(
        status_code=status_code,
        content=_build_gemini_error_payload(status_code, message),
    )


def _extract_openai_message_content(payload: Dict[str, Any]) -> str:
    choices = payload.get("choices", [])
    if not choices:
        return payload.get("result", "")

    message = choices[0].get("message", {})
    content = message.get("content", "")
    return content if isinstance(content, str) else ""


def _extract_url_from_openai_payload(payload: Dict[str, Any]) -> Optional[str]:
    direct_url = payload.get("url")
    if isinstance(direct_url, str) and direct_url.strip():
        return direct_url.strip()

    content = _extract_openai_message_content(payload).strip()
    if not content:
        return None

    image_match = MARKDOWN_IMAGE_RE.search(content)
    if image_match:
        return image_match.group(1).strip()

    video_match = HTML_VIDEO_RE.search(content)
    if video_match:
        return video_match.group(1).strip()

    return None


def _enrich_payload_with_direct_url(payload: Dict[str, Any]) -> Dict[str, Any]:
    extracted_url = _extract_url_from_openai_payload(payload)
    if extracted_url and not payload.get("url"):
        payload["url"] = extracted_url
    return payload


async def _build_image_parts_from_uri(uri: str) -> List[Dict[str, Any]]:
    if uri.startswith("data:image"):
        mime_type, _ = _decode_data_url(uri)
        match = DATA_URL_RE.match(uri)
        if match:
            return [
                {"inlineData": {"mimeType": mime_type, "data": match.group("data")}}
            ]

    image_bytes = await retrieve_image_data(uri)
    if image_bytes:
        mime_type = _detect_image_mime_type(
            image_bytes,
            fallback=_guess_mime_type(uri, "image/png"),
        )
        return [
            {
                "inlineData": {
                    "mimeType": mime_type,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        ]

    return [
        {
            "fileData": {
                "mimeType": _guess_mime_type(uri, "image/png"),
                "fileUri": uri,
            }
        },
        {"text": uri},
    ]


def _build_video_parts_from_uri(uri: str) -> List[Dict[str, Any]]:
    return [
        {
            "fileData": {
                "mimeType": _guess_mime_type(uri, "video/mp4"),
                "fileUri": uri,
            }
        }
    ]


async def _build_gemini_parts_from_output(output: str) -> List[Dict[str, Any]]:
    if not output:
        return []

    image_matches = MARKDOWN_IMAGE_RE.findall(output)
    if image_matches:
        parts: List[Dict[str, Any]] = []
        for uri in image_matches:
            parts.extend(await _build_image_parts_from_uri(uri))
        return parts

    video_matches = HTML_VIDEO_RE.findall(output)
    if video_matches:
        parts: List[Dict[str, Any]] = []
        for uri in video_matches:
            parts.extend(_build_video_parts_from_uri(uri))
        return parts

    return [{"text": output}]


def _expand_image_choices(
    payload: Dict[str, Any], normalized: NormalizedGenerationRequest
) -> None:
    """Keep native multi-image parts grouped unless independent candidates were requested."""
    if not normalized.separate_image_choices or (
        MODEL_CONFIG.get(normalized.model, {}).get("type") != "image"
    ):
        return
    choices = payload.get("choices", [])
    if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
        return
    choice = choices[0]
    key = "delta" if "delta" in choice else "message"
    message = choice[key]
    images = message["content"].split("\n\n")
    if len(images) > 1 and all(MARKDOWN_IMAGE_RE.fullmatch(image) for image in images):
        payload["choices"] = [
            {**choice, "index": index, key: {"role": "assistant", "content": image}}
            for index, image in enumerate(images)
        ]


async def _build_gemini_success_payload(
    payload: Dict[str, Any],
    response_model: str,
) -> Dict[str, Any]:
    choices = payload.get("choices") or [
        {"message": {"content": payload.get("result", "")}}
    ]
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": await _build_gemini_parts_from_output(
                        choice["message"]["content"]
                    ),
                },
                "finishReason": "STOP",
                "index": choice.get("index", index),
            }
            for index, choice in enumerate(choices)
        ],
        "modelVersion": response_model,
    }


def _normalize_finish_reason(reason: Optional[str]) -> Optional[str]:
    if reason is None:
        return None
    mapping = {
        "stop": "STOP",
        "length": "MAX_TOKENS",
        "content_filter": "SAFETY",
    }
    return mapping.get(reason, "STOP")


async def _convert_openai_stream_chunk_to_gemini_event(
    payload: Dict[str, Any],
    response_model: str,
) -> Optional[str]:
    candidates = []
    for index, choice in enumerate(payload.get("choices", [])):
        delta = choice.get("delta", {})
        text = delta.get("reasoning_content") or delta.get("content") or ""
        finish_reason = _normalize_finish_reason(choice.get("finish_reason"))
        candidate: Dict[str, Any] = {"index": choice.get("index", index)}
        if text:
            candidate["content"] = {
                "role": "model",
                "parts": await _build_gemini_parts_from_output(text),
            }
        if finish_reason:
            candidate["finishReason"] = finish_reason
        if text or finish_reason:
            candidates.append(candidate)

    if not candidates:
        return None
    chunk = {"candidates": candidates, "modelVersion": response_model}
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _iter_with_keepalive(
    gen,
    raw_request: Optional[Request] = None,
    keepalive_interval: Optional[float] = None,
    disconnect_check_interval: Optional[float] = None,
    disconnect_state: Optional[Dict[str, bool]] = None,
):
    """Iterate an async generator while emitting SSE keepalives and respecting client disconnects."""
    interval = (
        float(keepalive_interval)
        if keepalive_interval is not None
        else _get_sse_keepalive_interval()
    )
    if not math.isfinite(interval) or interval <= 0:
        interval = 15.0

    check_interval = (
        float(disconnect_check_interval)
        if disconnect_check_interval is not None
        else _get_disconnect_check_interval()
    )
    if not math.isfinite(check_interval) or check_interval <= 0:
        check_interval = 1.0

    watch_disconnect = _has_disconnect_checker(raw_request)
    gen_ctx = contextvars.copy_context()

    def _create_ctx_task(coro) -> asyncio.Task:
        try:
            return asyncio.create_task(coro, context=gen_ctx)
        except TypeError:
            return asyncio.create_task(coro)

    async def _cancel_pending(task: Optional[asyncio.Task]) -> None:
        await _cancel_and_await_task(task)

    loop = asyncio.get_running_loop()
    pending: Optional[asyncio.Task] = None
    try:
        while True:
            if watch_disconnect and await _is_request_disconnected(raw_request):
                if disconnect_state is not None:
                    disconnect_state["disconnected"] = True
                return

            pending = _create_ctx_task(gen.__anext__())
            next_keepalive_at = loop.time() + interval
            while not pending.done():
                remaining = next_keepalive_at - loop.time()
                if remaining <= 0:
                    if watch_disconnect and await _is_request_disconnected(raw_request):
                        if disconnect_state is not None:
                            disconnect_state["disconnected"] = True
                        return
                    if pending.done():
                        break
                    yield (True, ": keepalive\n\n")
                    next_keepalive_at = loop.time() + interval
                    continue

                wait_timeout = (
                    min(remaining, check_interval) if watch_disconnect else remaining
                )
                done, _ = await asyncio.wait({pending}, timeout=wait_timeout)
                if done:
                    break
                if watch_disconnect and await _is_request_disconnected(raw_request):
                    if disconnect_state is not None:
                        disconnect_state["disconnected"] = True
                    return
                if pending.done():
                    break
                if wait_timeout == remaining or loop.time() >= next_keepalive_at:
                    yield (True, ": keepalive\n\n")
                    next_keepalive_at = loop.time() + interval

            task = pending
            pending = None
            try:
                item = task.result()
            except StopAsyncIteration:
                return
            yield (False, item)
    finally:
        pending_task = pending
        pending = None
        if pending_task is not None:
            await _cancel_pending(pending_task)
        if pending_task is None or pending_task.done():
            aclose = getattr(gen, "aclose", None)
            if callable(aclose):
                aclose_task = _create_ctx_task(aclose())
                current = asyncio.current_task()
                cancelling_before = current.cancelling() if current is not None else 0
                with _shield_cancel_scope():
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(aclose_task),
                            timeout=_CLEANUP_SHIELD_TIMEOUT_SECONDS,
                        )
                    except asyncio.CancelledError:
                        cancelling_now = (
                            current.cancelling() if current is not None else 0
                        )
                        if (
                            aclose_task.cancelled()
                            and cancelling_now <= cancelling_before
                        ):
                            pass
                        else:
                            raise
                    except asyncio.TimeoutError:
                        if not aclose_task.done():
                            aclose_task.cancel()
                            aclose_task.add_done_callback(
                                _ignore_unretrieved_task_exception
                            )
                    except Exception:
                        pass


def _open_generation_stream(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
):
    handler = _ensure_generation_handler()
    extra_kwargs: Dict[str, Any] = {}
    if normalized.source_videos:
        extra_kwargs["source_videos"] = normalized.source_videos
    if normalized.thinking_level is not None:
        extra_kwargs["thinking_level"] = normalized.thinking_level
    if normalized.segment_edits is not None:
        extra_kwargs["segment_edits"] = normalized.segment_edits
    if normalized.aspect_ratio_override is not None:
        extra_kwargs["aspect_ratio_override"] = normalized.aspect_ratio_override
    if normalized.image_count is not None:
        extra_kwargs["image_count"] = normalized.image_count
    if normalized.project_id is not None:
        extra_kwargs["project_id_override"] = normalized.project_id
    if normalized.project_name is not None:
        extra_kwargs["project_name_override"] = normalized.project_name

    return handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=True,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        **extra_kwargs,
    )


def _parse_stream_payload(chunk: str, normalized: NormalizedGenerationRequest):
    payload = _parse_handler_result(chunk.removeprefix("data: ").strip())
    _expand_image_choices(payload, normalized)
    return payload


async def _iterate_openai_stream(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
    raw_request: Optional[Request] = None,
):
    gen = _open_generation_stream(normalized, base_url_override)
    disconnect_state = {"disconnected": False}
    async with aclosing(
        _iter_with_keepalive(
            gen, raw_request=raw_request, disconnect_state=disconnect_state
        )
    ) as keepalive_stream:
        async for is_keepalive, chunk in keepalive_stream:
            if is_keepalive:
                yield chunk
                continue
            if chunk.startswith("data: ") and not normalized.separate_image_choices:
                yield chunk
                continue
            payload = _parse_stream_payload(chunk, normalized)
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    if not disconnect_state["disconnected"] and not await _is_request_disconnected(
        raw_request
    ):
        yield "data: [DONE]\n\n"


async def _iterate_gemini_stream(
    normalized: NormalizedGenerationRequest,
    response_model: str,
    base_url_override: Optional[str] = None,
    raw_request: Optional[Request] = None,
):
    gen = _open_generation_stream(normalized, base_url_override)
    async with aclosing(
        _iter_with_keepalive(gen, raw_request=raw_request)
    ) as keepalive_stream:
        async for is_keepalive, chunk in keepalive_stream:
            if is_keepalive:
                yield chunk
                continue
            if chunk.startswith("data: ") and chunk[6:].strip() == "[DONE]":
                continue
            payload = _parse_stream_payload(chunk, normalized)
            if "error" in payload:
                error = _build_gemini_error_payload(
                    _get_error_status_code(payload),
                    payload["error"].get("message", "Generation failed"),
                )
                yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n"
                return

            event = await _convert_openai_stream_chunk_to_gemini_event(
                payload, response_model
            )
            if event:
                yield event


@router.get("/v1/models")
async def list_models(api_key: str = Depends(verify_api_key_flexible)):
    """List available models."""
    return Response(
        content=_ensure_model_catalog_cache()["openai_bytes"],
        media_type="application/json",
    )


@router.get("/v1/models/aliases")
async def list_model_aliases(api_key: str = Depends(verify_api_key_flexible)):
    """List simplified model aliases for generationConfig-based resolution."""
    return Response(
        content=_ensure_model_catalog_cache()["aliases_bytes"],
        media_type="application/json",
    )


@router.get("/v1beta/models")
@router.get("/models")
async def list_gemini_models(api_key: str = Depends(verify_api_key_flexible)):
    """List available models using Gemini-compatible response shape."""
    return Response(
        content=_ensure_model_catalog_cache()["gemini_bytes"],
        media_type="application/json",
    )


@router.get("/v1beta/models/{model}")
@router.get("/models/{model}")
async def get_gemini_model(model: str, api_key: str = Depends(verify_api_key_flexible)):
    """Return a single model using Gemini-compatible response shape."""
    catalog = _get_gemini_model_catalog()
    description = catalog.get(model)
    if not description:
        deprecated_msg = _get_deprecated_model_error(model)
        if deprecated_msg:
            return JSONResponse(
                status_code=410,
                content=_build_gemini_error_payload(410, deprecated_msg),
            )
        legacy_cfg = MODEL_CONFIG.get(model)
        if legacy_cfg:
            description = _build_model_description(legacy_cfg)
        else:
            return JSONResponse(
                status_code=404,
                content=_build_gemini_error_payload(404, f"Model not found: {model}"),
            )

    return _build_gemini_model_resource(model, description)


@router.post("/v1/chat/completions")
async def create_chat_completion(
    request: ChatCompletionRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """OpenAI-compatible unified generation endpoint."""
    try:
        deprecated = _deprecated_model_response(request.model, gemini=False)
        if deprecated:
            return deprecated
        normalized = await _normalize_openai_request(request)
        if normalized.model != request.model:
            deprecated = _deprecated_model_response(normalized.model, gemini=False)
            if deprecated:
                return deprecated
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        if request.stream:
            return _ClosingStreamingResponse(
                _iterate_openai_stream(
                    normalized, request_base_url, raw_request=raw_request
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        payload = _parse_handler_result(
            await _collect_non_stream_result(
                normalized.model,
                normalized.prompt,
                normalized.images,
                base_url_override=request_base_url,
                video_media_id=normalized.video_media_id,
                source_videos=normalized.source_videos,
                thinking_level=normalized.thinking_level,
                segment_edits=normalized.segment_edits,
                aspect_ratio_override=normalized.aspect_ratio_override,
                image_count=normalized.image_count,
                project_id_override=normalized.project_id,
                project_name_override=normalized.project_name,
                raw_request=raw_request,
            )
        )
        _expand_image_choices(payload, normalized)
        return _build_openai_json_response(payload)

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/v1beta/models/{model}:generateContent")
@router.post("/models/{model}:generateContent")
async def generate_content(
    model: str,
    request: GeminiGenerateContentRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Gemini official generateContent endpoint."""
    try:
        deprecated = _deprecated_model_response(model, gemini=True)
        if deprecated:
            return deprecated
        normalized = await _normalize_gemini_request(model, request)
        if normalized.model != model:
            deprecated = _deprecated_model_response(normalized.model, gemini=True)
            if deprecated:
                return deprecated
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        payload = _enrich_payload_with_direct_url(
            _parse_handler_result(
                await _collect_non_stream_result(
                    normalized.model,
                    normalized.prompt,
                    normalized.images,
                    base_url_override=request_base_url,
                    video_media_id=normalized.video_media_id,
                    source_videos=normalized.source_videos,
                    thinking_level=normalized.thinking_level,
                    segment_edits=normalized.segment_edits,
                    aspect_ratio_override=normalized.aspect_ratio_override,
                    image_count=normalized.image_count,
                    project_id_override=normalized.project_id,
                    project_name_override=normalized.project_name,
                    raw_request=raw_request,
                )
            )
        )
        if "error" in payload:
            return _build_gemini_error_response_from_handler(payload)

        _expand_image_choices(payload, normalized)
        return JSONResponse(
            content=await _build_gemini_success_payload(payload, normalized.model)
        )

    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_gemini_error_payload(exc.status_code, str(exc.detail)),
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content=_build_gemini_error_payload(500, str(exc)),
        )


@router.post("/v1beta/models/{model}:streamGenerateContent")
@router.post("/models/{model}:streamGenerateContent")
async def stream_generate_content(
    model: str,
    request: GeminiGenerateContentRequest,
    raw_request: Request,
    alt: Optional[str] = Query(None),
    api_key: str = Depends(verify_api_key_flexible),
):
    """Gemini official streamGenerateContent endpoint."""
    try:
        deprecated = _deprecated_model_response(model, gemini=True)
        if deprecated:
            return deprecated
        normalized = await _normalize_gemini_request(model, request)
        if normalized.model != model:
            deprecated = _deprecated_model_response(normalized.model, gemini=True)
            if deprecated:
                return deprecated
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        return _ClosingStreamingResponse(
            _iterate_gemini_stream(
                normalized, normalized.model, request_base_url, raw_request=raw_request
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_gemini_error_payload(exc.status_code, str(exc.detail)),
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content=_build_gemini_error_payload(500, str(exc)),
        )


class FlowMediaToolRequest(BaseModel):
    mediaId: Optional[str] = None
    image: Optional[str] = None
    prompt: Optional[str] = None
    aspectRatio: Optional[str] = None
    include_crops: bool = False
    download_local: bool = False


class FlowSvgGenerateRequest(BaseModel):
    prompt: str
    aspectRatio: Optional[str] = None
    mediaId: Optional[str] = None
    image: Optional[str] = None
    referenceMediaIds: Optional[List[str]] = None
    embed: bool = False
    download_local: bool = False


class FlowUpsampleRequest(BaseModel):
    mediaId: Optional[str] = None
    image: Optional[str] = None
    resolution: str = "2k"
    aspectRatio: Optional[str] = None


class FlowCropRequest(BaseModel):
    mediaId: Optional[str] = None
    image: Optional[str] = None
    top: float = 0.0
    left: float = 0.0
    bottom: float = 1.0
    right: float = 1.0
    aspectRatio: Optional[str] = None


async def _load_flow_tool_image_bytes(image_str: str) -> bytes:
    cleaned = str(image_str or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="image cannot be empty")
    if (
        cleaned.startswith("data:")
        or cleaned.startswith("http://")
        or cleaned.startswith("https://")
        or "/tmp/" in cleaned
    ):
        return await _load_image_bytes_from_uri(cleaned)
    try:
        return base64.b64decode(cleaned)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image payload: {exc}") from exc


def _normalize_tool_aspect_ratio(aspect_ratio: Optional[str]) -> Optional[str]:
    if not aspect_ratio:
        return None
    raw = str(aspect_ratio).strip()
    return ASPECT_RATIO_MAP.get(raw) or ASPECT_RATIO_MAP.get(raw.lower()) or raw


async def _prepare_flow_image_tool_context(
    *,
    model_for_tier: Optional[str] = None,
    media_id: Optional[str] = None,
    image: Optional[str] = None,
    image_bytes: Optional[bytes] = None,
    aspect_ratio: Optional[str] = None,
    require_media: bool = False,
):
    handler = _ensure_generation_handler()
    required_token_id = None
    origin_project_id = None
    resolved_media_id = (media_id or "").strip() or None
    if resolved_media_id and hasattr(handler.flow_client, "lookup_media_origin"):
        try:
            origin = await handler.flow_client.lookup_media_origin(resolved_media_id)
        except Exception as exc:
            debug_logger.log_warning(f"[FLOW_TOOL] Media origin lookup failed: {type(exc).__name__}")
            raise HTTPException(status_code=503, detail="无法查询图片来源") from exc
        if origin:
            required_token_id = origin["token_id"]
            origin_project_id = origin["project_id"]
            try:
                project = await handler.token_manager.find_generation_project(
                    origin_project_id, None
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="图片来源项目不可用") from exc
            if not project or project.token_id != required_token_id:
                raise HTTPException(status_code=409, detail="图片来源与项目归属不匹配")

    token = await handler.load_balancer.select_token(
        for_image_generation=True,
        model=model_for_tier,
        reserve=False,
        enforce_concurrency_filter=False,
        track_pending=False,
        required_token_id=required_token_id,
    )
    if required_token_id is not None and (not token or token.id != required_token_id):
        raise HTTPException(status_code=503, detail="图片来源账号不可用")
    if not token:
        reason = None
        if hasattr(handler.load_balancer, "get_unavailable_reason"):
            reason = await handler.load_balancer.get_unavailable_reason(
                for_image_generation=True,
                model=model_for_tier,
            )
        raise HTTPException(status_code=503, detail=reason or "No available Flow token")

    token = await handler.token_manager.ensure_valid_token(token)
    if not token:
        raise HTTPException(status_code=503, detail="Failed to validate Flow token")

    project_id = origin_project_id or await handler.token_manager.ensure_project_exists(token.id)
    if not resolved_media_id and image:
        if image_bytes is None:
            image_bytes = await _load_flow_tool_image_bytes(image)
        upload_aspect = _normalize_tool_aspect_ratio(aspect_ratio) or "IMAGE_ASPECT_RATIO_LANDSCAPE"
        try:
            resolved_media_id = await handler.flow_client.upload_image(
                token.at,
                image_bytes,
                upload_aspect,
                project_id=project_id,
                token_id=token.id,
                google_cookies=getattr(token, "google_cookies", None),
            )
        except HTTPException:
            raise
        except Exception as exc:
            _raise_flow_image_tool_error(exc)
    if require_media and not resolved_media_id:
        raise HTTPException(
            status_code=400, detail="Either mediaId or image must be provided"
        )
    return handler, token, project_id, resolved_media_id


FLOW_RPC_INVALID_ARGUMENT_CODE_RE = re.compile(
    r"\bcode=(?:\[\s*3(?=\s*(?:[,\]\)]|$))|3\b(?!\.\d))",
    re.IGNORECASE,
)
FLOW_RPC_PERMISSION_DENIED_CODE_RE = re.compile(
    r"\bcode=(?:\[\s*7(?=\s*(?:[,\]\)]|$))|7\b(?!\.\d))",
    re.IGNORECASE,
)


def _raise_flow_image_tool_error(exc: Exception) -> None:
    """Translate structured Google Flow RPC rejections into clean HTTP responses."""
    msg = str(exc) or exc.__class__.__name__
    upper = msg.upper()
    if "FLOW_SDK_REQUIRED" in upper:
        raise HTTPException(
            status_code=422,
            detail=(
                "Google Flow rejected this RPC with FLOW_SDK_REQUIRED "
                "(account/project is not entitled to the Flow SVG SDK endpoint)."
            ),
        ) from exc
    if "MODEL_REQUIREMENT_MISMATCH" in upper:
        raise HTTPException(
            status_code=422,
            detail=(
                "Google Flow rejected this upsample request with MODEL_REQUIREMENT_MISMATCH "
                "(SPrCad upsampling requires a Flow-generated mediaId compatible with the requested resolution)."
            ),
        ) from exc
    if "INVALID_ARGUMENT" in upper or FLOW_RPC_INVALID_ARGUMENT_CODE_RE.search(msg):
        raise HTTPException(status_code=400, detail=msg) from exc
    if "PERMISSION_DENIED" in upper or FLOW_RPC_PERMISSION_DENIED_CODE_RE.search(msg):
        raise HTTPException(status_code=403, detail=msg) from exc
    raise HTTPException(status_code=502, detail=msg) from exc


@asynccontextmanager
async def _flow_image_tool_request(request: FlowMediaToolRequest, *, layers: bool):
    """Prepare one account and log a single outcome for the complete request."""
    handler = _ensure_generation_handler()
    started = time.monotonic()
    token = None
    status = 500
    summary = {}
    try:
        source = None
        if not layers and not (request.mediaId or "").strip() and request.image:
            source = await _load_flow_tool_image_bytes(request.image)
        _, token, project, media_id = await _prepare_flow_image_tool_context(
            model_for_tier="gemini-flow-layers" if layers else "gemini-flow-segments",
            media_id=request.mediaId,
            image=request.image,
            image_bytes=source,
            aspect_ratio=request.aspectRatio,
            require_media=True,
        )
        yield handler, token, project, media_id, source, summary
        status = 200
    except HTTPException as exc:
        status = exc.status_code
        summary["error"] = "flow_request_failed"
        raise
    except LayerDownloadError as exc:
        status = 502
        summary["error"] = "layer_download_failed"
        raise HTTPException(status, "Failed to download image layers") from exc
    except ImageDecodeError as exc:
        status = 502 if layers or not source else 400
        summary["error"] = "image_decode_failed"
        raise HTTPException(status, "Unable to decode image data") from exc
    except OSError as exc:
        summary["error"] = "image_write_failed"
        raise HTTPException(500, "Failed to write image files to local storage") from exc
    finally:
        await handler._log_request(
            token_id=token.id if token else None,
            operation="flow_decompose_layers" if layers else "flow_segments",
            request_data={
                "has_media_id": bool(request.mediaId),
                "has_image": bool(request.image),
                "download_local": request.download_local,
                "include_crops": request.include_crops,
            },
            response_data=summary,
            status_code=status,
            duration=time.monotonic() - started,
        )


@router.post("/v1/flow/images/segments")
async def flow_segment_image(
    request: FlowMediaToolRequest,
    http_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Run Flow segmentation and optionally crop the source image."""
    async with _flow_image_tool_request(request, layers=False) as context:
        handler, token, project, media_id, source, summary = context
        try:
            result = await handler.flow_client.segment_image(
                token.at,
                project,
                media_id,
                token_id=token.id,
                google_cookies=token.google_cookies,
            )
            if request.include_crops and source is None and result["segments"]:
                media = await handler.flow_client.get_media(
                    token.at,
                    media_id,
                    project_id=project,
                    token_id=token.id,
                    google_cookies=token.google_cookies,
                )
                url = handler.flow_client._extract_resolved_image_url(media)
                source = await retrieve_image_data(url) if url else None
                if not source:
                    raise HTTPException(502, "Failed to download the source image for cropping")
        except HTTPException:
            raise
        except Exception as exc:
            _raise_flow_image_tool_error(exc)

        summary["segment_count"] = len(result["segments"])
        if source:
            await enrich_segments_result(
                result,
                image_bytes=source,
                include_crops=request.include_crops,
                cache_dir=handler.file_cache.cache_dir,
                base_url=handler._get_base_url(
                    {"base_url": _get_request_base_url(http_request)}
                ),
            )
        return {"mediaId": media_id, **result}


@router.post("/v1/flow/images/decompose-layers")
async def flow_decompose_image_layers(
    request: FlowMediaToolRequest,
    http_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Decompose the image once, then optionally package the returned layers."""
    async with _flow_image_tool_request(request, layers=True) as context:
        handler, token, project, media_id, _, summary = context
        try:
            result = await handler.flow_client.decompose_image_layers(
                token.at,
                project,
                media_id,
                prompt=request.prompt,
                token_id=token.id,
                google_cookies=token.google_cookies,
            )
        except HTTPException:
            raise
        except Exception as exc:
            _raise_flow_image_tool_error(exc)

        summary["layer_count"] = len(result["layers"])
        if request.download_local:
            await download_and_package_layers(
                result,
                media_id=media_id,
                downloader=retrieve_image_data,
                cache_dir=handler.file_cache.cache_dir,
                base_url=handler._get_base_url(
                    {"base_url": _get_request_base_url(http_request)}
                ),
            )
            summary["downloaded_count"] = result["manifest"]["downloaded_count"]
        return {"mediaId": media_id, **result}


@router.post("/v1/flow/images/svg")
async def flow_generate_svg(
    request: FlowSvgGenerateRequest,
    http_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Run Flow NY6MHc layered SVG generation."""
    if not str(request.prompt or "").strip():
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")
    handler, token, project_id, source_media_id = await _prepare_flow_image_tool_context(
        model_for_tier="gemini-flow-svg",
        media_id=request.mediaId,
        image=request.image,
        aspect_ratio=request.aspectRatio,
        require_media=False,
    )
    try:
        result = await handler.flow_client.generate_svg_layers(
            token.at,
            project_id,
            request.prompt,
            aspect_ratio=_normalize_tool_aspect_ratio(request.aspectRatio),
            source_media_id=source_media_id,
            reference_media_ids=request.referenceMediaIds,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        if request.embed or request.download_local:
            from ..services.svg_export import postprocess_svg_result

            async def resolve_layer_url(media_id: str) -> str:
                media = await handler.flow_client.get_media(
                    token.at,
                    media_id,
                    google_cookies=getattr(token, "google_cookies", None),
                    token_id=token.id,
                    project_id=project_id,
                )
                image = (media.get("image") or {}).get("generatedImage") or {}
                return str(image.get("fifeUrl") or "").strip()

            cache_dir = handler.file_cache.cache_dir if request.download_local else None
            base_url = (
                handler._get_base_url({"base_url": _get_request_base_url(http_request)})
                if request.download_local
                else ""
            )
            result = await postprocess_svg_result(
                result,
                embed=request.embed,
                download_local=request.download_local,
                downloader=retrieve_image_data,
                resolve_url=resolve_layer_url,
                cache_dir=cache_dir,
                base_url=base_url,
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        _raise_flow_image_tool_error(exc)


@router.get("/v1/flow/images/svg/{media_id}")
async def flow_get_svg(
    media_id: str,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Retrieve a Flow layered SVG via IeYTke."""
    handler, token, project_id, _ = await _prepare_flow_image_tool_context(
        model_for_tier="gemini-flow-svg",
        media_id=media_id,
        require_media=True,
    )
    try:
        return await handler.flow_client.get_svg_layers(
            token.at,
            project_id,
            media_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_flow_image_tool_error(exc)


@router.post("/v1/flow/images/crop")
async def flow_crop_image(
    request: FlowCropRequest,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Crop a Flow image using normalized bounds [top, left, bottom, right] in [0, 1] via sAVZzc."""
    if not (
        0.0 <= float(request.top) < float(request.bottom) <= 1.0
        and 0.0 <= float(request.left) < float(request.right) <= 1.0
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid crop bounds: require 0 <= top < bottom <= 1 and 0 <= left < right <= 1",
        )
    handler, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
        model_for_tier="gemini-flow-segments",
        media_id=request.mediaId,
        image=request.image,
        aspect_ratio=request.aspectRatio,
        require_media=True,
    )
    try:
        return await handler.flow_client.crop_image(
            token.at,
            project_id,
            resolved_media_id,
            request.top,
            request.left,
            request.bottom,
            request.right,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _raise_flow_image_tool_error(exc)


@router.post("/v1/flow/images/upsample")
async def flow_upsample_image(
    request: FlowUpsampleRequest,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Upsample a Flow image to 2K (SPrCad), 4K (SPrCad), or 8K (LcEY2c)."""
    res_lower = str(request.resolution or "2k").strip().lower()
    if "8k" in res_lower or res_lower == "e":
        target_res = "UPSAMPLE_IMAGE_RESOLUTION_E"
        tier_model = "gemini-3.1-flash-image-landscape-8k"
    elif "4k" in res_lower:
        target_res = "UPSAMPLE_IMAGE_RESOLUTION_4K"
        tier_model = "gemini-3.1-flash-image-landscape-4k"
    else:
        target_res = "UPSAMPLE_IMAGE_RESOLUTION_2K"
        tier_model = "gemini-3.1-flash-image-landscape-2k"

    handler, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
        model_for_tier=tier_model,
        media_id=request.mediaId,
        image=request.image,
        aspect_ratio=request.aspectRatio,
        require_media=True,
    )
    try:
        upscaled = await handler.flow_client.upsample_image(
            token.at,
            project_id,
            resolved_media_id,
            target_resolution=target_res,
            user_paygate_tier=getattr(token, "user_paygate_tier", None) or "PAYGATE_TIER_NOT_PAID",
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_flow_image_tool_error(exc)
    return {
        "mediaId": resolved_media_id,
        "resolution": target_res,
        "result": upscaled,
    }


class FlowProjectCreateRequest(BaseModel):
    name: str
    token_id: Optional[int] = None
    reuse_if_exists: bool = True


@router.get("/v1/flow/projects")
async def list_flow_projects(
    token_id: Optional[int] = Query(None),
    api_key: str = Depends(verify_api_key_flexible),
):
    """List Flow projects available for generation."""
    handler = _ensure_generation_handler()
    projects = await handler.token_manager.list_token_projects(token_id=token_id)
    return {"count": len(projects), "projects": projects}


@router.post("/v1/flow/projects")
async def create_flow_project(
    request: FlowProjectCreateRequest,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Create a named Flow project (or reuse an existing one with the same name)."""
    name = str(request.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Project name cannot be empty")
    handler = _ensure_generation_handler()
    token_id = request.token_id
    if token_id is None:
        existing = None
        if request.reuse_if_exists:
            try:
                existing = await handler.token_manager.find_generation_project(None, name)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        token = await handler.load_balancer.select_token(
            for_image_generation=True,
            required_token_id=existing.token_id if existing else None,
        )
        if not token:
            raise HTTPException(status_code=503, detail="No active Flow tokens available")
        token_id = token.id
    else:
        token = await handler.token_manager.get_token(token_id)
        if token is None:
            raise HTTPException(status_code=404, detail="Flow account not found")
        if not token.is_active:
            raise HTTPException(status_code=409, detail="Flow account is inactive")
    project_id, project_name, created = await handler.token_manager.resolve_or_create_project(
        token_id,
        project_name=name,
        reuse_if_exists=request.reuse_if_exists,
    )
    return {
        "project_id": project_id,
        "project_name": project_name,
        "token_id": token_id,
        "created": created,
    }


@router.websocket("/captcha_ws")
async def captcha_websocket_endpoint(websocket: WebSocket):
    from ..core.logger import debug_logger

    api_key = (
        websocket.query_params.get("key")
        or websocket.query_params.get("api_key")
        or websocket.headers.get("x-goog-api-key")
        or ""
    ).strip()
    authorization = (websocket.headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        api_key = authorization[7:].strip()

    if not api_key or not AuthManager.verify_api_key(api_key):
        await websocket.close(code=1008)
        return

    service = await ExtensionCaptchaService.get_instance()
    await service.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            await service.handle_message(websocket, data)
    except WebSocketDisconnect:
        service.disconnect(websocket)
    except Exception as e:
        debug_logger.log_error(f"WebSocket error: {e}")
        service.disconnect(websocket)
