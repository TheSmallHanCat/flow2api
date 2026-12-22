"""Image post-processing helpers for Flow segmentation and layer decomposition."""

from __future__ import annotations

import asyncio
import io
import json
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException
from PIL import Image

FLOW_RPC_INVALID_ARGUMENT_RE = re.compile(
    r"\bcode=(?:\[\s*3(?=\s*(?:[,\]\)]|$))|3\b(?!\.\d))",
    re.IGNORECASE,
)
FLOW_RPC_PERMISSION_DENIED_RE = re.compile(
    r"\bcode=(?:\[\s*7(?=\s*(?:[,\]\)]|$))|7\b(?!\.\d))",
    re.IGNORECASE,
)

NON_RETRYABLE_MARKERS = (
    "FLOW_SDK_REQUIRED",
    "MODEL_REQUIREMENT_MISMATCH",
    "INVALID_ARGUMENT",
    "PERMISSION_DENIED",
)


def is_retryable_flow_tool_error(
    exc: Exception,
    *,
    has_fixed_media_id: bool = False,
    origin_confirmed: bool = False,
) -> bool:
    """Return True if a Flow image-tool error should be retried on another account.

    When the caller passes an existing mediaId, that asset is owned by one specific
    Google Flow account; hitting another account yields code=[3]/[5]/[7]
    (INVALID_ARGUMENT / NOT_FOUND / PERMISSION_DENIED), so rotating accounts resolves
    ownership. FLOW_SDK_REQUIRED and MODEL_REQUIREMENT_MISMATCH always fast-fail.
    """
    if isinstance(exc, HTTPException):
        if origin_confirmed and exc.status_code == 400:
            return False
        if has_fixed_media_id and not origin_confirmed and exc.status_code in (400, 403, 404):
            return True
        return exc.status_code in (401, 408, 429, 500, 502, 503, 504)
    msg = str(exc) or exc.__class__.__name__
    upper = msg.upper()
    if "FLOW_SDK_REQUIRED" in upper or "MODEL_REQUIREMENT_MISMATCH" in upper:
        return False
    if has_fixed_media_id and not origin_confirmed:
        return True
    if any(marker in upper for marker in NON_RETRYABLE_MARKERS):
        return False
    if FLOW_RPC_INVALID_ARGUMENT_RE.search(msg) or FLOW_RPC_PERMISSION_DENIED_RE.search(msg):
        return False
    return True


