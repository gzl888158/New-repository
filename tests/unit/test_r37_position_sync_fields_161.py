"""#161 REST 持仓同步字段口径反证测试（第 37 轮）。

缺陷：`core/position_manager.py` 的 REST 同步分支读的是 `pos.liq_price` /
`pos.margin_ratio`，而 `kernel.models.Position` 根本没有这两个属性——真实字段叫
`liquidation_price`（已由 `_parse_position` 从 `liqPx` 填好），`margin_ratio`
当时在模型上压根不存在。`getattr(..., 0)` 的兜底把「读错字段」变成了「恒 0」，
于是下游两处保护性判定对 REST 同步来的持仓形同虚设：
  * `_check_position_risks` 的强平距离 < 2% → CRITICAL + liquidation_risk 事件
  * `_positions_changed` 用 margin_ratio 做差异判定 → REST(0) 与 WS(实值) 交替时恒判「变化」

实盘量纲取证（2026-11-20 只读 GET /api/v5/account/positions）：
  XRP-USDT-SWAP short: liqPx=1.1792846191316653 markPx=0.9591 mgnRatio=52.26933813361085 mmr=0.2033292
`mgnRatio` 是百分数量级（52.27），与 `risk_limits.margin_ratio_critical=0.3`
（小数）不同量纲——把它接进来若同时打开阈值判定，会造成「每个持仓恒 CRITICAL」的
假告警。所以本文件同时锁死量纲门禁（#174 记录阈值语义待决策）。
"""
import pytest

from core.okx_client import OKXClient
from core.position_manager import (
    PositionManager,
    PositionSide,
    PositionStatus,
)

# 实盘原值（2026-11-20 只读取证）
LIVE_XRP = {
    "instId": "XRP-USDT-SWAP",
    "posSide": "short",
    "instType": "SWAP",
    "pos": "-0.53",
    "avgPx": "0.9321",
    "markPx": "0.9591",
    "upl": "-1.4265",
    "margin": "10.4662258092919531",
    "lever": "5",
    "mmr": "0.2033292",
    "notionalUsd": "50.774859501",
    "liqPx": "1.1792846191316653",
    "mgnRatio": "52.26933813361085",
}


class _StubClient:
    """只提供 `_sync_positions` 需要的接口，`_parse_position` 用真实实现。"""

    def __init__(self, rows):
        self._rows = rows

    def get_positions_checked(self):
        return list(self._rows)

    def _parse_position(self, raw):
        return OKXClient._parse_position(self, raw)


def _pm(tmp_path, rows):
    cfg = {
        "system": {"data_dir": str(tmp_path / "data")},
        "position_manager": {"persistence": {"enabled": False}},
        "risk_limits": {
            "margin_ratio_warning": 0.5,
            "margin_ratio_critical": 0.3,
            "position_loss_limit": 0.1,
        },
        "execution": {"exchange_api_timeout": 5.0},
    }
    return PositionManager(cfg, okx_client=_StubClient(rows))


# ═══════════════════════════════════════════════════════════════════
# 1. 解析层：Position 模型要有 margin_ratio，且来自 mgnRatio
# ═══════════════════════════════════════════════════════════════════

def test_parse_position_exposes_liq_px_and_mgn_ratio():
    pos = OKXClient._parse_position(None, dict(LIVE_XRP))
    assert pos is not None
    assert pos.liquidation_price == 1.1792846191316653
    # 改前必红：Position 无 margin_ratio 属性
    assert pos.margin_ratio == 52.26933813361085
    # 语义隔离：mmr(0.2033292) 不能被挪用成 margin_ratio
    assert pos.maintenance_margin_rate == 0.2033292


# ═══════════════════════════════════════════════════════════════════
# 2. 同步层：REST 路径与 WS 路径必须给出同一口径
# ═══════════════════════════════════════════════════════════════════

async def test_rest_sync_populates_liquidation_price_and_margin_ratio(tmp_path):
    pm = _pm(tmp_path, [dict(LIVE_XRP)])
    assert await pm._sync_positions() is True
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.liquidation_price == 1.1792846191316653
    assert snap.margin_ratio == 52.26933813361085


