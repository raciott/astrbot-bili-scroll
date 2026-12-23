"""工具层接线：设置键对账、闸门可见性、配额硬挡、写操作硬挡。全程不联网。

跑法（容器里）：python3 data/plugins/astrbot_plugin_bili_scroll/tests/probe_tools.py
"""

from __future__ import annotations

import asyncio
import json
import re

from _boot import PKG, ck, finish

from astrbot_plugin_bili_scroll import tools as T
from astrbot_plugin_bili_scroll import store as S

# ===== 0. 设置键对账：代码在读的键，schema 里必须都有 =====
# 少一个键的后果是 cfg.get() 永远拿到 None，功能静默失效 —— 设置页上看不见，日志里也不说。
schema = json.loads((PKG / "_conf_schema.json").read_text(encoding="utf-8"))
cfg_keys = re.findall(r'"([A-Za-z]+)"',
                      re.search(r"CFG_KEYS = \((.*?)\)",
                                (PKG / "main.py").read_text(encoding="utf-8"), re.S).group(1))
ck("CFG_KEYS 与 schema 键数一致", len(cfg_keys) == len(schema), (len(cfg_keys), len(schema)))
ck("代码在读的键 schema 都有", not [k for k in cfg_keys if k not in schema],
   [k for k in cfg_keys if k not in schema])
ck("schema 没有多余的键", not [k for k in schema if k not in cfg_keys],
   [k for k in schema if k not in cfg_keys])

# ===== 1. 每个 spec 都有处理分支 =====
whole = (PKG / "tools.py").read_text(encoding="utf-8")
ck("dispatch 覆盖全部工具", all(f'"{k}"' in whole for k in T.TOOL_SPECS),
   [k for k in T.TOOL_SPECS if f'"{k}"' not in whole])

CFG = {
    "enabled": True, "targetUmo": "x", "providerId": "", "visionProviderId": "",
    "sttProviderId": "", "useRecommend": True, "keywords": ["AI", "  ", "键盘"],
    "recommendCount": 30, "searchNum": 8, "searchPages": 99, "maxVideos": 6,
    "minDuration": 60, "excludeWords": ["直播回放", "", "广告"], "autoRound": True,
    "windows": "12:00-14:00", "dailyQuota": 3, "perRoundMax": 5, "seenKeepDays": 14,
    "autoComment": False, "mentionUser": "", "commentMaxPerRound": 1, "commentLength": 80,
    "replyToComments": False, "replyPerRound": 1, "favFolderId": 0, "dmUid": "",
    "dmMode": "off", "dmWatch": False, "dmReplyPerDay": 0, "reportLevel": "full",
    "runTimeoutMinutes": 25, "manualMax": 0, "manualCooldownMin": 0,
    "transcribe": False, "visionEnabled": True, "debugLog": False,
}

# ===== 2. 默认全关：拿用户账号说话的工具连名字都看不见 =====
rt = T.Round.build(CFG, True, "attach", None)
ck("未开评论 → 看不见 reply", not rt._available("reply"))
ck("未开私信 → 看不见 send_dm/dm_inbox",
   not rt._available("send_dm") and not rt._available("dm_inbox"))
ck("未开回评 → 看不见 received_replies", not rt._available("received_replies"))
ck("未开转写 → 看不见 transcribe_*",
   not any(rt._available(k) for k in T.TOOL_SPECS if k.startswith("transcribe")))
ck("设置项夹在合理区间", rt.search_pages == 5 and rt.per_round_max == 5,
   (rt.search_pages, rt.per_round_max))
ck("排除词滤掉空串", rt.exclude_words == ("直播回放", "广告"), rt.exclude_words)
ck("评论字数上限", rt.comment_len == 80, rt.comment_len)

rt2 = T.Round.build(CFG, True, "off", None)
ck("模型看不了图 → 不给看图工具", not rt2._available("cover") and not rt2._available("frames"))

ON = {**CFG, "autoComment": True, "replyToComments": True, "dmMode": "both", "dmWatch": True,
      "dmUid": "12345", "transcribe": True, "mentionUser": "我的名字"}
rt3 = T.Round.build(ON, True, "attach", None)
ck("开了评论才露出 reply", rt3._available("reply"))
ck("开了私信才露出 send_dm/dm_inbox",
   rt3._available("send_dm") and rt3._available("dm_inbox"))
ck("开了回评才露出 received_replies", rt3._available("received_replies"))
ck("没登录时写操作全藏",
   not any(T.Round.build(ON, False, "attach", None)._available(k)
           for k in ("reply", "send_dm", "dm_inbox", "received_replies")))

names = [T.public_name(k) for k in T.TOOL_SPECS]
ck("工具名都有前缀", all(n.startswith(("bili_", "duty_")) for n in names), names)
ck("工具名不重复", len(set(names)) == len(names), names)

# ===== 3. 配额：只挡新增的 ### BV 行，收尾说明照样写得进 =====
S.report_path().parent.mkdir(parents=True, exist_ok=True)
S.report_path().write_text("# 日报\n\n### BV1aA411c7mD\n### BV1bB411c7mD\n### BV1cC411c7mD\n",
                           encoding="utf-8")
ck("配额已用满", S.quota_used() == 3, S.quota_used())


def _obj(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {"_text": str(raw)}


ck("超每日配额的新推荐被挡", "配额" in json.dumps(_obj(rt._ledger(
    "report_append", {"text": "### BV1dD411c7mD 第四条"})), ensure_ascii=False))
ck("没产出的说明照样写得进", "配额" not in json.dumps(_obj(rt._ledger(
    "report_append", {"text": "## 收尾\n\n今天先到这儿。"})), ensure_ascii=False))
ck("围栏里的例子不吃配额", "配额" not in json.dumps(_obj(rt._ledger(
    "report_append", {"text": "举例：\n```\n### BV1xX411c7mD\n```"})), ensure_ascii=False))
ck("配额还是 3", S.quota_used() == 3, S.quota_used())
per = T.Round.build({**CFG, "dailyQuota": 99}, True, "attach", None)
ck("单轮上限也会挡", "单轮上限" in json.dumps(_obj(per._ledger(
    "report_append", {"text": "### BV1qQ411c7mD\n### BV1rR411c7mD\n### BV1sS411c7mD\n"
                              "### BV1tT411c7mD\n### BV1uU411c7mD\n### BV1vV411c7mD"})),
    ensure_ascii=False))

# ===== 4. 闸门第二层：模型硬调也发不出去 =====
ck("reply 硬挡", "没开" in asyncio.run(rt._write("reply", {"bvid": "BV1aA411c7mD", "text": "hi"})))
ck("send_dm 硬挡", "off" in asyncio.run(rt._write("send_dm", {"text": "hi"}))
   or "没填" in asyncio.run(rt._write("send_dm", {"text": "hi"})))

raise SystemExit(finish())
