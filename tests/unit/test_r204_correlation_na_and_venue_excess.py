"""r204：correlation 单品种 N/A + 场地净仓超额识别（5s 风险环只告警）。

两个实盘事实被本文件钉死：
1. 单品种组合下 `risk_correlation` 恒 1.0000（2026-12-25 15:36:15 误武装 L0 KillSwitch）；
   相关性需要 ≥2 个品种才有定义 ⇒ 必须判 N/A（score=0.0 / INFO / reason=single_symbol_na），
   且不得在 ≥2 品种的真书上被顺手关掉。
2. 场地净仓 > 引擎台账持仓（15:31 手动 14.84 张 XRP = 1484 币）必须在风控环里当场可见，
   但只告警、不处置。
"""
import atexit
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from core.position_manager import PositionSide, PositionSnapshot
from core.risk_monitor import RealTimeRiskMonitor, RiskAlertLevel
from risk.venue_excess_watch import VenueExcessWatcher, ledger_coins, venue_coins

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="r204_")
atexit.register(shutil.rmtree, _TMP_DATA_DIR, True)


class _FakePositionManager:
    def __init__(self, positions):
        self._positions = positions

    def get_all_positions(self):
        return list(self._positions)

    def get_position_count(self):
        return len(self._positions)

    def get_account_risk(self):
        return None


class _FakeEquityMonitor:
    def __init__(self, equity):
        self._equity = equity

    def get_equity_status(self):
        return {"current_equity": self._equity, "peak_equity": self._equity,
                "max_drawdown_pct": 0.0}


def _pos(symbol="XRP-USDT-SWAP", notional=3.28, mark=0.82, side=PositionSide.LONG):
    return PositionSnapshot(
        symbol=symbol, side=side, quantity=notional / mark, avg_cost=mark,
        mark_price=mark, unrealized_pnl=0.0, margin=notional / 5, leverage=5,
        strategy_name="grid", notional_usd=notional,
    )


def _monitor(positions, equity=6.0):
    monitor = RealTimeRiskMonitor({
        "system": {"data_dir": _TMP_DATA_DIR},
        "risk_monitor": {"check_interval_sec": 9999, "alerts": {"cooldown_sec": 999999}},
    })
    monitor.inject_dependencies(
        position_manager=_FakePositionManager(positions),
        equity_monitor=_FakeEquityMonitor(equity),
    )
    monitor._save_risk_event = lambda event: None
    return monitor


# ── correlation 维度 ───────────────────────────────────────────────

def test_correlation_is_na_on_single_symbol_book():
    """单品种（哪怕名义 1.2×权益）：判 N/A，绝不再以 1.0 武装 L0。"""
    score = _monitor([_pos(notional=7.2)])._check_correlation_risk()
    assert score.score == pytest.approx(0.0)
    assert score.level == RiskAlertLevel.INFO
    assert score.details["skipped"] is True
    assert score.details["reason"] == "single_symbol_na"
    assert score.details["scoring"] == "n/a"
    assert score.details["symbols"] == ["XRP-USDT-SWAP"]


def test_correlation_is_na_on_same_symbol_two_strategies():
    """同品种两笔（多策略）仍是一个品种 ⇒ 相关性无定义，同样 N/A。"""
    score = _monitor([_pos(notional=3.0), _pos(notional=3.0)])._check_correlation_risk()
    assert score.details["reason"] == "single_symbol_na"
    assert score.score == pytest.approx(0.0)


def test_correlation_still_scored_on_two_symbol_book():
    """≥2 品种的真书不许被顺手关掉：同向名义/权益照旧生效。"""
    book = [_pos(notional=3.0), _pos(symbol="ETH-USDT-SWAP", notional=3.0, mark=3000.0)]
    score = _monitor(book)._check_correlation_risk()
    assert score.details.get("skipped") is not True
    assert score.score == pytest.approx(min(1.0, 6.0 / 6.0), abs=1e-6)
    assert score.level == RiskAlertLevel.EMERGENCY


def test_correlation_empty_book_is_na_not_emergency():
    score = _monitor([])._check_correlation_risk()
    assert score.score == pytest.approx(0.0)
    assert score.details["reason"] == "single_symbol_na"


# ── 场地净仓 vs 台账持仓 ───────────────────────────────────────────

