# -*- coding: utf-8 -*-
"""台账#392（第 87 轮）：补偿过的新鲜度必须带符号——`abs()` 把方向吃了。

台账#362 把两处新鲜度判据从裸 `abs(time.time() - ts)` 换成
`abs(exchange_aligned_now() - ts)`，**阈值一个字没动**，实盘 67 笔订单因此复活。
但 `abs()` 留下的洞此刻变成了承重风险：

  · 偏移为正（本机快）且读数正确 ⇒ 补偿后 age ≈ 1 s ⇒ 放行（#362 的战果）；
  · **运营者按建议修好 OS 时钟之后**，盘上那份旧读数（13 045 ms）还没过期
    （`TRADING_MAX_AGE_S=6h`、重测环 1800 s），于是 `aligned_now` 被拨到**过去** 13 s，
    真 ticker 的 `ts` 反而落在「未来」——`abs()` 把 −11.8 s 折成 **+11.8 s**，
    10 s 门与 5 s 门双双重新关死。**修时钟会把系统打回「不出单」，且没有任何一行日志说明为什么。**

所以判据必须**带符号**：`signed = aligned_now - server_ts`。

  1. `signed` 显著为负（ticker 比「对齐后的现在」还新）⇒ 补偿本身可疑，
     **退回裸比较**并把 basis 记成 `offset_inconsistent`——这一支的方向是
     「不让一个错的偏移数字挡住真数据」，与 #362 的「不让脏尺子冤枉新鲜数据」同一条心法；
  2. 其余情形按 `|signed|` 与阈值比，行为与 #362 逐字相同；
  3. **一把尺**：`_position_eviction`（10 s）与 `core/okx_client._ticker_server_age_seconds`（5 s）
     只能调 `utils.clock_skew.ticker_freshness()`，谁再自己写一遍窗口，第 4 组源码门禁就变红；
  4. 阈值（10 s／5 s）不是本轮对象，`config.yaml:93` 与 `_ticker_max_server_age_seconds` 不得动。
"""
import os
import time

import pytest

from execution.order_executor._position_eviction import PositionEvictionMixin
from utils import clock_skew

SKEW_MS = 13045                     # 11-26 07:59 实盘读数（本机快 13.045 s）
SKREW_S = SKEW_MS / 1000.0


def _fake_decision(applied=True, offset_s=0.0, basis="applied", aligned_now=None):
    """替换 `exchange_aligned_status`：只喂判据，不碰磁盘也不联网。"""
    def _inner(*a, **kw):
        return {"applied": applied, "offset_s": offset_s, "basis": basis,
                "aligned_now": aligned_now, "skew_ms": int(offset_s * 1000), "detail": "test"}
    return _inner


def _ms(seconds_from_real_now):
    return int((time.time() + seconds_from_real_now) * 1000)


# ── 1. 带符号判据本身 ────────────────────────────────────────────────────
def test_01_ticker_freshness_exists_and_is_the_single_ruler():
    assert hasattr(clock_skew, "ticker_freshness"), "跨交易所时间戳年龄必须只有一个出处"
    doc = clock_skew.ticker_freshness.__doc__ or ""
    assert "signed" in doc.lower() or "符号" in doc


def test_02_correct_compensation_still_passes_fresh_ticker(monkeypatch):
    """偏移读数可信且方向正确：age=1.2 s，放行——#362 的战果必须原样保住。

    注意 ts 的参照系：`ts` 是交易所自己的钟，「落后 1.2 s」是相对 **对齐后** 的现在，
    不是相对本机裸钟（本机快 13.045 s，按裸钟造数据就等于造出一条未来时间戳）。
    """
    aligned = time.time() - SKREW_S                       # 补偿后的交易所时间
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(True, SKREW_S, "applied", aligned))
    out = clock_skew.ticker_freshness((aligned - 1.2) * 1000, max_age_s=10.0)
    assert out["basis"] == "applied"
    assert out["age_s"] == pytest.approx(1.2, abs=0.4)
    assert out["fresh"] is True


def test_03_clock_corrected_with_stale_reading_must_not_block(monkeypatch):
    """核心：OS 已修好、盘上读数仍是 +13 s ⇒ 补偿把 ticker 推到「未来」。

    数据形态：ticker 的 ts 按真实时间走（本机裸钟已对齐，滞后 1.2 s），而读数还把
    aligned_now 往过去拨 13.045 s。这一支若按 `abs()` 判，会得到 11.8 s > 10 s
    （不出单）；带符号后必须退回裸比较（1.2 s）并如实记 basis=`offset_inconsistent`。
    """
    ts_ms = _ms(-1.2)                                     # 真实滞后 1.2 s
    stale_aligned = time.time() - SKREW_S                  # 过期的补偿：把现在拨到过去
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(True, SKREW_S, "applied", stale_aligned))
    out = clock_skew.ticker_freshness(ts_ms, max_age_s=10.0)
    assert out["future_dated"] is True
    assert out["basis"] == "offset_inconsistent"
    assert out["age_s"] == pytest.approx(1.2, abs=0.4)   # 裸比较，不是 |−11.8|
    assert out["fresh"] is True


def test_04_genuinely_stale_ticker_still_rejects(monkeypatch):
    """真过期（落后 30 s）不得被未来探测顺手放过——补偿正确时 signed=+30，照旧拒。"""
    aligned = time.time() - SKREW_S
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(True, SKREW_S, "applied", aligned))
    out = clock_skew.ticker_freshness((aligned - 30.0) * 1000, max_age_s=10.0)
    assert out["future_dated"] is False
    assert out["basis"] == "applied"
    assert out["age_s"] == pytest.approx(30.0, abs=0.6)
    assert out["fresh"] is False


