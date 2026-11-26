# -*- coding: utf-8 -*-
"""台账#362（第 86 轮）：时钟偏移下的价格新鲜度——量错的尺子不是安全余量。

原始事实（11-26 07:59，实盘）：本机时钟比 OKX 快 **13 045 ms**（`data/clock_skew_status.json`，
`sign_convention=local_minus_server`，正数＝本机快）。而两处新鲜度判据都用
`abs(time.time() - ticker["ts"]/1000)` 与阈值比：

  · `core/okx_client.py:1313` `_is_ticker_server_fresh` 阈值 5 s ⇒ **每个真 ticker 都被判陈旧**
    （11-26 全天 "Ignoring stale ticker response" 387 次）；
  · `execution/order_executor/_position_eviction.py:47` 阈值 10 s ⇒ **每一笔开仓被拒**
    （实测读数 13.3–14.7 s，真实滞后 0.6–1.1 s）。

于是「闸门都过了、就是不出单」的唯一卡点不是风控，而是**跨源时间窗的两端被挪动了 13 s**。
本文件钉住三条纪律：

  1. 新鲜度必须量「数据的真实年龄」，做法是减去**已验证**的时钟偏移（补偿的是测量，不是阈值）；
     `price_freshness_max_age_sec=10` / `ticker_max_server_age_seconds=5` 一个字都不放宽。
  2. 偏移读数**只在可信时参与**：读不到 / 超龄 / 量级离谱 ⇒ 一律不补偿，
     行为退回今天（fail-closed：宁可挡住，也不靠一个可疑数字放行）。
     台账#403 更正其中一支：「上次测量失败」不再等于失忆——盘上若还有 **≤ `FAILURE_REUSE_CYCLES`
     个周期**的好读数，以 `basis=stale_offset_applied` 继续沿用（超龄/超界/离谱仍不补偿）。
  3. 一把尺：跨交易所时间戳的年龄只能由 `utils.clock_skew` 提供，执行侧不得再写
     `time.time() - ts`（第 4 组是源码级门禁，防的就是下一个补丁又把窗口两端各挪一次）。
"""
import asyncio
import json
import os
import time
from datetime import datetime

import pytest

from execution.order_executor._position_eviction import PositionEvictionMixin
from utils import clock_skew
from utils.clock_skew import (COMPENSATION_BASES, DEFAULT_MAX_AGE_S,
                              TRADING_MAX_AGE_S, exchange_aligned_now,
                              exchange_aligned_status)


# ── 夹具：偏移读数写在 tmp（实盘 data/ 一个字节都不碰，#338） ──────────────
# 台账#408：锚点**必须取活的墙上时间**。`_write_status` 把它写进 `recorded_at_epoch`，
# 而新鲜度尺的 6 h 超龄判据 `TRADING_MAX_AGE_S` 是拿真实 now 去比这个数——历元一写死，
# 本文件就在那一刻 + 6 h 之后整片转红（11-26 实测 14:01:27 起爆），红的是夹具的日历而不是逻辑。
# 取活的 now 同时满足原注释的顾虑：量级是真历元，不会让「读数年龄」判据抢在补偿逻辑之前失败。
NOW = time.time()


def _write_status(tmp_path, skew_ms, *, recorded_ago_s=0.0, error=None, anchor=NOW):
    payload = {
        "skew_ms": skew_ms,
        "rtt_ms": 900,
        "server_ts_ms": int((anchor - (skew_ms or 0) / 1000.0) * 1000),
        "source": "test_r86",
        "error": error,
        "recorded_at": datetime.fromtimestamp(anchor - recorded_ago_s).isoformat(timespec="seconds"),
        "recorded_at_epoch": anchor - recorded_ago_s,
        "pid": os.getpid(),
        "sign_convention": clock_skew.SIGN_CONVENTION,
        "tolerance_ms": clock_skew.SKEW_TOLERANCE_MS,
        "max_age_s": DEFAULT_MAX_AGE_S,
    }
    path = os.path.join(str(tmp_path), clock_skew.NAME)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return path


def _exchange_ts_ms(*, real_age_s=0.0, local_skew_s=0.0):
    """交易所侧时间戳：数据真实年龄 real_age_s，且本机比交易所快 local_skew_s。

    同一瞬间本机读数 = 交易所时间 + local_skew_s，所以 ts = now − local_skew_s − real_age_s。
    """
    return int((time.time() - local_skew_s - real_age_s) * 1000)


class _Client:
    def __init__(self, ts_ms):
        self._ts = ts_ms

    async def get_ticker_async(self, symbol):
        return {"ts": str(self._ts), "last": "0.6677", "instId": symbol}


class _Host(PositionEvictionMixin):
    """只挂混合逻辑，避开整台执行器。"""

    def __init__(self, ts_ms, max_age_sec=10.0):
        self.okx_client = _Client(ts_ms)
        self.config = {"execution": {"price_freshness_max_age_sec": max_age_sec}}


