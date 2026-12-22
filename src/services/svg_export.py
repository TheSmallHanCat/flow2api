"""Post-processing helpers for Flow NY6MHc layered SVG export."""

from __future__ import annotations

import asyncio
import base64
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

_SVG_HREF_RE = re.compile(
    r"""(?P<attr>\b(?:xlink:)?href\s*=\s*)(?P<q>["'])(?P<val>[^"']+)(?P=q)"""
)


def embed_svg_rasters(svg_code: str, assets: Dict[str, Tuple[str, bytes]]) -> str:
    """Inline referenced raster hrefs in svg_code as base64 data: URIs."""
    if not svg_code or not assets:
        return svg_code

    def _replace(match: re.Match) -> str:
        val = match.group("val")
        entry = assets.get(val)
        if entry is None:
            leaf = val.rsplit("/", 1)[-1]
            entry = assets.get(leaf)
        if entry is None:
            return match.group(0)
        mime, raw = entry
        safe_mime = mime if str(mime or "").startswith("image/") else "image/png"
        b64 = base64.b64encode(raw).decode("ascii")
        q = match.group("q")
        return f"{match.group('attr')}{q}data:{safe_mime};base64,{b64}{q}"

    return _SVG_HREF_RE.sub(_replace, svg_code)


def _package_svg_local_sync(
    svg_code: str,
    layers: List[Dict[str, Any]],
    downloaded: Dict[int, Tuple[str, bytes]],
    cache_dir: Path,
    base_url: str,
    *,
    embed: bool = False,
) -> Dict[str, Any]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:12]
    base = base_url.rstrip("/")

    assets_for_embed: Dict[str, Tuple[str, bytes]] = {}
    zip_entries: List[Tuple[str, Path]] = []

    for pos, layer in enumerate(layers):
        if pos not in downloaded:
            continue
        mime, raw = downloaded[pos]
        name = str(layer.get("name") or f"layer_{pos:02d}.png")
        safe_name = (
            re.sub(r"[^A-Za-z0-9._-]+", "_", name.rsplit("/", 1)[-1]).strip("._")
            or f"layer_{pos:02d}.png"
        )
        out_path = cache_dir / f"svg_{run_id}_{safe_name}"
        out_path.write_bytes(raw)
        layer["local_url"] = (
            f"{base}/tmp/{out_path.name}" if base else f"/tmp/{out_path.name}"
        )
        layer["size_bytes"] = len(raw)
        zip_entries.append((safe_name, out_path))
        assets_for_embed[name] = (mime, raw)
        assets_for_embed[safe_name] = (mime, raw)
        if layer.get("url"):
            assets_for_embed[str(layer["url"])] = (mime, raw)

    final_svg = embed_svg_rasters(svg_code, assets_for_embed) if embed else svg_code
    svg_filename = f"svg_{run_id}.svg"
    svg_path = cache_dir / svg_filename
    svg_path.write_text(final_svg, encoding="utf-8")
    zip_entries.append(("output.svg", svg_path))

    zip_filename = f"svg_{run_id}.zip"
    zip_path = cache_dir / zip_filename
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, file_path in zip_entries:
            zf.write(file_path, arcname=arcname)

    return {
        "svg": final_svg,
        "embedded": bool(embed),
        "svg_local_url": (
            f"{base}/tmp/{svg_filename}" if base else f"/tmp/{svg_filename}"
        ),
        "zip_url": f"{base}/tmp/{zip_filename}" if base else f"/tmp/{zip_filename}",
    }


async def postprocess_svg_result(
    result: Dict[str, Any],
    *,
    embed: bool = False,
    download_local: bool = False,
    downloader: Optional[Callable[[str], Awaitable[Optional[bytes]]]] = None,
    cache_dir: Optional[Path] = None,
    base_url: str = "",
) -> Dict[str, Any]:
    """Optionally embed companion raster layers as base64 and/or package SVG + layers as a local ZIP."""
    if not embed and not download_local:
        return result
    layers = result.get("layers") or []
    downloaded: Dict[int, Tuple[str, bytes]] = {}
    if downloader and layers:
        sem = asyncio.Semaphore(4)

        async def _dl(pos: int, layer: Dict[str, Any]) -> None:
            url = str(layer.get("url") or "").strip()
            if not url:
                return
            async with sem:
                raw = await downloader(url)
            if raw:
                mime = str(layer.get("mimeType") or "image/png")
                downloaded[pos] = (mime, raw)

        await asyncio.gather(
            *(
                _dl(i, lyr)
                for i, lyr in enumerate(layers)
                if isinstance(lyr, dict)
            )
        )

    svg_code = str(result.get("svg") or "")
    if download_local and cache_dir is not None:
        packaged = await asyncio.to_thread(
            _package_svg_local_sync,
            svg_code,
            layers,
            downloaded,
            cache_dir,
            base_url,
            embed=embed,
        )
        result.update(packaged)
    elif embed and downloaded:
        assets_map: Dict[str, Tuple[str, bytes]] = {}
        for pos, (mime, raw) in downloaded.items():
            lyr = layers[pos]
            if lyr.get("name"):
                assets_map[str(lyr["name"])] = (mime, raw)
            if lyr.get("url"):
                assets_map[str(lyr["url"])] = (mime, raw)
        result["svg"] = embed_svg_rasters(svg_code, assets_map)
        result["embedded"] = True
    return result
