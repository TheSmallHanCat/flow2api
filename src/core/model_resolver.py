"""Model name resolver - converts simplified model names + generationConfig params to internal MODEL_CONFIG keys.

When upstream services (e.g. New API) send requests with a generic model name
along with generationConfig containing aspectRatio / imageSize, this module
resolves them to the specific internal model name used by flow2api.

Example:
    model = "gemini-3.0-pro-image"
    generationConfig.imageConfig.aspectRatio = "16:9"
    generationConfig.imageConfig.imageSize = "2k"
    → resolved to "gemini-3.0-pro-image-landscape-2k"
"""

import re
from io import BytesIO
from typing import Optional, Dict, Any, Tuple
from ..core.logger import debug_logger

# ──────────────────────────────────────────────
# 简化模型名 → 基础模型名前缀 的映射
# ──────────────────────────────────────────────
IMAGE_BASE_MODELS = {
    # Gemini 3.0 Pro (GEM_PIX_2)
    "gemini-3.0-pro-image": "gemini-3.0-pro-image",
    "nano-banana-pro": "gemini-3.0-pro-image",
    # Nano Banana 2.1, with the existing Gemini 3.1 alias retained.
    "gemini-3.1-flash-image": "gemini-3.1-flash-image",
    "nano-banana-2.1": "gemini-3.1-flash-image",
    "nano-banana-3": "gemini-3.1-flash-image-thinking-medium",
    "gemini-3.1-flash-lite-image": "gemini-3.1-flash-lite-image",
    "nano-banana-2-lite": "gemini-3.1-flash-lite-image",
    # Thinking variants (BELUGA_THINKING_MED + thinking_level enum)
    "gemini-3.1-flash-image-thinking-low": "gemini-3.1-flash-image-thinking-low",
    "gemini-3.1-flash-image-thinking-medium": "gemini-3.1-flash-image-thinking-medium",
    "gemini-3.1-flash-image-thinking-high": "gemini-3.1-flash-image-thinking-high",
}

ALL_IMAGE_ASPECTS = [
    "landscape",
    "portrait",
    "square",
    "four-three",
    "three-four",
    "two-three",
    "three-two",
    "four-five",
    "five-four",
    "ultrawide",
    "one-four",
    "four-one",
    "one-eight",
    "eight-one",
]

# ──────────────────────────────────────────────
# aspectRatio 转换映射
# 支持 Gemini 原生格式 ("16:9") 和内部格式 ("landscape")
# ──────────────────────────────────────────────
ASPECT_RATIO_MAP = {
    # Gemini 标准 ratio 格式 (全部 14 种)
    "16:9": "landscape",
    "9:16": "portrait",
    "1:1": "square",
    "4:3": "four-three",
    "3:4": "three-four",
    "2:3": "two-three",
    "3:2": "three-two",
    "4:5": "four-five",
    "5:4": "five-four",
    "21:9": "ultrawide",
    "1:4": "one-four",
    "4:1": "four-one",
    "1:8": "one-eight",
    "8:1": "eight-one",
    # 英文名直接映射
    "landscape": "landscape",
    "portrait": "portrait",
    "square": "square",
    "four-three": "four-three",
    "three-four": "three-four",
    "two-three": "two-three",
    "three-two": "three-two",
    "four-five": "four-five",
    "five-four": "five-four",
    "ultrawide": "ultrawide",
    "one-four": "one-four",
    "four-one": "four-one",
    "one-eight": "one-eight",
    "eight-one": "eight-one",
    "four_three": "four-three",
    "three_four": "three-four",
    "two_three": "two-three",
    "three_two": "three-two",
    "four_five": "four-five",
    "five_four": "five-four",
    "one_four": "one-four",
    "four_one": "four-one",
    "one_eight": "one-eight",
    "eight_one": "eight-one",
    # 大写形式
    "LANDSCAPE": "landscape",
    "PORTRAIT": "portrait",
    "SQUARE": "square",
    "ULTRAWIDE": "ultrawide",
    # Flow 枚举全称
    "IMAGE_ASPECT_RATIO_SQUARE": "square",
    "IMAGE_ASPECT_RATIO_PORTRAIT": "portrait",
    "IMAGE_ASPECT_RATIO_LANDSCAPE": "landscape",
    "IMAGE_ASPECT_RATIO_16_9": "landscape",
    "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR": "three-four",
    "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE": "four-three",
    "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE": "two-three",
    "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO": "three-two",
    "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE": "four-five",
    "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR": "five-four",
    "IMAGE_ASPECT_RATIO_ULTRAWIDE": "ultrawide",
    "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR": "one-four",
    "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE": "four-one",
    "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT": "one-eight",
    "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE": "eight-one",
}

# 每个基础模型支持的 aspectRatio 列表
# 如果请求的 ratio 不在支持列表中，降级到默认值
MODEL_SUPPORTED_ASPECTS = {
    "gemini-3.0-pro-image": list(ALL_IMAGE_ASPECTS),
    "gemini-3.1-flash-image": list(ALL_IMAGE_ASPECTS),
    "gemini-3.1-flash-lite-image": list(ALL_IMAGE_ASPECTS),
    "gemini-3.1-flash-image-thinking-low": list(ALL_IMAGE_ASPECTS),
    "gemini-3.1-flash-image-thinking-medium": list(ALL_IMAGE_ASPECTS),
    "gemini-3.1-flash-image-thinking-high": list(ALL_IMAGE_ASPECTS),
}