def _fresh(host):
    return asyncio.run(host._check_price_freshness("SUI-USDT-SWAP"))


def _patch_skew(monkeypatch, path):
    """调用点仍走默认路径；测试把默认路径指向 tmp 里的那份读数。

    台账#392（第 87 轮）之后，消费点从「各文件自己调 `exchange_aligned_now`」改成
    统一调 `clock_skew.ticker_freshness()`，所以夹具改钉**路径解析**这一层
    （`status_path`）而不是消费点的函数名：判据本身一个字没动——仍是真实消费点
    读 tmp 里那份偏移读数，只是不再依赖调用点怎么 import。
    """
    monkeypatch.setattr(clock_skew, "status_path", lambda _path=None: path)


# ══════════════════════════════════════════════════════════════════
# 1. 补偿本身：只在可信读数上生效，方向与符号约定一致
# ══════════════════════════════════════════════════════════════════
def test_compensation_subtracts_verified_skew(tmp_path):
    now = NOW
    out = exchange_aligned_status(path=_write_status(tmp_path, 13045), now=now)
    assert out["applied"] is True
    assert out["basis"] == "applied"
    assert out["offset_s"] == pytest.approx(13.045)
    assert out["skew_ms"] == 13045
    # 正数＝本机快 ⇒ 对齐到交易所时间要往回拨
    assert out["aligned_now"] == pytest.approx(now - 13.045)


def test_compensation_direction_for_a_slow_local_clock(tmp_path):
    now = NOW
    out = exchange_aligned_status(path=_write_status(tmp_path, -5000), now=now)
    assert out["applied"] is True
    assert out["aligned_now"] == pytest.approx(now + 5.0)


def test_helper_basis_vocabulary_is_closed(tmp_path):
    assert isinstance(COMPENSATION_BASES, tuple)
    out = exchange_aligned_status(path=_write_status(tmp_path, 13045), now=NOW)
    assert out["basis"] in COMPENSATION_BASES


# ══════════════════════════════════════════════════════════════════
# 2. 不可信 ⇒ 不补偿（fail-closed：行为退回「本机时钟就当它对」的今天）
# ══════════════════════════════════════════════════════════════════
def test_no_status_file_is_not_applied(tmp_path):
    now = NOW
    aligned, basis = exchange_aligned_now(path=os.path.join(str(tmp_path), "nope.json"), now=now)
    assert aligned == pytest.approx(now)
    assert basis in COMPENSATION_BASES and basis != "applied"


def test_measurement_failed_status_is_not_applied(tmp_path):
    path = _write_status(tmp_path, None, error="ConnectTimeout: proxy down")
    aligned, basis = exchange_aligned_now(path=path, now=NOW)
    assert basis == "measurement_failed"
    assert aligned == pytest.approx(NOW)


def test_stale_status_is_not_applied(tmp_path):
    path = _write_status(tmp_path, 13045, recorded_ago_s=TRADING_MAX_AGE_S + 120)
    aligned, basis = exchange_aligned_now(path=path, now=NOW)
    assert basis.startswith("stale")
    assert aligned == pytest.approx(NOW)


def test_absurd_skew_magnitude_is_not_applied(tmp_path):
    path = _write_status(tmp_path, 12 * 60 * 1000)
    aligned, basis = exchange_aligned_now(path=path, now=NOW)
    assert basis == "cap_exceeded"
    assert aligned == pytest.approx(NOW)


def test_skew_of_zero_is_harmless(tmp_path):
    aligned, basis = exchange_aligned_now(path=_write_status(tmp_path, 0), now=NOW)
    assert basis == "applied"
    assert aligned == pytest.approx(NOW)


# ══════════════════════════════════════════════════════════════════
# 3. 两个实盘判据：真实年龄 0.8 s 的数据在 +13 s 偏移下必须算新鲜；
#    真实年龄 25 s 的数据补偿之后仍必须算过期
# ══════════════════════════════════════════════════════════════════
def test_fresh_ticker_survives_fast_local_clock(monkeypatch, tmp_path):
    host = _Host(_exchange_ts_ms(real_age_s=0.8, local_skew_s=13.045))
    _patch_skew(monkeypatch, _write_status(tmp_path, 13045))
    assert _fresh(host) is True


