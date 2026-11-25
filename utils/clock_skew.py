"""本机时钟 vs 交易所时钟：算一次就落盘，并给只读出口（第 78 轮 台账#326）。

台账#326 的原始事实是「本机比 OKX 快 ≈10.34 s」，但它只在
`scripts/ops/exchange_drift_check.py:168` 算过一次、随文本报告一起消失。这不只是难看：
本仓所有「跨源时间窗」判据（bills 对账、#238 的日志窗谓词、订单时效）都隐含
「本机时钟可信」这个前提，而前提一旦错了 10 秒，窗口的两端就都被挪动了 10 秒。

三条口径：
  · **符号约定**：`skew_ms = 本机往返中点 - 交易所时间`，**正数＝本机快**。
    读数字段自带 `sign_convention`，不让下一个读的人去猜方向。
  · **一把尺**：偏移算法 `skew_ms_from_roundtrip()` 与告警阈值 `SKEW_TOLERANCE_MS`
    由本模块导出，漂移工具必须 import 使用（常驻规则：门禁不得重写探针的谓词）。
  · **读侧不联网**：`read_status()` 只读盘；测速是 `measure_once()`/工具的事，
    否则看板每次刷新都会打一次交易所 API。

四态与装载指纹共用 `utils/status_file.py`，「读不到」永远不塌成「值为 0」。
"""

import os
import sys
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

NAME = "clock_skew_status.json"
SIGN_CONVENTION = "local_minus_server"      # 正数＝本机比交易所快
SKEW_TOLERANCE_MS = 10000                    # 原 exchange_drift_check.py:169 的字面量，收编为唯一出处
DEFAULT_MAX_AGE_S = 24 * 3600                # 超过 24h 的读数只能算「历史值」，不能当现状
BASE_URL = "https://www.okx.com"
TIME_PATH = "/api/v5/public/time"
REFRESH_HINT = "python scripts/ops/exchange_drift_check.py"

__all__ = ["NAME", "SIGN_CONVENTION", "SKEW_TOLERANCE_MS", "DEFAULT_MAX_AGE_S",
           "status_path", "skew_ms_from_roundtrip", "record_exchange_skew",
           "read_status", "measure_once"]


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def status_path(path: Optional[str] = None) -> Optional[str]:
    """状态文件路径（绝对量，默认仓库 `data/`，与 #330 同一把尺，不依赖 CWD）。

    台账#338：默认路径在 pytest 会话里是 **None**——只读探针的测试不得在实盘 `data/`
    里造文件。显式传 `path=` 的测试不受影响（该走 tmp_path 就走 tmp_path）。
    """
    from utils.status_file import default_data_path

    if path:
        return os.path.abspath(path)
    return default_data_path(NAME)


def skew_ms_from_roundtrip(t0: float, t1: float, server_ms: int) -> int:
    """偏移＝往返中点的本机毫秒 - 交易所毫秒；中点取法与工具原有实现逐字相同。"""
    return int(((t0 + t1) / 2) * 1000 - int(server_ms))


def record_exchange_skew(skew_ms: Optional[int], rtt_ms: Optional[int] = None,
                         source: str = "", path: Optional[str] = None,
                         error: Optional[str] = None,
                         server_ts_ms: Optional[int] = None) -> bool:
    """把一次测量结果落到磁盘；`skew_ms=None` + `error` 就是「测过但失败了」的记录。"""
    from utils.atomic_writer import atomic_write_json

    now = datetime.now()
    payload: Dict[str, Any] = {
        "skew_ms": int(skew_ms) if skew_ms is not None else None,
        "rtt_ms": int(rtt_ms) if rtt_ms is not None else None,
        "server_ts_ms": server_ts_ms,
        "source": str(source or ""),
        "error": str(error) if error else None,
        "recorded_at": now.isoformat(timespec="seconds"),
        "recorded_at_epoch": now.timestamp(),
        "pid": os.getpid(),
        "sign_convention": SIGN_CONVENTION,
        "tolerance_ms": SKEW_TOLERANCE_MS,
        "max_age_s": DEFAULT_MAX_AGE_S,
    }
    target = status_path(path)
    if target is None:
        # 台账#338：宁可这条记录不落盘，也不让只读探针在实盘 data/ 里造真文件。
        logger.warning("时钟偏移状态未落盘：默认路径在测试会话中被禁用（台账#338），"
                       f"测试请显式传 path=；本次 skew={skew_ms} source={source}")
        return False
    ok = atomic_write_json(target, payload)
    if not ok:
        logger.warning(f"时钟偏移状态落盘失败: skew={payload['skew_ms']} source={source}")
    return ok


