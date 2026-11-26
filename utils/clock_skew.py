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
from typing import Any, Dict, Optional, Tuple

from loguru import logger

NAME = "clock_skew_status.json"
SIGN_CONVENTION = "local_minus_server"      # 正数＝本机比交易所快
SKEW_TOLERANCE_MS = 10000                    # 原 exchange_drift_check.py:169 的字面量，收编为唯一出处
DEFAULT_MAX_AGE_S = 24 * 3600                # 超过 24h 的读数只能算「历史值」，不能当现状
TRADING_MAX_AGE_S = 6 * 3600                 # 台账#362：参与交易判据的读数最多允许 6h 老
COMPENSATION_CAP_S = 60.0                   # 台账#362：量级离谱的读数不当尺子用（宁可挡住）
MEMO_TTL_S = 5.0                            # 台账#362：偏移是「钟对钟」的属性，5s 内不必重读盘
#: 台账#403：一次刷新失败**不该把上次好读数冲掉**——11-26 13:19–13:28 就是这件事让
#: 34 条真 ticker 被裸本机钟判成过期（实盘失明 9 分钟）。允许沿用的连续失败周期数；
#: 超界即回到 #362 的原行为（不补偿＝挡住），因为那时「上次好读数」已经不是现状了。
FAILURE_REUSE_CYCLES = 3
REUSE_ALERT_S = 300.0                       # 沿用告警限流：判据在下单热路径上，不许每单一条

BASE_URL = "https://www.okx.com"
TIME_PATH = "/api/v5/public/time"
REFRESH_HINT = "python scripts/ops/exchange_drift_check.py"

#: 台账#362：补偿结论的封闭词表。词表外的结论＝缺陷（与 #148/#230/#354 同一纪律）。
#: 「为什么没补偿」必须可枚举，否则新鲜度挡住出单时又一次只能靠猜。
COMPENSATION_BASES: Tuple[str, ...] = (
    "applied",              # 读数可信，已按符号约定拨回交易所时间
    "path_unavailable",     # #338：pytest 会话里没有默认 data 路径
    "no_verified_reading",  # 从没测过 / 文件不存在
    "measurement_failed",   # 上次测量失败（error 或无 skew_ms）
    "stale_offset_applied",  # 台账#403：测量失败但沿用上次好读数（有界），仍补偿、仍如实报失败
    "stale_reading",        # 读数超过 TRADING_MAX_AGE_S，只能算历史值
    "cap_exceeded",         # |skew| 超过 COMPENSATION_CAP_S，可疑不当尺子
    "offset_inconsistent",  # 台账#392：补偿把数据推到「未来」⇒ 读数本身可疑，退回裸比较
    "no_ts",                # 台账#392：行情连 ts 都没有，年龄无从谈起（绝不塌成 0）
)

#: 台账#392：`signed = aligned_now - server_ts` 允许的最小负值（秒）。
#: 网络抖动与取整能把 signed 推到 −0.5 s 量级，容差取 2 s 把噪声挡在判据之外；
#: 真出现「比对齐后的现在还新 2 s 以上」，只能是偏移方向/大小错了或时间戳被污染。
FUTURE_TOLERANCE_S = 2.0

__all__ = ["NAME", "SIGN_CONVENTION", "SKEW_TOLERANCE_MS", "DEFAULT_MAX_AGE_S",
           "TRADING_MAX_AGE_S", "COMPENSATION_CAP_S", "COMPENSATION_BASES",
           "FAILURE_REUSE_CYCLES", "FUTURE_TOLERANCE_S",
           "status_path", "skew_ms_from_roundtrip", "record_exchange_skew",
           "read_status", "measure_once",
           "exchange_aligned_status", "exchange_aligned_now", "ticker_freshness",
           "refresh_measured_skew", "reset_offset_memo"]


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


def _carry_forward(target: Optional[str], now_epoch: float) -> Dict[str, Any]:
    """台账#403：把「最后一次成功读数」与连续失败次数抄进新记录。

    存在的原因是一条实盘事故：探测连续失败时 `record_exchange_skew(None, error=...)`
    会把盘上那份好读数整体覆盖成 `skew_ms=None`，新鲜度尺于是退回裸本机钟——
    「测不到」被实现成了「从没测过」。失败记录仍要如实写 `skew_ms=None`＋`error`
    （不把失败洗成成功），只是别再把已知事实丢掉。
    """
    from utils import status_file as sf

    good_ms, good_epoch, failures = None, None, 0
    if target:
        state, data, _gap = sf.read_json_status(target, now_epoch)
        if state == sf.STATE_OK and data:
            prev_ms = data.get("skew_ms")
            if prev_ms is not None and not data.get("error"):
                good_ms, good_epoch, failures = int(prev_ms), data.get("recorded_at_epoch"), 0
            else:
                prev_good = data.get("last_good_skew_ms")
                good_ms = int(prev_good) if prev_good is not None else None
                good_epoch = data.get("last_good_epoch")
                try:
                    failures = int(data.get("consecutive_failures") or 0)
                except (TypeError, ValueError):
                    failures = 0
    return {"last_good_skew_ms": good_ms, "last_good_epoch": good_epoch,
            "consecutive_failures": failures}