# 每个基础模型支持的 imageSize（分辨率）列表
MODEL_SUPPORTED_SIZES = {
    "gemini-3.0-pro-image": ["2k", "4k", "8k"],
    "gemini-3.1-flash-image": ["2k", "4k", "8k"],
    "gemini-3.1-flash-lite-image": ["2k", "4k", "8k"],
    "gemini-3.1-flash-image-thinking-low": ["2k", "4k", "8k"],
    "gemini-3.1-flash-image-thinking-medium": ["2k", "4k", "8k"],
    "gemini-3.1-flash-image-thinking-high": ["2k", "4k", "8k"],
}

# imageSize 归一化映射
IMAGE_SIZE_MAP = {
    "1k": "1k",
    "1K": "1k",
    "2k": "2k",
    "2K": "2k",
    "4k": "4k",
    "4K": "4k",
    "8k": "8k",
    "8K": "8k",
    "1080p": "1080p",
    "1080P": "1080p",
    "360p": "360p",
    "360P": "360p",
    "": "",
}

# 默认 aspectRatio
DEFAULT_ASPECT = "landscape"

OPENAI_IMAGE_SIZE_RE = re.compile(r"^(?P<w>\d{2,5})\s*[xX]\s*(?P<h>\d{2,5})$")

# OpenAI 常见 quality → imageSize 映射
# - 这里的 imageSize 是 flow2api 的“放大档位”，并不等价于 OpenAI 的像素尺寸；
#   但可用作“画质/清晰度”的近似映射。
OPENAI_QUALITY_MAP = {
    "low": None,
    "standard": None,
    "medium": "2k",
    "high": "4k",
    "hd": "4k",
    "ultra": "4k",
}

# 用于把 OpenAI size（如 1024x1792）映射到最接近的 flow2api aspect 选项
ASPECT_RATIO_FLOAT_MAP = {
    "landscape": 16 / 9,
    "portrait": 9 / 16,
    "square": 1.0,
    "four-three": 4 / 3,
    "three-four": 3 / 4,
    "two-three": 2 / 3,
    "three-two": 3 / 2,
    "four-five": 4 / 5,
    "five-four": 5 / 4,
    "ultrawide": 21 / 9,
    "one-four": 1 / 4,
    "four-one": 4.0,
    "one-eight": 1 / 8,
    "eight-one": 8.0,
}


def _aspect_from_dimensions(
    width: int, height: int, *, video_mode: bool = False
) -> Optional[str]:
    if width <= 0 or height <= 0:
        return None

    ratio = width / height
    inferred = min(
        ASPECT_RATIO_FLOAT_MAP.items(),
        key=lambda item: abs(ratio - item[1]),
    )[0]

    if video_mode and inferred not in {"landscape", "portrait"}:
        return "portrait" if height > width else "landscape"
    return inferred


def _infer_aspect_ratio_from_images(
    images: Any,
    *,
    video_mode: bool = False,
) -> Optional[str]:
    if not isinstance(images, (list, tuple)):
        return None

    source_bytes = next(
        (
            bytes(item)
            for item in images
            if isinstance(item, (bytes, bytearray)) and item
        ),
        None,
    )
    if not source_bytes:
        return None

    try:
        from PIL import Image, ImageOps

        with Image.open(BytesIO(source_bytes)) as image:
            normalized = ImageOps.exif_transpose(image)
            width, height = normalized.size
    except Exception as exc:
        debug_logger.log_warning(
            f"[MODEL_RESOLVER] 参考图尺寸解析失败，跳过自动比例跟随: {exc}"
        )
        return None

    inferred = _aspect_from_dimensions(width, height, video_mode=video_mode)
    if inferred:
        debug_logger.log_info(
            f"[MODEL_RESOLVER] 未显式指定 aspectRatio，已按参考图尺寸自动推断: {width}x{height} -> {inferred}"
        )
    return inferred


