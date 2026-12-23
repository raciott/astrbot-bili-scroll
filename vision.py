"""看封面 / 看画面：取图落盘，再按需要转述成文字。

两种模式，`tools.py` 按模型的视觉能力选：
- `attach` —— 原图直接回给 runner，下一步模型自己看（保真，见 runner 的 prepare_tool_result）；
- `caption` —— 这里存图 + 让「看图模型」转述成文字，值班模型拿到的是文本。
`caption` 模式下 `images/` 里会留下当时取到的图，出问题时能复查到底看到了什么。
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .store import HOME, bili

IMG_DIR = HOME / "images"
IMG_DIR.mkdir(parents=True, exist_ok=True)

CaptionFn = Callable[[str, list[str]], Awaitable[str]]

_CAPTION_PROMPT = (
    "你在帮人判断一只 B 站视频值不值得点开。看图后用 3-5 句中文说清："
    "画面实际在拍什么、制作粗糙还是精细、有没有标题党迹象、看完这组图能不能判断题材。"
    "不要客套，不要复述标题。"
)


def _unwrap(result: Any) -> tuple[dict, list[tuple[str, str]]]:
    """把 vendored 工具返回的 [TextContent, ImageContent...] 拆成 (meta, [(mime, bytes_b64)])。"""
    meta: dict = {}
    imgs: list[tuple[str, str]] = []
    for part in result if isinstance(result, list) else [result]:
        text = getattr(part, "text", None)
        data = getattr(part, "data", None)
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    meta = parsed
            except (ValueError, TypeError):
                meta = {"raw": str(text)[:400]}
        elif data:
            imgs.append((getattr(part, "mimeType", "image/jpeg") or "image/jpeg", data))
    return meta, imgs


def _dump(bvid: str, tag: str, index: int, mime: str, b64: str) -> str | None:
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(mime, "jpg")
    path = IMG_DIR / f"{bvid}_{tag}{index}.{ext}"
    try:
        path.write_bytes(base64.b64decode(b64))
        return str(path)
    except (OSError, ValueError) as e:
        logger.warning("[刷B站] 存图失败 %s: %s", path, e)
        return None


def _prune_images(keep: int = 60) -> None:
    """一轮存十几张图，留最近 keep 张就够，别让 plugin_data 无限长。"""
    try:
        files = sorted(IMG_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


async def look(bvid: str, kind: str, num: int, caption: CaptionFn | None, at: list | None = None) -> dict:
    """kind: cover / frames。返回 {ok, title?, caption, images, error?}。"""
    if kind == "cover":
        raw = await bili.bili_cover(bvid)
    elif kind == "frames":
        raw = await bili.bili_frames(bvid, num, at)
    else:
        return {"bvid": bvid, "ok": False, "error": f"不认识的画面类型：{kind}"}

    meta, imgs = _unwrap(raw)
    if not meta.get("ok", True) or not imgs:
        return {**meta, "ok": bool(meta.get("ok", False)), "images": [],
                "error": meta.get("error") or ("没取到图" if meta.get("ok", True) else "")}

    paths = []
    for i, (mime, b64) in enumerate(imgs):
        p = _dump(bvid, "cover" if kind == "cover" else "frame", i, mime, b64)
        if p:
            paths.append(p)
    _prune_images()

    out = {**meta, "ok": True, "images": paths}
    if not paths:
        return {**out, "ok": False, "error": "图存不下来（数据目录写不了？）"}
    if caption is None:
        return {**out, "caption": "", "note": "没设「看图模型」，只存了图没看内容"}
    try:
        out["caption"] = (await caption(_CAPTION_PROMPT, paths) or "").strip()
    except Exception as e:  # noqa: BLE001 - 看图失败不该毁掉整轮
        logger.warning("[刷B站] 看图转述失败 %s: %s", bvid, e)
        out["caption"] = ""
        out["error"] = f"看图转述失败：{type(e).__name__}"
    return out
