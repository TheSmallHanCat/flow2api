"""Post-processing helpers for Flow NY6MHc layered SVG export."""

from __future__ import annotations

import asyncio
import base64
import re
import uuid
import zipfile
from html import unescape
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from ..core.logger import debug_logger

_IMAGE_TAG = re.compile(
    r"""<(?:[\w.-]+:)?(?:image|feImage)\b(?:[^>"']|"[^"]*"|'[^']*')*>"""
)
_SVG_HREF_RE = re.compile(
    r"""(?P<attr>\s(?:xlink:)?href\s*=\s*)(?P<q>["'])(?P<val>.*?)(?P=q)""", re.S
)
Asset = Tuple[str, bytes]


def _data_uri(asset: Asset) -> str:
    mime, raw = asset
    if not re.fullmatch(r"image/[\w.+-]+", mime):
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _path(value: str) -> str:
    return (
        unquote(value.split("?", 1)[0].split("#", 1)[0])
        .replace("\\", "/")
        .removeprefix("./")
    )


def _rewrite_images(
    svg: str, layers: List[dict], targets: Dict[int, str]
) -> Tuple[str, bool, bool]:
    # Index all layers, including failed downloads, so a missing file never takes
    # the contents of another layer with the same basename.
    aliases = {}
    leaves = {}
    for pos, layer in enumerate(layers):
        for value in (layer.get("name"), layer.get("url")):
            if not value:
                continue
            path = _path(value)
            for index, key in (
                (aliases, value),
                (aliases, path),
                (leaves, path.rsplit("/", 1)[-1]),
            ):
                if index.setdefault(key, pos) != pos:
                    index[key] = None

    matched = False
    missing = False

    def replace(match: re.Match) -> str:
        nonlocal matched, missing
        href = unescape(match["val"]).strip()
        if href.startswith(("#", "data:")):
            return match[0]
        path = _path(href)
        pos = aliases.get(href, aliases.get(path, leaves.get(path.rsplit("/", 1)[-1])))
        if pos not in targets:
            missing = True
            return match[0]
        matched = True
        return f"{match['attr']}{match['q']}{targets[pos]}{match['q']}"

    rewritten = _IMAGE_TAG.sub(lambda tag: _SVG_HREF_RE.sub(replace, tag[0]), svg)
    complete = (
        bool(svg)
        and not missing
        and len(targets) == len(layers)
        and (matched or not layers)
    )
    return rewritten, matched, complete


def embed_svg_rasters(svg_code: str, assets: Dict[str, Asset]) -> str:
    """Inline referenced raster hrefs in svg_code as base64 data: URIs."""
    layers = [{"name": name} for name in assets]
    targets = {pos: _data_uri(asset) for pos, asset in enumerate(assets.values())}
    return _rewrite_images(svg_code, layers, targets)[0]


def _package_svg_local_sync(
    svg_code: str,
    layers: List[Dict[str, Any]],
    downloaded: Dict[int, Asset],
    cache_dir: Path,
    base_url: str,
    *,
    embed: bool = False,
) -> Dict[str, Any]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"svg_{uuid.uuid4().hex[:12]}"
    base = f"{base_url.rstrip('/')}/tmp/"
    local_refs = {}
    zip_refs = {}
    used = {"output.svg"}
    zip_path = cache_dir / f"{prefix}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for pos, layer in enumerate(layers):
            if pos not in downloaded:
                continue
            _, raw = downloaded[pos]
            leaf = _path(layer.get("name") or "").rsplit("/", 1)[-1]
            name = re.sub(r"[^\w.-]+", "_", leaf).strip("._") or f"layer_{pos:02d}.png"
            while name.casefold() in used:
                name = f"{pos}_{name}"
            used.add(name.casefold())
            local_path = cache_dir / f"{prefix}_{name}"
            local_path.write_bytes(raw)
            local_refs[pos] = quote(local_path.name)
            zip_refs[pos] = quote(name)
            layer.update(local_url=base + local_refs[pos], size_bytes=len(raw))
            archive.writestr(name, raw)

        if embed:
            local_refs = zip_refs = {
                i: _data_uri(asset) for i, asset in downloaded.items()
            }
        local_svg, matched, complete = _rewrite_images(svg_code, layers, local_refs)
        zip_svg = local_svg if embed else _rewrite_images(svg_code, layers, zip_refs)[0]
        archive.writestr("output.svg", zip_svg)

    svg_path = cache_dir / f"{prefix}.svg"
    svg_path.write_text(local_svg, encoding="utf-8")
    return {
        "svg": local_svg,
        "embedded": embed and matched and complete,
        "export_complete": complete,
        "svg_local_url": base + svg_path.name,
        "zip_url": base + zip_path.name,
    }


async def postprocess_svg_result(
    result: Dict[str, Any],
    *,
    embed: bool = False,
    download_local: bool = False,
    downloader: Optional[Callable[[str], Awaitable[Optional[bytes]]]] = None,
    cache_dir: Optional[Path] = None,
    base_url: str = "",
    resolve_url: Optional[Callable[[str], Awaitable[str]]] = None,
) -> Dict[str, Any]:
    """Optionally embed companion raster layers and/or package SVG and layers."""
    if not embed and not download_local:
        return result
    layers = result.get("layers") or []
    downloaded: Dict[int, Asset] = {}
    sem = asyncio.Semaphore(4)

    async def download(pos: int, layer: dict) -> None:
        layer["downloaded"] = False
        async with sem:
            try:
                url = str(layer.get("url") or "").strip()
                if not url and resolve_url and layer.get("mediaId"):
                    url = await resolve_url(layer["mediaId"])
                    if url:
                        layer["url"] = url
                if not url or not downloader:
                    return
                raw = await downloader(url)
            except Exception as exc:
                debug_logger.log_warning(
                    f"[SVG] 图层 {pos} 下载失败: {type(exc).__name__}"
                )
                return
            if raw:
                downloaded[pos] = (layer.get("mimeType") or "image/png", raw)
                layer["downloaded"] = True

    await asyncio.gather(*(download(i, layer) for i, layer in enumerate(layers)))
    svg_code = str(result.get("svg") or "")
    if download_local and cache_dir is not None:
        result.update(
            await asyncio.to_thread(
                _package_svg_local_sync,
                svg_code,
                layers,
                downloaded,
                cache_dir,
                base_url,
                embed=embed,
            )
        )
    else:
        targets = (
            {i: _data_uri(asset) for i, asset in downloaded.items()} if embed else {}
        )
        result["svg"], matched, complete = _rewrite_images(svg_code, layers, targets)
        result["embedded"] = embed and matched and complete
        result["export_complete"] = complete and not download_local
    return result
