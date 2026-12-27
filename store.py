"""数据目录、账本读写、谷时窗口 —— 一轮值班要碰的"文件侧"都在这。"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.util import get_astrbot_data_path

PLUGIN_ID = "bili_scroll"
BEIJING_OFFSET = dt.timedelta(hours=8)

# ⚠️ 记账的写口在 bili_api（读 BILI_DUTY_HOME），读口和配额在这儿 —— 两边必须同一个根，
#    否则配额永远数不到刚写进去的 ### BV 行。
_ROOT = Path(os.environ.get("BILI_DUTY_HOME")
             or Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_ID)
for _sub in ("out", "digest", "images", "tmp/jobs", "charter"):
    (_ROOT / _sub).mkdir(parents=True, exist_ok=True)

# bili_api 在 import 时就把这些环境变量读成模块级常量，必须先设再 import
os.environ.setdefault("BILI_DATA_DIR", str(_ROOT))
os.environ.setdefault("BILI_DUTY_HOME", str(_ROOT))

from . import bili_api as bili  # noqa: E402

HOME = _ROOT
CHARTER_DIR = _ROOT / "charter"


def beijing_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC) + BEIJING_OFFSET


def day_key(when: dt.datetime | None = None) -> str:
    return (when or beijing_now()).strftime("%Y-%m-%d")


def report_path(day: str | None = None) -> Path:
    return HOME / "out" / f"{day or day_key()}.md"


def seen_path() -> Path:
    return HOME / "seen.md"


# ========== 谷时窗口 ==========

_WIN_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def parse_windows(spec: str) -> list[tuple[int, int]]:
    """`12:00-14:00,18:00-09:00` → [(720,840),(1080,540)]；写错的段直接丢。"""
    out = []
    for part in str(spec or "").split(","):
        m = _WIN_RE.match(part)
        if not m:
            continue
        a = int(m.group(1)) * 60 + int(m.group(2))
        b = int(m.group(3)) * 60 + int(m.group(4))
        out.append((a, b))
    return out


def in_window(when: dt.datetime, windows: list[tuple[int, int]]) -> bool:
    """周末全天算谷时；工作日只看落在窗口里的分钟（支持跨零点）。"""
    if when.weekday() >= 5:
        return True
    mins = when.hour * 60 + when.minute
    for a, b in windows:
        if a == b or (a < b and a <= mins < b) or (a > b and (mins >= a or mins < b)):
            return True
    return False


def next_window_gap(windows: list[tuple[int, int]], when: dt.datetime | None = None) -> int:
    """距离下一个谷时开始还有多少分钟，用来给日志/UI 提示。"""
    if not windows:
        return -1
    w = when or beijing_now()
    if in_window(w, windows):
        return 0
    best = 24 * 60
    for a, _b in windows:
        mins = w.hour * 60 + w.minute
        gap = (a - mins) % (24 * 60)
        best = min(best, gap or 24 * 60)
    return best


# ========== 判重表 ==========

def seen_bvids(days: int = 14) -> set[str]:
    """最近 N 天判过的 BV（含当天），用来给候选去重。"""
    p = seen_path()
    if not p.exists():
        return set()
    cutoff = (beijing_now() - dt.timedelta(days=max(0, days) - 1)).strftime("%Y-%m-%d")
    out = set()
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0][:4].isdigit():
            continue
        if cells[0] >= cutoff and cells[1].startswith("BV"):
            out.add(cells[1])
    return out


def digest_path(month: str | None = None) -> Path:
    return HOME / "digest" / f"{month or beijing_now().strftime('%Y-%m')}.md"


def prune_seen(days: int = 14, archive: bool = True) -> int:
    """把超过 N 天的行丢掉，返回删掉的行数。

    ⚠️ 删之前先抄进本月归档 —— 判重表是"最近没重复"的窗口，不是全部历史；
    直接删等于把主人几个月的观影记录扔掉。
    """
    p = seen_path()
    if not p.exists():
        return 0
    cutoff = (beijing_now() - dt.timedelta(days=max(0, days) - 1)).strftime("%Y-%m-%d")
    kept, dropped = [], []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0][:4].isdigit() and cells[0] < cutoff:
            dropped.append(ln.strip())
            continue
        kept.append(ln)
    if not dropped:
        return 0
    if archive:
        try:
            _append(digest_path(), "## 判重表清理 " + day_key() + "\n"
                    + "\n".join(dropped) + "\n")
        except OSError as e:  # noqa: BLE001 - 归档写不进不能拦着清理
            logger.warning("[刷B站] 判重表归档失败（照旧删掉 %d 行）：%s", len(dropped), e)
    p.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
    return len(dropped)


def _append(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    return path


# ========== 配额 ==========

RECO_LINE_RE = re.compile(r"^###\s+BV[0-9A-Za-z]{5,}", re.M)
_FENCE_RE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$")


def strip_fences(text: str) -> str:
    """去掉 ``` 围栏里的整块内容。

    ⚠️ 配额是按 `### BV` 行数出来的：模型在报告里贴一段"章程要求的格式"示例、
    或者把日志尾巴抄进来的时候，那些 BV 是"举例子"，不是"今天挑的片子" ✗
    算进去会把当天额度白白吃光（傍晚那轮直接不跑）。
    """
    return _FENCE_RE.sub("", text or "")


def quota_used(day: str | None = None) -> int:
    """今天日报里已经写了几条推荐（### BV 行，围栏里的不算）。"""
    p = report_path(day)
    if not p.exists():
        return 0
    try:
        return len(RECO_LINE_RE.findall(strip_fences(p.read_text(encoding="utf-8", errors="replace"))))
    except OSError:
        return 0


