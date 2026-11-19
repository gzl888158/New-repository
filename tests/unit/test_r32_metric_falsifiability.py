# -*- coding: utf-8 -*-
"""第 32 轮 #145：风险维度判据可证伪化（恒真 1.0 修复）

实盘证据（data/risk_events.jsonl，2026-11-19 统计）：
  direction emergency "executed" ×4172、concentration critical ×4929+、
  concentration emergency ×41（最近 16:20，旧代码仍在刷）。
旧判据是恒真的：
  direction     = |L-S| / (L+S)          → 任何单一方向持仓结构性 1.0
  concentration = 0.6×(币种/总暴露) + 0.4×(策略/总暴露) → 自归一，单一币种结构性 1.0
后果：判据与资金规模无关，既无法区分 9 USDT 名义与 4×权益名义，也无法被证伪。
恒真的实际代价（第 32 轮重启取证更正）＝告警噪声（每 311s 三维各落一行 emergency）
＋风险快照失真＋#126 emergency_stop 无法接线。曾推断它经
core/strategy_engine.py:211 _check_risk_gate「任一维度 ≥0.85 拒单」长期压制开仓，
实盘证据否定：`Signal filtered by risk gate` 近 6 个交易日全 0，且该门只挂在
StrategyEngine.process_tick/process_bar 上，生产开仓路径（策略 _process_tick +
AGI hard_block_reason）无调用方 ⇒ 登记 #155（pre_trade_risk_check 属空头开关）。

新语义（本文件断言）：用权益做分母，使阈值重新具备可解释的量纲。
  direction     = 失衡率 × min(1, 总暴露/权益)   （保留 15% 权益跳过门）
  concentration = 0.6×min(1, 最大币种暴露/权益) + 0.4×min(1, 最大策略暴露/权益)
  权益未知（<=0 或查询异常）→ 回退旧自归一比（fail-closed，宁可高估不可低估）。

离线复现（同一 RealTimeRiskMonitor 代码路径，改前实测）：
  单仓 暴露540(4.2×权益) → direction 1.00[emergency] concentration 1.00[emergency]
  单仓 暴露108(0.83×权益)→ direction 1.00[emergency] concentration 1.00[emergency]
  单仓 暴露  9(0.07×权益)→ direction 0.00[info]      concentration 1.00[emergency]  ← 恒真
  对锁           净敞口 0 → direction 0.00[info]      concentration 1.00[emergency]  ← 恒真
"""
import asyncio
import atexit
import os
import shutil
import tempfile
import unittest

from core.risk_monitor import RealTimeRiskMonitor, RiskAlertLevel

EQUITY = 130.0  # 近似实盘 equity_monitor_state.json last_known_equity

# 测试面持久化目录：system.data_dir 显式注入（#147），risk_events.jsonl 只会落这里，
# 绝不落生产 data/——异步 _check_risks() 会走告警落盘路径，必须物理隔离而非只靠打桩。
_TMP_DATA_DIR = tempfile.mkdtemp(prefix="r32_metric_")
atexit.register(shutil.rmtree, _TMP_DATA_DIR, True)


class _Side:
    def __init__(self, value):
        self.value = value


class _Pos:
    def __init__(self, symbol, side, quantity, mark_price, leverage, strategy="grid"):
        self.symbol = symbol
        self.side = _Side(side)
        self.quantity = quantity
        self.mark_price = mark_price
        self.leverage = leverage
        self.strategy_name = strategy
        self.margin = quantity * mark_price / leverage
        # #153 随附更新：生产敞口口径改为快照 notional_usd（名义 USDT），本 fixture 的
        # 「exposure」参数一直是按名义给的，故显式赋同一值，保持本文件断言量纲不变。
        self.notional_usd = quantity * mark_price * leverage
        self.entry_price = mark_price
        self.unrealized_pnl = 0.0
        self.position_id = f"{symbol}:{side}"


class _PM:
    def __init__(self, positions):
        self._positions = positions

    def get_all_positions(self):
        return self._positions

    def get_position_count(self):
        return len(self._positions)


class _EQ:
    def __init__(self, equity, raise_error=False):
        self._equity = equity
        self._raise = raise_error

    def get_equity_status(self):
        if self._raise:
            raise RuntimeError("equity unavailable")
        return {"current_equity": self._equity}


def _monitor(positions, equity=EQUITY, inject_equity=True):
    m = RealTimeRiskMonitor({
        "system": {"data_dir": _TMP_DATA_DIR},
        "risk_monitor": {
            "check_interval_sec": 9999,
            "alerts": {"cooldown_sec": 999999},
        }
    })
    m.inject_dependencies(
        position_manager=_PM(positions),
        equity_monitor=_EQ(equity) if inject_equity else None,
    )
    # 双保险：即便 data_dir 注入失效，也不碰生产 risk_events.jsonl
    m._save_risk_event = lambda event: None
    return m


# 暴露额＝名义 USDT（#153 后由快照 notional_usd 承载），与生产判据同一口径
def _pos(exposure, side="long", symbol="BTC-USDT-SWAP", strategy="grid"):
    return _Pos(symbol, side, exposure / 90000.0 / 3.0, 90000.0, 3.0, strategy)


