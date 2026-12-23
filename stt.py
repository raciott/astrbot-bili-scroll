"""给没字幕的片子补一条路：下音频 → 交给 AstrBot 的 STT 模型转成文字。

DSH 那版是自带 faster-whisper 脚本（yt-dlp 下音轨 + 本地跑模型）。这个端口两样都没有：
容器里没装 yt-dlp，也不该让插件自己去拉几百 MB 的模型 —— AstrBot 本来就有 STT provider
体系（设置里那个「语音转写模型」下拉框就是它），所以这里只做两件事：
    ① 用 bilibili_api 的 playurl 取 DASH 音轨，落到插件自己目录里的临时文件；
    ② 把文件路径交给 provider.get_text()，跑完立刻删掉。

结果文件仍然由 bili_api 负责（tmp/<BV>.txt），这样"上一轮转过就别再转"的缓存照旧生效。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from astrbot.api import logger

from .store import HOME, bili

AUDIO_DIR = HOME / "tmp" / "asr"
MAX_AUDIO_BYTES = 80 * 1024 * 1024      # 多数 whisper 兼容接口上限 25MB，留点余量再靠时长挡
MAX_VIDEO_SECONDS = 45 * 60             # 超过这个长度别整片转，挑一段还差不多
STT_TIMEOUT = 600                       # 单条转写最多等 10 分钟


def _provider_of(ctx, stt_id: str):
    """按设置取 STT 模型；没填就退回"当前在用的/列表里第一个"。返回 (实例, 错误文案)。"""
    pid = str(stt_id or "").strip()
    if pid:
        try:
            prov = ctx.provider_manager.inst_map.get(pid)
        except Exception:  # noqa: BLE001 - 版本对不上时退回通用查找，别把转写整个弄死
            prov = None
        if prov is None:
            return None, f"设置里的「语音转写模型」{pid} 找不到（可能已被删掉，去 AstrBot 模型列表确认）"
        if not hasattr(prov, "get_text"):
            return None, f"{pid} 不是语音转写类型的模型（要在 AstrBot 里把它配成 STT）"
        return prov, ""
    try:
        prov = ctx.get_using_stt_provider()
    except Exception:  # noqa: BLE001
        prov = None
    if prov is None:
        provs = ctx.get_all_stt_providers() or []
        prov = provs[0] if provs else None
    if prov is None:
        return None, "这个 AstrBot 没有配任何语音转写模型：加一个 STT 类型的模型，或在设置里选「语音转写模型」"
    if not hasattr(prov, "get_text"):
        return None, "选中的 STT 模型不支持转写（这个版本没有 get_text）"
    return prov, ""


async def _audio_track(bv: str) -> tuple[str, int, str]:
    """取一条够用的音轨。返回 (url, 视频秒数, 错误)。"""
    v = bili.video.Video(bvid=bv, credential=bili.get_cred())
    info = await v.get_info()
    duration = int((info or {}).get("duration") or 0)
    pages = (info or {}).get("pages") or []
    cid = int(pages[0].get("cid") or 0) if pages else int((info or {}).get("cid") or 0)
    data = await v.get_download_url(page_index=0, cid=cid or None)
    dash = ((data or {}).get("data") or {}).get("dash") or {}
    tracks = dash.get("audio") or []
    if not tracks:
        return "", duration, "这条片子没取到独立音轨（DASH 里没有 audio，可能是付费/会员专属）"
    # 挑接近 64kbps 的那档：转写只需要听得清人话，下最好的纯属浪费时间和流量
    pick = min(tracks, key=lambda t: abs(int(t.get("bandwidth") or 0) - 64_000))
    url = str(pick.get("baseUrl") or pick.get("backupUrl") or "")
    if not url:
        return "", duration, "音轨地址是空的（B站换了字段？把这条 BV 号发给我）"
    return url, duration, ""


async def _download(url: str, bv: str) -> Path:
    import aiohttp

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    dest = AUDIO_DIR / f"{bv}.m4a"
    if dest.exists():
        dest.unlink(missing_ok=True)
    headers = {
        "User-Agent": bili._UA,
        "Referer": "https://www.bilibili.com/",
        "Accept-Encoding": "identity",
    }
    got = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
        async with s.get(url, headers=headers, proxy=bili._PROXY or None) as resp:
            if resp.status != 200:
                raise RuntimeError(f"下载音轨被拒 HTTP {resp.status}")
            with dest.open("wb") as f:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    got += len(chunk)
                    if got > MAX_AUDIO_BYTES:
                        raise RuntimeError(f"音频超过 {MAX_AUDIO_BYTES // 1024 // 1024}MB，转写这一路放弃")
                    f.write(chunk)
    if not got:
        dest.unlink(missing_ok=True)
        raise RuntimeError("音轨下下来是空的")
    return dest


async def transcribe(ctx, stt_id: str, bv: str) -> tuple[bool, str]:
    """bili_api 的转写后端。返回 (是否拿到文字, 文字或原因)——契约见 bili_api.set_stt_hook。"""
    prov, why = _provider_of(ctx, stt_id)
    if prov is None:
        return False, why
    try:
        url, duration, why = await _audio_track(bv)
    except Exception as e:  # noqa: BLE001 - playurl 失败最常见的是风控/会员片
        return False, f"取音轨失败：{type(e).__name__}: {str(e)[:160]}"
    if not url:
        return False, why
    if duration > MAX_VIDEO_SECONDS:
        return False, (f"这条 {duration // 60} 分钟太长了，整片转写会把这一轮拖死 —— "
                       "有字幕就优先读字幕，没字幕就按画面判或记「跳过（无字幕）」")
    dest = None
    try:
        dest = await _download(url, bv)
        text = await asyncio.wait_for(prov.get_text(str(dest)), timeout=STT_TIMEOUT)
        text = str(text or "").strip()
        if not text:
            return False, "转写回来是空的（这条多半没有可识别的人声）"
        logger.info("[刷B站] STT 转写 %s：%d 字（模型 %s）", bv, len(text),
                    getattr(prov, "provider_config", {}).get("id", "?"))
        return True, text
    except TimeoutError:
        return False, f"转写超过 {STT_TIMEOUT // 60} 分钟被掐断"
    except Exception as e:  # noqa: BLE001 - 一只片子转不动不影响整轮
        return False, f"转写失败：{type(e).__name__}: {str(e)[:200]}"
    finally:
        if dest is not None:
            Path(dest).unlink(missing_ok=True)