async def test_rest_and_ws_snapshots_agree(tmp_path):
    """WS 与 REST 交替喂同一笔持仓，两侧字段必须逐位相同（否则 _positions_changed 恒判变化）。"""
    pm = _pm(tmp_path, [dict(LIVE_XRP)])
    await pm._sync_positions()
    rest = pm._positions["XRP-USDT-SWAP:short"]

    ws_frame = {
        "instId": LIVE_XRP["instId"],
        "posSide": LIVE_XRP["posSide"],
        "pos": LIVE_XRP["pos"],
        "avgPx": LIVE_XRP["avgPx"],
        "markPx": LIVE_XRP["markPx"],
        "upl": LIVE_XRP["upl"],
        "margin": LIVE_XRP["margin"],
        "lever": LIVE_XRP["lever"],
        "notionalUsd": LIVE_XRP["notionalUsd"],
        "liqPx": float(LIVE_XRP["liqPx"]),
        "mgnRatio": float(LIVE_XRP["mgnRatio"]),
    }
    pm._positions.clear()
    pm.update_position_from_ws([ws_frame])
    ws = pm._positions["XRP-USDT-SWAP:short"]

    assert rest.liquidation_price == ws.liquidation_price
    assert rest.margin_ratio == ws.margin_ratio
    # 交替回灌不得被判成「持仓变化」
    assert pm._positions_changed(ws, rest) is False


# ═══════════════════════════════════════════════════════════════════
# 3. 保护性判定：强平距离检查对 REST 同步的持仓真的会发射
# ═══════════════════════════════════════════════════════════════════

async def test_liquidation_distance_check_fires_for_rest_synced_position(tmp_path):
    raw = dict(LIVE_XRP)
    # 构造真实可达场景：空头，强平价距标记价 1%（阈值 2%）
    raw["markPx"] = "1.0000"
    raw["liqPx"] = "1.0100"
    pm = _pm(tmp_path, [raw])
    await pm._sync_positions()
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.liquidation_price == 1.01
    assert snap.status is not PositionStatus.CRITICAL

    await pm._check_position_risks()

    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.status is PositionStatus.CRITICAL
    events = [e for e in pm.get_risk_events(50) if e.event_type == "liquidation_risk"]
    assert events, "强平距离判定对 REST 同步持仓必须可发射（改前恒 0 → 永不发射）"
    assert events[-1].symbol == "XRP-USDT-SWAP"


async def test_far_liquidation_price_does_not_trip(tmp_path):
    """反向锁：实盘真实距离 22.96% 远大于 2%，不得因为字段接通就误报。"""
    pm = _pm(tmp_path, [dict(LIVE_XRP)])
    await pm._sync_positions()
    await pm._check_position_risks()
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.status is not PositionStatus.CRITICAL
    # 真实亏损 1.4265/50.7749 = 2.81% → 落在 2%~5% 档扣 0.15（改前用「张数×均价」
    # 当分母，算成 287% → 扣 0.3 并产出假 position_loss 告警 + WARNING 状态）
    assert snap.health_score == pytest.approx(0.85)
    assert snap.status is not PositionStatus.WARNING
    assert not [e for e in pm.get_risk_events(50) if e.event_type == "liquidation_risk"]


# ═══════════════════════════════════════════════════════════════════
# 4. 量纲门禁：百分数级 mgnRatio 不得被当成小数阈值直接比较
# ═══════════════════════════════════════════════════════════════════

async def test_percent_scale_mgn_ratio_cannot_falsely_trip_critical(tmp_path):
    """OKX mgnRatio 实盘 52.27 是百分数量级；阈值 0.3/0.5 是小数量纲。

    接通字段后若不设量纲门禁，`margin_ratio >= critical` 会对每个持仓恒真
    → 全仓 CRITICAL + 健康分 -0.5，这是假告警而不是保护。
    """
    pm = _pm(tmp_path, [dict(LIVE_XRP)])
    await pm._sync_positions()
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.margin_ratio > 1.0  # 确认量纲前提成立

    await pm._check_position_risks()

    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.status is not PositionStatus.CRITICAL
    # 52.27 若被当成小数阈值直接比较 → −0.5（且状态 CRITICAL）；量纲门禁下只剩真实
    # 亏损 2.81% 带来的 −0.15
    assert snap.health_score == pytest.approx(0.85)
    assert not [e for e in pm.get_risk_events(50)
                if e.event_type in ("liquidation_risk", "margin_risk")]


