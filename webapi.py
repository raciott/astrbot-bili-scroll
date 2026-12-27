"""WebUI 面板的后端：把「状态 / 日报 / 视频墙 / 跑一轮 / 扫码」开成插件 Web API。

页面侧只能走 `bridge.apiGet/apiPost`（AstrBot 的插件页面桥），所以这里不暴露原始
FastAPI 请求对象，一律 `json_response`。图片走 data URL —— 插件页面的静态资源带
path-token，直接拼 URL 反而麻烦。
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import re

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from . import duty
from .store import (
    HOME,
    beijing_now,
    day_key,
    in_window,
    last_round_day,
    logged_comments,
    next_window_gap,
    parse_windows,
    report_text,
    seen_path,
    status_snapshot,
)

PLUGIN = "bili_scroll"
IMG_DIR = HOME / "images"
MAX_IMAGE = 2 * 1024 * 1024
_PANEL_SETTINGS = (
    "providerId", "visionProviderId", "sttProviderId", "autoRound", "windows",
    "transcribe", "visionEnabled", "useRecommend", "keywords",
)

_BLOCK_RE = re.compile(r"(?m)^###\s+(BV[0-9A-Za-z]{5,})\s*(.*)$")
_TIER_RE = re.compile(r"档位[^:：]{0,4}[:：]\s*\*{0,2}\s*(值得看|可以看|不值当)")
_UP_RE = re.compile(r"UP\s*主?[^:：]{0,2}[:：]\s*([^\n|]{1,40})")
_LABEL_RE = re.compile(r"^\*{0,2}\s*(UP\s*主?|档位|链接|播放量|时长|字幕|结论|理由|小结)[^:：]{0,4}[:：]")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")


def _valid_window(part: str) -> bool:
    match = _WINDOW_RE.fullmatch(part.strip())
    if not match:
        return False
    sh, sm, eh, em = map(int, match.groups())
    return sh < 24 and eh < 24 and sm < 60 and em < 60


def _reco_blocks(text: str) -> list[dict]:
    """日报里每个 `### BV号 标题` 段落 → 一张卡片（档位 / UP / 理由）。"""
    out = []
    hits = list(_BLOCK_RE.finditer(text or ""))
    for i, m in enumerate(hits):
        body = text[m.end(): hits[i + 1].start()] if i + 1 < len(hits) else text[m.end():]
        up = _UP_RE.search(body)
        tier = _TIER_RE.search(body)
        reason = " ".join(
            ln.strip(" #-*\u3000") for ln in body.splitlines()
            if ln.strip() and "http" not in ln and not _LABEL_RE.match(ln.strip())
        )
        out.append({
            "bvid": m.group(1),
            "title": m.group(2).strip().strip("*#\u3000").strip(),
            "up": (up.group(1).strip() if up else ""),
            "tier": tier.group(1) if tier else "",
            "reason": reason[:160],
            "link": f"https://www.bilibili.com/video/{m.group(1)}",
        })
    return out


_HEAD_RE = re.compile(r"(?m)^#{2,4}\s")


def _block_raw(text: str, bvid: str) -> str:
    """日报里这只片子那一段的原文（含 `###` 行）——卡片只截 160 字，点开要看全的。"""
    for m in _BLOCK_RE.finditer(text or ""):
        if m.group(1) != bvid:
            continue
        nxt = _HEAD_RE.search(text, m.end())
        return text[m.start(): nxt.start() if nxt else len(text)].strip()
    return ""


def _cover_of(bvid: str) -> str:
    """这只片子有没有落过图（封面或抽帧），有就取最近那张的文件名。"""
    try:
        files = [p for p in IMG_DIR.glob(f"{bvid}_*") if p.is_file()]
    except OSError:
        return ""
    if not files:
        return ""
    try:
        return max(files, key=lambda p: p.stat().st_mtime).name
    except OSError:
        return ""


def _seen_rows(limit: int) -> list[dict]:
    p = seen_path()
    if not p.exists():
        return []
    rows = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) < 5 or not cells[0][:4].isdigit():
            continue
        rows.append({"date": cells[0], "bvid": cells[1], "title": cells[2],
                     "up": cells[3], "status": cells[4]})
    rows.sort(key=lambda r: (r["date"], r["bvid"]), reverse=True)
    return rows[:limit]


def _provider_option(provider, fallback_id: str = "") -> dict | None:
    config = getattr(provider, "provider_config", None)
    config = config if isinstance(config, dict) else {}
    config_id = config.get("id") or getattr(getattr(provider, "provider_config", None), "id", "")
    config_name = config.get("name") or config.get("provider") or getattr(
        getattr(provider, "provider_config", None), "name", "")
    pid = str(config_id or getattr(provider, "id", "") or fallback_id or "").strip()
    if not pid:
        return None
    name = str(config_name or getattr(provider, "name", "") or pid)
    return {"id": pid, "name": name}


def _chat_provider_options(ctx) -> list[dict]:
    manager = getattr(ctx, "provider_manager", None)
    instances = getattr(manager, "inst_map", {}) or {}
    if not isinstance(instances, dict):
        return []
    out = []
    for key, provider in instances.items():
        option = _provider_option(provider, str(key))
        if option:
            out.append(option)
    return out


def _stt_provider_options(ctx) -> list[dict]:
    try:
        providers = ctx.get_all_stt_providers() or []
    except Exception:  # noqa: BLE001 - 老版本没有 STT provider 列表
        providers = []
    out = []
    for provider in providers:
        option = _provider_option(provider)
        if option:
            out.append(option)
    return out


class Panel:
    """把手册里那些命令背后的数据开给页面；跑一轮用后台任务，别把 HTTP 请求挂住。"""

    def __init__(self, star, cfg_of, config=None) -> None:
        self.star = star
        self.cfg_of = cfg_of
        self.config = config if config is not None else getattr(star, "config", None)
        self.task: asyncio.Task | None = None
        self.last: dict = {}
        self._last_login_state = ""

    def busy(self) -> bool:
        """面板要看得见的"有轮在跑" —— 包括定时器或聊天里手动起的那轮，不只是自己点的。"""
        if self.task and not self.task.done():
            return True
        try:
            return bool(self.star.busy())
        except Exception:  # noqa: BLE001 - 版本对不上时退回自己那份判断
            return False

    def register(self) -> None:
        ctx = self.star.context
        routes = (
            (f"/{PLUGIN}/status", self.status, ["GET"]),
            (f"/{PLUGIN}/report", self.report, ["GET"]),
            (f"/{PLUGIN}/wall", self.wall, ["GET"]),
            (f"/{PLUGIN}/reco", self.reco, ["GET"]),
            (f"/{PLUGIN}/seen", self.seen, ["GET"]),
            (f"/{PLUGIN}/image", self.image, ["GET"]),
            (f"/{PLUGIN}/run", self.run, ["POST"]),
            (f"/{PLUGIN}/settings", self.settings, ["GET"]),
            (f"/{PLUGIN}/settings", self.save_settings, ["POST"]),
            (f"/{PLUGIN}/login/start", self.login_start, ["POST"]),
            (f"/{PLUGIN}/login/poll", self.login_poll, ["GET"]),
            (f"/{PLUGIN}/selfcheck", self.selfcheck, ["GET"]),
            (f"/{PLUGIN}/recheck", self.recheck, ["POST"]),
        )
        for route, handler, methods in routes:
            ctx.register_web_api(route, handler, methods, "刷B站 WebUI")
        logger.info("[刷B站][debug] 面板 API 注册完成 routes=%d config_available=%s",
                    len(routes), self.config is not None)

    # ========== 只读 ==========

    async def status(self):
        started = dt.datetime.now()
        try:
            cfg = self.cfg_of()
            snap = status_snapshot()
            windows = parse_windows(cfg.get("windows") or "")
            gap = next_window_gap(windows)
            snap.update({
                "quota": int(cfg.get("dailyQuota") or 3),
                "auto_round": bool(cfg.get("autoRound")),
                "enabled": bool(cfg.get("enabled")),
                "in_window": in_window(beijing_now(), windows) if windows else False,
                "next_gap": gap,
                "last_round": last_round_day(),
                "auto_comment": bool(cfg.get("autoComment")),
                "fav_folder": int(cfg.get("favFolderId") or 0),
                "comments_today": len(logged_comments()),
                "dm_mode": cfg.get("dmMode") or "off",
                "model": cfg.get("providerId") or "(跟会话走)",
                "vision": cfg.get("visionProviderId") or "(不转述)",
                "home": str(HOME),
                "running": self.busy(),
                "last_result": self.last,
            })
        except Exception:
            logger.exception("[刷B站][debug] API status failed")
            raise
        logger.info("[刷B站][debug] API status ok logged_in=%s running=%s quota=%d report_chars=%d elapsed_ms=%d",
                    snap["logged_in"], snap["running"], snap["quota_used"], snap["report_chars"],
                    int((dt.datetime.now() - started).total_seconds() * 1000))
        return json_response(snap)

    async def report(self):
        day = str(request.query.get("day") or "").strip()
        if day and not _DAY_RE.match(day):
            logger.warning("[刷B站][debug] API report rejected invalid day=%r", day[:32])
            return error_response("day 要写成 2026-12-21 这样")
        text = report_text(day or None)
        logger.info("[刷B站][debug] API report ok day=%s chars=%d", day or day_key(), len(text))
        return json_response({"day": day or day_key(), "text": text,
                              "items": _reco_blocks(text)})

    async def wall(self):
        days = max(1, min(int(request.query.get("days", 3, type=int) or 3), 30))
        cards, taken = [], set()
        try:
            now = beijing_now()
            for i in range(days):
                day = (now - dt.timedelta(days=i)).strftime("%Y-%m-%d")
                for item in _reco_blocks(report_text(day)):
                    if item["bvid"] in taken:
                        continue
                    taken.add(item["bvid"])
                    cards.append({**item, "day": day, "cover": _cover_of(item["bvid"])})
        except Exception:
            logger.exception("[刷B站][debug] API wall failed days=%d", days)
            raise
        logger.info("[刷B站][debug] API wall ok days=%d cards=%d", days, len(cards))
        return json_response({"days": days, "cards": cards})

    async def reco(self):
        """点开卡片看完整判断：返回这只 BV 在日报里那一段的原文。"""
        bvid = str(request.query.get("bvid") or "").strip()
        if not re.fullmatch(r"BV[0-9A-Za-z]{5,}", bvid):
            return error_response("bvid 要写成 BV1xx411c7mD 这样")
        day = str(request.query.get("day") or "").strip()
        if day and not _DAY_RE.match(day):
            return error_response("day 要写成 2026-12-21 这样")
        day = day or day_key()
        raw = _block_raw(report_text(day), bvid)
        if not raw:
            return error_response(f"{day} 的日报里没有 {bvid} 这一段", status_code=404)
        item = next((i for i in _reco_blocks(raw) if i["bvid"] == bvid), {})
        return json_response({
            "day": day, "bvid": bvid, "text": raw, "cover": _cover_of(bvid),
            "title": item.get("title", ""), "up": item.get("up", ""),
            "tier": item.get("tier", ""), "link": f"https://www.bilibili.com/video/{bvid}",
        })

    async def seen(self):
        limit = request.query.get("limit", 40, type=int)
        return json_response({"rows": _seen_rows(max(1, min(int(limit or 40), 300)))})

    async def settings(self):
        """面板只读取少量可安全编辑的设置，不把整个插件配置透给页面。"""
        try:
            cfg = self.cfg_of()
            providers = _chat_provider_options(self.star.context)
            stt_providers = _stt_provider_options(self.star.context)
            logged_in = status_snapshot()["logged_in"]
        except Exception:
            logger.exception("[刷B站][debug] API settings failed")
            raise
        logger.info("[刷B站][debug] API settings ok logged_in=%s chat_providers=%d stt_providers=%d",
                    logged_in, len(providers), len(stt_providers))
        return json_response({
            "values": {key: cfg.get(key) for key in _PANEL_SETTINGS},
            "providers": providers,
            "stt_providers": stt_providers,
            "logged_in": logged_in,
        })

    async def save_settings(self):
        """仅允许更新明确列出的面板设置，并验证模型 ID。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - request 解析失败按空请求处理
            body = {}
        data = body.get("settings") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            logger.warning("[刷B站][debug] API settings.save rejected settings_type=%s",
                           type(data).__name__)
            return error_response("settings 必须是对象")
        unknown = set(data) - set(_PANEL_SETTINGS)
        if unknown:
            logger.warning("[刷B站][debug] API settings.save rejected unknown_keys=%s",
                           ",".join(sorted(str(key)[:40] for key in unknown)[:8]))
            return error_response("包含不允许修改的设置项")

        chat_ids = {item["id"] for item in _chat_provider_options(self.star.context)}
        stt_ids = {item["id"] for item in _stt_provider_options(self.star.context)}
        clean = {}
        try:
            for key, value in data.items():
                if key in {"providerId", "visionProviderId"}:
                    value = str(value or "").strip()
                    if value and value not in chat_ids:
                        return error_response(f"{key} 不是当前可用的对话模型")
                elif key == "sttProviderId":
                    value = str(value or "").strip()
                    if value and value not in stt_ids:
                        return error_response("sttProviderId 不是当前可用的语音转写模型")
                elif key in {"autoRound", "transcribe", "visionEnabled", "useRecommend"}:
                    if not isinstance(value, bool):
                        return error_response(f"{key} 必须是布尔值")
                elif key == "windows":
                    value = str(value or "").strip()
                    windows = parse_windows(value)
                    valid_parts = [part.strip() for part in value.split(",") if part.strip()]
                    if (len(value) > 120 or not windows or len(windows) != len(valid_parts)
                            or any(not _valid_window(part) for part in valid_parts)):
                        return error_response("谷时窗口格式无效，例如 12:00-14:00,18:00-09:00")
                elif key == "keywords":
                    if not isinstance(value, list) or len(value) > 30:
                        return error_response("关键词需要是最多 30 项的列表")
                    value = [str(item).strip()[:80] for item in value if str(item).strip()]
                clean[key] = value
        except (TypeError, ValueError) as e:
            logger.warning("[刷B站][debug] API settings.save invalid value %s: %s",
                           type(e).__name__, str(e)[:160])
            return error_response(f"设置值无效：{e}")

        try:
            for key, value in clean.items():
                self.config[key] = value
            self.config.save_config()
        except Exception as e:  # noqa: BLE001 - 保存失败向 UI 返回可读原因
            logger.exception("[刷B站][debug] API settings.save failed keys=%s", ",".join(clean))
            return error_response(f"保存失败：{type(e).__name__}: {e}")
        logger.info("[刷B站][debug] API settings.save ok keys=%s", ",".join(sorted(clean)))
        return json_response({"ok": True, "values": clean})

    async def image(self):
        """只吐 images/ 下我们自己在的那批图，名字由 `_dump` 决定。"""
        name = str(request.query.get("name") or "").strip()
        if not re.fullmatch(r"BV[0-9A-Za-z]{5,}_[a-z]{3,10}\d{0,3}\.(jpg|png|webp|gif)", name):
            return error_response("不是插件存过的图")
        path = (IMG_DIR / name).resolve()
        if not path.is_file() or path.parent != IMG_DIR.resolve():
            return error_response("图不在了", status_code=404)
        if path.stat().st_size > MAX_IMAGE:
            return error_response("图太大了")
        mime = {"jpg": "image/jpeg", "png": "image/png",
                "webp": "image/webp", "gif": "image/gif"}[path.suffix.lstrip(".")]
        data = base64.b64encode(path.read_bytes()).decode()
        return json_response({"data_url": f"data:{mime};base64,{data}", "name": name})

    # ========== 会动东西的 ==========

    async def run(self):
        if self.busy():
            logger.warning("[刷B站][debug] API run rejected another round is running")
            return json_response({"started": False, "reason": "已经有一轮在跑"})
        cfg = self.cfg_of()
        self.last = {}
        self.task = asyncio.create_task(self._round(cfg))
        logger.info("[刷B站][debug] API run accepted")
        return json_response({"started": True})

    async def _round(self, cfg) -> None:
        try:
            res = await self.star.run_round(cfg, trigger="WebUI")
        except Exception as e:  # noqa: BLE001 - 后台任务炸了也要留下能看的原因
            logger.exception("[刷B站] WebUI 这一轮炸了")
            res = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
        self.last = {k: v for k, v in res.items() if k != "report"}
        if self.last.get("report_chars") is None:
            self.last["report_chars"] = len(report_text())
        logger.info("[刷B站][debug] API run finished ok=%s produced=%s seconds=%s reason=%s",
                    res.get("ok"), res.get("produced"), res.get("seconds"),
                    str(res.get("reason") or "")[:180])

    async def login_start(self):
        logger.info("[刷B站][debug] API login.start requested")
        try:
            data = _as_dict(await _bili_login())
        except Exception as e:  # noqa: BLE001 - 连不上 B 站要说清出口，别只给个 :（
            logger.exception("[刷B站][debug] API login.start failed")
            return json_response({"status": "failed",
                                  "message": f"{type(e).__name__}: {e or '（无详情）'}"})
        if not data or data.get("status") != "qrcode_ready":
            logger.info("[刷B站][debug] API login.start result status=%s",
                        (data or {}).get("status", "invalid_response"))
            return json_response(data or {"status": "failed", "message": "登录没起来"})
        png = HOME / "qrcode_login.png"
        try:
            b64 = base64.b64encode(png.read_bytes()).decode()
            data["qrcode_data"] = f"data:image/png;base64,{b64}"
        except OSError:
            data["qrcode_data"] = ""
            logger.warning("[刷B站][debug] API login.start QR image file unavailable")
        data.pop("qrcode_image", None)
        data.pop("qrcode_terminal", None)
        logger.info("[刷B站][debug] API login.start ok qr_image=%s", bool(data["qrcode_data"]))
        return json_response(data)

    async def login_poll(self):
        try:
            data = _as_dict(await _bili_login_check()) or {"status": "unknown"}
            state = str(data.get("status") or "unknown")
            if state != self._last_login_state:
                logger.info("[刷B站][debug] API login.poll state=%s", state)
                self._last_login_state = state
            return json_response(data)
        except Exception as e:  # noqa: BLE001
            logger.exception("[刷B站][debug] API login.poll failed")
            return json_response({"status": "scanning", "message": f"暂时问不到：{e}"})

    async def selfcheck(self):
        return json_response({"text": await self.star._selfcheck()})

    async def recheck(self):
        """面板上催一次评论复核 —— 后台那 90 秒的复核已经排过了，这里是"我现在就要看"。

        最多 6 条、每条之间歇 0.7 秒，请求会挂十几秒；比让用户去翻日志快。
        """
        if not logged_comments():
            return json_response({"count": 0, "reason": "今天没有已发出的评论可复核"})
        try:
            n = await duty.recheck_comments(None, 0)
        except Exception as e:  # noqa: BLE001 - 复核失败要说得出原因，别让按钮点了没反应
            logger.exception("[刷B站] 面板复核失败")
            return json_response({"count": 0, "reason": f"{type(e).__name__}: {e}"})
        return json_response({"count": n})


def _as_dict(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


async def _bili_login():
    from . import bili_api

    return await bili_api.bili_login()


async def _bili_login_check():
    from . import bili_api

    return await bili_api.bili_login_check()
