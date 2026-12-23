"""值班轮的工具层：把 bili_api 的函数包成 AstrBot 的 FunctionTool，闸门在这里（不在提示词里）。

模型看不见的工具 = 不进 ToolSet；看见了也不一定能用 = dispatch 里再核一次配置。
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import mcp.types
from pydantic.dataclasses import dataclass as pdataclass

from astrbot.api import ToolSet
from astrbot.api import logger
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.agent.tool import FunctionTool

from . import vision
from .store import bili, bump_day_counter, day_counter, quota_used, strip_fences

CaptionFn = Callable[[str, list[str]], Awaitable[str]]

def _p(desc: str, typ: str = "string", default: Any = None, req: bool = True) -> dict:
    out: dict[str, Any] = {"type": typ, "description": desc}
    if default is not None:
        out["default"] = default
    if req:
        out["_req"] = True
    return out


def _schema(**props) -> dict:
    """_req 只是调用处标必填的记号，拼 schema 时要摘掉，别把它发给模型。"""
    fields, required = {}, []
    for key, raw in props.items():
        spec = dict(raw)
        if spec.pop("_req", False):
            required.append(key)
        fields[key] = spec
    out: dict[str, Any] = {"type": "object", "properties": fields}
    if required:
        out["required"] = required
    return out


_S_BVID = _p("视频 BV 号，如 BV1uNk1YxEJQ")


def _to_uid(raw) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def _as_dict(text) -> dict:
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _seconds(raw) -> list[int]:
    """"30,120" → [30, 120]；模型写歪了就当没写。"""
    out = []
    for part in re.split(r"[,\s;、]+", str(raw or "")):
        try:
            n = int(float(part))
        except ValueError:
            continue
        if n >= 0:
            out.append(n)
    return out[:6]


def _dur_seconds(raw) -> int:
    """B站 有的接口回秒数、有的回 "12:34" / "1:02:03" —— 统一成秒；认不出就 0（不当短，免得误杀）。"""
    if isinstance(raw, (int, float)):
        return int(raw)
    s = str(raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if len(parts) not in (2, 3) or not all(p.strip().isdigit() for p in parts):
        return 0
    n = 0
    for p in parts:
        n = n * 60 + int(p)
    return n


# kind -> (description, parameters json-schema)
TOOL_SPECS: dict[str, tuple[str, dict]] = {
    "search": (
        "按关键词搜 B 站视频，返回标题/BV号/UP主/时长/播放量/发布日期。",
        _schema(keyword=_p("关键词"), num=_p("返回条数，默认 8", "integer", 8, req=False),
                order=_p("排序：totalrank(综合)/pubdate(最新)/click(播放最多)/dm(弹幕多)", "string", "totalrank", req=False))),
    "recommend": (
        "取首页推荐流的片子（不用想关键词）。这是默认片源。",
        _schema(ps=_p("取几条，默认 30", "integer", 30, req=False))),
    "hot": (
        "当前热门视频榜。",
        _schema(pn=_p("页码", "integer", 1, req=False), ps=_p("每页几条", "integer", 20, req=False))),
    "rank": (
        "分区排行榜。category: all/tech(科技)/life(生活)/ent(娱乐)/fashion(时尚)/digital(数码) 等。",
        _schema(category=_p("分区，默认 all", "string", "all", req=False))),
    "video_info": (
        "看一只视频的详情：标题、简介、UP主、时长、播放、发布日期、有没有字幕。",
        _schema(bvid=_S_BVID)),
    "subtitle": (
        "读这只视频的**字幕原文**（判定主要靠它）。返回按时间排序的文本；没有人工字幕时会返回可用轨道说明。",
        _schema(bvid=_S_BVID)),
    "comments": (
        "看这只视频的热评，用来判断观众反应和有没有值得接的话头。",
        _schema(bvid=_S_BVID, num=_p("取几条，默认 30", "integer", 30, req=False))),
    "danmaku": (
        "看这只视频的弹幕（写评论前扫一眼，用**这条视频当场**的梗，别用通用梗）。",
        _schema(bvid=_S_BVID, num=_p("取几条，默认 30", "integer", 30, req=False))),
    "cover": (
        "看封面（最便宜的一眼）。返回里 caption 是对封面的文字描述。",
        _schema(bvid=_S_BVID)),
    "frames": (
        "从 B 站故事板里裁几帧看画面。没字幕的实机演示/教程类必须看画面再判，别只看封面就下结论。",
        _schema(bvid=_S_BVID, num=_p("取几帧，1-6，默认 3", "integer", 3, req=False),
                at=_p("盯哪几秒，逗号分隔，如 \"30,120\"；留空就均匀取", "string", "", req=False))),
    "transcribe_start": (
        "没字幕时，起一个后台语音转写任务，返回 job_id。转写慢，本轮可能出不来，下轮用 job_id 取。",
        _schema(bvid=_S_BVID)),
    "transcribe_result": (
        "按 job_id 取转写结果。没好会返回进度说明。",
        _schema(job_id=_p("transcribe_start 返回的 job_id"))),
    "seen_recent": (
        "查最近判过哪些片子（判重）。传 bvid 就只看那一只。",
        _schema(limit=_p("看最近多少行", "integer", 40, req=False), bvid=_p("只看某只视频", "string", "", req=False))),
    "seen_append": (
        "把判过的一只记进表：status 只能是 挑了 / 跳过 / 评论。每判完一只都要记，否则下轮会重复。",
        _schema(bvid=_S_BVID, title=_p("标题"), up=_p("UP 主"),
                status=_p("挑了 / 跳过 / 评论"), date=_p("YYYY-MM-DD，一般留空", "string", "", req=False))),
    "report_append": (
        "往今天的日报追加一段 markdown。推荐一条就写一行 `### BV号 标题` 开头（配额按这个数）。",
        _schema(text=_p("要追加的 markdown 内容"))),
    "digest_append": (
        "往本月归档追加一行：`日期 · BV号 · 标题 · UP · 一句话结论 · 链接`。挑中和跳过的都要记。",
        _schema(text=_p("要追加的内容"))),
    "paths": (
        "看这一轮能写的三个位置（日报 / 判重表 / 归档）在哪。",
        _schema()),
    "whoami": (
        "确认 B 站登录态和我是谁。",
        _schema()),
    "reply": (
        "给视频发评论（可选 @ 人）。只在配置开了「允许发评论」时可用，且要遵守章程的语感要求。",
        _schema(bvid=_S_BVID, text=_p("评论内容"),
                rpid=_p("回复某条评论的 id，0=直接评视频", "integer", 0, req=False),
                root=_p("楼中楼时那条评论所属的根评论 id，一般同 rpid；直接评填 0", "integer", 0, req=False))),
    "send_dm": (
        "发私信给「设置里指定的那个人」（500 字内）。收件人固定，你只能写正文。只在私信模式不是 off 时可用。",
        _schema(text=_p("私信内容"))),
    "dm_inbox": (
        "看私信收件箱：谁在最后等你说话（waiting=true 才是对方发了你没回）。"
        "只回设置里那个 UID，别回陌生人。",
        _schema(size=_p("每个会话取几条，默认 6", "integer", 6, req=False))),
    "received_replies": (
        "看别人在你评论下面回的话 —— 有人接话时值得再回一句，但每轮有上限。",
        _schema()),
}

# 哪些工具需要 B 站登录态（没登录就别给模型，省得它白花一轮）。
# ⚠️ 账本类不在这里：它们写的是插件自己的目录，不登录也得留着 ——
# 否则失败的一轮连"我看过什么"都记不下来，配额也就数不准了。
_NEEDS_LOGIN = {"subtitle", "comments", "danmaku", "transcribe_start", "transcribe_result",
                "whoami", "dm_inbox", "received_replies", "reply", "send_dm"}

# 开一只新片子的动作，用来数"这轮判了几只"
_JUDGE_KINDS = {"subtitle", "comments", "cover", "frames", "video_info", "transcribe_start", "danmaku"}

# 回的是"一片视频"的，出来先过一遍最短时长 / 排除词
_LIST_KINDS = {"search", "recommend", "hot", "rank"}

_RECO_HEAD_RE = re.compile(r"(?m)^###\s+(BV[0-9A-Za-z]{5,})")


_LEDGER_KINDS = {"seen_recent", "seen_append", "report_append", "digest_append", "paths"}


def public_name(kind: str) -> str:
    """模型看到的工具名：加前缀，免得跟别的插件撞，也更好认。"""
    return f"duty_{kind}" if kind in _LEDGER_KINDS else f"bili_{kind}"


@pdataclass
class _GateTool(FunctionTool[AstrAgentContext]):
    """通用壳：真正的执行在 RoundCtx.dispatch，闸门也在那。"""

    kind: str = ""

    async def call(self, context, **kwargs) -> str:  # noqa: ANN001
        rt = _CURRENT
        if rt is None:
            return json.dumps({"ok": False, "error": "不在值班轮里，工具不能单独用"}, ensure_ascii=False)
        return await rt.dispatch(self.kind, kwargs)


_CURRENT: "_Round | None" = None


@dataclass
class Round:
    """一轮的值班上下文：配置快照 + 配额计数 + 本轮记过的账。"""

    cfg: dict
    logged_in: bool = True
    vision_mode: str = "off"  # attach=直接给模型看图 / caption=转述成文字 / off=不看
    caption: CaptionFn | None = None
    judged: int = 0
    touched: set = field(default_factory=set)
    commented: int = 0
    commented_items: list[dict] = field(default_factory=list)
    max_videos: int = 6
    quota: int = 3
    allow_comment: bool = False
    allow_dm: bool = False
    mention: str = ""
    dm_uid: int = 0
    allow_transcribe: bool = False
    debug: bool = False
    search_num: int = 8
    search_pages: int = 1
    min_duration: int = 0
    exclude_words: tuple = ()
    comment_len: int = 0
    per_round_max: int = 5
    reply_per_round: int = 1
    dm_reply_per_day: int = 0
    reco_written: int = 0            # 这一轮往日报里新增了几条 ### BV
    saved_bvids: list = field(default_factory=list)   # 这一轮新增的 BV，收尾时自动进收藏夹
    threads_used: int = 0            # 这一轮回过几条别人的评论

    @classmethod
    def build(cls, cfg: dict, logged_in: bool, vision_mode: str, caption: CaptionFn | None) -> "Round":
        dm = str(cfg.get("dmMode") or "off").lower()
        return cls(
            cfg=cfg,
            logged_in=logged_in,
            vision_mode=vision_mode,
            caption=caption,
            max_videos=int(cfg.get("maxVideos", 6) or 6),
            quota=int(cfg.get("dailyQuota", 3) or 3),
            # 评论要同时满足两个条件：开了开关，且填了 @ 谁 —— 拿别人的号说话不能是默认值
            allow_comment=bool(cfg.get("autoComment")) and bool(str(cfg.get("mentionUser") or "").strip()),
            allow_dm=dm in {"only", "both"},
            mention=str(cfg.get("mentionUser") or "").strip(),
            dm_uid=_to_uid(cfg.get("dmUid")),
            allow_transcribe=bool(cfg.get("transcribe")),
            debug=bool(cfg.get("debugLog")),
            search_num=max(1, min(int(cfg.get("searchNum") or 8), 50)),
            search_pages=max(1, min(int(cfg.get("searchPages") or 1), 5)),
            min_duration=max(0, int(cfg.get("minDuration") or 0)),
            exclude_words=tuple(str(w).strip() for w in (cfg.get("excludeWords") or []) if str(w).strip()),
            comment_len=max(0, int(cfg.get("commentLength") or 0)),
            per_round_max=max(1, int(cfg.get("perRoundMax") or 5)),
            reply_per_round=max(0, int(cfg.get("replyPerRound") or 1)),
            dm_reply_per_day=max(0, int(cfg.get("dmReplyPerDay") or 0)),
        )

    def toolset(self) -> ToolSet:
        ts = ToolSet()
        for kind, (desc, params) in TOOL_SPECS.items():
            if not self._available(kind):
                continue
            ts.add_tool(_GateTool(name=public_name(kind), description=desc, parameters=params, kind=kind))
        return ts

    def _available(self, kind: str) -> bool:
        """闸门第一层：不该出现在工具列表里的，模型连名字都看不见。"""
        if kind in _NEEDS_LOGIN and not self.logged_in:
            return False
        if kind == "recommend":
            return bool(self.cfg.get("useRecommend", True))
        if kind in {"cover", "frames"}:
            return bool(self.cfg.get("visionEnabled", True)) and self.vision_mode != "off"
        if kind.startswith("transcribe"):
            return bool(self.cfg.get("transcribe", False))
        if kind == "reply":
            return bool(self.allow_comment)
        if kind == "send_dm":
            return bool(self.allow_dm and self.dm_uid)
        if kind == "dm_inbox":
            return bool(self.allow_dm or self.cfg.get("dmWatch"))
        if kind == "received_replies":
            return bool(self.allow_comment and self.cfg.get("replyToComments"))
        return True

    async def dispatch(self, kind: str, args: dict) -> Any:
        if self.debug:
            logger.info("[刷B站] tool %s(%s)", kind, json.dumps(args, ensure_ascii=False)[:160])
        if kind in _JUDGE_KINDS:
            bv = str(args.get("bvid") or "")
            if bv:
                if bv not in self.touched and len(self.touched) >= self.max_videos:
                    return (f"这轮已经碰过 {len(self.touched)} 只片子，到上限了。"
                            "别再开新片，把日报写完、给一句收尾就停。")
                self.touched.add(bv)
                self.judged = len(self.touched)
        if kind in {"cover", "frames"}:
            return await self._vision(kind, args)
        if kind in _LEDGER_KINDS:
            return self._ledger(kind, args)
        if kind in {"reply", "send_dm"}:
            return await self._write(kind, args)
        return await self._read(kind, args)

    # ---- 只读 ----
    async def _read(self, kind: str, args: dict) -> str:
        fn = {
            "search": lambda: self._search(args),
            "recommend": lambda: bili.bili_recommend(int(args.get("ps") or self.cfg.get("recommendCount", 30))),
            "hot": lambda: bili.bili_hot_videos(int(args.get("pn") or 1), int(args.get("ps") or 20)),
            "rank": lambda: bili.bili_rank(str(args.get("category") or "all")),
            "video_info": lambda: bili.bili_video_info(args.get("bvid", "")),
            "subtitle": lambda: bili.bili_subtitle(args.get("bvid", "")),
            "comments": lambda: bili.bili_comments(args.get("bvid", ""), int(args.get("num") or 30)),
            "danmaku": lambda: bili.bili_danmaku(args.get("bvid", ""), int(args.get("num") or 30)),
            "transcribe_start": lambda: bili.bili_transcribe_start(args.get("bvid", "")),
            "transcribe_result": lambda: bili.bili_transcribe_result(args.get("job_id", "")),
            "whoami": lambda: bili.bili_check_credential(),
            "dm_inbox": lambda: bili.bili_dm_inbox(0, int(args.get("size") or 6)),
            "received_replies": lambda: bili.bili_received_replies(),
        }.get(kind)
        if fn is None:
            return json.dumps({"ok": False, "error": f"没有这个工具：{kind}"}, ensure_ascii=False)
        try:
            out = await fn()
        except Exception as e:  # noqa: BLE001 - 一只片子取不到不该毁掉整轮
            logger.warning("[刷B站] 工具 %s 炸了：%s: %s", kind, type(e).__name__, e)
            return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        if kind in _LIST_KINDS:
            out = self._screen(out)
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)

    async def _search(self, args: dict) -> str:
        """按设置把「每个关键词几条 / 翻几页」拼起来 —— 模型传的 num 优先。"""
        kw = str(args.get("keyword") or "").strip()
        num = int(args.get("num") or self.search_num)
        order = str(args.get("order") or "totalrank")
        if self.search_pages <= 1:
            return await bili.bili_search(kw, num, order, 1)
        rows, seen, err = [], set(), ""
        for pn in range(1, self.search_pages + 1):
            data = _as_dict(await bili.bili_search(kw, num, order, pn)) or {}
            if not data.get("videos"):
                err = str(data.get("error") or data.get("message") or "")
                break
            for v in data["videos"]:
                bv = str(v.get("bvid") or "")
                if bv and bv not in seen:
                    seen.add(bv)
                    rows.append(v)
        return json.dumps({"keyword": kw, "count": len(rows), "pages": pn,
                           "videos": rows, **({"error": err} if err and not rows else {})},
                          ensure_ascii=False)

    def _screen(self, out):
        """片源列表过一遍「最短时长」和「排除词」——这两条是设置里的主人在划界线，不是建议。"""
        if not isinstance(out, str):
            return out
        data = _as_dict(out)
        if not data or not isinstance(data.get("videos"), list):
            return out
        keep, cut = [], {"短": 0, "词": 0}
        for v in data["videos"]:
            if self.min_duration and _dur_seconds(v.get("duration")) and _dur_seconds(v.get("duration")) < self.min_duration:
                cut["短"] += 1
                continue
            hay = f"{v.get('title') or ''} {v.get('author') or v.get('up') or ''}"
            if any(w in hay for w in self.exclude_words):
                cut["词"] += 1
                continue
            keep.append(v)
        data["videos"] = keep
        data["count"] = len(keep)
        if cut["短"] or cut["词"]:
            data["screened"] = (f"按设置滤掉 {cut['短']} 条短于 {self.min_duration} 秒的、"
                                f"{cut['词']} 条命中排除词的 —— 这些是被主人排除的，别再想办法找回来")
        return json.dumps(data, ensure_ascii=False, default=str)

    async def _vision(self, kind: str, args: dict) -> Any:
        bvid = str(args.get("bvid") or "")
        if not bvid:
            return json.dumps({"ok": False, "error": "bvid 是空的"}, ensure_ascii=False)
        num = int(args.get("num") or 3)
        at = _seconds(args.get("at"))
        if self.vision_mode == "attach":
            # runner 会把 ImageContent 缓存下来给下一步的模型看，比转述保真
            raw = await (bili.bili_cover(bvid) if kind == "cover"
                         else bili.bili_frames(bvid, num, at or None))
            return mcp.types.CallToolResult(content=list(raw))
        res = await vision.look(bvid, "cover" if kind == "cover" else "frames", num, self.caption, at or None)
        return json.dumps(res, ensure_ascii=False, default=str)

    # ---- 账本 ----
    def _ledger(self, kind: str, args: dict) -> str:
        if kind == "seen_recent":
            return bili.duty_seen_recent(int(args.get("limit") or 40), str(args.get("bvid") or ""))
        if kind == "paths":
            return bili.duty_paths()
        if kind == "seen_append":
            return bili.duty_seen_append(args.get("bvid", ""), args.get("title", ""),
                                         args.get("up", ""), args.get("status", "跳过"),
                                         args.get("date", ""))
        if kind == "digest_append":
            return bili.duty_digest_append(args.get("text", ""))
        text = str(args.get("text") or "")
        # 只挡「新增的 ### BV 行」超配额 —— 收尾、跳过说明、失败交代这些还得写得出去，
        # 否则失败的一轮在日报里一个字都留不下（章程的"保底"就落空了）。
        new_bvs = [m.group(1) for m in _RECO_HEAD_RE.finditer(strip_fences(text))]
        adding = len(new_bvs)
        used = quota_used()
        if adding and used + adding > self.quota:
            left = max(0, self.quota - used)
            return (f"今天已推荐 {used} 条，配额 {self.quota} 只剩 {left} 条，"
                    f"这段里有 {adding} 个 `### BV` 行，超了。"
                    "把多余的改成普通段落（不带 ###）或者干脆别写，只留放得下的那几条。")
        if adding and self.reco_written + adding > self.per_round_max:
            return (f"这一轮已经写了 {self.reco_written} 条推荐，单轮上限 {self.per_round_max} 条 —— "
                    "剩下的记进判重表就好，别硬塞进今天的日报。")
        out = bili.duty_report_append(text)
        if adding:
            self.reco_written += adding
            self.saved_bvids.extend(new_bvs)
        return out

    # ---- 写操作 ----
    async def _write(self, kind: str, args: dict) -> str:
        if kind == "reply":
            if not self.allow_comment:
                return json.dumps({"ok": False, "error": "没开「允许发评论」"}, ensure_ascii=False)
            into_thread = int(args.get("rpid") or 0) > 0
            if into_thread:
                if not self.cfg.get("replyToComments"):
                    return json.dumps({"ok": False, "error": "没开「回别人评论」"}, ensure_ascii=False)
                if self.threads_used >= self.reply_per_round:
                    return json.dumps({"ok": False,
                                       "error": f"这轮回评上限 {self.reply_per_round} 条用完了"},
                                      ensure_ascii=False)
            elif self.commented >= int(self.cfg.get("commentMaxPerRound") or 1):
                return json.dumps({"ok": False, "error": "本轮评论条数用完了"}, ensure_ascii=False)
            text = str(args.get("text") or "")
            if self.comment_len and len(text) > self.comment_len:
                return json.dumps({"ok": False,
                                   "error": f"评论 {len(text)} 字，超过设置里的上限 {self.comment_len} 字"
                                            "—— 砍到一句半以内再发"}, ensure_ascii=False)
            if self.mention and not re.search(r"@\s*" + re.escape(self.mention), text):
                # B站 只认 `@昵称` 紧挨着的写法，漏了等于没通知到人
                text = f"{text}\n@{self.mention}"
            out = await self._read_with_guard(bili.bili_reply(args.get("bvid", ""), text,
                                                              int(args.get("rpid") or 0),
                                                              int(args.get("root") or 0)))
            data = _as_dict(out)
            if data.get("ok"):
                if into_thread:
                    self.threads_used += 1
                else:
                    self.commented += 1
                self.commented_items.append({"bvid": args.get("bvid", ""), "text": text,
                                             "root": int(args.get("root") or 0),
                                             "rpid": data.get("rpid") or data.get("rpid_str") or ""})
            return out
        if not self.allow_dm:
            return json.dumps({"ok": False, "error": "私信模式是 off"}, ensure_ascii=False)
        if not self.dm_uid:
            return json.dumps({"ok": False, "error": "没填「私信给谁」（UID）"}, ensure_ascii=False)
        if self.dm_reply_per_day and day_counter("dm-reply") >= self.dm_reply_per_day:
            return json.dumps({"ok": False,
                               "error": f"今天私信已经发过 {day_counter('dm-reply')} 条，到上限了"
                                        f"（{self.dm_reply_per_day} 条）"}, ensure_ascii=False)
        # 收件人固定在设置里，不由模型传 —— 免得它拿用户的号去私信陌生人
        out = await self._read_with_guard(bili.bili_send_message(self.dm_uid,
                                                                str(args.get("text") or "")))
        data = _as_dict(out)
        if data.get("success") or data.get("ok"):
            bump_day_counter("dm-reply")
        return out

    async def _read_with_guard(self, coro) -> str:  # noqa: ANN001
        try:
            out = await coro
        except Exception as e:  # noqa: BLE001
            logger.warning("[刷B站] 写操作炸了：%s: %s", type(e).__name__, e)
            return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)


def start_round(rt: Round) -> ToolSet:
    global _CURRENT
    _CURRENT = rt
    return rt.toolset()


def end_round() -> None:
    global _CURRENT
    _CURRENT = None
