"""账本侧：配额口径、判重表归档、谷时档位、手动闸门、评论落盘、日报分区。

跑法（容器里）：python3 data/plugins/astrbot_plugin_bili_scroll/tests/probe_store.py
"""

from __future__ import annotations

import datetime as dt

from _boot import ck, finish

from astrbot_plugin_bili_scroll import store as S

day = S.day_key()

# ===== 配额：代码围栏里举例子的 ### BV 不算今天的推荐 =====
S.report_path().parent.mkdir(parents=True, exist_ok=True)
S.report_path(day).write_text(
    "# 日报\n\n### BV1real0001 真推荐\n\n```\n### BV1fake9999 举例\n```\n\n"
    "~~~text\n### BV1fake8888 举例2\n~~~\n\n### BV1real0002 又一条\n", encoding="utf-8")
ck("配额排除代码围栏", S.quota_used(day) == 2, S.quota_used(day))
ck("strip_fences 去掉整块", "BV1fake9999" not in S.strip_fences(S.report_text(day)))

# ===== 判重表：清过期行之前先抄进月度归档 =====
old = (S.beijing_now() - dt.timedelta(days=40)).strftime("%Y-%m-%d")
S.seen_path().write_text(
    f"| {day} | BV1keep0001 | 留 | UP | 值得看 |\n"
    f"| {old} | BV1drop0001 | 丢 | UP | 可以看 |\n", encoding="utf-8", newline="\n")
ck("prune 删掉过期行", S.prune_seen(14) == 1, S.seen_path().read_text(encoding="utf-8"))
ck("判重表留下新的", "BV1keep0001" in S.seen_path().read_text(encoding="utf-8"))
ck("过期行抄进月度归档", "BV1drop0001" in S.digest_path().read_text(encoding="utf-8"),
   S.digest_path().read_text(encoding="utf-8")[:120])

# ===== 谷时档位：跑成才算数，失败同档还能再试 =====
k = "12:00"
ck("窗口标识按档", S.window_key(S.beijing_now(), [(720, 840)]) in (k, ""),
   S.window_key(S.beijing_now(), [(720, 840)]))
ck("跨零点窗口算在内",
   S.window_key(S.beijing_now().replace(hour=23, minute=30), [(1080, 540)]) == "18:00",
   S.window_key(S.beijing_now().replace(hour=23, minute=30), [(1080, 540)]))
sat = S.beijing_now().replace(hour=3, minute=5)
while sat.weekday() < 5:
    sat += dt.timedelta(days=1)
ck("周末全天算一档", S.window_key(sat, [(720, 840)]) == "all-day",
   (sat.weekday(), S.window_key(sat, [(720, 840)])))
ck("周末也算在窗口里", S.in_window(sat, [(720, 840)]))

S._save_windows_state({})
ck("新档未跑过", not S.round_done(k) and S.round_tries(k) == 0)
n1 = S.note_window_try(k)
ck("第 1 次失败不作废", n1 == 1 and not S.round_done(k), n1)
S.note_window_try(k)
n3 = S.note_window_try(k)
ck("试满 3 次作废", n3 == 3 and S.round_done(k), (n3, S.round_done(k)))
S._save_windows_state({})
S.mark_window_done(k)
ck("跑成即 done", S.round_done(k) and S.round_tries(k) == 0)

# ===== 手动轮闸门：冷却 + 当日次数 =====
S.MANUAL_PATH.parent.mkdir(parents=True, exist_ok=True)
S.MANUAL_PATH.write_text("[]", encoding="utf-8")
ck("闸门放行", S.manual_gate(3, 10) == "", S.manual_gate(3, 10))
S.note_manual_run()
ck("冷却挡住第二次", "再等" in S.manual_gate(3, 10), S.manual_gate(3, 10))
ck("当日次数上限", "手动跑了 1 轮" in S.manual_gate(1, 0), S.manual_gate(1, 0))

# ===== 评论落盘：复核要看的就是这份账 =====
S.COMMENTS_PATH.write_text("[]", encoding="utf-8")
S.log_comments([{"bvid": "BV1real0001", "rpid": "123456", "root": "", "text": "好看"}])
S.log_comments([{"bvid": "BV1real0001", "rpid": "123456", "root": "", "text": "重复记一次"}])
rows = S.logged_comments()
ck("评论记账且 rpid 去重", len(rows) == 1 and rows[0]["rpid"] == "123456", rows)
ck("空列表不写坏账", (S.log_comments([]) or len(S.logged_comments())) == 1)

# ===== 日报分区原地替换，别越堆越长 =====
S.replace_section("评论复核", "- a")
S.replace_section("评论复核", "- b\n- c")
txt = S.report_text(day)
ck("分区不越堆越长", txt.count("## 评论复核") == 1, txt.count("## 评论复核"))
ck("分区内容是新的", "- b" in txt and "- a" not in txt)

# ===== 占位报告不吃自己的配额 =====
before = S.quota_used(day)
stub = S.stub_report("网络抖动", "判重表新增 3 只\n### BV1sNeak001 这行不该算推荐")
tail = stub.read_text(encoding="utf-8")
tail = tail[tail.index("## 本轮没产出"):]
ck("占位报告不产出 ### BV 行", not S.RECO_LINE_RE.search(tail), tail[-200:])
ck("配额没被自己吃", S.quota_used(day) == before, (before, S.quota_used(day)))

ck("状态快照字段齐",
   all(x in S.status_snapshot() for x in ("logged_in", "quota_used", "seen_count", "report_path")),
   S.status_snapshot())

raise SystemExit(finish())
