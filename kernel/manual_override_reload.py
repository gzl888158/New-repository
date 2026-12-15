"""r179 P2-a: 手动豁免表 merge-only 热重载判据（只加不减，绝不移除/覆盖内存已有条目）。

B4：白名单原先只在 OrderExecutor.__init__ 加载一次 —— 运行期新增条目不生效。
本模块只提供纯函数：文件指纹、只读加载、归一化后仅并入新键；是否/何时调用由
scheduler 60s 巡检（`_monitoring.py::_auto_recovery_loop` → `_manual_protection_tick`）决定。
不写文件、不删键、不覆盖已有键、不产生任何交易动作。
"""
import json
import os
from typing import Any, Callable, Mapping, Optional, Tuple


def file_signature(path: str) -> Optional[Tuple[int, int]]:
    """(mtime_ns, size) 作为变化指纹；stat 失败返回 None（调用方 fail-safe 保留原表）。"""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def load_raw_entries(path: str) -> Tuple[Optional[dict], str]:
    """只读加载顶层 JSON 对象；任何失败返回 (None, error)，不抛异常。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:  # noqa: BLE001 —— fail-safe：读不到/坏 JSON = 本轮不推进
        return None, str(e)
    if not isinstance(raw, dict):
        return None, f"top-level not object: {type(raw).__name__}"
    return raw, ""


def merge_new_entries(current: Any, raw: Mapping[str, Any],
                      normalize: Callable[[Mapping[str, Any]], Mapping[str, Any]]
                      ) -> Tuple[dict, list]:
    """归一化 raw 后只并入 current 中不存在的键；已有键保留内存值（绝不移除/覆盖）。

    normalize 须与启动加载同一口径（executor._normalize_override_keys）；其异常向上传递，
    由调用方 fail-safe 保留原表。返回 (merged, added_keys 升序)。
    """
    merged = dict(current or {})
    normalized = normalize(dict(raw or {})) or {}
    added = sorted(k for k in normalized if k not in merged)
    for k in added:
        merged[k] = normalized[k]
    return merged, added
