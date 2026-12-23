"""一轮值班：拼章程 → 跑 agent 循环 → 送日报。"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.provider.capabilities import supports_modality
from astrbot.core.star.context import Context

from . import stt
from . import tools as bili_tools
from .store import (CHARTER_DIR, HOME, RunLock, bili, day_counter, day_key, log_comments,
                    logged_comments, prune_seen, quota_used, replace_section, report_text,
                    status_snapshot, stub_report)
from .util import deliver_report

MAX_STEPS = 40
TOOL_TIMEOUT = 120
ROUND_TIMEOUT = 25 * 60            # 设置里没填 runTimeoutMinutes 时用这个
RECHECK_AFTER = 90                 # 发完评论隔这么久去复核：B站 有审核延迟，立刻查必然"没查到"

CHARTER_SRC = Path(__file__).parent / "prompts" / "duty.md"

_bg_tasks: set = set()             # 后台任务要强引用着，不然会被 GC 悄悄收掉（踩过）


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def ensure_charter() -> Path:
    """用户改过就留他那份，新版另存 duty.md.new —— 别覆盖掉人家自己写的章程。"""
    target = CHARTER_DIR / "duty.md"
    default = CHARTER_SRC.read_text(encoding="utf-8")
    ledger = CHARTER_DIR / "duty.sha256"
    if not target.exists():
        target.write_text(default, encoding="utf-8", newline="\n")
        ledger.write_text(_sha(default), encoding="utf-8")
        return target
    mine = _sha(target.read_text(encoding="utf-8", errors="replace"))
    known = ledger.read_text(encoding="utf-8").strip() if ledger.exists() else ""
    if mine == _sha(default):
        return target
    if mine == known:
        # 装完一字没改 ⇒ 升上去是安全的。以前这里直接 return，
        # 结果从没动过章程的人永远拿着旧版判定口径 ✗
        target.write_text(default, encoding="utf-8", newline="\n")
        ledger.write_text(_sha(default), encoding="utf-8")
        logger.info("[刷B站] 章程跟着插件升到新版（你没改过它）")
        return target
    (CHARTER_DIR / "duty.md.new").write_text(default, encoding="utf-8", newline="\n")
    return target


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def charter_text(extra: str = "", persona: str = "") -> str:
    body = ensure_charter().read_text(encoding="utf-8", errors="replace")
    tail = []
    if str(persona or "").strip():
        tail.append("## 你是谁\n" + str(persona).strip())
    if str(extra or "").strip():
        tail.append("## 主人的额外偏好\n" + str(extra).strip())
    return "\n\n".join([body] + tail) + "\n" if tail else body


def build_event(ctx: Context, umo: str, prompt: str) -> AgentWakeupEvent | None:
    """没有来自聊天窗的消息也要能跑一轮：自己造一个 wake-up 事件。"""
    try:
        session = MessageSession.from_str(umo)
    except (ValueError, IndexError):
        logger.warning("[刷B站] 会话标识格式不对：%s（应为 platform:type:session_id）", umo)
        return None
    platform = ctx.get_platform_inst(session.platform_id)
    if platform is None:
        logger.warning("[刷B站] 没有叫 %s 的平台，发不到 %s", session.platform_id, umo)
        return None
    return AgentWakeupEvent(
        context=ctx,
        session=session,
        platform_meta=platform.meta(),
        prompt=prompt,
        source="plugin",
        source_id="bili_scroll",
    )


def _id_of(ctx: Context, provider: Any) -> str:
    for key, inst in getattr(ctx.provider_manager, "inst_map", {}).items():
        if inst is provider:
            return key
    return ""


async def resolve_provider(ctx: Context, cfg: dict, umo: str) -> tuple[str, Any]:
    """设置里指定的模型 → 该会话在用的模型 → 第一个可用的。返回 (id, 实例)。"""
    pid = str(cfg.get("providerId") or "").strip()
    if pid:
        return pid, await ctx.provider_manager.get_provider_by_id(pid)
    found = None
    if umo:
        try:
            pid = await ctx.get_current_chat_provider_id(umo)
        except Exception:  # noqa: BLE001 - 会话没记录过模型时取不到
            pid = ""
        if pid:
            found = await ctx.provider_manager.get_provider_by_id(pid)
            if found is not None:
                return pid, found
    found = ctx.get_using_provider(umo or None)
    if found is not None:
        return _id_of(ctx, found), found
    return "", None


def make_caption(ctx: Context, cfg: dict):
    """没配看图模型就返回 None —— 上层据此把看图工具整个摘掉。"""
    vp = str(cfg.get("visionProviderId") or "").strip()
    if not vp:
        return None

    async def cap(prompt: str, paths: list[str]) -> str:
        resp = await ctx.llm_generate(chat_provider_id=vp, prompt=prompt, image_urls=paths)
        return getattr(resp, "completion_text", "") or ""

    return cap


async def run_round(ctx: Context, cfg: dict, *, trigger: str = "手动", umo: str = "") -> dict:
    """跑一轮。返回 {ok, produced, reason?, delivered, seconds, ...}。

    ⚠️ `ok=False` = 这一轮崩了/被掐了；`ok=True, produced=False` = 跑完了但日报没变长。
    自动跑那边两种都要**重试**，别把失败算成"今天跑过了"（这是从 DSH 那边学来的教训）。
    """
    started = dt.datetime.now()
    lock = RunLock()
    if not lock.acquire():
        return {"ok": False, "reason": "已经有一轮在跑，这轮跳过", "seconds": 0}

    target = str(umo or cfg.get("targetUmo") or "").strip()
    level = str(cfg.get("reportLevel") or "full").lower()
    try:
        snap = status_snapshot()
        pid, prov = await resolve_provider(ctx, cfg, target)
        if not pid:
            return {"ok": False, "reason": "没有可用的对话模型：去 AstrBot 加一个，或在设置里选「值班模型」",
                    "seconds": _elapsed(started)}

        can_see = bool(prov is not None and supports_modality(prov, "image"))
        if not can_see and cfg.get("visionEnabled", True):
            can_see = False
        caption = None if can_see else make_caption(ctx, cfg)
        if can_see:
            mode = "attach"
        elif caption is not None:
            mode = "caption"
        else:
            mode = "off"

        # 转写后端：设置里有 STT 模型就接上去；没有就别拦着（本地 asr.py 那条路仍然通）
        bili_hook = ""
        if cfg.get("transcribe"):
            stt_id = str(cfg.get("sttProviderId") or "").strip()
            if stt_id:
                bili.set_stt_hook(lambda bv: stt.transcribe(ctx, stt_id, bv))
                bili_hook = f"STT {stt_id}"
            else:
                bili_hook = "本地 asr.py（没选「语音转写模型」）"

        rt = bili_tools.Round.build(cfg, snap["logged_in"], mode, caption)
        tools = bili_tools.start_round(rt)
        before = len(report_text())
        try:
            event = build_event(ctx, target or FALLBACK_UMO, f"[{trigger}] 开始今天这轮值班。")
            if event is None:
                return {"ok": False, "reason": "造不出投递会话：在设置里选一个「日报发到哪个会话」",
                        "seconds": _elapsed(started)}
            resp = await asyncio.wait_for(
                ctx.tool_loop_agent(
                    event=event,
                    chat_provider_id=pid,
                    prompt=_round_input(cfg, snap, mode, rt, bili_hook),
                    tools=tools,
                    system_prompt=charter_text(cfg.get("charterAppend", ""),
                                               cfg.get("personaPrompt", "")),
                    max_steps=MAX_STEPS,
                    tool_call_timeout=TOOL_TIMEOUT,
                ),
                timeout=_round_timeout(cfg),
            )
        finally:
            bili_tools.end_round()

        after = report_text()
        produced = len(after) > before
        if not produced and level != "off":
            stub_report(f"{trigger}这一轮没往日报里写任何东西"
                        f"（{(getattr(resp, 'completion_text', '') or '')[:120] or '模型没留话'}）",
                        "跑完判重表新增 " + str(len(rt.touched)) + " 只；详情看 AstrBot 日志里的 [刷B站]")
            after = report_text()
        delivered = await deliver_report(ctx, target, after) if produced and target else False
        if produced:
            _note_delivery(rt, delivered, trigger)
        _finish_round(ctx, cfg, rt, produced)
        return {
            "ok": True,
            "produced": produced,
            "delivered": delivered,
            "judged": len(rt.touched),
            "commented": rt.commented,
            "recheck": bool(rt.commented_items),
            "vision_mode": mode,
            "quota_used": quota_used(),
            "seconds": _elapsed(started),
            "model": pid,
            "report": after,
            "note": (getattr(resp, "completion_text", "") or "")[:200] if resp else "",
        }
    except TimeoutError:
        limit = _round_timeout(cfg)
        logger.warning("[刷B站] 一轮超过 %s 秒，掐了", limit)
        if level != "off":
            stub_report(f"超过 {limit // 60} 分钟被掐断（设置里「一轮最多跑几分钟」可调大）")
        return {"ok": False, "reason": f"超过 {limit // 60} 分钟被掐断", "seconds": _elapsed(started)}
    except Exception as e:  # noqa: BLE001 - 一轮失败要留下能看懂的原因
        logger.exception("[刷B站] 这轮炸了")
        if level != "off":
            stub_report(f"{type(e).__name__}: {e}")
        return {"ok": False, "reason": f"{type(e).__name__}: {e}", "seconds": _elapsed(started)}
    finally:
        lock.release()
        bili.set_stt_hook(None)


def _round_timeout(cfg: dict) -> int:
    try:
        mins = int(cfg.get("runTimeoutMinutes") or 0)
    except (TypeError, ValueError):
        mins = 0
    return max(5, min(mins or ROUND_TIMEOUT // 60, 120)) * 60


def _finish_round(ctx: Context, cfg: dict, rt, produced: bool) -> None:
    """收尾三件宿主自己干的活：清判重表（先归档）、存收藏夹、复核评论。"""
    try:
        dropped = prune_seen(int(cfg.get("seenKeepDays") or 14))
        if dropped:
            logger.info("[刷B站] 判重表清了 %d 行（已抄进本月归档）", dropped)
    except Exception:  # noqa: BLE001 - 清不动表不影响这一轮的结果
        logger.exception("[刷B站] 清判重表失败")

    fid = int(cfg.get("favFolderId") or 0)
    if produced and fid > 0 and rt.saved_bvids:
        _spawn(_auto_fav(fid, rt.saved_bvids))
    if rt.commented_items:
        log_comments(rt.commented_items)
        _spawn(recheck_comments(rt.commented_items, RECHECK_AFTER))


async def _auto_fav(media_id: int, bvids: list) -> None:
    for bv in dict.fromkeys(bvids):                      # 去重且保持顺序
        try:
            data = _as_dict(await bili.bili_fav_add(bv, media_id))
            logger.info("[刷B站] 收藏夹 %s ← %s：%s", media_id, bv,
                        "已存" if data.get("ok") else data.get("error"))
        except Exception as e:  # noqa: BLE001 - 存不进收藏夹不该影响日报
            logger.warning("[刷B站] 存收藏夹失败 %s：%s", bv, e)
        await asyncio.sleep(1.2)


RECHECK_CACHE = HOME / "tmp" / "recheck.json"
RECHECK_KEEP_DAYS = 7


def _cached_visible() -> dict:
    """7 天内已经确认"公开可见"的 rpid 不再重复查 —— 面板上连点复核会打爆 B站 接口。"""
    try:
        raw = json.loads(RECHECK_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    floor = (dt.datetime.now() - dt.timedelta(days=RECHECK_KEEP_DAYS)).timestamp()
    return {k: v for k, v in raw.items() if isinstance(v, (int, float)) and v >= floor}


async def recheck_comments(items: list | None = None, delay: int = 0) -> int:
    """发完 90 秒去 B站 上把这条评论找出来 —— "接口回了成功" 不等于 "公开可见"。

    items 不给就从落盘的评论账上取今天的；返回写进行数的条数。
    """
    items = items if items is not None else logged_comments()
    if delay:
        await asyncio.sleep(delay)
    seen_ok, rows, cached = _cached_visible(), [], 0
    for it in items[:6]:
        bv, rid, root = str(it.get("bvid") or ""), int(it.get("rpid") or 0), int(it.get("root") or 0)
        if not bv or rid <= 0:
            rows.append(f"- `{bv or '?'}` 没拿到评论 id —— 复核不了（这轮自己的回执里就没有）")
            continue
        if str(rid) in seen_ok:
            cached += 1
            continue
        try:
            data = _as_dict(await bili.bili_verify_comment(bv, rid, root))
        except Exception as e:  # noqa: BLE001
            rows.append(f"- `{bv}` rpid **{rid}** —— 查不了：{type(e).__name__}: {str(e)[:80]}")
            continue
        visible = data.get("visible")
        if visible:
            seen_ok[str(rid)] = dt.datetime.now().timestamp()
        mark = "公开可见" if visible else ("没查到" if visible is None else "被藏了/仅自己可见")
        rows.append(f"- `{bv}` rpid **{rid}** —— {mark}"
                    + (f"（赞 {data.get('likes')}）" if visible else "")
                    + f" · 依据：{data.get('how') or '?'}")
        await asyncio.sleep(0.7)
    try:
        RECHECK_CACHE.parent.mkdir(parents=True, exist_ok=True)
        RECHECK_CACHE.write_text(json.dumps(seen_ok), encoding="utf-8")
    except OSError:
        pass
    if not rows:
        if cached:
            rows.append(f"- （{cached} 条最近已确认公开可见，没重复查）")
        else:
            return 0
    body = "\n".join(rows)
    if replace_section("评论复核", body + "\n\n> 「没查到」不等于没发出去：可能是排序、分页或还在审核。"):
        logger.info("[刷B站] 评论复核结果已写进日报（%d 条）", len(rows))
    return len(rows)


def _note_delivery(rt, delivered: bool, trigger: str) -> None:
    lines = [f"- 触发：{trigger} ｜ 碰过 {len(rt.touched)} 只，新增推荐 {rt.reco_written} 条",
             f"- 评论：{rt.commented} 条" + (f"（已排复核，{RECHECK_AFTER} 秒后查）" if rt.commented_items else ""),
             f"- 日报投递：{'已发到绑定会话' if delivered else '没发出去（只落在文件里）'}"]
    if rt.threads_used:
        lines.append(f"- 回评：{rt.threads_used} 条")
    replace_section("投递", "\n".join(lines))


def _as_dict(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        return {}


FALLBACK_UMO = "webchat:FriendMessage:bili-scroll"


def _elapsed(started: dt.datetime) -> int:
    return int((dt.datetime.now() - started).total_seconds())


def _round_input(cfg: dict, snap: dict, mode: str, rt, stt_backend: str = "") -> str:
    kws = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
    lines = [
        f"今天是 {day_key()}（北京时间）。",
        f"今天日报已写 {snap['quota_used']}/{rt.quota} 条推荐，近 14 天判过 {snap['seen_count']} 只片。",
        f"B 站登录态：{'有（uid ' + snap['uid'] + '）' if snap['logged_in'] else '没有 —— 字幕/评论/弹幕取不到，先 bili_login 之外就只写日报' }。",
    ]
    if cfg.get("useRecommend", True):
        lines.append("片源：先用 bili_recommend 取首页推荐，别一上来就搜。")
    if kws:
        lines.append(f"也可以按这些关键词补搜（每个词 {rt.search_num} 条"
                     + (f"、翻 {rt.search_pages} 页" if rt.search_pages > 1 else "") + "）："
                     + "、".join(kws[:12]))
    if rt.min_duration:
        lines.append(f"短于 {rt.min_duration} 秒的片子工具已经替你滤掉了，不用惦记它们。")
    if rt.exclude_words:
        lines.append("这些词命中标题或 UP 主的直接不选：" + "、".join(rt.exclude_words[:12]))
    lines.append({
        "attach": "看图工具（bili_cover / bili_frames）会把原图直接给你，看完再判。",
        "caption": "看图工具返回的是另一个模型对图的转述（字段 caption），不是原图。",
        "off": "这一轮看不了画面：没字幕又必须看画面的，记「跳过」并写明原因。",
    }[mode])
    lines.append(f"这一轮最多碰 {rt.max_videos} 只片子、最多写 {rt.per_round_max} 条推荐。"
                 "按章程办：判完一只立刻 duty_seen_append。")
    lines.append(_delivery_line(rt))
    if not rt.allow_transcribe:
        lines.append("转写没开：没字幕的演示类就靠画面，画面也说明不了就记「跳过（无字幕）」。")
    elif stt_backend.startswith("STT"):
        lines.append(f"转写走 {stt_backend}：没字幕就 bili_transcribe_start，本轮排上就行。")
    else:
        lines.append(f"转写后端：{stt_backend}（第一次用可能会说装不起来，那就照常记「跳过（无字幕）」）。")
    level = str(cfg.get("reportLevel") or "full").lower()
    if level == "light":
        lines.append("日报从简：每只片子只写「档位 + 一句话理由 + 链接」，别展开成长段。")
    lines.append(f"收藏夹归档：{'挑中的会自动存进收藏夹 ' + str(int(cfg.get('favFolderId') or 0)) + '，你不用管' if int(cfg.get('favFolderId') or 0) > 0 else '没设（设置里填「收藏夹 ID」就会自动存）'}")
    return "\n".join(lines)


def _delivery_line(rt) -> str:
    """把闸门算出来的结果讲给模型听 —— 它能用什么，取决于设置，不是它想不想。"""
    bits = []
    bits.append(f"公开评论：{'开（每轮最多 ' + str(int(rt.cfg.get('commentMaxPerRound') or 1)) + ' 条，正文末尾会自动 @' + rt.mention + '）' if rt.allow_comment else '关'}")
    if rt.allow_comment and rt.comment_len:
        bits.append(f"评论别超过 {rt.comment_len} 字")
    if rt.allow_comment and rt.cfg.get("replyToComments"):
        bits.append(f"回别人评论：开（每轮最多 {rt.reply_per_round} 条，"
                    "用 bili_received_replies 看谁接了话，回的时候带上 rpid/root）")
    dm = str(rt.cfg.get("dmMode") or "off").lower()
    if dm == "only":
        bits.append("私信：只发私信，一条公开评论都不要发" if rt.dm_uid else "私信：设置说要走私信，但没填 UID，发不了")
    elif dm == "both":
        bits.append("私信：评论之外再合并发一条" if rt.dm_uid else "私信：没填 UID，发不了")
    else:
        bits.append("私信：关")
    if (rt.allow_dm or rt.cfg.get("dmWatch")) and rt.dm_uid:
        left = ("不限" if not rt.dm_reply_per_day
                else str(max(0, rt.dm_reply_per_day - day_counter("dm-reply"))) + " 条")
        bits.append(f"私信收件箱：用 bili_dm_inbox 看主人在等你回什么，今天还能发 {left}")
    return "投递：" + "｜".join(bits) + "。"