def inspect_image_bytes(image_bytes: bytes) -> Dict[str, Any]:
    """Inspect image bytes with Pillow and return dimensions, format, alpha, size."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        width, height = img.size
        fmt = (img.format or "PNG").upper()
        has_alpha = (
            img.mode in ("RGBA", "LA", "PA", "RGBa", "La")
            or (img.mode == "P" and "transparency" in img.info)
        )
    return {
        "width": int(width),
        "height": int(height),
        "format": fmt,
        "has_alpha": bool(has_alpha),
        "size_bytes": len(image_bytes),
    }


def compute_pixel_box(
    box: Any,
    image_width: int,
    image_height: int,
) -> Optional[Dict[str, int]]:
    """Convert Google Flow normalized [y1, x1, y2, x2] (0..1000) to pixel coordinates."""
    if not isinstance(box, (list, tuple)) or len(box) < 4:
        return None
    if image_width <= 0 or image_height <= 0:
        return None
    try:
        y1_n, x1_n, y2_n, x2_n = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    except (TypeError, ValueError):
        return None

    y1 = max(0, min(image_height, int(round(y1_n * image_height / 1000.0))))
    x1 = max(0, min(image_width, int(round(x1_n * image_width / 1000.0))))
    y2 = max(y1, min(image_height, int(round(y2_n * image_height / 1000.0))))
    x2 = max(x1, min(image_width, int(round(x2_n * image_width / 1000.0))))
    return {
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "width": max(0, x2 - x1),
        "height": max(0, y2 - y1),
    }


def _enrich_segments_sync(
    result: Dict[str, Any],
    image_bytes: bytes,
    *,
    include_crops: bool = False,
    cache_dir: Optional[Path] = None,
    base_url: str = "",
) -> Dict[str, Any]:
    segments = result.get("segments")
    if not isinstance(segments, list):
        return result

    with Image.open(io.BytesIO(image_bytes)) as img:
        img_w, img_h = img.size
        result["image_size"] = {"width": int(img_w), "height": int(img_h)}
        run_id = uuid.uuid4().hex[:12]
        if include_crops and cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
        base = base_url.rstrip("/")

        for idx, seg in enumerate(segments):
            if not isinstance(seg, dict):
                continue
            pbox = compute_pixel_box(seg.get("box"), img_w, img_h)
            if pbox is None:
                continue
            seg["pixel_box"] = pbox
            if (
                include_crops
                and cache_dir is not None
                and pbox["width"] > 0
                and pbox["height"] > 0
            ):
                cropped = img.crop((pbox["x1"], pbox["y1"], pbox["x2"], pbox["y2"]))
                filename = f"crop_{run_id}_{idx:02d}.png"
                out_path = cache_dir / filename
                cropped.save(out_path, format="PNG")
                seg["crop_url"] = f"{base}/tmp/{filename}" if base else f"/tmp/{filename}"
                seg["crop_width"] = int(cropped.width)
                seg["crop_height"] = int(cropped.height)
    return result


async def enrich_segments_result(
    result: Dict[str, Any],
    image_bytes: Optional[bytes],
    *,
    include_crops: bool = False,
    cache_dir: Optional[Path] = None,
    base_url: str = "",
) -> Dict[str, Any]:
    """Attach pixel_box (and optional cropped PNGs) to a segments result."""
    if not image_bytes:
        return result
    return await asyncio.to_thread(
        _enrich_segments_sync,
        result,
        image_bytes,
        include_crops=include_crops,
        cache_dir=cache_dir,
        base_url=base_url,
    )



def compute_alpha_box(img: Image.Image) -> Optional[Dict[str, int]]:
    """Compute bounding box of non-transparent pixels for an image with alpha."""
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    bbox = rgba.getchannel("A").getbbox()
    if bbox is None:
        return None
    x1, y1, x2, y2 = bbox
    return {
        "x1": int(x1),
        "y1": int(y1),
        "x2": int(x2),
        "y2": int(y2),
        "width": int(max(0, x2 - x1)),
        "height": int(max(0, y2 - y1)),
    }


def _format_to_ext(fmt: str) -> str:
    upper = (fmt or "").upper()
    if upper in ("JPEG", "JPG"):
        return "jpg"
    if upper == "WEBP":
        return "webp"
    if upper == "GIF":
        return "gif"
    return "png"


def _write_layers_and_zip_sync(
    media_id: Optional[str],
    layers: List[Dict[str, Any]],
    downloaded: Dict[int, bytes],
    cache_dir: Path,
    base_url: str,
) -> Tuple[Optional[str], Dict[str, Any], Optional[str]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:12]
    base = base_url.rstrip("/")

    manifest_layers: List[Dict[str, Any]] = []
    zip_entries: List[Tuple[str, Path]] = []
    composite_canvas: Optional[Image.Image] = None

    for pos, layer in enumerate(layers):
        if not isinstance(layer, dict):
            continue
        idx = layer.get("index", pos)
        raw = downloaded.get(pos)
        if not raw:
            manifest_layers.append({
                "index": idx,
                "name": layer.get("name"),
                "is_background": bool(layer.get("is_background", idx == 0)),
                "downloaded": False,
            })
            continue

        info = inspect_image_bytes(raw)
        ext = _format_to_ext(info["format"])
        role = "background" if layer.get("is_background", idx == 0) else f"fg{idx}"
        filename = f"layers_{run_id}_{idx:02d}_{role}.{ext}"
        out_path = cache_dir / filename
        out_path.write_bytes(raw)

        alpha_box = None
        try:
            with Image.open(io.BytesIO(raw)) as img:
                if info["has_alpha"]:
                    alpha_box = compute_alpha_box(img)
                rgba_layer = img.convert("RGBA")
                if composite_canvas is None:
                    composite_canvas = Image.new("RGBA", rgba_layer.size, (0, 0, 0, 0))
                if rgba_layer.size != composite_canvas.size:
                    rgba_layer = rgba_layer.resize(composite_canvas.size, Image.Resampling.LANCZOS)
                composite_canvas = Image.alpha_composite(composite_canvas, rgba_layer)
        except Exception:
            pass

        local_url = f"{base}/tmp/{filename}" if base else f"/tmp/{filename}"
        layer["width"] = info["width"]
        layer["height"] = info["height"]
        layer["format"] = info["format"]
        layer["has_alpha"] = info["has_alpha"]
        layer["size_bytes"] = info["size_bytes"]
        layer["local_url"] = local_url
        if alpha_box is not None:
            layer["alpha_box"] = alpha_box

        arcname = f"layer_{idx:02d}_{role}.{ext}"
        zip_entries.append((arcname, out_path))
        manifest_entry = {
            "index": idx,
            "name": layer.get("name"),
            "is_background": bool(layer.get("is_background", idx == 0)),
            "file": arcname,
            "width": info["width"],
            "height": info["height"],
            "format": info["format"],
            "has_alpha": info["has_alpha"],
            "size_bytes": info["size_bytes"],
            "local_url": local_url,
            "downloaded": True,
        }
        if alpha_box is not None:
            manifest_entry["alpha_box"] = alpha_box
        manifest_layers.append(manifest_entry)

    composite_preview_url: Optional[str] = None
    if composite_canvas is not None:
        comp_filename = f"layers_{run_id}_composite_preview.png"
        comp_path = cache_dir / comp_filename
        composite_canvas.save(comp_path, format="PNG")
        composite_preview_url = f"{base}/tmp/{comp_filename}" if base else f"/tmp/{comp_filename}"
        zip_entries.append(("composite_preview.png", comp_path))

    manifest = {
        "source_media_id": media_id,
        "layer_count": len(layers),
        "downloaded_count": len(downloaded),
        "composite_preview_url": composite_preview_url,
        "layers": manifest_layers,
    }

    zip_url: Optional[str] = None
    if zip_entries:
        zip_filename = f"layers_{run_id}.zip"
        zip_path = cache_dir / zip_filename
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, file_path in zip_entries:
                zf.write(file_path, arcname=arcname)
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zip_url = f"{base}/tmp/{zip_filename}" if base else f"/tmp/{zip_filename}"

    return zip_url, manifest, composite_preview_url


async def download_and_package_layers(
    result: Dict[str, Any],
    *,
    media_id: Optional[str],
    downloader: Callable[[str], Awaitable[Optional[bytes]]],
    cache_dir: Path,
    base_url: str = "",
) -> Dict[str, Any]:
    """Download resolved layer URLs to cache_dir, inspect with Pillow, and build a ZIP bundle."""
    layers = result.get("layers")
    if not isinstance(layers, list) or not layers:
        result["zip_url"] = None
        result["manifest"] = {
            "mediaId": media_id,
            "layer_count": 0,
            "downloaded_count": 0,
            "layers": [],
        }
        return result

    sem = asyncio.Semaphore(4)
    downloaded: Dict[int, bytes] = {}

    async def _fetch(pos: int, url: str) -> None:
        async with sem:
            data = await downloader(url)
            if data:
                downloaded[pos] = data

    tasks = [
        _fetch(pos, str(layer.get("url") or "").strip())
        for pos, layer in enumerate(layers)
        if isinstance(layer, dict) and str(layer.get("url") or "").strip()
    ]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    zip_url, manifest, composite_preview_url = await asyncio.to_thread(
        _write_layers_and_zip_sync,
        media_id,
        layers,
        downloaded,
        cache_dir,
        base_url,
    )
    result["zip_url"] = zip_url
    if composite_preview_url:
        result["composite_preview_url"] = composite_preview_url
    result["manifest"] = manifest
    return result
