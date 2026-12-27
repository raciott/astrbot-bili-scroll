"""刷B站 —— AstrBot 插件入口。

一轮值班的形状和 DSH 版一致：谷时窗口里跑一次 agent 循环，读字幕判断，写日报，
可选发评论 @ 你。差别在投递：这里发到 AstrBot 的会话(IM)，不再是 DSH 的 WebUI。
"""

from __future__ import annotations

import asyncio
import json
import re

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

from . import duty, webapi
from .store import (
    HOME,
    MAX_WINDOW_TRIES,
    beijing_now,
    bili,
    day_key,
    in_window,
    last_round_day,
    logged_comments,
    manual_gate,
    mark_round_done,
    mark_window_done,
    next_window_gap,
    note_manual_run,
    note_window_try,
    parse_windows,
    prune_seen,
    quota_used,
    report_text,
    round_done,
    round_tries,
    seen_bvids,
    status_snapshot,
    window_key,
)
from .util import recommended

JOB_NAME = "bili-scroll-tick"
CRON_EVERY = "*/30 * * * *"
CMD_RE = re.compile(r"^(?:\S*?)\s*(?:/|＃|#)?\s*(刷B站|bili|b站值班)\s*(.*)$", re.I | re.S)
CFG_KEYS = ("enabled", "targetUmo", "providerId", "visionProviderId", "sttProviderId",
            "useRecommend", "keywords", "recommendCount", "searchNum", "searchPages", "maxVideos",
            "minDuration", "excludeWords", "autoRound", "windows", "dailyQuota", "perRoundMax",
            "seenKeepDays", "autoComment", "mentionUser", "commentMaxPerRound", "commentLength",
            "replyToComments", "replyPerRound", "favFolderId", "dmUid", "dmMode", "dmWatch",
            "dmReplyPerDay", "personaPrompt", "reportLevel", "runTimeoutMinutes",
            "manualMax", "manualCooldownMin", "transcribe", "visionEnabled", "charterAppend",
            "debugLog")


def _cfg_dict(cfg) -> dict:
    """self.config 是 dict 子类，但里面可能夹着 AstrBot 自己的对象；拷平一份给工具层用。"""
    out = {}
    for key in CFG_KEYS:
        try:
            out[key] = cfg.get(key)
        except Exception:  # noqa: BLE001 - 少一个键不该让整轮起不来
            out[key] = None
    if not out.get("windows"):
        out["windows"] = "12:00-14:00,18:00-09:00"
    if out.get("dailyQuota") is None:
        out["dailyQuota"] = 3
    if out.get("maxVideos") is None:
        out["maxVideos"] = 6
    return out


def _sub_of(text: str) -> str:
    """从 "/刷B站 跑一轮" 里取出 "跑一轮"；指令词不在开头时也认。"""
    m = CMD_RE.match((text or "").strip())
    if m:
        return re.sub(r"\s+", " ", m.group(2)).strip()
    head = (text or "").strip().split(" ", 1)
    return head[1].strip() if len(head) > 1 else ""


@register("bili_scroll", "Harlan", "0.3.1",
          "每天替你在 B 站值班：搜片、读字幕判断、写日报，可选评论并 @ 你。")