def report_text(day: str | None = None) -> str:
    p = report_path(day)
    if not p.exists():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("[刷B站] 读日报失败 %s: %s", p, e)
        return ""


MARK_PATH = HOME / "tmp" / "last-round"
WINDOWS_PATH = HOME / "tmp" / "windows.json"

# 一档谷时最多试几次就认栽 —— 一次网络抖动不该把整档作废，但持续失败也别每 30 分钟烧一次 token。
MAX_WINDOW_TRIES = 3


def last_round_day() -> str:
    """上一次**跑成了**是哪天（北京时间 YYYY-MM-DD）；没跑过返回空串。只给展示用。"""
    try:
        return MARK_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def mark_round_done(day: str | None = None) -> None:
    try:
        MARK_PATH.write_text(day or day_key(), encoding="utf-8")
    except OSError as e:
        logger.warning("[刷B站] 写运行标记失败：%s", e)


def window_key(when: dt.datetime, windows: list[tuple[int, int]]) -> str:
    """现在落在哪一档谷时（用那档的开始时间当标识）；不在窗口里返回空串。

    周末全天算一档，否则一天只能跑一次 —— 跟 in_window 的口径保持一致。
    """
    if not windows:
        return ""
    if when.weekday() >= 5:
        return "all-day"
    mins = when.hour * 60 + when.minute
    for a, b in windows:
        if a == b or (a < b and a <= mins < b) or (a > b and (mins >= a or mins < b)):
            return f"{a // 60:02d}:{a % 60:02d}"
    return ""