# ──────────────────────────────────────────────
# 视频模型简化名映射
# ──────────────────────────────────────────────
VIDEO_BASE_MODELS = {
    # T2V models
    "veo_3_1_t2v_fast": {
        "landscape": "veo_3_1_t2v_fast_landscape",
        "portrait": "veo_3_1_t2v_fast_portrait",
    },
    "veo_3_1_t2v_fast_4s": {
        "landscape": "veo_3_1_t2v_fast_4s",
        "portrait": "veo_3_1_t2v_fast_portrait_4s",
    },
    "veo_3_1_t2v_fast_6s": {
        "landscape": "veo_3_1_t2v_fast_6s",
        "portrait": "veo_3_1_t2v_fast_portrait_6s",
    },
    "veo_3_1_t2v_fast_8s": {
        "landscape": "veo_3_1_t2v_fast_8s",
        "portrait": "veo_3_1_t2v_fast_portrait_8s",
    },
    "veo_3_1_t2v_fast_ultra": {
        "landscape": "veo_3_1_t2v_fast_ultra",
        "portrait": "veo_3_1_t2v_fast_portrait_ultra",
    },
    "veo_3_1_t2v_fast_ultra_relaxed": {
        "landscape": "veo_3_1_t2v_fast_ultra_relaxed",
        "portrait": "veo_3_1_t2v_fast_portrait_ultra_relaxed",
    },
    "veo_3_1_t2v": {
        "landscape": "veo_3_1_t2v_landscape",
        "portrait": "veo_3_1_t2v_portrait",
    },
    "veo_3_1_t2v_4s": {
        "landscape": "veo_3_1_t2v_4s",
        "portrait": "veo_3_1_t2v_portrait_4s",
    },
    "veo_3_1_t2v_6s": {
        "landscape": "veo_3_1_t2v_6s",
        "portrait": "veo_3_1_t2v_portrait_6s",
    },
    "veo_3_1_t2v_8s": {
        "landscape": "veo_3_1_t2v_8s",
        "portrait": "veo_3_1_t2v_portrait_8s",
    },
    "veo_3_1_t2v_4s_4k": {
        "landscape": "veo_3_1_t2v_4s_4k",
        "portrait": "veo_3_1_t2v_portrait_4s_4k",
    },
    "veo_3_1_t2v_4s_1080p": {
        "landscape": "veo_3_1_t2v_4s_1080p",
        "portrait": "veo_3_1_t2v_portrait_4s_1080p",
    },
    "veo_3_1_t2v_6s_4k": {
        "landscape": "veo_3_1_t2v_6s_4k",
        "portrait": "veo_3_1_t2v_portrait_6s_4k",
    },
    "veo_3_1_t2v_6s_1080p": {
        "landscape": "veo_3_1_t2v_6s_1080p",
        "portrait": "veo_3_1_t2v_portrait_6s_1080p",
    },
    "veo_3_1_t2v_8s_4k": {
        "landscape": "veo_3_1_t2v_8s_4k",
        "portrait": "veo_3_1_t2v_portrait_8s_4k",
    },
    "veo_3_1_t2v_8s_1080p": {
        "landscape": "veo_3_1_t2v_8s_1080p",
        "portrait": "veo_3_1_t2v_portrait_8s_1080p",
    },
    "veo_3_1_t2v_4k": {
        "landscape": "veo_3_1_t2v_4k",
        "portrait": "veo_3_1_t2v_portrait_4k",
    },
    "veo_3_1_t2v_1080p": {
        "landscape": "veo_3_1_t2v_1080p",
        "portrait": "veo_3_1_t2v_portrait_1080p",
    },
    "veo_3_1_t2v_lite": {
        "landscape": "veo_3_1_t2v_lite_landscape",
        "portrait": "veo_3_1_t2v_lite_portrait",
    },
    "veo_3_1_t2v_lite_4s": {
        "landscape": "veo_3_1_t2v_lite_4s_landscape",
        "portrait": "veo_3_1_t2v_lite_4s_portrait",
    },
    "veo_3_1_t2v_lite_6s": {
        "landscape": "veo_3_1_t2v_lite_6s_landscape",
        "portrait": "veo_3_1_t2v_lite_6s_portrait",
    },
    "veo_3_1_t2v_lite_8s": {
        "landscape": "veo_3_1_t2v_lite_8s_landscape",
        "portrait": "veo_3_1_t2v_lite_8s_portrait",
    },
    "omni": {
        "landscape": "omni",
        "portrait": "omni_portrait",
    },
    # I2V models
    "veo_3_1_i2v_s_fast_fl": {
        "landscape": "veo_3_1_i2v_s_fast_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_fl",
    },
    "veo_3_1_i2v_s_fast_4s_fl": {
        "landscape": "veo_3_1_i2v_s_fast_4s_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_4s_fl",
    },
    "veo_3_1_i2v_s_fast_6s_fl": {
        "landscape": "veo_3_1_i2v_s_fast_6s_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_6s_fl",
    },
    "veo_3_1_i2v_s_fast_8s_fl": {
        "landscape": "veo_3_1_i2v_s_fast_8s_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_8s_fl",
    },
    "veo_3_1_i2v_s_fast_ultra_fl": {
        "landscape": "veo_3_1_i2v_s_fast_ultra_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
    },
    "veo_3_1_i2v_s_fast_ultra_relaxed": {
        "landscape": "veo_3_1_i2v_s_fast_ultra_relaxed",
        "portrait": "veo_3_1_i2v_s_fast_portrait_ultra_relaxed",
    },
    "veo_3_1_i2v_s": {
        "landscape": "veo_3_1_i2v_s_landscape",
        "portrait": "veo_3_1_i2v_s_portrait",
    },
    "veo_3_1_i2v_s_4s": {
        "landscape": "veo_3_1_i2v_s_4s",
        "portrait": "veo_3_1_i2v_s_portrait_4s",
    },
    "veo_3_1_i2v_s_6s": {
        "landscape": "veo_3_1_i2v_s_6s",
        "portrait": "veo_3_1_i2v_s_portrait_6s",
    },
    "veo_3_1_i2v_s_8s": {
        "landscape": "veo_3_1_i2v_s_8s",
        "portrait": "veo_3_1_i2v_s_portrait_8s",
    },
    "veo_3_1_i2v_s_4s_4k": {
        "landscape": "veo_3_1_i2v_s_4s_4k",
        "portrait": "veo_3_1_i2v_s_portrait_4s_4k",
    },
    "veo_3_1_i2v_s_4s_1080p": {
        "landscape": "veo_3_1_i2v_s_4s_1080p",
        "portrait": "veo_3_1_i2v_s_portrait_4s_1080p",
    },
    "veo_3_1_i2v_s_6s_4k": {
        "landscape": "veo_3_1_i2v_s_6s_4k",
        "portrait": "veo_3_1_i2v_s_portrait_6s_4k",
    },
    "veo_3_1_i2v_s_6s_1080p": {
        "landscape": "veo_3_1_i2v_s_6s_1080p",
        "portrait": "veo_3_1_i2v_s_portrait_6s_1080p",
    },
    "veo_3_1_i2v_s_8s_4k": {
        "landscape": "veo_3_1_i2v_s_8s_4k",
        "portrait": "veo_3_1_i2v_s_portrait_8s_4k",
    },
    "veo_3_1_i2v_s_8s_1080p": {
        "landscape": "veo_3_1_i2v_s_8s_1080p",
        "portrait": "veo_3_1_i2v_s_portrait_8s_1080p",
    },
    "veo_3_1_i2v_s_4k": {
        "landscape": "veo_3_1_i2v_s_4k",
        "portrait": "veo_3_1_i2v_s_portrait_4k",
    },
    "veo_3_1_i2v_s_1080p": {
        "landscape": "veo_3_1_i2v_s_1080p",
        "portrait": "veo_3_1_i2v_s_portrait_1080p",
    },
    "veo_3_1_i2v_lite": {
        "landscape": "veo_3_1_i2v_lite_landscape",
        "portrait": "veo_3_1_i2v_lite_portrait",
    },
    "veo_3_1_i2v_lite_4s": {
        "landscape": "veo_3_1_i2v_lite_4s_landscape",
        "portrait": "veo_3_1_i2v_lite_4s_portrait",
    },
    "veo_3_1_i2v_lite_6s": {
        "landscape": "veo_3_1_i2v_lite_6s_landscape",
        "portrait": "veo_3_1_i2v_lite_6s_portrait",
    },
    "veo_3_1_i2v_lite_8s": {
        "landscape": "veo_3_1_i2v_lite_8s_landscape",
        "portrait": "veo_3_1_i2v_lite_8s_portrait",
    },
    "veo_3_1_interpolation_lite": {
        "landscape": "veo_3_1_interpolation_lite_landscape",
        "portrait": "veo_3_1_interpolation_lite_portrait",
    },
    "veo_3_1_interpolation_lite_4s": {
        "landscape": "veo_3_1_interpolation_lite_4s_landscape",
        "portrait": "veo_3_1_interpolation_lite_4s_portrait",
    },
    "veo_3_1_interpolation_lite_6s": {
        "landscape": "veo_3_1_interpolation_lite_6s_landscape",
        "portrait": "veo_3_1_interpolation_lite_6s_portrait",
    },
    "veo_3_1_interpolation_lite_8s": {
        "landscape": "veo_3_1_interpolation_lite_8s_landscape",
        "portrait": "veo_3_1_interpolation_lite_8s_portrait",
    },
    # R2V models
    "veo_3_1_r2v_fast": {
        "landscape": "veo_3_1_r2v_fast",
        "portrait": "veo_3_1_r2v_fast_portrait",
    },
    "veo_3_1_r2v_fast_8s": {
        "landscape": "veo_3_1_r2v_fast_8s",
        "portrait": "veo_3_1_r2v_fast_portrait_8s",
    },
    "veo_3_1_r2v_fast_ultra": {
        "landscape": "veo_3_1_r2v_fast_ultra",
        "portrait": "veo_3_1_r2v_fast_portrait_ultra",
    },
    "veo_3_1_r2v_fast_ultra_8s": {
        "landscape": "veo_3_1_r2v_fast_ultra_8s",
        "portrait": "veo_3_1_r2v_fast_portrait_ultra_8s",
    },
    "veo_3_1_r2v_fast_ultra_relaxed": {
        "landscape": "veo_3_1_r2v_fast_ultra_relaxed",
        "portrait": "veo_3_1_r2v_fast_portrait_ultra_relaxed",
    },
    "veo_3_1_r2v_fast_ultra_relaxed_8s": {
        "landscape": "veo_3_1_r2v_fast_ultra_relaxed_8s",
        "portrait": "veo_3_1_r2v_fast_portrait_ultra_relaxed_8s",
    },
    # Extend models (视频续写)
    "veo_3_1_extend": {
        "landscape": "veo_3_1_extend",
        "portrait": "veo_3_1_extend_portrait",
    },
}