async def test_fraction_scale_mgn_ratio_still_uses_the_threshold(tmp_path):
    """小数口径（0-1）时阈值判定必须照常生效——量纲门禁不能把检查彻底关掉。"""
    raw = dict(LIVE_XRP)
    raw["mgnRatio"] = "0.62"  # 高于 warning(0.5)
    raw["liqPx"] = "1.0"      # 与 markPx 1.0000 同价：不触发强平距离
    raw["markPx"] = "1.0"
    pm = _pm(tmp_path, [raw])
    await pm._sync_positions()
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.margin_ratio == 0.62
    before = snap.health_score
    await pm._check_position_risks()
    snap = pm._positions["XRP-USDT-SWAP:short"]
    assert snap.health_score < before or snap.status is PositionStatus.WARNING


# ═══════════════════════════════════════════════════════════════════
# 5. #162 名义口径：统计/建议出口不得再用「张数 × 价格」
# ═══════════════════════════════════════════════════════════════════

async def test_public_exits_use_notional_not_contracts_times_price(tmp_path):
    """实盘这笔 XRP short：交易所名义 50.7749 USDT，张数 0.53。

    改前 get_total_exposure()=0.53×0.9591=0.508（低报 100×），
    集中度/冲突/减仓建议里的 exposure 与 target_exposure_reduction 全部不可比。
    """
    pm = _pm(tmp_path, [dict(LIVE_XRP)])
    await pm._sync_positions()
    pm.set_position_strategy("XRP-USDT-SWAP", "short", "grid")
    pm._account_risk.total_equity = 132.48571142639406  # 实盘取证值

    assert pm.get_total_exposure() == pytest.approx(50.774859501)
    stats = pm.get_stats()
    assert stats["total_exposure"] == pytest.approx(50.774859501)

    conc = pm.get_position_concentration()
    assert conc["concentration"]["by_symbol"]["XRP-USDT-SWAP"] == pytest.approx(1.0)
    assert conc["top_symbols"][0]["exposure"] == pytest.approx(50.77)
    assert conc["hhi"] == pytest.approx(1.0)

    order = pm.get_optimal_position_close_order(10.0)
    assert order and order[0]["exposure"] == pytest.approx(50.77)
    # 亏损率 2.81% → loss_score 0.281（改前 287% 直接顶满 1.0，把这笔健康仓位
    # 排成「最该先平」）；此处四项加权 ≈0.17
    await pm._check_position_risks()
    order = pm.get_optimal_position_close_order(10.0)
    assert order[0]["priority"] == pytest.approx(0.1731, abs=0.005)


async def test_notional_fallback_ladder(tmp_path):
    """无 notionalUsd 时用 margin×leverage 反推；两者皆无才退回张数×价格。"""
    pm = _pm(tmp_path, [])
    from core.position_manager import PositionSnapshot, PositionSide as _Side

    with_notional = PositionSnapshot(symbol="A", side=_Side.LONG, quantity=1.0, avg_cost=1.0,
                                     mark_price=2.0, unrealized_pnl=0.0, margin=3.0,
                                     leverage=5, notional_usd=100.0)
    margin_only = PositionSnapshot(symbol="B", side=_Side.LONG, quantity=1.0, avg_cost=1.0,
                                   mark_price=2.0, unrealized_pnl=0.0, margin=3.0,
                                   leverage=5, notional_usd=0.0)
    legacy = PositionSnapshot(symbol="C", side=_Side.LONG, quantity=4.0, avg_cost=1.0,
                              mark_price=2.0, unrealized_pnl=0.0, margin=0.0,
                              leverage=5, notional_usd=0.0)
    assert pm._position_notional(with_notional) == 100.0
    assert pm._position_notional(margin_only) == 15.0
    assert pm._position_notional(legacy) == 8.0
    # 成本口径兜底：亏损分母按均价，而不是标记价
    assert pm._position_notional(legacy, basis_price=1.0) == 4.0

