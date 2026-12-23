"""tests/ 公用起手式：把包按目录加载、数据目录指到临时处，绝不留人在真实账本上做实验。

在仓库里跑、还是被 AstrBot 装在 data/plugins 下跑，都认得 —— 包名不靠目录名。
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import types

PKG = pathlib.Path(__file__).resolve().parent.parent
TESTS = pathlib.Path(__file__).resolve().parent
if TESTS.exists() and str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

if "astrbot_plugin_bili_scroll" not in sys.modules:
    _pkg = types.ModuleType("astrbot_plugin_bili_scroll")
    _pkg.__path__ = [str(PKG)]
    _pkg.__package__ = "astrbot_plugin_bili_scroll"
    sys.modules["astrbot_plugin_bili_scroll"] = _pkg

# store / bili_api 都在 import 时就把这两个环境变量读成模块级常量，必须先设
ROOT = pathlib.Path(tempfile.mkdtemp(prefix="bili-probe-"))
os.environ["BILI_DUTY_HOME"] = str(ROOT)
os.environ["BILI_DATA_DIR"] = str(ROOT)

try:
    import astrbot.api  # noqa: F401
except ImportError as e:  # pragma: no cover - 只在本机没装 AstrBot 时走到
    raise SystemExit(
        f"这些探针要 import astrbot（logger、config 那些）：把本仓库放进 AstrBot 的 data/plugins "
        f"里、用它的解释器跑。原始错误：{e}"
    )

_fails: list[str] = []


def ck(name: str, cond, got="") -> bool:
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {got!r}"))
    if not cond:
        _fails.append(name)
    return bool(cond)


def finish() -> int:
    print("\nOverall:", "FAIL " + ", ".join(_fails) if _fails else "Pass")
    return 1 if _fails else 0