class BiliScroll(Star):
    def __init__(self, context: Context, config=None) -> None:
        super().__init__(context)
        self.config = config
        self._login_task: asyncio.Task | None = None
        self._round_task: asyncio.Task | None = None
        self._panel = webapi.Panel(self, lambda: _cfg_dict(self.config), self.config)

    # ========== 跑一轮的唯一入口 ==========

    def busy(self) -> bool:
        return bool(self._round_task and not self._round_task.done())

    async def run_round(self, cfg: dict, *, trigger: str, umo: str = "") -> dict:
        """定时器 / 手动命令 / WebUI 面板都走这里 —— 三个口径各判各的"有没有人在跑"，
        就能同时起两轮往同一份日报里写（面板那侧只挡得住自己）。"""
        cur = asyncio.current_task()
        if self.busy() and cur is not self._round_task:
            return {"ok": False, "collided": True, "reason": "已经有一轮在跑，这轮跳过", "seconds": 0}
        self._round_task = cur
        try:
            return await duty.run_round(self.context, cfg, trigger=trigger, umo=umo)
        finally:
            if self._round_task is cur:
                self._round_task = None

    # ========== 生命周期 ==========

    async def initialize(self) -> None:
        try:
            duty.ensure_charter()
        except Exception:  # noqa: BLE001 - 章程写不出来只让这一轮没章程，别把整个插件弄没
            logger.exception("[刷B站] 初始化章程失败")
        try:
            self._panel.register()
        except Exception:  # noqa: BLE001 - 面板起不来不该影响聊天侧的命令和定时器
            logger.exception("[刷B站] 注册 WebUI 接口失败")
        await self._register_tick()
        logger.info("[刷B站] 就位。数据目录 %s", HOME)

    async def terminate(self) -> None:
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        try:
            cm = self.context.cron_manager
            if cm is not None:
                for job in await cm.list_jobs():
                    if getattr(job, "name", "") == JOB_NAME:
                        await cm.delete_job(job.job_id)
        except Exception:  # noqa: BLE001 - 卸载时删不掉定时器不算错
            pass

    async def _register_tick(self) -> None:
        """cron 的 handler 不进数据库，进程重启后必须重新登记，否则定时任务永远不触发。"""
        cm = self.context.cron_manager
        if cm is None:
            logger.warning("[刷B站] 这个 AstrBot 没有定时器，自动跑用不了，只能手动 /刷B站 跑一轮")
            return
        for job in await cm.list_jobs():
            if getattr(job, "name", "") == JOB_NAME:
                try:
                    await cm.delete_job(job.job_id)
                except Exception:  # noqa: BLE001
                    pass
        try:
            await cm.add_basic_job(
                name=JOB_NAME,
                cron_expression=CRON_EVERY,
                handler=self._tick,
                description="刷B站：谷时窗口里自动跑一轮",
                timezone="Asia/Shanghai",
                enabled=True,
                persistent=True,
            )
        except Exception:  # noqa: BLE001 - 注册失败只影响自动跑
            logger.exception("[刷B站] 注册谷时定时器失败")

    async def _tick(self, **_payload) -> None:
        cfg = _cfg_dict(self.config)
        now = beijing_now()
        if not cfg.get("enabled") or not cfg.get("autoRound"):
            return
        key = window_key(now, parse_windows(cfg["windows"]))
        if not key or round_done(key):
            return                      # 不在谷时窗口里，或者这一档已经跑成了
        if round_tries(key) >= MAX_WINDOW_TRIES:
            mark_window_done(key)
            return
        if quota_used() >= int(cfg.get("dailyQuota") or 3):
            return
        if not cfg.get("targetUmo"):
            logger.info("[刷B站] 到谷时了但没设「日报发到哪个会话」，这轮不跑")
            return
        # ⚠️ 先跑、跑成了再记账：以前是开跑前就写"今天跑过了"，一次网络抖动当天就废了 ✗
        result = await self.run_round(cfg, trigger="谷时定时器")
        if result.get("collided"):
            return                      # 撞上手轮那一轮，不算这一档失败
        if result.get("produced"):
            mark_window_done(key)
            mark_round_done()
        else:
            n = note_window_try(key)
            logger.info("[刷B站] 谷时这档（%s）第 %d/%d 次没产出：%s", key, n, MAX_WINDOW_TRIES,
                        result.get("reason") or "日报没变长")
        logger.info("[刷B站] 定时器这轮结束：ok=%s 用了 %ss，产出=%s",
                    result.get("ok"), result.get("seconds"), result.get("produced"))

    # ========== 命令 ==========

    @filter.command("刷B站", alias={"bili", "b站值班"})
    async def main(self, event: AstrMessageEvent):
        sub = _sub_of(event.get_message_str())
        cfg = _cfg_dict(self.config)
        key = sub.split(" ", 1)[0].lower() if sub else ""

        if not sub or key in {"帮助", "help"}:
            yield event.plain_result(self._usage(cfg))
        elif key in {"状态", "status"}:
            yield event.plain_result(self._status_text(cfg))
        elif key == "登录":
            async for r in self._login(event):
                yield r
        elif key == "绑定":
            self.config["targetUmo"] = event.unified_msg_origin
            self.config.save_config()
            yield event.plain_result(f"好，以后日报发到这个会话：{event.unified_msg_origin}")
        elif key == "日报":
            body = report_text()
            yield event.plain_result(body or f"{day_key()} 还没有日报。")
        elif key in {"测一下", "自检", "check"}:
            yield event.plain_result(await self._selfcheck())
        elif key in {"跑一轮", "run", "现在跑"}:
            gate = manual_gate(int(cfg.get("manualMax") or 0),
                               int(cfg.get("manualCooldownMin") or 0))
            if self.busy():
                yield event.plain_result("已经有一轮在跑了，等它结束（几分钟）。")
            elif gate:
                yield event.plain_result(gate)
            else:
                note_manual_run()
                yield event.plain_result("开始跑了，一轮大概几分钟，别走开。")
                res = await self.run_round(cfg, trigger="手动", umo=event.unified_msg_origin)
                yield event.plain_result(self._round_summary(res))
        elif key in {"收藏夹", "fav"}:
            async for r in self._fav_folders(event):
                yield r
        elif key in {"复核", "复核评论"}:
            yield event.plain_result(await self._recheck_now())
        else:
            yield event.plain_result(f"不认识的操作「{sub}」。发 /刷B站 看能用哪些。")

    async def _fav_folders(self, event: AstrMessageEvent):
        try:
            data = _json_or_none(await bili.bili_fav_lists()) or {}
        except Exception as e:  # noqa: BLE001 - 列不出来多半是没登录
            yield event.plain_result(f"收藏夹列不出来：{type(e).__name__}: {e}")
            return
        if not data.get("ok"):
            yield event.plain_result(f"收藏夹列不出来：{data.get('error') or '未登录？先 /刷B站 登录'}")
            return
        folders = data.get("folders") or []
        if not folders:
            yield event.plain_result("这个号还没有收藏夹。在手机 B站 建一个再来看 id。")
            return
        now = int(str(self.config.get("favFolderId") or 0)) if self.config else 0
        lines = [f"{'→ ' if int(f['id']) == now else '  '}#{f['id']} {f['title']}（{f['count']} 条）"
                 for f in folders[:20]]
        lines.append("把要自动归档的那个 id 填进设置里的「收藏夹 ID」（填 0 = 不自动存）。")
        yield event.plain_result("我的收藏夹：\n" + "\n".join(lines))

    async def _recheck_now(self) -> str:
        """手动催一次评论复核 —— 后台那 90 秒的复核已经排过了，这里是"我现在就要看"。"""
        if not logged_comments():
            return "今天没有已发出的评论可复核（评论开关是关的，或者那一轮没抢到评论机会）。"
        n = await duty.recheck_comments(None, 0)
        return (f"复核完了，日报的「## 评论复核」里更新了 {n} 条。"
                "（已经确认过公开可见的不会重查；没查到也不等于没发出去。）")

    def _usage(self, cfg: dict) -> str:
        gap = next_window_gap(parse_windows(cfg.get("windows") or ""), beijing_now())
        nxt = "现在就在谷时窗口里" if gap == 0 else f"下一个谷时还有约 {gap} 分钟"
        return (
            "/刷B站 状态        看登录、配额、今天写了啥\n"
            "/刷B站 登录        出二维码，手机 B 站 App 扫\n"
            "/刷B站 测一下      不调模型，只验能不能连 B 站\n"
            "/刷B站 跑一轮      立刻跑一轮（几分钟）\n"
            "/刷B站 绑定        把当前会话设成日报投递目标\n"
            "/刷B站 日报        重发今天的日报\n"
            "/刷B站 收藏夹      列收藏夹 id，用来填「自动归档」\n"
            "/刷B站 复核        立刻复核今天发出去的评论\n\n"
            f"自动跑：{'开' if cfg.get('autoRound') else '关'}（{nxt}）｜"
            f"今天已自动跑：{last_round_day() or '没有'}｜"
            f"评论：{'开' if cfg.get('autoComment') else '关'}｜"
            f"私信：{cfg.get('dmMode') or 'off'}"
        )

    def _status_text(self, cfg: dict) -> str:
        s = status_snapshot()
        return "\n".join([
            f"登录：{'✓ uid ' + s['uid'] if s['logged_in'] else '✗ 还没扫码（/刷B站 登录）'}",
            f"今天：{s['today']}｜已推荐 {s['quota_used']}/{cfg.get('dailyQuota') or 3}"
            f"｜近 14 天判过 {s['seen_count']} 只",
            f"日报：{s['report_chars']} 字 → {s['report_path']}",
            f"模型：{cfg.get('providerId') or '(跟着会话走)'}"
            f"｜看图模型：{cfg.get('visionProviderId') or '(不用转述)'}",
            f"出口：{_proxy_desc()}",
            f"会话：{cfg.get('targetUmo') or '(没绑定，只能手动跑一轮时发当前会话)'}",
            f"章程：{duty.ensure_charter()}",
        ])

    def _round_summary(self, res: dict) -> str:
        if not res.get("ok"):
            return f"这轮没跑成：{res.get('reason')}"
        recs = recommended(res.get("report", ""))
        lines = [
            f"跑完了，{res.get('seconds')} 秒，看了 {res.get('judged')} 只。",
            f"模型：{res.get('model')}｜看图：{res.get('vision_mode')}",
            f"今天累计推荐 {res.get('quota_used')} 条｜评论 {res.get('commented')} 条",
            f"日报投递：{'已发' if res.get('delivered') else '没发出去'}",
        ]
        if recs:
            lines.append("今天推的：" + "、".join(f"{r['bvid']} {r['title'][:16]}" for r in recs[:6]))
        if res.get("note"):
            lines.append("模型收尾：" + res["note"][:120])
        return "\n".join(lines)

    # ========== 扫码登录 ==========

    async def _login(self, event: AstrMessageEvent):
        try:
            raw = await bili.bili_login()
        except Exception as e:  # noqa: BLE001 - 拿不到二维码要能说清为什么，别甩个 :（
            logger.warning("[刷B站] 生成二维码失败：%s: %s", type(e).__name__, e)
            yield event.plain_result(
                f"二维码没生成：{type(e).__name__}: {e or '（无详情）'}\n"
                f"当前出口：{_proxy_desc()}\n"
                "超时多半是这台机器连不上 B 站 —— 容器里要设 HTTPS_PROXY（或本插件的 BILI_PROXY），"
                "并且给企业代理 CA 建好信任。"
            )
            return
        data = _json_or_none(raw)
        if data is None:
            yield event.plain_result(f"登录没起来：{str(raw)[:300]}")
            return
        state = data.get("status")
        if state == "already_logged_in":
            yield event.plain_result("已经登录过了，不用重扫。要换号就先删 "
                                     f"{HOME / 'bili_credential.json'}")
            return
        if state != "qrcode_ready":
            yield event.plain_result(f"登录没起来：{data.get('message') or str(raw)[:300]}")
            return
        qr_path = data.get("qrcode_file") or ""
        if qr_path:
            try:
                yield event.image_result(qr_path)
            except Exception as e:  # noqa: BLE001 - 有些平台发不了图，下面还有文字兜底
                logger.warning("[刷B站] 二维码图片发不出去：%s", e)
                yield event.plain_result(f"这个会话发不了图片，二维码在这里：{qr_path}")
        yield event.plain_result(
            "用手机 B 站 App 扫上面这个码（180 秒内），扫完点确认，我会自己接着查。\n"
            "不想扫也可以直接在手机浏览器打开：" + str(data.get("qrcode_url") or "(取不到链接)")
        )
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        self._login_task = asyncio.create_task(self._poll_login(event.unified_msg_origin))

    async def _poll_login(self, umo: str) -> None:
        for _ in range(70):  # 3 秒一次，最多 ~210 秒，比二维码的 180 秒长一点
            await asyncio.sleep(3)
            try:
                raw = await bili.bili_login_check()
            except Exception as e:  # noqa: BLE001 - 检查失败下一轮再试
                logger.warning("[刷B站] 查登录状态失败：%s", e)
                continue
            data = _json_or_none(raw) or {}
            state = data.get("status")
            if state in {"scanning", "confirming", "no_session"}:
                continue
            if state == "done":
                uname = str(data.get("uname") or "")
                uid = str(data.get("uid") or "")
                who = "、".join(x for x in (uname, f"uid {uid}" if uid else "") if x)
                msg = f"登录上了 ✓{('（' + who + '）') if who else ''} 现在字幕、评论、私信都能用了。"
            elif state == "already_logged_in":
                msg = "已经登录过了 ✓"
            elif state == "timeout":
                msg = "二维码过期了，重新 /刷B站 登录。"
            else:
                msg = f"登录状态：{state} — {data.get('message', '')}"
            try:
                await self.context.send_message(umo, MessageChain().message(msg))
            except Exception as e:  # noqa: BLE001
                logger.warning("[刷B站] 登录结果发不出去：%s", e)
            return

    # ========== 自检（不调模型） ==========

    async def _selfcheck(self) -> str:
        lines = ["自检开始（不花模型的钱）："]
        snap = status_snapshot()
        lines.append(f"1. 登录态：{'✓ uid ' + snap['uid'] if snap['logged_in'] else '✗ 未登录（先 /刷B站 登录）'}")
        lines.append(f"2. 数据目录：{HOME}")

        bvid = ""
        try:
            raw_rec = await bili.bili_recommend(ps=6)
        except Exception as e:  # noqa: BLE001 - 连不上 B 站是最常见的一档，要说清出口
            raw_rec = None
            lines.append(f"3. 推荐流：✗ {type(e).__name__}: {e}（{_proxy_desc()}）")
        data = _json_or_none(raw_rec) if raw_rec is not None else None
        if data is None and raw_rec is not None:
            lines.append(f"3. 推荐流：✗ 返回不是 JSON → {str(raw_rec)[:160]}")
        elif data is not None and not data.get("ok"):
            lines.append(f"3. 推荐流：✗ {data.get('error') or str(data)[:160]}")
        elif data is not None:
            vids = data.get("videos") or []
            bvid = str(vids[0].get("bvid")) if vids else ""
            lines.append(f"3. 推荐流：✓ 取到 {len(vids)} 条" +
                         (f"（第一条 {bvid} {(vids[0].get('title') or '')[:20]}）" if vids else ""))

        if bvid:
            try:
                sub = _json_or_none(await bili.bili_subtitle(bvid)) or {}
            except Exception as e:  # noqa: BLE001 - 一只片子取不到不该让自检整段崩
                sub = {"error": f"{type(e).__name__}: {e}"}
            if sub.get("text"):
                lines.append(f"4. 字幕({bvid})：✓ {sub['segments']} 段，{len(sub['text'])} 字")
            else:
                lines.append(f"4. 字幕({bvid})：⚠ {sub.get('message') or sub.get('error') or '这只没字幕'}"
                             "（换一只再看，不代表链路坏了）")
            try:
                cov = await bili.bili_cover(bvid)
                kinds = [getattr(c, "type", "?") for c in cov] if isinstance(cov, list) else ["?"]
                lines.append(f"5. 封面：✓ 返回 {len(cov) if isinstance(cov, list) else 1} 段（{','.join(map(str, kinds))}）")
            except Exception as e:  # noqa: BLE001
                lines.append(f"5. 封面：✗ {type(e).__name__}: {e}")
        else:
            lines.append("4. 字幕 / 5. 封面：跳过（没有可试的 BV）")

        lines.append(f"6. 账本：判重表 {len(seen_bvids(14))} 条，今天推荐 {quota_used()} 条，"
                     f"清了过期 {prune_seen(int(self.config.get('seenKeepDays') or 14))} 行")
        lines.append(f"7. 章程：{duty.ensure_charter()}")
        lines.append("下一步：/刷B站 跑一轮 —— 这条会真调模型。")
        return "\n".join(lines)


def _proxy_desc() -> str:
    """这一轮 B 站请求实际走哪儿 —— 排障时最先要看的一行。"""
    proxy = str(getattr(bili, "_PROXY", "") or "").strip()
    return f"代理 {proxy}" if proxy else "直连（没设 HTTPS_PROXY / BILI_PROXY）"


def _json_or_none(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None