class TestDirectionScalesWithExposure(unittest.TestCase):
    def test_same_imbalance_different_size_scores_differently(self):
        """同一失衡率、不同资金规模必须给出不同分数（旧代码恒 1.0）"""
        big = _monitor([_pos(540.0)])._check_direction_risk()
        mid = _monitor([_pos(108.0)])._check_direction_risk()
        self.assertAlmostEqual(big.score, 1.0, places=3, msg="4.2×权益应饱和于 1.0")
        self.assertAlmostEqual(mid.score, 108.0 / EQUITY, places=3)
        self.assertLess(mid.score, big.score, "恒真判据未修复：规模不影响分数")

    def test_small_exposure_still_skipped_by_15pct_gate(self):
        """15% 权益跳过门保留：微仓方向失衡记 0 并标注 skipped"""
        score = _monitor([_pos(9.0)])._check_direction_risk()
        self.assertEqual(score.score, 0.0)
        self.assertEqual(score.level, RiskAlertLevel.INFO)
        self.assertTrue(score.details.get("skipped"))

    def test_gate_boundary_is_continuous(self):
        """跳过门边界不得跳变：刚好过门的分数≈15%，而不是直接冲到高位"""
        just_over = _monitor([_pos(EQUITY * 0.16)])._check_direction_risk()
        self.assertLess(just_over.score, 0.25, "边界处出现分数跳变")

    def test_hedged_book_direction_score_is_zero(self):
        """对锁盘方向失衡为 0（与规模无关）"""
        score = _monitor([_pos(540.0, "long"), _pos(540.0, "short")])._check_direction_risk()
        self.assertEqual(score.score, 0.0)

    def test_no_positions_unchanged(self):
        """空盘兼容 test_20/test_21：INFO + 0.0"""
        score = _monitor([])._check_direction_risk()
        self.assertEqual(score.level, RiskAlertLevel.INFO)
        self.assertEqual(score.score, 0.0)


class TestConcentrationScalesWithEquity(unittest.TestCase):
    def test_tiny_single_symbol_is_not_emergency(self):
        """9 USDT 名义 / 130 权益不可能构成集中度紧急（旧代码 1.00 EMERGENCY）"""
        score = _monitor([_pos(9.0)])._check_concentration_risk()
        self.assertAlmostEqual(score.score, 9.0 / EQUITY, places=3)
        self.assertEqual(score.level, RiskAlertLevel.INFO)
        self.assertLess(score.score, 0.3)

    def test_same_book_higher_equity_lowers_score(self):
        """同一持仓、权益更大 → 集中度必须更低（旧代码恒 1.0）"""
        tight = _monitor([_pos(108.0)], equity=EQUITY)._check_concentration_risk()
        loose = _monitor([_pos(108.0)], equity=1000.0)._check_concentration_risk()
        self.assertAlmostEqual(tight.score, 108.0 / EQUITY, places=3)
        self.assertLess(loose.score, tight.score)
        self.assertEqual(loose.level, RiskAlertLevel.INFO)

    def test_score_saturates_not_exceeds_one(self):
        score = _monitor([_pos(900.0)])._check_concentration_risk()
        self.assertAlmostEqual(score.score, 1.0, places=6)

    def test_diversified_book_scores_below_concentrated_one(self):
        """分散发两个币种/两个策略的分数必须低于同规模单币种单策略"""
        spread = _monitor([_pos(60.0, "long", "BTC-USDT-SWAP", "grid"),
                           _pos(60.0, "long", "ETH-USDT-SWAP", "trend")])._check_concentration_risk()
        single = _monitor([_pos(120.0)])._check_concentration_risk()
        self.assertLess(spread.score, single.score)
        self.assertAlmostEqual(single.score, 120.0 / EQUITY, places=3)
        # 币种/策略各占一半：0.6×(60/130) + 0.4×(60/130)
        self.assertAlmostEqual(spread.score, 60.0 / EQUITY, places=3)

    def test_no_positions_unchanged(self):
        score = _monitor([])._check_concentration_risk()
        self.assertEqual(score.level, RiskAlertLevel.INFO)
        self.assertEqual(score.score, 0.0)


class TestFailClosedWhenEquityUnknown(unittest.TestCase):
    def test_direction_falls_back_to_legacy_ratio(self):
        """权益未知 → 回退旧自归一比（宁可高估）"""
        score = _monitor([_pos(108.0)], inject_equity=False)._check_direction_risk()
        self.assertAlmostEqual(score.score, 1.0, places=6)
        self.assertEqual(score.details.get("scoring"), "legacy_no_equity")

    def test_concentration_falls_back_to_legacy_ratio(self):
        score = _monitor([_pos(108.0)], inject_equity=False)._check_concentration_risk()
        self.assertAlmostEqual(score.score, 1.0, places=6)
        self.assertEqual(score.details.get("scoring"), "legacy_no_equity")

    def test_equity_query_exception_falls_back(self):
        m = _monitor([_pos(108.0)])
        m._equity_monitor = _EQ(0.0, raise_error=True)
        score = m._check_concentration_risk()
        self.assertAlmostEqual(score.score, 1.0, places=6)


class TestOverallScoreNotChronicInflated(unittest.TestCase):
    def test_small_book_overall_is_not_warning_level(self):
        """微仓账户总体分不得因恒真维度常驻 warning（#126 接线先决条件）"""
        m = _monitor([_pos(9.0)])
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(m._check_risks())
        finally:
            loop.close()
        snap = m.get_risk_snapshot()
        dims = snap["dimensions"]
        self.assertEqual(dims["direction"]["score"], 0.0)
        self.assertLess(dims["concentration"]["score"], 0.3)
        self.assertLess(snap["overall_score"], 0.15)
        self.assertEqual(snap["overall_level"], RiskAlertLevel.INFO.value)
        # 落盘面必须由 system.data_dir 引到隔离目录：异步 _check_risks() 会走告警落盘路径，
        # 实盘 data/risk_events.jsonl 绝不能由测试面写（#147 的原始事故面）。
        self.assertTrue(
            str(m._risk_log_file).replace("\\", "/").startswith(_TMP_DATA_DIR.replace("\\", "/"))
        )


if __name__ == "__main__":
    unittest.main()