def _windows_state() -> dict:
    """今天的档位账；跨零点那档还归在开始那天，所以只按"日期前缀是不是今天或昨天"清。"""
    try:
        raw = json.loads(WINDOWS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    keep = {day_key(), (beijing_now() - dt.timedelta(days=1)).strftime("%Y-%m-%d")}
    return {k: v for k, v in raw.items() if k.split("|", 1)[0] in keep}


def _save_windows_state(state: dict) -> None:
    try:
        WINDOWS_PATH.parent.mkdir(parents=True, exist_ok=True)
        WINDOWS_PATH.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.warning("[刷B站] 写档位标记失败：%s", e)


def _slot(key: str) -> str:
    return f"{day_key()}|{key}"


def round_done(key: str) -> bool:
    """这一档今天已经跑成过了（就不再跑）。"""
    return bool(_windows_state().get(_slot(key), {}).get("done"))


def round_tries(key: str) -> int:
    return int(_windows_state().get(_slot(key), {}).get("tries") or 0)


def mark_window_done(key: str) -> None:
    state = _windows_state()
    state[_slot(key)] = {**state.get(_slot(key), {}), "done": True}
    _save_windows_state(state)


def note_window_try(key: str) -> int:
    """这一档跑废了一次：次数 +1，试满 MAX_WINDOW_TRIES 就当它作废。返回新的次数。"""
    state = _windows_state()
    n = int(state.get(_slot(key), {}).get("tries") or 0) + 1
    state[_slot(key)] = {"tries": n, "done": n >= MAX_WINDOW_TRIES}
    _save_windows_state(state)
    return n


# ========== 日报里的分区（原地替换，别越堆越长） ==========

def replace_section(title: str, body: str, day: str | None = None) -> bool:
    """把 `## title` 那一节整体换成 body；文件里没有这一节就追加到末尾。

    复核结果每天会被点好几次 —— 用追加的话日报底下能堆出七八个「## 评论复核」✗
    """
    p = report_path(day)
    if not p.exists():
        return False
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    block = f"## {title}\n\n{body.strip()}\n"
    head = re.compile(r"(?m)^##\s+" + re.escape(title) + r"\s*$")
    m = head.search(text)
    if not m:
        _append(p, "\n" + block)
        return True
    nxt = re.compile(r"(?m)^##\s").search(text, m.end())
    end = nxt.start() if nxt else len(text)
    p.write_text(text[:m.start()] + block + "\n" + text[end:], encoding="utf-8", newline="\n")
    return True


def stub_report(reason: str, extra: str = "", day: str | None = None) -> Path:
    """这一轮什么都没写时补一段 —— 别让主人打开面板是空白页。

    注意这里**不写 `### BV` 行**：占位报告不算推荐，否则配额被自己写的说明吃光。
    """
    lines = [f"## 本轮没产出（{beijing_now().strftime('%H:%M')}）", "",
             f"- 原因：{reason or '那一轮结束时日报没有变长'}"]
    for ln in str(extra or "").strip().splitlines()[:8]:
        flat = re.sub(r"^[#`>\-\*\s]+", "", ln.strip())
        if flat:
            lines.append("- " + flat)
    p = report_path(day)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        _append(p, f"# 刷B站日报 {day or day_key()}\n\n")
    return _append(p, "\n" + "\n".join(lines) + "\n")


# ========== 手动轮：次数和冷却 ==========

MANUAL_PATH = HOME / "tmp" / "manual.json"


def manual_log(max_kept: int = 40) -> list[float]:
    """最近几次手动跑的时间戳（epoch 秒），用来算 cooldown 和当日次数。"""
    try:
        raw = json.loads(MANUAL_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for x in raw if isinstance(raw, list) else []:
        try:
            out.append(float(x))
        except (TypeError, ValueError):
            continue
    return sorted(out)[-max_kept:]


def note_manual_run() -> None:
    stamps = manual_log() + [time.time()]
    try:
        MANUAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANUAL_PATH.write_text(json.dumps(stamps[-40:]), encoding="utf-8")
    except OSError as e:
        logger.warning("[刷B站] 记手动轮失败：%s", e)


def manual_gate(limit: int, cooldown_min: int) -> str:
    """该不该让用户再手动跑一轮；不该就返回一句给人看的原因。"""
    stamps = manual_log()
    now = time.time()
    if cooldown_min > 0 and stamps:
        left = int(cooldown_min * 60 - (now - stamps[-1]))
        if left > 0:
            return f"上一轮手动跑完才 {int((now - stamps[-1]) // 60)} 分钟，再等 {left // 60 + 1} 分钟（冷却 {cooldown_min} 分钟）。"
    day_start = (beijing_now().replace(hour=0, minute=0, second=0, microsecond=0)
                 - BEIJING_OFFSET).timestamp()
    used = len([s for s in stamps if s >= day_start])
    if limit > 0 and used >= limit:
        return f"今天已经手动跑了 {used} 轮，到上限了（设置里「手动跑每天最多几轮」是 {limit}）。明天再跑，或者把它调大。"
    return ""


# ========== 每天的小额度（私信回复等） ==========

def day_counter(name: str) -> int:
    try:
        raw = json.loads((HOME / "tmp" / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return int(raw.get("n") or 0) if raw.get("day") == day_key() else 0


def bump_day_counter(name: str, step: int = 1) -> int:
    p = HOME / "tmp" / f"{name}.json"
    cur = day_counter(name) + step
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"day": day_key(), "n": cur}), encoding="utf-8")
    except OSError as e:
        logger.warning("[刷B站] 记 %s 失败：%s", name, e)
    return cur


# ========== 这一轮发出去的评论（复核要看它） ==========

COMMENTS_PATH = HOME / "tmp" / "comments.json"


def log_comments(items: list) -> None:
    """把 `bili_reply` 拿到的 rpid 落盘 —— 不然"轮次结束后再复核"就没有依据可查。

    ⚠️ 判重表只有 5 列（日期|BV|标题|UP|状态），没有评论 id：靠去扫 seen.md
    猜哪个数字是 rpid 太脆了，单独记一份。
    """
    if not items:
        return
    cut = (beijing_now() - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
    rows = [x for x in _comment_rows() if str(x.get("at") or "") >= cut]
    day = day_key()
    now = beijing_now().strftime("%Y-%m-%d %H:%M")
    for it in items:
        rid = str(it.get("rpid") or "").strip()
        if rid and all(str(r.get("rpid")) != rid for r in rows):
            rows.append({"day": day, "at": now, "bvid": it.get("bvid", ""), "rpid": rid,
                         "root": str(it.get("root") or ""), "text": str(it.get("text") or "")[:80]})
    try:
        COMMENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        COMMENTS_PATH.write_text(json.dumps(rows[-50:], ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.warning("[刷B站] 记评论失败：%s", e)


def _comment_rows() -> list:
    try:
        raw = json.loads(COMMENTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return raw if isinstance(raw, list) else []


def logged_comments(day: str | None = None) -> list:
    """某天发出去的评论（默认今天），复核用。"""
    day = day or day_key()
    return [x for x in _comment_rows() if x.get("day") == day]


# ========== 运行锁 ==========

class RunLock:
    """同一时刻只允许一轮在跑；锁死了(>2h)自动抢。"""

    def __init__(self, name: str = "round") -> None:
        self.path = HOME / "tmp" / f"{name}.lock"
        self.held = False

    def acquire(self) -> bool:
        try:
            if self.path.exists():
                age = time.time() - self.path.stat().st_mtime
                if age < 2 * 3600:
                    return False
                self.path.unlink(missing_ok=True)
            self.path.write_text(f"{os.getpid()} {time.time()}", encoding="utf-8")
            self.held = True
            return True
        except OSError as e:
            logger.warning("[刷B站] 拿锁失败：%s", e)
            return False

    def release(self) -> None:
        if self.held:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self.held = False

    def __enter__(self) -> "RunLock":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


# ========== 状态快照（给 /刷B站 状态 和 WebUI 用） ==========

def status_snapshot() -> dict:
    # bili_api 可能因 BILI_DATA_DIR 被单独指定而把凭证存到不同目录；
    # 状态显示必须检查它实际使用的凭证路径，而不是账本目录下的同名文件。
    cred_file = bili.CRED_FILE
    logged_in = False
    who = ""
    if cred_file.exists():
        try:
            who = str(json.loads(cred_file.read_text(encoding="utf-8")).get("dedeuserid") or "")
            logged_in = bool(who)
        except (OSError, ValueError):
            logged_in = False
    day = day_key()
    return {
        "logged_in": logged_in,
        "uid": who,
        "today": day,
        "quota_used": quota_used(day),
        "seen_count": len(seen_bvids(14)),
        "report_chars": len(report_text(day)),
        "report_path": str(report_path(day)),
    }