def read_status(path: Optional[str] = None, max_age_s: Optional[float] = None,
                now: Optional[float] = None) -> Dict[str, Any]:
    """只读出口：不联网、不写盘；读不到也回结构化结论（#272/#318 契约）。"""
    from utils import status_file as sf

    target = status_path(path)
    now = datetime.now().timestamp() if now is None else now
    limit = DEFAULT_MAX_AGE_S if max_age_s is None else float(max_age_s)
    out: Dict[str, Any] = {
        "state": sf.STATE_OK, "path": target, "skew_ms": None, "rtt_ms": None,
        "source": None, "error": None, "recorded_at": None, "recorded_at_epoch": None,
        "age_s": None, "max_age_s": limit, "tolerance_ms": SKEW_TOLERANCE_MS,
        "sign_convention": SIGN_CONVENTION, "exceeds_tolerance": None,
        "gaps": [], "how_to_refresh": REFRESH_HINT,
        "checked_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "writable_evidence": "read-only: no open(w)/makedirs/unlink in this module",
    }
    if target is None:
        out["state"] = sf.STATE_MISSING
        out["gaps"].append("no_default_path_in_test_session")   # 台账#338
        return out
    state, data, gap = sf.read_json_status(target, now)
    if state != sf.STATE_OK:
        out["state"] = state
        out["gaps"].append("never_recorded" if state == sf.STATE_MISSING else gap)
        return out

    epoch = data.get("recorded_at_epoch")
    if not isinstance(epoch, (int, float)):
        epoch = data.get("_mtime")
        out["gaps"].append("recorded_at_epoch_absent_used_mtime")
    skew = data.get("skew_ms")
    out.update(skew_ms=skew, rtt_ms=data.get("rtt_ms"), source=data.get("source"),
               error=data.get("error"), recorded_at=data.get("recorded_at"),
               recorded_at_epoch=epoch, age_s=sf.age_s(epoch, now))

    if skew is None or data.get("error"):
        out["state"] = sf.STATE_FAILED
        out["gaps"].append(f"last_measurement_failed:{data.get('error') or 'no_skew_value'}")
    elif out["age_s"] is not None and out["age_s"] > limit:
        out["state"] = sf.STATE_STALE          # 判陈旧不等于把值藏掉：读数仍在，只是不能当现状
        out["gaps"].append(f"stale:{int(out['age_s'])}s>{int(limit)}s")
    if skew is not None:
        out["exceeds_tolerance"] = abs(int(skew)) > SKEW_TOLERANCE_MS
        if out["exceeds_tolerance"]:
            out["gaps"].append(f"exceeds_tolerance:{skew}ms>{SKEW_TOLERANCE_MS}ms")
    return out


def measure_once(base_url: str = BASE_URL, timeout: float = 6.0,
                 proxy: Optional[str] = "", path: Optional[str] = None,
                 persist: bool = False, source: str = "utils.clock_skew") -> Dict[str, Any]:
    """现场测一次偏移（唯一联网入口）：任何异常都转成结构化失败，绝不抛（#309）。"""
    import time

    result: Dict[str, Any] = {"ok": False, "skew_ms": None, "rtt_ms": None,
                              "server_ts_ms": None, "error": ""}
    try:
        import requests

        proxies = None if not proxy else {"http": proxy, "https": proxy}
        t0 = time.time()
        resp = requests.get(base_url.rstrip("/") + TIME_PATH, proxies=proxies, timeout=timeout)
        t1 = time.time()
        resp.raise_for_status()
        server_ms = int(resp.json()["data"][0]["ts"])
        result.update(ok=True, server_ts_ms=server_ms, rtt_ms=int((t1 - t0) * 1000),
                      skew_ms=skew_ms_from_roundtrip(t0, t1, server_ms), error="")
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    if persist:
        record_exchange_skew(result["skew_ms"], rtt_ms=result["rtt_ms"], source=source,
                             path=path, error=result["error"] or None,
                             server_ts_ms=result["server_ts_ms"])
    return result


if __name__ == "__main__":
    res = measure_once(persist="--record" in sys.argv)
    print(f"[clock_skew] {res}")
    print(f"[clock_skew] status {read_status()}")
