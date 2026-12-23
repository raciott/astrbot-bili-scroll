"""章程升级口径 + 一轮输入拼装 + 超时夹取。

跑法（容器里）：python3 data/plugins/astrbot_plugin_bili_scroll/tests/probe_charter.py
"""

from __future__ import annotations

import pathlib

from _boot import ck, finish

from astrbot_plugin_bili_scroll import duty as D

# 把"出厂章程"和"用户章程目录"都换到临时处，别碰真数据
base = pathlib.Path(__file__).resolve().parent
src_dir = base / "_fixture"
src_dir.mkdir(exist_ok=True)
user_dir = src_dir / "charter"
user_dir.mkdir(exist_ok=True)
src = src_dir / "duty.md"
src.write_text("第一版章程\n判定口径 A\n", encoding="utf-8", newline="\n")
D.CHARTER_SRC, D.CHARTER_DIR = src, user_dir

# ===== 1. 首次安装 =====
p = D.ensure_charter()
ck("首次落一份章程", p.read_text(encoding="utf-8") == src.read_text(encoding="utf-8"))
ck("记下出厂指纹", (user_dir / "duty.sha256").exists())

# ===== 2. 出厂版升级 + 用户一字没改 ⇒ 跟上新版 =====
# 老逻辑在这里直接 return，结果从没改过章程的人永远拿着旧判定口径 ✗
src.write_text("第二版章程\n判定口径 B\nrpid 由宿主自动记\n", encoding="utf-8", newline="\n")
D.ensure_charter()
ck("没改过 → 升到新版", "判定口径 B" in p.read_text(encoding="utf-8"), p.read_text(encoding="utf-8"))
ck("没改过 → 不留 duty.md.new", not (user_dir / "duty.md.new").exists())

# ===== 3. 用户自己改过 ⇒ 保住他那份，新版另存 =====
p.write_text("第二版章程\n判定口径 B\n我自己加的：只看技术区\n", encoding="utf-8", newline="\n")
D.ensure_charter()
ck("改过 → 保住他那份", "只看技术区" in p.read_text(encoding="utf-8"))
ck("改过 → 新版落到 .new", (user_dir / "duty.md.new").exists())
(user_dir / "duty.md.new").unlink()

src.write_text("第三版章程\n判定口径 C\n", encoding="utf-8", newline="\n")
D.ensure_charter()
ck("改过 + 新版 → 留 .new", (user_dir / "duty.md.new").exists())
ck("改过 + 新版 → 他那份不动", "只看技术区" in p.read_text(encoding="utf-8"))
ck(".new 里是新内容", "判定口径 C" in (user_dir / "duty.md.new").read_text(encoding="utf-8"))

# ===== 4. charter_text：人设在前、私人偏好在后 =====
body = D.charter_text("我在学 Rust", "你是个只关心动手教程的值班员")
ck("人设排在偏好前", body.index("你是谁") < body.index("主人的额外偏好"))
ck("正文含两者", "只关心动手教程" in body and "Rust" in body)
ck("都没填 → 就是原章程", D.charter_text("", "") == p.read_text(encoding="utf-8"))

# ===== 5. 一轮超时夹在 5~120 分钟 =====
ck("默认超时 = 25 分钟", D._round_timeout({}) == 1500, D._round_timeout({}))
ck("填太小被抬到 5 分钟", D._round_timeout({"runTimeoutMinutes": 1}) == 300)
ck("填太大被压到 120 分钟", D._round_timeout({"runTimeoutMinutes": 999}) == 7200)
ck("写坏了走默认", D._round_timeout({"runTimeoutMinutes": "十五"}) == 1500)
ck("填了就用填的", D._round_timeout({"runTimeoutMinutes": 40}) == 2400)

raise SystemExit(finish())
