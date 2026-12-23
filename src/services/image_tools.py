"""Image post-processing helpers for Flow segmentation and layer decomposition."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from PIL import Image


class ImageDecodeError(ValueError):
    """The source or downloaded layer cannot be decoded."""


class LayerDownloadError(RuntimeError):
    """No usable image data was returned for a non-empty layer list."""


def _decode_image(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        return image
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageDecodeError("Invalid image data") from exc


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
        y1_n, x1_n, y2_n, x2_n = (
            float(box[0]),
            float(box[1]),
            float(box[2]),
            float(box[3]),
        )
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

    with _decode_image(image_bytes) as img:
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
                cropped = img.crop(
                    (pbox["x1"], pbox["y1"], pbox["x2"], pbox["y2"])
                ).convert("RGBA")
                filename = f"crop_{run_id}_{idx:02d}.png"
                out_path = cache_dir / filename
                cropped.save(out_path, format="PNG")
                seg["crop_url"] = (
                    f"{base}/tmp/{filename}" if base else f"/tmp/{filename}"
                )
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


def _write_layers_and_zip_sync(
    media_id: Optional[str],
    layers: List[Dict[str, Any]],
    downloaded: Dict[int, bytes],
    cache_dir: Path,
    base_url: str,
) -> Tuple[Optional[str], Dict[str, Any], Optional[str]]:
    if layers:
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
            manifest_layers.append(
                {
                    "index": idx,
                    "name": layer.get("name"),
                    "is_background": bool(layer.get("is_background", idx == 0)),
                    "downloaded": False,
                }
            )
            continue

        with _decode_image(raw) as img:
            fmt = img.format
            ext = {"JPEG": "jpg", "WEBP": "webp", "GIF": "gif", "PNG": "png"}.get(fmt)
            has_alpha = "A" in img.getbands() or "transparency" in img.info
            rgba_layer = img.convert("RGBA")
            if not ext:
                # Convert formats without a matching web extension before publishing.
                output = io.BytesIO()
                rgba_layer.save(output, format="PNG")
                raw, fmt, ext, has_alpha = output.getvalue(), "PNG", "png", True
            info = {
                "width": img.width,
                "height": img.height,
                "format": fmt,
                "has_alpha": has_alpha,
                "size_bytes": len(raw),
            }
        alpha_box = compute_alpha_box(rgba_layer) if has_alpha else None
        if composite_canvas is None:
            composite_canvas = rgba_layer
        else:
            if rgba_layer.size != composite_canvas.size:
                rgba_layer = rgba_layer.resize(
                    composite_canvas.size, Image.Resampling.LANCZOS
                )
            composite_canvas.alpha_composite(rgba_layer)

        role = "background" if layer.get("is_background", idx == 0) else f"fg{idx}"
        filename = f"layers_{run_id}_{idx:02d}_{role}.{ext}"
        out_path = cache_dir / filename
        out_path.write_bytes(raw)

        local_url = f"{base}/tmp/{filename}" if base else f"/tmp/{filename}"
        info["local_url"] = local_url
        if alpha_box is not None:
            info["alpha_box"] = alpha_box
        layer.update(info)
        arcname = f"layer_{idx:02d}_{role}.{ext}"
        zip_entries.append((arcname, out_path))
        manifest_entry = {
            "index": idx,
            "name": layer.get("name"),
            "is_background": bool(layer.get("is_background", idx == 0)),
            "file": arcname,
            "downloaded": True,
            **info,
        }
        manifest_layers.append(manifest_entry)

    composite_preview_url: Optional[str] = None
    if composite_canvas is not None:
        comp_filename = f"layers_{run_id}_composite_preview.png"
        comp_path = cache_dir / comp_filename
        composite_canvas.save(comp_path, format="PNG")
        composite_preview_url = (
            f"{base}/tmp/{comp_filename}" if base else f"/tmp/{comp_filename}"
        )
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
            zf.writestr(
                "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2)
            )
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
    layers = result["layers"]
    sem = asyncio.Semaphore(4)
    downloaded: Dict[int, bytes] = {}

    async def _fetch(pos: int, url: str) -> None:
        async with sem:
            try:
                data = await downloader(url)
            except OSError as exc:
                raise LayerDownloadError("Layer download failed") from exc
            if data:
                downloaded[pos] = data

    tasks = [
        _fetch(pos, str(layer.get("url") or "").strip())
        for pos, layer in enumerate(layers)
        if isinstance(layer, dict) and str(layer.get("url") or "").strip()
    ]
    if tasks:
        await asyncio.gather(*tasks)
    if layers and not downloaded:
        raise LayerDownloadError("No downloadable image layers")

    zip_url, manifest, composite_preview_url = await asyncio.to_thread(
        _write_layers_and_zip_sync,
        media_id,
        layers,
        downloaded,
        cache_dir,
        base_url,
    )
    result["zip_url"] = zip_url
    result["composite_preview_url"] = composite_preview_url
    result["manifest"] = manifest
    return result
