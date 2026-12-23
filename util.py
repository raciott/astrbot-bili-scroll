"""日报的投递与解析。"""

from __future__ import annotations

import re

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.core.star.context import Context

BV_RE = re.compile(r"^###\s+(BV[0-9A-Za-z]{5,})\s*(.*)$", re.M)
MAX_PUSH = 3800


def recommended(text: str) -> list[dict]:
    """从日报里抽出「推荐了哪几只」：`### BV号 标题` 的行。"""
    return [{"bvid": m.group(1), "title": m.group(2).strip()} for m in BV_RE.finditer(text or "")]


async def deliver_report(ctx: Context, umo: str, report: str) -> bool:
    text = (report or "").strip() or "今天这轮没写出东西。"
    if len(text) > MAX_PUSH:
        text = text[:MAX_PUSH] + "\n\n…（太长截断了，完整日报在插件数据目录的 out/ 里）"
    try:
        return bool(await ctx.send_message(umo, MessageChain().message(text)))
    except Exception as e:  # noqa: BLE001 - 发不出去也不该让整轮算失败
        logger.warning("[刷B站] 发日报失败：%s: %s", type(e).__name__, e)
        return False