def record_exchange_skew(skew_ms: Optional[int], rtt_ms: Optional[int] = None,
                         source: str = "", path: Optional[str] = None,
                         error: Optional[str] = None,
                         server_ts_ms: Optional[int] = None) -> bool:
    """把一次测量结果落到磁盘；`skew_ms=None` + `error` 就是「测过但失败了」的记录。

    台账#403：失败记录额外携带 `last_good_*`/`consecutive_failures`——
    沿用与否由读侧判定，写侧只负责不把上次好读数洗掉。
    """
    from utils.atomic_writer import atomic_write_json

    now = datetime.now()
    target = status_path(path)
    carried = _carry_forward(target, now.timestamp())
    if skew_ms is not None and not error:
        carried = {"last_good_skew_ms": int(skew_ms),
                   "last_good_epoch": now.timestamp(), "consecutive_failures": 0}
    else:
        carried["consecutive_failures"] = int(carried["consecutive_failures"] or 0) + 1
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
        **carried,
    }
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
        "last_good_skew_ms": None, "last_good_epoch": None, "consecutive_failures": 0,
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
               recorded_at_epoch=epoch, age_s=sf.age_s(epoch, now),
               last_good_skew_ms=data.get("last_good_skew_ms"),
               last_good_epoch=data.get("last_good_epoch"),
               consecutive_failures=int(data.get("consecutive_failures") or 0))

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


#: 台账#362：偏移决定的短缓存 `{path: (bucket, decision)}`——读盘不该每笔订单都来一次。
_OFFSET_MEMO: Dict[str, Any] = {}
#: 台账#403：沿用告警限流 `{path: 上次出声的墙上时间}`。
_REUSE_ALERT_AT: Dict[str, float] = {}


def reset_offset_memo() -> None:
    """台账#362：清掉偏移决定的短缓存（测试/换读数后用，不留跨场景污染）。"""
    _OFFSET_MEMO.clear()
    _REUSE_ALERT_AT.clear()


