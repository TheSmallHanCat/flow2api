"""API routes for OpenAI-compatible and Gemini generateContent endpoints."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import asyncio
import base64
import json
import mimetypes
import re
import time
from urllib.parse import urlparse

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
from ..services.generation_handler import MODEL_CONFIG, GenerationHandler
from ..services.browser_captcha_extension import ExtensionCaptchaService
from ..services.idempotency_store import (
    IdempotencyConflictError,
    InvalidIdempotencyKeyError,
    build_generation_fingerprint,
    build_upsample_fingerprint,
    extract_request_id_from_headers,
    resolve_idempotency_store,
)

router = APIRouter()

MARKDOWN_IMAGE_RE = re.compile(r"!\[.*?\]\((.*?)\)")
HTML_VIDEO_RE = re.compile(r"<video[^>]+src=['\"](.*?)['\"]", re.IGNORECASE)
IMAGE_UUID_RE = re.compile(r"/image/([0-9a-fA-F-]{36})(?:[/?]|$)")
DATA_URL_RE = re.compile(r"^data:(?P<mime>[^;]+);base64,(?P<data>.+)$", re.DOTALL)
_BACKGROUND_STREAM_TASKS: set[asyncio.Task[Any]] = set()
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
    429: "RESOURCE_EXHAUSTED",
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
        sum(1 for cfg in MODEL_CONFIG.values() if cfg.get("listed", True)),
    )
    if _MODEL_CATALOG_CACHE.get("signature") == signature:
        return _MODEL_CATALOG_CACHE

    openai_catalog: List[Dict[str, str]] = []
    gemini_catalog: Dict[str, str] = {}
    for model_id, model_config in MODEL_CONFIG.items():
        if not model_config.get("listed", True):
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
    return {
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
        raise HTTPException(status_code=400, detail=f"Failed to load image from {uri}")

    raise HTTPException(status_code=400, detail=f"Unsupported image URI: {uri}")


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


async def _normalize_openai_request(
    request: ChatCompletionRequest,
) -> NormalizedGenerationRequest:
    extras = extract_generation_extras(request)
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
        )

    if request.contents:
        gemini_request = GeminiGenerateContentRequest(
            contents=_coerce_gemini_contents(request.contents),
            generationConfig=request.generationConfig,
        )
        normalized = await _normalize_gemini_request(request.model, gemini_request)
        normalized.messages = request.messages
        return normalized

    raise HTTPException(status_code=400, detail="Messages or contents cannot be empty")


async def _normalize_gemini_request(
    model: str,
    request: GeminiGenerateContentRequest,
) -> NormalizedGenerationRequest:
    prompt, images = await _extract_prompt_and_images_from_gemini_contents(
        request.contents
    )
    video_media_id = _extract_gemini_video_media_id(request, request.contents)
    resolved_model = _resolve_request_model(model, request, images=images)
    extras = extract_generation_extras(request)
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
    )


def _allow_empty_prompt(normalized: NormalizedGenerationRequest) -> bool:
    if normalized.model in {"gemini-flow-segments", "gemini-flow-layers"}:
        return True
    if normalized.segment_edits and normalized.images:
        return True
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
) -> str:
    handler = _ensure_generation_handler()
    result = None
    extra_kwargs: Dict[str, Any] = {}
    if thinking_level is not None:
        extra_kwargs["thinking_level"] = thinking_level
    if segment_edits is not None:
        extra_kwargs["segment_edits"] = segment_edits
    if aspect_ratio_override is not None:
        extra_kwargs["aspect_ratio_override"] = aspect_ratio_override

    async for chunk in handler.handle_generation(
        model=model,
        prompt=prompt,
        images=images if images else None,
        stream=False,
        base_url_override=base_url_override,
        video_media_id=video_media_id,
        **extra_kwargs,
    ):
        result = chunk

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


async def _build_gemini_success_payload(
    payload: Dict[str, Any],
    response_model: str,
) -> Dict[str, Any]:
    output = _extract_openai_message_content(payload)
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": await _build_gemini_parts_from_output(output),
                },
                "finishReason": "STOP",
                "index": 0,
            }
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
    choices = payload.get("choices", [])
    if not choices:
        return None

    choice = choices[0]
    delta = choice.get("delta", {})
    text = delta.get("reasoning_content") or delta.get("content") or ""
    finish_reason = _normalize_finish_reason(choice.get("finish_reason"))

    candidate: Dict[str, Any] = {"index": choice.get("index", 0)}
    if text:
        candidate["content"] = {
            "role": "model",
            "parts": await _build_gemini_parts_from_output(text),
        }
    if finish_reason:
        candidate["finishReason"] = finish_reason

    if len(candidate) == 1:
        return None

    chunk = {
        "candidates": [candidate],
        "modelVersion": response_model,
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _iterate_openai_stream(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
):
    handler = _ensure_generation_handler()
    extra_kwargs: Dict[str, Any] = {}
    if normalized.thinking_level is not None:
        extra_kwargs["thinking_level"] = normalized.thinking_level
    if normalized.segment_edits is not None:
        extra_kwargs["segment_edits"] = normalized.segment_edits
    if normalized.aspect_ratio_override is not None:
        extra_kwargs["aspect_ratio_override"] = normalized.aspect_ratio_override

    async for chunk in handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=True,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        **extra_kwargs,
    ):
        if chunk.startswith("data: "):
            yield chunk
            continue

        payload = _parse_handler_result(chunk)
        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield "data: [DONE]\n\n"


def _build_replay_sse_chunk(request_id: str, model: str, content: str) -> str:
    chunk = {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _replay_idempotent_openai_stream(
    request_id: str,
    model: str,
    response_payload: Dict[str, Any],
):
    content = _extract_openai_message_content(response_payload)
    if content:
        yield _build_replay_sse_chunk(request_id, model, content)
    yield "data: [DONE]\n\n"


async def _wait_and_replay_openai_stream(
    store: Any,
    request_id: str,
    model: str,
    event: asyncio.Event,
):
    while not event.is_set():
        try:
            await asyncio.wait_for(event.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            yield ": keep-alive\n\n"

    rec = store.lookup(request_id)
    if rec and rec.get("status") == "completed" and isinstance(rec.get("response"), dict):
        async for chunk in _replay_idempotent_openai_stream(
            request_id, model, rec["response"]
        ):
            yield chunk
        return

    err_payload = {
        "error": {
            "message": "Concurrent stream did not complete",
            "status_code": 502,
        }
    }
    yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


async def _drive_idempotent_openai_stream(
    normalized: NormalizedGenerationRequest,
    request_base_url: Optional[str],
    request_id: str,
    fingerprint: str,
    store: Any,
    queue: asyncio.Queue[Optional[str]],
) -> None:
    content_parts: List[str] = []
    error_payload: Optional[Dict[str, Any]] = None
    try:
        async for chunk in _iterate_openai_stream(normalized, request_base_url):
            if chunk.startswith("data: "):
                raw_data = chunk[6:].strip()
                if raw_data and raw_data != "[DONE]":
                    try:
                        parsed = json.loads(raw_data)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict):
                        if "error" in parsed:
                            error_payload = parsed
                        else:
                            for choice in parsed.get("choices") or []:
                                if not isinstance(choice, dict):
                                    continue
                                delta = choice.get("delta") or {}
                                msg = choice.get("message") or {}
                                piece = delta.get("content")
                                if piece is None:
                                    piece = msg.get("content")
                                if isinstance(piece, str) and piece:
                                    content_parts.append(piece)
            try:
                queue.put_nowait(chunk)
            except Exception:
                pass
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        error_payload = {
            "error": {
                "message": err_msg,
                "status_code": 500,
            }
        }
        try:
            queue.put_nowait(f"data: {json.dumps(error_payload, ensure_ascii=False)}\n\n")
            queue.put_nowait("data: [DONE]\n\n")
        except Exception:
            pass
    finally:
        final_content = "".join(content_parts).strip()
        if error_payload is None and final_content:
            store.finish_stream(
                request_id=request_id,
                endpoint="/v1/chat/completions",
                fingerprint=fingerprint,
                status_code=200,
                response={
                    "id": f"chatcmpl-{request_id}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": normalized.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": final_content,
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        else:
            err_status = _get_error_status_code(error_payload or {})
            if err_status == 200:
                err_status = 502
            store.finish_stream(
                request_id=request_id,
                endpoint="/v1/chat/completions",
                fingerprint=fingerprint,
                status_code=err_status,
                response=error_payload
                or {
                    "error": {
                        "message": "Stream ended without media output",
                        "status_code": 502,
                    }
                },
            )
        try:
            queue.put_nowait(None)
        except Exception:
            pass


async def _consume_stream_queue(queue: asyncio.Queue[Optional[str]]):
    while True:
        item = await queue.get()
        if item is None:
            break
        yield item


async def _iterate_gemini_stream(
    normalized: NormalizedGenerationRequest,
    response_model: str,
    base_url_override: Optional[str] = None,
):
    handler = _ensure_generation_handler()
    extra_kwargs: Dict[str, Any] = {}
    if normalized.thinking_level is not None:
        extra_kwargs["thinking_level"] = normalized.thinking_level
    if normalized.segment_edits is not None:
        extra_kwargs["segment_edits"] = normalized.segment_edits
    if normalized.aspect_ratio_override is not None:
        extra_kwargs["aspect_ratio_override"] = normalized.aspect_ratio_override

    async for chunk in handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=True,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        **extra_kwargs,
    ):
        if chunk.startswith("data: "):
            payload_text = chunk[6:].strip()
            if payload_text == "[DONE]":
                continue
            payload = _parse_handler_result(payload_text)
            if "error" in payload:
                yield (
                    f"data: {json.dumps(_build_gemini_error_payload(_get_error_status_code(payload), payload['error'].get('message', 'Generation failed')), ensure_ascii=False)}\n\n"
                )
                return

            event = await _convert_openai_stream_chunk_to_gemini_event(
                payload,
                response_model,
            )
            if event:
                yield event
            continue

        payload = _parse_handler_result(chunk)
        if "error" in payload:
            yield (
                f"data: {json.dumps(_build_gemini_error_payload(_get_error_status_code(payload), payload['error'].get('message', 'Generation failed')), ensure_ascii=False)}\n\n"
            )
            return

        event = await _convert_openai_stream_chunk_to_gemini_event(
            payload,
            response_model,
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
        normalized = await _normalize_openai_request(request)
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)
        try:
            client_request_id = extract_request_id_from_headers(raw_request.headers)
        except InvalidIdempotencyKeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if request.stream:
            stream_headers = {
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            }
            if client_request_id:
                store = resolve_idempotency_store(_ensure_generation_handler())
                fingerprint = build_generation_fingerprint(
                    endpoint="/v1/chat/completions",
                    model=normalized.model,
                    prompt=normalized.prompt,
                    images=normalized.images,
                    video_media_id=normalized.video_media_id,
                    thinking_level=normalized.thinking_level,
                    segment_edits=normalized.segment_edits,
                    aspect_ratio_override=normalized.aspect_ratio_override,
                )
                try:
                    mode, cached_resp, stream_evt = await store.prepare_stream(
                        request_id=client_request_id,
                        endpoint="/v1/chat/completions",
                        fingerprint=fingerprint,
                    )
                except IdempotencyConflictError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc

                stream_headers["X-Flow-Request-ID"] = client_request_id
                if mode == "replay" and isinstance(cached_resp, dict):
                    stream_headers["X-Idempotent-Replayed"] = "true"
                    return StreamingResponse(
                        _replay_idempotent_openai_stream(
                            client_request_id, normalized.model, cached_resp
                        ),
                        media_type="text/event-stream",
                        headers=stream_headers,
                    )
                if mode == "wait" and stream_evt is not None:
                    stream_headers["X-Idempotent-Replayed"] = "true"
                    return StreamingResponse(
                        _wait_and_replay_openai_stream(
                            store, client_request_id, normalized.model, stream_evt
                        ),
                        media_type="text/event-stream",
                        headers=stream_headers,
                    )

                queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
                task = asyncio.create_task(
                    _drive_idempotent_openai_stream(
                        normalized,
                        request_base_url,
                        client_request_id,
                        fingerprint,
                        store,
                        queue,
                    )
                )
                _BACKGROUND_STREAM_TASKS.add(task)
                task.add_done_callback(_BACKGROUND_STREAM_TASKS.discard)
                return StreamingResponse(
                    _consume_stream_queue(queue),
                    media_type="text/event-stream",
                    headers=stream_headers,
                )

            return StreamingResponse(
                _iterate_openai_stream(normalized, request_base_url),
                media_type="text/event-stream",
                headers=stream_headers,
            )

        async def _compute_openai_completion():
            res_payload = _parse_handler_result(
                await _collect_non_stream_result(
                    normalized.model,
                    normalized.prompt,
                    normalized.images,
                    base_url_override=request_base_url,
                    video_media_id=normalized.video_media_id,
                    thinking_level=normalized.thinking_level,
                    segment_edits=normalized.segment_edits,
                    aspect_ratio_override=normalized.aspect_ratio_override,
                )
            )
            return _get_error_status_code(res_payload), res_payload

        if client_request_id:
            store = resolve_idempotency_store(_ensure_generation_handler())
            fingerprint = build_generation_fingerprint(
                endpoint="/v1/chat/completions",
                model=normalized.model,
                prompt=normalized.prompt,
                images=normalized.images,
                video_media_id=normalized.video_media_id,
                thinking_level=normalized.thinking_level,
                segment_edits=normalized.segment_edits,
                aspect_ratio_override=normalized.aspect_ratio_override,
            )
            try:
                status_code, payload, replayed = await store.execute(
                    request_id=client_request_id,
                    endpoint="/v1/chat/completions",
                    fingerprint=fingerprint,
                    compute=_compute_openai_completion,
                )
            except IdempotencyConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            resp_headers = {"X-Flow-Request-ID": client_request_id}
            if replayed:
                resp_headers["X-Idempotent-Replayed"] = "true"
            return JSONResponse(content=payload, status_code=status_code, headers=resp_headers)

        _, payload = await _compute_openai_completion()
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
        normalized = await _normalize_gemini_request(model, request)
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)
        try:
            client_request_id = extract_request_id_from_headers(raw_request.headers)
        except InvalidIdempotencyKeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def _compute_gemini_content():
            raw_payload = _enrich_payload_with_direct_url(
                _parse_handler_result(
                    await _collect_non_stream_result(
                        normalized.model,
                        normalized.prompt,
                        normalized.images,
                        base_url_override=request_base_url,
                        video_media_id=normalized.video_media_id,
                        thinking_level=normalized.thinking_level,
                        segment_edits=normalized.segment_edits,
                        aspect_ratio_override=normalized.aspect_ratio_override,
                    )
                )
            )
            if "error" in raw_payload:
                err_status = _get_error_status_code(raw_payload)
                err_msg = raw_payload.get("error", {}).get("message", "Generation failed")
                return err_status, _build_gemini_error_payload(err_status, err_msg)
            return 200, await _build_gemini_success_payload(raw_payload, normalized.model)

        if client_request_id:
            store = resolve_idempotency_store(_ensure_generation_handler())
            fingerprint = build_generation_fingerprint(
                endpoint="gemini:generateContent",
                model=normalized.model,
                prompt=normalized.prompt,
                images=normalized.images,
                video_media_id=normalized.video_media_id,
                thinking_level=normalized.thinking_level,
                segment_edits=normalized.segment_edits,
                aspect_ratio_override=normalized.aspect_ratio_override,
            )
            try:
                status_code, body, replayed = await store.execute(
                    request_id=client_request_id,
                    endpoint="gemini:generateContent",
                    fingerprint=fingerprint,
                    compute=_compute_gemini_content,
                )
            except IdempotencyConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            resp_headers = {"X-Flow-Request-ID": client_request_id}
            if replayed:
                resp_headers["X-Idempotent-Replayed"] = "true"
            return JSONResponse(status_code=status_code, content=body, headers=resp_headers)

        status_code, body = await _compute_gemini_content()
        return JSONResponse(status_code=status_code, content=body)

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
        normalized = await _normalize_gemini_request(model, request)
        if not normalized.prompt and not _allow_empty_prompt(normalized):
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        return StreamingResponse(
            _iterate_gemini_stream(normalized, normalized.model, request_base_url),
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


class FlowSvgGenerateRequest(BaseModel):
    prompt: str
    aspectRatio: Optional[str] = None
    mediaId: Optional[str] = None
    image: Optional[str] = None
    referenceMediaIds: Optional[List[str]] = None


class FlowUpsampleRequest(BaseModel):
    request_id: Optional[str] = None
    mediaId: Optional[str] = None
    image: Optional[str] = None
    resolution: str = "2k"
    aspectRatio: Optional[str] = None


def _parse_upsample_resolution(resolution: Optional[str]) -> tuple[str, str, str]:
    res_lower = str(resolution or "2k").strip().lower()
    if res_lower in ("8k", "e", "upsample_image_resolution_e"):
        return "UPSAMPLE_IMAGE_RESOLUTION_E", "gemini-3.1-flash-image-landscape-8k", "8K"
    if res_lower in ("4k", "upsample_image_resolution_4k"):
        return "UPSAMPLE_IMAGE_RESOLUTION_4K", "gemini-3.1-flash-image-landscape-4k", "4K"
    if res_lower in ("2k", "upsample_image_resolution_2k"):
        return "UPSAMPLE_IMAGE_RESOLUTION_2K", "gemini-3.1-flash-image-landscape-2k", "2K"
    raise HTTPException(status_code=400, detail="Provide resolution 2K, 4K, or 8K")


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
    aspect_ratio: Optional[str] = None,
    require_media: bool = False,
):
    handler = _ensure_generation_handler()
    token = await handler.load_balancer.select_token(
        for_image_generation=True,
        model=model_for_tier,
        reserve=False,
        enforce_concurrency_filter=False,
        track_pending=False,
    )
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

    project_id = await handler.token_manager.ensure_project_exists(token.id)
    resolved_media_id = (media_id or "").strip() or None
    if not resolved_media_id and image:
        image_bytes = await _load_flow_tool_image_bytes(image)
        upload_aspect = _normalize_tool_aspect_ratio(aspect_ratio) or "IMAGE_ASPECT_RATIO_LANDSCAPE"
        resolved_media_id = await handler.flow_client.upload_image(
            token.at,
            image_bytes,
            upload_aspect,
            project_id=project_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
    if require_media and not resolved_media_id:
        raise HTTPException(
            status_code=400, detail="Either mediaId or image must be provided"
        )
    return handler, token, project_id, resolved_media_id


@router.post("/v1/flow/images/segments")
async def flow_segment_image(
    request: FlowMediaToolRequest,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Run Flow CsdYNb object segmentation on an uploaded or existing mediaId."""
    handler, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
        model_for_tier="gemini-flow-segments",
        media_id=request.mediaId,
        image=request.image,
        aspect_ratio=request.aspectRatio,
        require_media=True,
    )
    result = await handler.flow_client.segment_image(
        token.at,
        project_id,
        resolved_media_id,
        token_id=token.id,
        google_cookies=getattr(token, "google_cookies", None),
    )
    return {"mediaId": resolved_media_id, **result}