def test_fixture_anchor_must_age_with_real_clock():
    """台账#408：夹具锚点**不得写死历元**。

    `_write_status` 把 `recorded_at_epoch` 写成 `anchor - recorded_ago_s`，而新鲜度尺的
    6 h 超龄判据（`TRADING_MAX_AGE_S`）是拿**真实墙上时间**去比这个数的：锚点一旦写死，
    本文件就在「写完 6 h 之后」整片转红——红的是夹具的日历，不是被测逻辑。
    这条测试是那颗定时炸弹本身的门禁：写死即红。
    """
    age = time.time() - NOW
    assert age < TRADING_MAX_AGE_S, (
        f"#408 复发：夹具锚点已老 {age:.0f}s > TRADING_MAX_AGE_S={TRADING_MAX_AGE_S}s "
        f"⇒ 所有『读数新鲜』的用例会先被判 stale，测不到补偿逻辑"
    )


def test_genuinely_stale_ticker_still_rejected_with_compensation(monkeypatch, tmp_path):
    host = _Host(_exchange_ts_ms(real_age_s=25.0, local_skew_s=13.045))
    _patch_skew(monkeypatch, _write_status(tmp_path, 13045))
    assert _fresh(host) is False


def test_rejects_when_no_verified_skew_and_data_is_raw_stale(monkeypatch, tmp_path):
    """读不到偏移 ⇒ 不补偿：本机快 13 s 的数据照旧被挡住，不靠猜放行。"""
    host = _Host(_exchange_ts_ms(real_age_s=0.8, local_skew_s=13.045))
    _patch_skew(monkeypatch, os.path.join(str(tmp_path), "absent.json"))
    assert _fresh(host) is False


def test_stale_reading_does_not_rescue_a_stale_ticker(monkeypatch, tmp_path):
    """偏移读数超龄 ⇒ 不补偿；此时真实年龄 0.4 s 的数据会被挡住（可见的代价，不是隐患）。"""
    host = _Host(_exchange_ts_ms(real_age_s=0.4, local_skew_s=13.045))
    path = _write_status(tmp_path, 13045, recorded_ago_s=TRADING_MAX_AGE_S + 1)
    _patch_skew(monkeypatch, path)
    assert _fresh(host) is False


def _bare_client():
    from core.okx_client import OKXClient
    client = object.__new__(OKXClient)
    client._ticker_cache = {}
    client._ticker_cache_ttl_normal = 2.0
    client._ticker_cache_ttl_degraded = 30.0
    client._ticker_max_server_age_seconds = 5.0
    client._network_healthy = True
    return client


def test_client_server_fresh_compensates_skew(monkeypatch, tmp_path):
    path = _write_status(tmp_path, 13045)
    _patch_skew(monkeypatch, path)
    client = _bare_client()
    ticker = {"ts": str(_exchange_ts_ms(real_age_s=0.4, local_skew_s=13.045)), "last": "100"}
    assert client._is_ticker_server_fresh(ticker) is True


def test_client_server_fresh_still_rejects_real_staleness(monkeypatch, tmp_path):
    path = _write_status(tmp_path, 13045)
    _patch_skew(monkeypatch, path)
    client = _bare_client()
    ticker = {"ts": str(_exchange_ts_ms(real_age_s=20.0, local_skew_s=13.045)), "last": "100"}
    assert client._is_ticker_server_fresh(ticker) is False


def test_client_server_fresh_without_skew_reading_is_unchanged():
    """pytest 会话里默认路径为 None（#338）⇒ 不补偿，20 s 数据照旧判陈旧。"""
    client = _bare_client()
    assert client._is_ticker_server_fresh({"ts": str(_exchange_ts_ms(real_age_s=20.0)),
                                           "last": "100"}) is False


def test_client_pre_cache_hit_no_longer_blocks_fresh_ws_ticker(monkeypatch, tmp_path):
    """今天的连带伤害：+13 s 偏移让 WS 写入的 ticker 在缓存命中判据上也被丢掉。"""
    path = _write_status(tmp_path, 13045)
    _patch_skew(monkeypatch, path)
    client = _bare_client()
    ticker = {"ts": str(_exchange_ts_ms(real_age_s=0.4, local_skew_s=13.045)), "last": "100"}
    client._ticker_cache["SUI-USDT-SWAP"] = {"data": ticker, "ts": time.time()}
    client._make_request = lambda *a: (_ for _ in ()).throw(AssertionError("不该再打 REST"))
    assert client.get_ticker("SUI-USDT-SWAP") is ticker


# ══════════════════════════════════════════════════════════════════
# 4. 一把尺：跨交易所时间戳的年龄不得在执行侧另写一份
# ══════════════════════════════════════════════════════════════════
def _repo_read(rel):
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


def _second_ruler_lines(src):
    out = []
    for ln in src.splitlines():
        s = ln.strip()
        if s.startswith("#") or "time.time()" not in s:
            continue
        if "int(ts)" in s or "server_ts" in s:
            out.append(s)
    return out


@pytest.mark.parametrize("rel", [
    "execution/order_executor/_position_eviction.py",
    "execution/order_executor/_executor.py",
    "core/okx_client.py",
])
def test_no_second_ruler_for_exchange_timestamp_age(rel):
    offenders = _second_ruler_lines(_repo_read(rel))
    assert not offenders, f"{rel} 仍在自己算跨源年龄：{offenders}"