def test_05_uncompensated_paths_keep_pre_r87_behaviour(monkeypatch):
    """读数不可信（stale/无/失败）⇒ 与今天逐字相同：用裸 age 判，basis 原样带出。"""
    ts_ms = _ms(-1.2)
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(False, 0.0, "stale_reading", time.time()))
    out = clock_skew.ticker_freshness(ts_ms, max_age_s=10.0)
    assert out["basis"] == "stale_reading"
    assert out["future_dated"] is False
    assert out["age_s"] == pytest.approx(1.2, abs=0.4)
    assert out["fresh"] is True


def test_06_future_beyond_small_tolerance_only():
    """滞后 1 s 的抖动不是「未来」：容差内不得改判，否则把测量噪声当缺陷。"""
    assert clock_skew.FUTURE_TOLERANCE_S >= 1.0


def test_07_missing_ts_is_structured_not_zero(monkeypatch):
    """无 ts ⇒ age=None／fresh=False，绝不塌成「0 秒所以新鲜」。"""
    out = clock_skew.ticker_freshness(None, max_age_s=10.0)
    assert out["basis"] == "no_ts" and out["age_s"] is None and out["fresh"] is False
    out2 = clock_skew.ticker_freshness("not-a-number", max_age_s=10.0)
    assert out2["basis"] == "no_ts" and out2["fresh"] is False


def test_08_seconds_unit_ts_normalized(monkeypatch):
    """秒级 ts（<1e11）与毫秒级 ts 必须同一把尺。"""
    ts_s = time.time() - 1.2
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(False, 0.0, "no_verified_reading", time.time()))
    out = clock_skew.ticker_freshness(ts_s, max_age_s=10.0)
    assert out["age_s"] == pytest.approx(1.2, abs=0.4) and out["fresh"] is True


def test_09_basis_vocabulary_is_closed_and_includes_new_member():
    """`COMPENSATION_BASES` 是封闭词表：新结论必须显式入库（#148/#230/#354 同一纪律）。"""
    assert "offset_inconsistent" in clock_skew.COMPENSATION_BASES
    assert len(set(clock_skew.COMPENSATION_BASES)) == len(clock_skew.COMPENSATION_BASES)


def test_10_refresh_loop_interval_tightened():
    """重测环从 1800 s 收到 600 s：读数错的最大暴露窗必须小于「一单都发不出去」的忍耐阈值。"""
    src = os.path.join(clock_skew.repo_root(), "orchestration", "scheduler", "_monitoring.py")
    body = open(src, encoding="utf-8").read()
    assert '"clock_skew_refresh", 600' in body


# ── 2. 两个消费点必须走同一把尺 ──────────────────────────────────────────
def _run_eviction_check(monkeypatch, ts_ms, max_age_s=10.0):
    host = PositionEvictionMixin()
    host.config = {"execution": {"price_freshness_max_age_sec": max_age_s}}
    host.okx_client = None
    import asyncio
    return asyncio.run(host._check_price_freshness("SUI-USDT-SWAP", ticker={"ts": ts_ms, "last": "0.67"}))


def test_11_eviction_gate_opens_after_clock_fix(monkeypatch):
    """OS 修好、读数没跟上：执行侧不得再挡单（实盘形态＝修完时钟反而不出单）。"""
    ts_ms = _ms(-1.2)                                    # 真实新鲜的一拍
    stale_aligned = time.time() - SKREW_S                # 过期的补偿把它推到「未来」
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(True, SKREW_S, "applied", stale_aligned))
    assert _run_eviction_check(monkeypatch, ts_ms) is True


def test_12_eviction_gate_still_closes_on_real_staleness(monkeypatch):
    aligned = time.time() - SKREW_S
    monkeypatch.setattr(clock_skew, "exchange_aligned_status",
                        _fake_decision(True, SKREW_S, "applied", aligned))
    assert _run_eviction_check(monkeypatch, (aligned - 31.0) * 1000) is False


def test_13_no_ticker_and_no_ts_paths_fail_closed():
    import asyncio
    host = PositionEvictionMixin()
    host.config = {"execution": {"price_freshness_max_age_sec": 10.0}}
    host.okx_client = None
    assert asyncio.run(host._check_price_freshness("X-USDT", ticker=None)) is False


def test_14_source_gate_both_sites_use_the_single_ruler():
    """门禁：三处判据不得再自己写窗口（#362 的补丁若被复制粘贴就白做）。

    第三处＝`_executor._maybe_refresh_price_before_placement` 的 3 s 预下单校验：
    它只重报价不挡单，危害小，但同一把尺必须只有一个出处（#230 词表纪律同源）。
    """
    root = clock_skew.repo_root()
    for rel in (os.path.join("execution", "order_executor", "_position_eviction.py"),
                os.path.join("core", "okx_client.py"),
                os.path.join("execution", "order_executor", "_executor.py")):
        body = open(os.path.join(root, rel), encoding="utf-8").read()
        assert "ticker_freshness(" in body, f"{rel} 必须调用 utils.clock_skew.ticker_freshness()"
        assert "abs(aligned_now -" not in body, f"{rel} 仍在自算对齐年龄（符号被 abs 吃掉）"
        assert "abs(_aligned -" not in body, f"{rel} 仍在自算对齐年龄（符号被 abs 吃掉）"