def _reuse_after_failure(st: Dict[str, Any], max_age_s: float, cap_s: float,
                         now: float) -> Tuple[Optional[int], str]:
    """台账#403：测量失败时能否沿用上次好读数——三道界，任一不过即回到 #362 原行为。

    返回 `(可沿用的 skew_ms, basis)`。刻意不把「沿用」做成新的信任级：
    超界、超龄、量级离谱三种情况各归各自的原 basis，运营者看得见是哪一道拦的。
    """
    good = st.get("last_good_skew_ms")
    if good is None:
        return None, "measurement_failed"          # 从没测成功过＝与今天逐字节一致，绝不无中生有
    try:
        good = int(good)
    except (TypeError, ValueError):
        return None, "measurement_failed"
    try:
        failures = int(st.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = FAILURE_REUSE_CYCLES + 1
    if failures > FAILURE_REUSE_CYCLES:
        return None, "measurement_failed"          # 沿用有界：超周期就不再当现状用
    epoch = st.get("last_good_epoch")
    if not isinstance(epoch, (int, float)):
        return None, "stale_reading"
    if now - float(epoch) > max_age_s:
        return None, "stale_reading"               # 超龄读数不能因「至少比没有强」而复活
    if abs(good) > cap_s * 1000.0:
        return None, "cap_exceeded"                # 量级护栏在沿用路径上同样成立
    return good, "stale_offset_applied"


def _alert_reuse(resolved: Optional[str], good: int, st: Dict[str, Any], now: float) -> None:
    """出声一次（限流）：新鲜度挡住出单时，日志里必须看得见「此刻在沿用上次的偏移」。"""
    key = resolved or "<none>"
    last = _REUSE_ALERT_AT.get(key)
    if last is not None and now - last < REUSE_ALERT_S:
        return
    _REUSE_ALERT_AT[key] = now
    epoch = st.get("last_good_epoch")
    age_s = now - float(epoch) if isinstance(epoch, (int, float)) else -1
    logger.warning(
        f"[CLOCK_SKEW_STALE_REUSE] 探测失败但沿用上次好 skew={good}ms"
        f"（连续失败 {st.get('consecutive_failures')}/{FAILURE_REUSE_CYCLES} 周期，"
        f"该读数已老 {age_s:.0f}s）——台账#403：修复 OS 时钟或代理后此 basis 自动消失"
    )


def _offset_decision(resolved: Optional[str], max_age_s: float, cap_s: float,
                     now: float) -> Dict[str, Any]:
    """读一次盘，得出「该拨多少秒、为什么」。纯读，绝不联网（读侧不联网是本模块的口径）。"""
    from utils import status_file as sf

    if resolved is None:
        return {"applied": False, "offset_s": 0.0, "basis": "path_unavailable",
                "skew_ms": None, "detail": "no_default_path_in_test_session"}

    st = read_status(path=resolved, max_age_s=max_age_s, now=now)
    skew = st.get("skew_ms")
    state = st.get("state")
    if state == sf.STATE_FAILED:
        good, basis = _reuse_after_failure(st, max_age_s, cap_s, now)
        if basis == "stale_offset_applied":
            _alert_reuse(resolved, good, st, now)
            return {"applied": True, "offset_s": good / 1000.0, "basis": basis,
                    "skew_ms": good,
                    "detail": (f"consecutive_failures={st.get('consecutive_failures')};"
                               f"last_measurement_failed:{st.get('error')}")}
        return {"applied": False, "offset_s": 0.0, "basis": basis, "skew_ms": None,
                "detail": ";".join(str(g) for g in (st.get("gaps") or [])) or "n/a"}
    if state == sf.STATE_STALE:
        basis, val = "stale_reading", skew
    elif state != sf.STATE_OK or skew is None:
        basis, val = "no_verified_reading", skew
    elif abs(int(skew)) > cap_s * 1000.0:
        basis, val = "cap_exceeded", skew
    else:
        # 符号约定 local_minus_server：正数＝本机快 ⇒ 拨回交易所时间要减
        return {"applied": True, "offset_s": int(skew) / 1000.0, "basis": "applied",
                "skew_ms": int(skew), "detail": f"age_s={st.get('age_s')}"}
    return {"applied": False, "offset_s": 0.0, "basis": basis, "skew_ms": val,
            "detail": ";".join(str(g) for g in (st.get("gaps") or [])) or "n/a"}


def exchange_aligned_status(path: Optional[str] = None, max_age_s: float = TRADING_MAX_AGE_S,
                           cap_s: float = COMPENSATION_CAP_S,
                           now: Optional[float] = None) -> Dict[str, Any]:
    """台账#362 唯一的「对齐到交易所时间」出口：把已验证的时钟偏移从本机读数里拨掉。

    存在的原因是一条实盘事实：11-26 07:59 本机比 OKX 快 13 045 ms，而 `abs(time.time() -
    ticker["ts"])` 这类**跨源时间窗**把两端各挪了 13 s——新鲜数据被判过期，开仓被 10 s
    新鲜度门全部拒掉。补偿的是**测量**，不是阈值：阈值一个字节都不动，读数不可信时行为
    与今天完全一致（fail-closed，挡住而不是放过）。

    返回 `{"aligned_now","offset_s","applied","basis","skew_ms","detail","path"}`；
    `basis` 只能落在 `COMPENSATION_BASES` 里，「没补偿」永远带着原因。
    """
    import time as _t

    now = _t.time() if now is None else float(now)
    resolved = status_path(path)
    memo_key = resolved or "<none>"
    bucket = int(now // MEMO_TTL_S)
    cached = _OFFSET_MEMO.get(memo_key)
    if cached and cached[0] == bucket:
        decision = cached[1]
    else:
        decision = _offset_decision(resolved, max_age_s, cap_s, now)
        if path is None:
            _OFFSET_MEMO[memo_key] = (bucket, decision)
    out = dict(decision)
    out["aligned_now"] = now - out["offset_s"]
    out["path"] = resolved
    out["queried_at"] = datetime.fromtimestamp(now).isoformat(timespec="seconds")
    return out


def exchange_aligned_now(path: Optional[str] = None, max_age_s: float = TRADING_MAX_AGE_S,
                         cap_s: float = COMPENSATION_CAP_S,
                         now: Optional[float] = None) -> Tuple[float, str]:
    """`(对齐后的当前时间, basis)`——调用点只需一行，日志里必须带上 basis。"""
    st = exchange_aligned_status(path=path, max_age_s=max_age_s, cap_s=cap_s, now=now)
    return float(st["aligned_now"]), str(st["basis"])


def _normalize_ts_seconds(ts: Any) -> Optional[float]:
    """把行情时间戳归一到「秒」：OKX 既可能给毫秒（>1e11）也可能给秒。"""
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val / 1000.0 if val > 1e11 else val


def ticker_freshness(ts: Any, max_age_s: float, path: Optional[str] = None,
                     now: Optional[float] = None) -> Dict[str, Any]:
    """台账#392：**唯一**的「这条行情多久了」判据——带符号，且只读盘不联网。

    #362 把年龄从裸本机时间换成对齐交易所时间，但留了 `abs()`：偏移读数一旦过期或
    方向不对（运营者修好 OS 时钟后盘上还是旧的 +13 s），真 ticker 会被推到
    「对齐后的未来」，`abs()` 把 −11.8 s 折成 +11.8 s，两道新鲜度门双双重新关死，
    而且日志里看不出是补偿在杀人。所以：

      · `signed = aligned_now - server_ts` 显著为负 ⇒ 补偿可疑 ⇒ **basis 改记
        `offset_inconsistent` 并退回裸比较**（宁可少补，不可错挡）；
      · 其余情形按 `|signed|` 与阈值比，与 #362 逐字相同；
      · 阈值由调用点给（执行侧 10 s、`okx_client` 5 s），本函数不含任何阈值。

    返回 `{age_s, raw_age_s, signed_age_s, basis, applied, future_dated, fresh,
    max_age_s, server_ts}`；无 ts ⇒ `age_s=None / basis="no_ts" / fresh=False`。
    """
    import time as _t

    now = _t.time() if now is None else float(now)
    server_ts = _normalize_ts_seconds(ts)
    out: Dict[str, Any] = {"server_ts": server_ts, "max_age_s": float(max_age_s),
                           "raw_age_s": None, "signed_age_s": None, "age_s": None,
                           "applied": False, "basis": "no_ts", "future_dated": False,
                           "fresh": False}
    if server_ts is None:
        return out
    out["raw_age_s"] = now - server_ts
    st = exchange_aligned_status(path=path, now=now)
    aligned_now = float(st["aligned_now"])
    signed = aligned_now - server_ts
    out["signed_age_s"] = signed
    out["applied"] = bool(st["applied"])
    basis = str(st["basis"])
    if out["applied"] and signed < -FUTURE_TOLERANCE_S:
        # 补偿把数据推到未来＝这把尺子可疑：退回裸比较，并让调用点把 basis 打进日志。
        basis = "offset_inconsistent"
        out["future_dated"] = True
        out["age_s"] = abs(out["raw_age_s"])
    else:
        out["age_s"] = abs(signed)
    out["basis"] = basis
    out["fresh"] = bool(out["age_s"] is not None and out["age_s"] <= float(max_age_s))
    return out


def refresh_measured_skew(proxy: str = "", source: str = "clock_skew.refresh",
                          path: Optional[str] = None, timeout: float = 6.0) -> Dict[str, Any]:
    """台账#362：现场测一次并落盘，返回 `{ok, skew_ms, basis, detail}`（唯一会联网的出口）。

    存在的原因是补偿依赖盘上那份读数，而读数一旦超过 `TRADING_MAX_AGE_S` 就**自动失效**
    ——失效方向是 fail-closed（挡住开仓），但「六小时后再也没下过单」这种事故不该靠人记得
    手动跑工具。引擎侧周期调用本函数即可；任何异常都转成结构化结果，绝不抛（#309）。
    """
    res = measure_once(proxy=proxy, persist=True, source=source, path=path, timeout=timeout)
    out: Dict[str, Any] = {"ok": bool(res.get("ok")), "skew_ms": res.get("skew_ms"),
                           "rtt_ms": res.get("rtt_ms"), "detail": res.get("error") or ""}
    import time as _t

    decision = _offset_decision(status_path(path), TRADING_MAX_AGE_S,
                                COMPENSATION_CAP_S, _t.time())
    out["basis"] = decision["basis"]
    out["offset_s"] = decision["offset_s"]
    return out


if __name__ == "__main__":
    res = measure_once(persist="--record" in sys.argv)
    print(f"[clock_skew] {res}")
    print(f"[clock_skew] status {read_status()}")
    print(f"[clock_skew] aligned {exchange_aligned_status()}")