# ══════════════════════════════════════════════════════════════════
# 5. 补偿依赖的那份读数必须自己保持新鲜：刷新失败＝**有界沿用**上次好读数（#403），超界才回到「挡住」
# ══════════════════════════════════════════════════════════════════
def _persisting_fake_measure(skew_ms, error=""):
    """替身：不联网，但照真实实现把结果落盘（persist 那一步是本函数的职责）。"""
    def fake(proxy="", persist=False, source="", path=None, timeout=6.0, base_url=None):
        if persist:
            clock_skew.record_exchange_skew(
                skew_ms, rtt_ms=900 if skew_ms is not None else None, source=source, path=path,
                error=error or None,
                server_ts_ms=int((time.time() - (skew_ms or 0) / 1000.0) * 1000) if skew_ms is not None else None)
        return {"ok": skew_ms is not None, "skew_ms": skew_ms,
                "rtt_ms": 900 if skew_ms is not None else None,
                "server_ts_ms": None, "error": error}
    return fake


def test_refresh_persists_and_the_reader_immediately_uses_it(tmp_path, monkeypatch):
    path = os.path.join(str(tmp_path), clock_skew.NAME)
    seen = {}
    inner = _persisting_fake_measure(13045)

    def fake(*a, **kw):
        seen.update(kw)
        return inner(**kw)

    monkeypatch.setattr(clock_skew, "measure_once", fake)
    out = clock_skew.refresh_measured_skew(proxy="http://127.0.0.1:7897", path=path)
    assert out["ok"] is True and out["skew_ms"] == 13045
    assert out["basis"] == "applied" and out["offset_s"] == pytest.approx(13.045)
    assert seen["proxy"] == "http://127.0.0.1:7897" and seen["persist"] is True
    aligned, basis = exchange_aligned_now(path=path)
    assert basis == "applied" and aligned == pytest.approx(time.time() - 13.045, abs=0.5)


def test_refresh_failure_keeps_the_value_and_reuses_it_bounded(tmp_path, monkeypatch):
    """台账#403 更正本用例原口径：一次失败**不再等于**立刻停止补偿。

    原来钉的是「失败即停补偿」（fail-closed 方向），代价是 11-26 13:19–13:28 那 9 分钟实盘失明：
    盘上有可信读数，判据却退回裸本机钟，把 0.5 s 的行情量成 12 s。签字后的口径＝
    **有界沿用**（≤ `FAILURE_REUSE_CYCLES` 个刷新周期），超界照旧停止补偿。
    本用例原样保留它真正在保的两件事：失败如实写盘（`error` ＋ `skew_ms=None`）＋好读数不被抹掉。
    """
    path = _write_status(tmp_path, 13045)
    assert exchange_aligned_now(path=path, now=NOW)[1] == "applied"

    monkeypatch.setattr(clock_skew, "measure_once",
                        lambda *a, **kw: _persisting_fake_measure(None, "ConnectTimeout: proxy down")(**kw))
    out = clock_skew.refresh_measured_skew(path=path)
    assert out["ok"] is False
    assert out["basis"] == "stale_offset_applied"          # 第 1 个周期：沿用，不再失明
    raw = json.load(open(path, encoding="utf-8"))
    assert raw["error"] and raw["skew_ms"] is None         # 失败事实仍然可见（没洗成成功）
    assert raw["last_good_skew_ms"] == 13045               # 好读数没被覆盖掉
    aligned, basis = exchange_aligned_now(path=path, now=NOW)
    assert basis == "stale_offset_applied" and aligned == pytest.approx(NOW - 13.045)

    for _ in range(clock_skew.FAILURE_REUSE_CYCLES):       # 超界⇒回到原行为：不补偿＝挡住
        clock_skew.refresh_measured_skew(path=path)
    aligned, basis = exchange_aligned_now(path=path, now=NOW)
    assert basis == "measurement_failed" and aligned == pytest.approx(NOW)


def test_monitoring_loop_survives_a_broken_client():
    """刷新循环不能因异常终止：任务死了＝补偿不再续期，六小时后开仓全被挡住。"""
    import asyncio

    from orchestration.scheduler._monitoring import MonitoringMixin

    class _Boom:
        def active_proxy(self):
            raise RuntimeError("client gone")

    class _Host(MonitoringMixin):
        def __init__(self):
            self.okx_client = _Boom()

        def _get_loop_interval(self, name, default):
            return default

    async def _round():
        task = asyncio.ensure_future(_Host()._clock_skew_refresh_loop())
        await asyncio.sleep(0.3)
        alive = not task.done()
        task.cancel()
        return alive

    assert asyncio.run(_round()) is True