@router.post("/v1/flow/images/decompose-layers")
async def flow_decompose_image_layers(
    request: FlowMediaToolRequest,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Run Flow b7qELb decompose-image-layers on an uploaded or existing mediaId."""
    handler, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
        model_for_tier="gemini-flow-layers",
        media_id=request.mediaId,
        image=request.image,
        aspect_ratio=request.aspectRatio,
        require_media=True,
    )
    result = await handler.flow_client.decompose_image_layers(
        token.at,
        project_id,
        resolved_media_id,
        prompt=request.prompt,
        token_id=token.id,
        google_cookies=getattr(token, "google_cookies", None),
    )
    return {"mediaId": resolved_media_id, **result}


@router.post("/v1/flow/images/svg")
async def flow_generate_svg(
    request: FlowSvgGenerateRequest,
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
    return await handler.flow_client.generate_svg_layers(
        token.at,
        project_id,
        request.prompt,
        aspect_ratio=_normalize_tool_aspect_ratio(request.aspectRatio),
        source_media_id=source_media_id,
        reference_media_ids=request.referenceMediaIds,
        token_id=token.id,
        google_cookies=getattr(token, "google_cookies", None),
    )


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
    return await handler.flow_client.get_svg_layers(
        token.at,
        project_id,
        media_id,
        token_id=token.id,
        google_cookies=getattr(token, "google_cookies", None),
    )


@router.get("/v1/generations/{request_id}")
async def retrieve_generation(
    request_id: str,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Retrieve a previously recorded idempotent generation or upsample response."""
    store = resolve_idempotency_store(_ensure_generation_handler())
    try:
        record = store.lookup(request_id)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="Generation request not found")
    status_code = 202 if record.get("status") == "processing" else 200
    return JSONResponse(
        status_code=status_code,
        content=record,
        headers={"X-Flow-Request-ID": request_id},
    )


