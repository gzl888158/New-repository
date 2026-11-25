"""状态文件读写的共同底座：四态读数 + 挂钟陈旧度（第 78 轮 台账#326/#330 共用）。

存在的理由只有两个：

1. **一把尺**。`missing` / `empty` / `unreadable` / `stat_error` 这四态在
   `core/config_file_audit.py`（#308 B1）里已经立过一次，新的只读出口若各自再写一遍
   `os.path.exists` 判断，就会出现「同一个文件在两个端点里说法不同」。本模块把它抽成
   `read_json_status()`，调用方只补自己的语义字段。
2. **陈旧度算法**。`age_s()` 一律按挂钟差算（#311 常驻规则：判读不得写死日历时间），
   并且**不把「文件不存在」当成「值为 0」**（#263/#265 同族病）。

本模块只读盘 + 走 `utils/atomic_writer.py` 的原子门（#89 有界重试、#308 非原子写主教训），
自己不做任何业务判断。
"""

import os
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

STATE_OK = "ok"
STATE_MISSING = "missing"
STATE_EMPTY = "empty"
STATE_UNREADABLE = "unreadable"
STATE_STAT_ERROR = "stat_error"
STATE_STALE = "stale"
STATE_FAILED = "failed"

__all__ = ["STATE_OK", "STATE_MISSING", "STATE_EMPTY", "STATE_UNREADABLE",
           "STATE_STAT_ERROR", "STATE_STALE", "STATE_FAILED",
           "age_s", "stamp", "read_json_status", "default_data_path"]


def age_s(anchor_epoch: Optional[float], now: float) -> Optional[float]:
    """陈旧度＝挂钟差；锚点未知时返回 None，绝不折叠成 0。"""
    if anchor_epoch is None:
        return None
    return max(0.0, now - float(anchor_epoch))


def stamp(epoch: Optional[float] = None) -> Tuple[float, str]:
    """返回 (epoch, 本地 ISO 文本)，与仓内其他状态文件同一时间基准。"""
    ts = datetime.now() if epoch is None else datetime.fromtimestamp(epoch)
    return ts.timestamp(), ts.isoformat(timespec="seconds")


def read_json_status(path: str, now: Optional[float] = None
                     ) -> Tuple[str, Dict[str, Any], str]:
    """读一份 JSON 状态文件，返回 (state, data, gap)。

    `state` 取 `ok` / `missing` / `empty` / `unreadable` / `stat_error`；
    `gap` 是给运维看的一句原因，调用方负责把它并进自己的 `gaps` 列表。
    任何一态都不会抛，也不会把「读不到」伪装成「值为空dict 的正常读数」。
    """
    if now is None:
        now = datetime.now().timestamp()
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return STATE_MISSING, {}, f"missing:{path}"
    except OSError as e:
        return STATE_STAT_ERROR, {}, f"stat_error:{type(e).__name__}:{e}"
    if st.st_size == 0:
        return STATE_EMPTY, {}, f"empty:{path} size=0"
    try:
        import json

        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError) as e:
        return STATE_UNREADABLE, {}, f"unreadable:{type(e).__name__}"
    if not isinstance(data, dict):
        return STATE_UNREADABLE, {}, f"unreadable:not_a_dict:{type(data).__name__}"
    data.setdefault("_mtime", st.st_mtime)
    data.setdefault("_age_s", age_s(st.st_mtime, now))
    return STATE_OK, data, ""


def default_data_path(name: str) -> Optional[str]:
    """默认落盘路径＝仓库绝对 `data/<name>`；**pytest 会话返回 None**（台账#338）。

    存在的理由是一次实盘事故：第 78 轮把「算完即落盘」接进
    `scripts/ops/exchange_drift_check.py` 之后，`tests/unit/test_ops_drift_and_backup_coverage.py`
    里那 4 处 `dc.check()`（本意是只读探针的覆盖测试）在**实盘 `data/` 里造出了一个真文件**
    `clock_skew_status.json`，conftest 守护当场报 `created_not_removed`。一个「只读」工具
    的副作用写进了实盘目录，而且没有任何测试会失败——这类缺陷只能靠默认路径拒绝命中实盘。

    判据与 `kernel/signal_funnel.py:216-221 _default_persist_path()` 逐字相同，但**不 import 它**：
    `utils → kernel` 的边已由 `utils/helpers.py:20` 立着，kernel 再反向 import utils 就是
    一个新的包级双向依赖环（架构门禁 [A] 直接红）。所以同一把尺暂留两份拷贝，
    登记为 台账#339，等 kernel↔utils 解环后再合并。调用方拿到 None 必须**不写、出声、退 False**，
    而不是退回 CWD 相对路径（#264 同族病）。
    """
    import sys

    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo, "data", name)