def _make_db(tmp_path, rows):
    db = Path(tmp_path) / "trading.db"
    con = sqlite3.connect(str(db))
    try:
        con.execute("CREATE TABLE trade_records (symbol TEXT, quantity REAL, status TEXT)")
        con.executemany("INSERT INTO trade_records VALUES (?, ?, ?)", rows)
        con.commit()
    finally:
        con.close()
    return str(db)


def test_venue_coins_uses_notional_over_mark():
    pos = _pos(notional=3.28, mark=0.82)
    assert venue_coins(pos) == pytest.approx(4.0, rel=1e-6)
    pos.notional_usd = 0.0
    assert venue_coins(pos) is None, "名义缺失时不得拿张数冒充币数"


def test_ledger_coins_sums_open_records_only(tmp_path):
    db = _make_db(tmp_path, [
        ("XRP-USDT-SWAP", 4.0, "open"),
        ("XRP-USDT-SWAP", 3.0, "open"),
        ("XRP-USDT-SWAP", 999.0, "closed"),
    ])
    assert ledger_coins(db) == {"XRP-USDT-SWAP": pytest.approx(7.0)}


def test_venue_excess_detected_and_alerted_once(tmp_path):
    """1484 币 vs 台账 7 币：必须识别为超额；同品种第二 tick 不重复刷屏。"""
    db = _make_db(tmp_path, [("XRP-USDT-SWAP", 7.0, "open")])
    watcher = VenueExcessWatcher(db_path=db, ttl=0.0, cooldown=300.0)
    pos = _pos(notional=1484 * 0.82, mark=0.82)
    gaps = watcher.alert([pos], now=1000.0)
    assert len(gaps) == 1
    gap = gaps[0]
    assert gap["symbol"] == "XRP-USDT-SWAP"
    assert gap["venue_coins"] == pytest.approx(1484.0, rel=1e-9)
    assert gap["ledger_coins"] == pytest.approx(7.0)
    assert gap["excess_coins"] == pytest.approx(1477.0, rel=1e-9)
    again = watcher.alert([pos], now=1100.0)
    assert len(again) == 1, "识别结果照旧返回，只是告警被限频"


def test_venue_no_excess_when_aligned(tmp_path):
    db = _make_db(tmp_path, [("XRP-USDT-SWAP", 7.0, "open")])
    watcher = VenueExcessWatcher(db_path=db, ttl=0.0)
    assert watcher.detect([_pos(notional=7.0 * 0.82)], now=1000.0) == []


def test_venue_aggregates_rows_of_same_symbol(tmp_path):
    """同品种多策略各一行：必须按 symbol 汇总后再比台账，否则超额被拆没。"""
    db = _make_db(tmp_path, [("XRP-USDT-SWAP", 7.0, "open")])
    watcher = VenueExcessWatcher(db_path=db, ttl=0.0)
    rows = [_pos(notional=4.0 * 0.82), _pos(notional=6.0 * 0.82)]
    gaps = watcher.detect(rows, now=1000.0)
    assert len(gaps) == 1
    assert gaps[0]["venue_coins"] == pytest.approx(10.0, rel=1e-9)
    assert gaps[0]["excess_coins"] == pytest.approx(3.0, rel=1e-9)


def test_venue_symbol_absent_from_ledger_is_not_flagged(tmp_path):
    """纯框架外/跟单品种（台账无记录）不在这里重复告警——来源识别归 #497。"""
    db = _make_db(tmp_path, [("XRP-USDT-SWAP", 7.0, "open")])
    watcher = VenueExcessWatcher(db_path=db, ttl=0.0)
    foreign = _pos(symbol="DOGE-USDT-SWAP", notional=100.0, mark=0.2)
    assert watcher.detect([foreign], now=1000.0) == []


def test_venue_unreadable_ledger_is_silent(tmp_path):
    """台账不可读 ⇒ 空结果（fail-safe 不臆测），且绝不抛异常进 5s 环。"""
    watcher = VenueExcessWatcher(db_path=str(Path(tmp_path) / "missing.db"), ttl=0.0)
    assert watcher.detect([_pos(notional=1000.0)], now=1000.0) == []
    assert ledger_coins(str(Path(tmp_path) / "missing.db")) is None