def _read_value(obj: Any, *keys: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        for key in keys:
            if key in obj:
                return obj.get(key)
        return None

    for key in keys:
        if hasattr(obj, key):
            value = getattr(obj, key, None)
            if value is not None:
                return value

    extra = getattr(obj, "__pydantic_extra__", None) or {}
    for key in keys:
        if key in extra:
            return extra.get(key)
    return None


def _extract_generation_params(request) -> Tuple[Optional[str], Optional[str]]:
    """从请求中提取 aspectRatio 和 imageSize 参数。

    优先级：
    1. request.generationConfig.imageConfig (顶层 Gemini 参数)
    2. extra fields 中的 generationConfig (extra_body 透传)
    3. OpenAI 风格字段（size/quality）兼容：可在 generationConfig/imageConfig 或顶层 extra 中出现

    Returns:
        (aspect_ratio, image_size) 归一化后的值
    """

    def _normalize_str(value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text if text else None

    def _normalize_aspect_ratio(value: Any) -> Optional[str]:
        raw = _normalize_str(value)
        if not raw:
            return None

        token = (
            raw.replace("：", ":")
            .replace("/", ":")
            .replace("x", ":")
            .replace("X", ":")
            .replace(" ", "")
            .strip()
        )

        mapped = ASPECT_RATIO_MAP.get(token)
        if mapped:
            return mapped
        mapped = ASPECT_RATIO_MAP.get(token.lower())
        if mapped:
            return mapped
        mapped = ASPECT_RATIO_MAP.get(token.upper())
        if mapped:
            return mapped
        return token

    def _normalize_image_size(value: Any) -> Optional[str]:
        raw = _normalize_str(value)
        if not raw:
            return None

        token = raw.replace(" ", "").strip()
        mapped = IMAGE_SIZE_MAP.get(token)
        if mapped is not None:
            return mapped or None
        mapped = IMAGE_SIZE_MAP.get(token.lower())
        if mapped is not None:
            return mapped or None
        mapped = IMAGE_SIZE_MAP.get(token.upper())
        if mapped is not None:
            return mapped or None
        return token.lower()

    def _aspect_from_openai_size(value: Any) -> Optional[str]:
        raw = _normalize_str(value)
        if not raw:
            return None

        match = OPENAI_IMAGE_SIZE_RE.match(raw)
        if not match:
            return None

        try:
            width = int(match.group("w"))
            height = int(match.group("h"))
        except Exception:
            return None

        return _aspect_from_dimensions(width, height)

    def _image_size_from_openai_quality(value: Any) -> Optional[str]:
        raw = _normalize_str(value)
        if not raw:
            return None

        token = raw.strip().lower()
        if token in IMAGE_SIZE_MAP:
            return _normalize_image_size(token)

        mapped = OPENAI_QUALITY_MAP.get(token)
        if mapped:
            return mapped
        return None

    def _apply_image_config(
        image_config: Any, aspect_ratio: Optional[str], image_size: Optional[str]
    ) -> Tuple[Optional[str], Optional[str]]:
        # 显式 aspectRatio/imageSize
        if not aspect_ratio:
            aspect_ratio = _normalize_aspect_ratio(
                _read_value(image_config, "aspectRatio", "aspect_ratio", "aspect")
            )
        if not image_size:
            image_size = _normalize_image_size(
                _read_value(image_config, "imageSize", "image_size", "resolution")
            )

        # OpenAI size/quality
        if not aspect_ratio:
            aspect_ratio = _aspect_from_openai_size(_read_value(image_config, "size"))
        if not image_size:
            image_size = _image_size_from_openai_quality(
                _read_value(image_config, "quality", "imageQuality", "image_quality")
            )

        return aspect_ratio, image_size

    aspect_ratio: Optional[str] = None
    image_size: Optional[str] = None

    # 1) 优先从 request.generationConfig 解析
    gen_config = getattr(request, "generationConfig", None)
    if gen_config is not None:
        image_config = _read_value(gen_config, "imageConfig", "image_config")
        if image_config is not None:
            aspect_ratio, image_size = _apply_image_config(
                image_config, aspect_ratio, image_size
            )

        # 有些上游会把字段放在 generationConfig 顶层
        if not aspect_ratio:
            aspect_ratio = _normalize_aspect_ratio(
                _read_value(gen_config, "aspectRatio", "aspect_ratio")
            )
        if not image_size:
            image_size = _normalize_image_size(
                _read_value(gen_config, "imageSize", "image_size")
            )

        if not aspect_ratio:
            aspect_ratio = _aspect_from_openai_size(_read_value(gen_config, "size"))
        if not image_size:
            image_size = _image_size_from_openai_quality(
                _read_value(gen_config, "quality")
            )

    # 2) 顶层没有时，再尝试从 extra fields (Pydantic extra="allow") 中透传的 generationConfig
    if (aspect_ratio is None or image_size is None) and hasattr(
        request, "__pydantic_extra__"
    ):
        extra = request.__pydantic_extra__ or {}
        gen_config_raw = extra.get("generationConfig")
        if not isinstance(gen_config_raw, dict):
            extra_body = extra.get("extra_body") or extra.get("extraBody")
            if isinstance(extra_body, dict):
                gen_config_raw = extra_body.get("generationConfig")

        if isinstance(gen_config_raw, dict):
            image_config_raw = (
                gen_config_raw.get("imageConfig")
                or gen_config_raw.get("image_config")
                or {}
            )
            if image_config_raw:
                aspect_ratio, image_size = _apply_image_config(
                    image_config_raw, aspect_ratio, image_size
                )

            if aspect_ratio is None:
                aspect_ratio = _normalize_aspect_ratio(
                    gen_config_raw.get("aspectRatio")
                    or gen_config_raw.get("aspect_ratio")
                )
            if image_size is None:
                image_size = _normalize_image_size(
                    gen_config_raw.get("imageSize") or gen_config_raw.get("image_size")
                )

            if aspect_ratio is None:
                aspect_ratio = _aspect_from_openai_size(gen_config_raw.get("size"))
            if image_size is None:
                image_size = _image_size_from_openai_quality(
                    gen_config_raw.get("quality")
                )

    # 3) OpenAI 风格 size/quality（顶层 extra）兼容
    if (aspect_ratio is None or image_size is None) and hasattr(
        request, "__pydantic_extra__"
    ):
        extra = request.__pydantic_extra__ or {}
        if aspect_ratio is None:
            aspect_ratio = _aspect_from_openai_size(extra.get("size"))
        if image_size is None:
            image_size = _image_size_from_openai_quality(extra.get("quality"))

        # 一些上游可能直接传 aspect_ratio/image_size
        if aspect_ratio is None:
            aspect_ratio = _normalize_aspect_ratio(
                extra.get("aspect_ratio") or extra.get("aspectRatio")
            )
        if image_size is None:
            image_size = _normalize_image_size(
                extra.get("image_size") or extra.get("imageSize")
            )

    return aspect_ratio, image_size


def extract_generation_extras(request: Any) -> Dict[str, Any]:
    """Extract extended Gemini/Flow generation parameters from a request."""
    if request is None:
        return {}

    aspect_ratio, image_size = _extract_generation_params(request)

    def _get_nested_extra_gen_config() -> Optional[Dict[str, Any]]:
        extra = getattr(request, "__pydantic_extra__", None) or {}
        if not isinstance(extra, dict):
            return None
        gen_raw = extra.get("generationConfig")
        if isinstance(gen_raw, dict):
            return gen_raw
        extra_body = extra.get("extra_body") or extra.get("extraBody")
        if isinstance(extra_body, dict) and isinstance(extra_body.get("generationConfig"), dict):
            return extra_body.get("generationConfig")
        return None

    gen_config = getattr(request, "generationConfig", None)
    gen_config_raw = _get_nested_extra_gen_config()
    extra_top = getattr(request, "__pydantic_extra__", None) or {}
    if not isinstance(extra_top, dict):
        extra_top = {}

    thinking_level = None
    segment_edits = None
    response_mime_type = None
    project_id = None
    project_name = None

    def _parse_image_count(raw: Any) -> Optional[int]:
        if raw is None:
            return None
        if type(raw) is not int or not 1 <= raw <= 4:
            raise ValueError("Image count must be an integer from 1 to 4")
        return raw

    for cfg in (gen_config, gen_config_raw):
        if cfg is None:
            continue
        if not response_mime_type:
            raw_mime = _read_value(cfg, "responseMimeType", "response_mime_type")
            if raw_mime:
                response_mime_type = str(raw_mime).strip().lower()
        if not thinking_level:
            thinking_cfg = _read_value(cfg, "thinkingConfig", "thinking_config")
            raw_thinking = _read_value(
                thinking_cfg, "thinkingLevel", "thinking_level"
            ) or _read_value(cfg, "thinkingLevel", "thinking_level")
            if raw_thinking:
                thinking_level = str(raw_thinking).strip().lower()
        if segment_edits is None:
            image_cfg = _read_value(cfg, "imageConfig", "image_config")
            raw_edits = _read_value(
                image_cfg, "segmentEdits", "segment_edits"
            ) or _read_value(cfg, "segmentEdits", "segment_edits")
            if isinstance(raw_edits, list) and raw_edits:
                segment_edits = raw_edits
        if not project_id:
            raw_pid = _read_value(cfg, "projectId", "project_id")
            if raw_pid:
                project_id = str(raw_pid).strip()
        if not project_name:
            raw_pname = _read_value(cfg, "projectName", "project_name")
            if raw_pname:
                project_name = str(raw_pname).strip()

    # Candidate counts select independent responses. Image counts select parts
    # within one response. OpenAI n takes precedence over forwarded extensions.
    configs = (gen_config, gen_config_raw, extra_top)
    image_count = _parse_image_count(getattr(request, "n", None))
    for cfg in configs:
        if image_count is None:
            image_count = _parse_image_count(
                _read_value(cfg, "candidateCount", "candidate_count")
            )
    separate_image_choices = image_count is not None and image_count > 1
    for cfg in configs:
        if image_count is None:
            image_cfg = (
                cfg if cfg is extra_top else _read_value(cfg, "imageConfig", "image_config")
            )
            image_count = _parse_image_count(
                _read_value(
                    image_cfg, "numberOfImages", "number_of_images", "imageCount", "image_count", "count"
                )
            )

    if not thinking_level:
        raw_thinking = extra_top.get("thinkingLevel") or extra_top.get("thinking_level")
        if raw_thinking:
            thinking_level = str(raw_thinking).strip().lower()
    if segment_edits is None:
        raw_edits = extra_top.get("segmentEdits") or extra_top.get("segment_edits")
        if isinstance(raw_edits, list) and raw_edits:
            segment_edits = raw_edits
    if not response_mime_type:
        raw_mime = extra_top.get("responseMimeType") or extra_top.get("response_mime_type")
        if raw_mime:
            response_mime_type = str(raw_mime).strip().lower()

    if not project_id:
        raw_pid = extra_top.get("projectId") or extra_top.get("project_id")
        if raw_pid:
            project_id = str(raw_pid).strip()
    if not project_name:
        raw_pname = extra_top.get("projectName") or extra_top.get("project_name")
        if raw_pname:
            project_name = str(raw_pname).strip()

    if thinking_level == "med":
        thinking_level = "medium"

    return {
        "aspect_ratio": aspect_ratio,
        "image_size": image_size,
        "thinking_level": thinking_level,
        "segment_edits": segment_edits,
        "response_mime_type": response_mime_type,
        "image_count": image_count,
        "separate_image_choices": separate_image_choices,
        "project_id": project_id,
        "project_name": project_name,
    }


_CANONICAL_VIDEO_FAMILIES = ("fast", "quality", "lite")
_CANONICAL_VEO_MODELS = {f"veo-3.1-{family}" for family in _CANONICAL_VIDEO_FAMILIES}
_CANONICAL_VEO_EXTEND_MODELS = {
    f"veo-3.1-{family}-extend" for family in _CANONICAL_VIDEO_FAMILIES
}
_VEO_DEFAULT_I2V_MAP = {
    "fast": {
        "landscape": "veo_3_1_i2v_s_fast_fl",
        "portrait": "veo_3_1_i2v_s_fast_portrait_fl",
    },
    "quality": {
        "landscape": "veo_3_1_i2v_s_landscape",
        "portrait": "veo_3_1_i2v_s_portrait",
    },
    "lite": {
        "landscape": "veo_3_1_i2v_lite_landscape",
        "portrait": "veo_3_1_i2v_lite_portrait",
    },
}


def _parse_duration_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = int(round(value))
        return parsed if parsed > 0 else None
    text = str(value).strip().rstrip("sS").strip()
    if text.isdigit():
        parsed = int(text)
        return parsed if parsed > 0 else None
    return None


def _extract_duration_seconds(request: Any) -> Optional[int]:
    """Extract durationSeconds from videoConfig / generationConfig / extra fields."""
    if request is None:
        return None

    def _from_container(container: Any) -> Optional[int]:
        if container is None:
            return None
        video_cfg = _read_value(container, "videoConfig", "video_config")
        for src in (video_cfg, container):
            val = _read_value(src, "durationSeconds", "duration_seconds", "duration")
            parsed = _parse_duration_int(val)
            if parsed is not None:
                return parsed
        return None

    gen_config = getattr(request, "generationConfig", None)
    parsed = _from_container(gen_config)
    if parsed is not None:
        return parsed

    extra = getattr(request, "__pydantic_extra__", None) or {}
    if isinstance(extra, dict):
        gen_raw = extra.get("generationConfig")
        if not isinstance(gen_raw, dict):
            extra_body = extra.get("extra_body") or extra.get("extraBody")
            if isinstance(extra_body, dict):
                gen_raw = extra_body.get("generationConfig")
        parsed = _from_container(gen_raw)
        if parsed is not None:
            return parsed
        parsed = _from_container(extra)
        if parsed is not None:
            return parsed

    return None


def _resolve_canonical_video_model(
    model: str,
    request: Any,
    model_config: Optional[Dict[str, Any]],
    images: Any,
) -> Optional[str]:
    aspect_ratio, image_size = _extract_generation_params(request) if request else (None, None)
    if aspect_ratio not in ("landscape", "portrait"):
        aspect_ratio = _infer_aspect_ratio_from_images(images, video_mode=True)
    if aspect_ratio not in ("landscape", "portrait"):
        aspect_ratio = "landscape"

    seconds = _extract_duration_seconds(request)
    candidate: Optional[str] = None

    # Omni 1.2 defaults to 720p; imageSize / resolution "360p" selects the 360p variant.
    omni_suffix = "-360p" if image_size == "360p" else ""
    if model == "omni-1.2-flash":
        dur = seconds if (seconds is not None and 3 <= seconds <= 15) else 8
        candidate = f"omni-1.2-flash-{dur}s-{aspect_ratio}{omni_suffix}"
    elif model == "omni-1.2-flash-extend":
        dur = seconds if (seconds is not None and 3 <= seconds <= 10) else 8
        candidate = f"omni-1.2-flash-extend-{dur}s-{aspect_ratio}{omni_suffix}"
    elif model == "omni-1.1-flash":
        dur = seconds if seconds in (4, 6, 8, 10) else 8
        candidate = f"omni-1.1-flash-{dur}s-{aspect_ratio}"
    elif model in _CANONICAL_VEO_EXTEND_MODELS:
        family = model.split("-")[2]
        candidate = f"veo-3.1-{family}-extend-8s-{aspect_ratio}"
    elif model in _CANONICAL_VEO_MODELS:
        family = model.rsplit("-", 1)[-1]
        img_count = len(images) if isinstance(images, (list, tuple)) else 0
        if img_count >= 3 and family in ("fast", "lite"):
            candidate = f"veo-3.1-{family}-r2v-8s-{aspect_ratio}"
        elif family == "quality" and image_size in ("1080p", "4k"):
            dur = seconds if seconds in (4, 6, 8) else 8
            orient_part = "_portrait" if aspect_ratio == "portrait" else ""
            sized_key = (
                f"veo_3_1_i2v_s{orient_part}_{dur}s_{image_size}"
                if img_count >= 1
                else f"veo_3_1_t2v{orient_part}_{dur}s_{image_size}"
            )
            if not model_config or sized_key in model_config:
                candidate = sized_key
        if candidate is None:
            if img_count >= 1:
                if seconds in (4, 6):
                    candidate = f"veo-3.1-{family}-i2v-{seconds}s-{aspect_ratio}"
                else:
                    default_i2v = _VEO_DEFAULT_I2V_MAP[family][aspect_ratio]
                    if not model_config or default_i2v in model_config:
                        candidate = default_i2v
                    else:
                        candidate = f"veo-3.1-{family}-i2v-6s-{aspect_ratio}"
            else:
                dur = seconds if seconds in (4, 6, 8) else 8
                candidate = f"veo-3.1-{family}-{dur}s-{aspect_ratio}"

    if candidate and (not model_config or candidate in model_config):
        debug_logger.log_info(
            f"[MODEL_RESOLVER] 视频模型名转换: {model} → {candidate} "
            f"(aspectRatio={aspect_ratio}, durationSeconds={seconds or 'default'})"
        )
        return candidate
    return None


def resolve_model_name(
    model: str, request=None, model_config: Dict[str, Any] = None, images: Any = None
) -> str:
    """将简化模型名 + generationConfig 参数解析为内部 MODEL_CONFIG key。

    如果 model 已经是有效的 MODEL_CONFIG key，直接返回。
    如果 model 是简化名（基础模型名），则根据 generationConfig 中的
    aspectRatio / imageSize / responseMimeType 拼接出完整的内部模型名。

    Args:
        model: 请求中的模型名
        request: ChatCompletionRequest / GeminiGenerateContentRequest 实例
        model_config: MODEL_CONFIG 字典（用于验证解析后的模型名）

    Returns:
        解析后的内部模型名
    """
    extras = extract_generation_extras(request) if request else {}
    if (
        extras.get("response_mime_type") == "image/svg+xml"
        and model_config
        and "gemini-flow-svg" in model_config
        and model in IMAGE_BASE_MODELS
    ):
        return "gemini-flow-svg"

    # ────── 图片模型解析 ──────
    if model in IMAGE_BASE_MODELS:
        base = IMAGE_BASE_MODELS[model]
        if model == "nano-banana-3":
            think = extras.get("thinking_level")
            think_map = {
                "minimal": "gemini-3.1-flash-image",
                "low": "gemini-3.1-flash-image-thinking-low",
                "medium": "gemini-3.1-flash-image-thinking-medium",
                "high": "gemini-3.1-flash-image-thinking-high",
            }
            if think in think_map:
                base = think_map[think]
        aspect_ratio, image_size = (
            _extract_generation_params(request) if request else (None, None)
        )

        if not aspect_ratio:
            aspect_ratio = _infer_aspect_ratio_from_images(images)

        # 默认 aspect ratio
        if not aspect_ratio:
            aspect_ratio = DEFAULT_ASPECT

        # 检查支持的 aspect ratio
        supported_aspects = MODEL_SUPPORTED_ASPECTS.get(base, [])
        if aspect_ratio not in supported_aspects and supported_aspects:
            debug_logger.log_warning(
                f"[MODEL_RESOLVER] 模型 {base} 不支持 aspectRatio={aspect_ratio}，"
                f"降级到 {DEFAULT_ASPECT}"
            )
            aspect_ratio = DEFAULT_ASPECT

        # 拼接模型名
        resolved = f"{base}-{aspect_ratio}"

        # 检查支持的 imageSize
        if image_size and image_size != "1k":
            supported_sizes = MODEL_SUPPORTED_SIZES.get(base, [])
            if image_size in supported_sizes:
                resolved = f"{resolved}-{image_size}"
            else:
                debug_logger.log_warning(
                    f"[MODEL_RESOLVER] 模型 {base} 不支持 imageSize={image_size}，忽略"
                )

        # 最终验证
        if model_config and resolved not in model_config:
            debug_logger.log_warning(
                f"[MODEL_RESOLVER] 解析后的模型名 {resolved} 不在 MODEL_CONFIG 中，"
                f"回退到原始模型名 {model}"
            )
            return model

        debug_logger.log_info(
            f"[MODEL_RESOLVER] 模型名转换: {model} → {resolved} "
            f"(aspectRatio={aspect_ratio}, imageSize={image_size or 'default'})"
        )
        return resolved

    # ────── 标准精简视频模型解析 (aspectRatio + durationSeconds + 参考图数量) ──────
    if (
        model in _CANONICAL_VEO_MODELS
        or model in _CANONICAL_VEO_EXTEND_MODELS
        or model in {"omni-1.2-flash", "omni-1.2-flash-extend", "omni-1.1-flash"}
    ):
        resolved_canonical = _resolve_canonical_video_model(
            model, request, model_config, images
        )
        if resolved_canonical:
            return resolved_canonical

    # ────── 兼容视频基础别名解析 ──────
    if model in VIDEO_BASE_MODELS:
        aspect_ratio, image_size = (
            _extract_generation_params(request) if request else (None, None)
        )

        if not aspect_ratio:
            aspect_ratio = _infer_aspect_ratio_from_images(images, video_mode=True)

        # 视频默认横屏
        if not aspect_ratio or aspect_ratio not in ("landscape", "portrait"):
            aspect_ratio = "landscape"

        if (
            image_size in ("4k", "1080p")
            and f"{model}_{image_size}" in VIDEO_BASE_MODELS
        ):
            model = f"{model}_{image_size}"

        orientation_map = VIDEO_BASE_MODELS[model]
        resolved = orientation_map.get(aspect_ratio)

        if resolved and model_config and resolved in model_config:
            debug_logger.log_info(
                f"[MODEL_RESOLVER] 视频模型名转换: {model} → {resolved} "
                f"(aspectRatio={aspect_ratio})"
            )
            return resolved

        debug_logger.log_warning(
            f"[MODEL_RESOLVER] 视频模型 {model} 解析失败 (aspect={aspect_ratio})，"
            f"使用原始模型名"
        )
        return model

    # 如果已经是有效的 MODEL_CONFIG key，直接返回
    if model_config and model in model_config:
        return model

    # 未知模型名，原样返回（由下游 MODEL_CONFIG 校验报错）
    return model


def get_base_model_aliases() -> Dict[str, str]:
    """返回标准基础模型名及其能力说明，用于 /v1/models/aliases 接口展示。"""
    aliases = {}

    for alias, base in IMAGE_BASE_MODELS.items():
        aspects = MODEL_SUPPORTED_ASPECTS.get(base, [])
        sizes = MODEL_SUPPORTED_SIZES.get(base, [])
        desc_parts = [f"aspects: {', '.join(aspects)}"]
        if sizes:
            desc_parts.append(f"sizes: {', '.join(sizes)}")
        aliases[alias] = f"Image generation (alias) - {'; '.join(desc_parts)}"

    canonical_videos = {
        "omni-1.2-flash": "Omni 1.2 Flash - supports aspectRatio (16:9/9:16), durationSeconds (3-15), imageSize (720p/360p), and up to 3 images",
        "omni-1.2-flash-extend": "Omni 1.2 Flash Extend - supports aspectRatio (16:9/9:16), durationSeconds (3-10), and imageSize (720p/360p)",
        "veo-3.1-fast": "Veo 3.1 Fast - supports aspectRatio (16:9/9:16), durationSeconds (4/6/8), I2V and R2V",
        "veo-3.1-quality": "Veo 3.1 Quality - supports aspectRatio (16:9/9:16), durationSeconds (4/6/8) and I2V",
        "veo-3.1-lite": "Veo 3.1 Lite - supports aspectRatio (16:9/9:16), durationSeconds (4/6/8), I2V and R2V",
        "veo-3.1-fast-extend": "Veo 3.1 Fast Extend - supports aspectRatio (16:9/9:16)",
        "veo-3.1-quality-extend": "Veo 3.1 Quality Extend - supports aspectRatio (16:9/9:16)",
        "veo-3.1-lite-extend": "Veo 3.1 Lite Extend - supports aspectRatio (16:9/9:16)",
    }
    aliases.update(canonical_videos)
    return aliases