@router.post("/v1/flow/images/upsample")
async def flow_upsample_image(
    request: FlowUpsampleRequest,
    raw_request: Request,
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

    try:
        client_request_id = extract_request_id_from_headers(raw_request.headers)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    preloaded_image_bytes: Optional[bytes] = None
    if not (request.mediaId or "").strip() and request.image:
        preloaded_image_bytes = await _load_flow_tool_image_bytes(request.image)

    async def _compute_upsample():
        handler, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
            model_for_tier=tier_model,
            media_id=request.mediaId,
            image=request.image,
            aspect_ratio=request.aspectRatio,
            require_media=True,
        )
        upscaled = await handler.flow_client.upsample_image(
            token.at,
            project_id,
            resolved_media_id,
            target_resolution=target_res,
            user_paygate_tier=getattr(token, "user_paygate_tier", None) or "PAYGATE_TIER_NOT_PAID",
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        return 200, {
            "mediaId": resolved_media_id,
            "resolution": target_res,
            "result": upscaled,
        }

    if client_request_id:
        store = resolve_idempotency_store(_ensure_generation_handler())
        fingerprint = build_upsample_fingerprint(
            endpoint="/v1/flow/images/upsample",
            media_id=request.mediaId,
            image_bytes=preloaded_image_bytes,
            resolution=target_res,
            aspect_ratio=request.aspectRatio,
        )
        try:
            status_code, body, replayed = await store.execute(
                request_id=client_request_id,
                endpoint="/v1/flow/images/upsample",
                fingerprint=fingerprint,
                compute=_compute_upsample,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        resp_headers = {"X-Flow-Request-ID": client_request_id}
        if replayed:
            resp_headers["X-Idempotent-Replayed"] = "true"
        return JSONResponse(status_code=status_code, content=body, headers=resp_headers)

    _, body = await _compute_upsample()
    return body


@router.post("/v1/images/upsample")
async def upsample_existing_or_provided_image(
    request: FlowUpsampleRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """OpenAI-style image upsample supporting prior `request_id`, `mediaId`, or `image` (2K/4K/8K)."""
    target_res, tier_model, res_label = _parse_upsample_resolution(request.resolution)
    try:
        client_request_id = extract_request_id_from_headers(raw_request.headers)
    except InvalidIdempotencyKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    handler = _ensure_generation_handler()
    store = resolve_idempotency_store(handler)
    eff_media_id = (request.mediaId or "").strip() or None
    eff_image = (request.image or "").strip() or None

    if request.request_id and not eff_media_id and not eff_image:
        try:
            src_record = store.lookup(request.request_id)
        except InvalidIdempotencyKeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not src_record or src_record.get("status") != "completed":
            raise HTTPException(status_code=404, detail="Completed source generation not found")
        src_payload = src_record.get("response") if isinstance(src_record.get("response"), dict) else src_record
        src_url = _extract_url_from_openai_payload(src_payload or {})
        if not src_url:
            raise HTTPException(status_code=400, detail="Source must contain a completed image URL or data URI")
        media_match = IMAGE_UUID_RE.search(src_url)
        if media_match:
            eff_media_id = media_match.group(1)
        else:
            eff_image = src_url

    if not eff_media_id and not eff_image:
        raise HTTPException(status_code=400, detail="Provide request_id, mediaId, or image")

    preloaded_image_bytes: Optional[bytes] = None
    if not eff_media_id and eff_image:
        preloaded_image_bytes = await _load_flow_tool_image_bytes(eff_image)

    request_base_url = (_get_request_base_url(raw_request) or "").rstrip("/")

    async def _compute_openai_upsample():
        h, token, project_id, resolved_media_id = await _prepare_flow_image_tool_context(
            model_for_tier=tier_model,
            media_id=eff_media_id,
            image=eff_image,
            aspect_ratio=request.aspectRatio,
            require_media=True,
        )
        upscaled = await h.flow_client.upsample_image(
            token.at,
            project_id,
            resolved_media_id,
            target_resolution=target_res,
            user_paygate_tier=getattr(token, "user_paygate_tier", None) or "PAYGATE_TIER_NOT_PAID",
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        if not upscaled:
            raise HTTPException(status_code=502, detail="Upsample returned no image")

        raw_upscaled = str(upscaled)
        if raw_upscaled.startswith("https://") or raw_upscaled.startswith("http://") or raw_upscaled.startswith("data:"):
            final_url = raw_upscaled
        else:
            file_cache = getattr(h, "file_cache", None)
            if file_cache is not None and hasattr(file_cache, "cache_base64_image"):
                cached_name = await file_cache.cache_base64_image(raw_upscaled, res_label)
                base_url = h._get_base_url({"base_url": request_base_url}) if hasattr(h, "_get_base_url") else request_base_url
                final_url = f"{base_url.rstrip('/')}/tmp/{cached_name}"
            else:
                final_url = f"data:image/jpeg;base64,{raw_upscaled}"

        out_req_id = client_request_id or request.request_id or ""
        return 200, {
            "request_id": out_req_id,
            "source_request_id": request.request_id,
            "mediaId": resolved_media_id,
            "resolution": res_label,
            "url": final_url,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"![Generated Image]({final_url})",
                    },
                    "finish_reason": "stop",
                }
            ],
        }

    if client_request_id:
        fingerprint = build_upsample_fingerprint(
            endpoint="/v1/images/upsample",
            media_id=eff_media_id,
            image_bytes=preloaded_image_bytes,
            resolution=target_res,
            aspect_ratio=request.aspectRatio,
        )
        try:
            status_code, body, replayed = await store.execute(
                request_id=client_request_id,
                endpoint="/v1/images/upsample",
                fingerprint=fingerprint,
                compute=_compute_openai_upsample,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        resp_headers = {"X-Flow-Request-ID": client_request_id}
        if replayed:
            resp_headers["X-Idempotent-Replayed"] = "true"
        return JSONResponse(status_code=status_code, content=body, headers=resp_headers)

    _, body = await _compute_openai_upsample()
    return body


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
