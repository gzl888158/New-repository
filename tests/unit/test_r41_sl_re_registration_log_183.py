"""第 41 轮回归：#183 止损补注册的"重启恢复"日志语义错位与逐轮刷屏。

`_recover_stop_losses_after_restart` 的 docstring 声称只在重启后跑一次，实盘调用点在
`_perform_reconciliation` 里——每个对账周期都跑。后果不是行为错，是证据被淹：
2026-11-20 实盘 `跳过 … 手动开单白名单持仓` 2376 条 INFO，而真正代表动手的
`Recovered stop loss registration` 0 条。运维按关键词找"这一轮到底补挂了没有"必然找不到。

口径：跳过仍要留痕（它是"本系统主动不碰"的证据），但每个 (symbol, side) 一个进程内只报一次；
真补注册的那条不能被降级，且措辞不再谎称只发生在重启后。
"""
import asyncio
from unittest.mock import MagicMock, Mock

from loguru import logger

from execution.order_executor._reconciliation import ReconciliationMixin
from kernel.models import Position

MANUAL_KEY = "AZTEC-USDT-SWAP:long"
OWNED_KEY = "ETH-USDT-SWAP:short"
SKIP_MARK = "手动开单白名单持仓"


def _position(symbol, side, qty):
    return Position(symbol=symbol, side=side, quantity=qty, avg_cost=0.01, mark_price=0.01,
                    unrealized_pnl=-1.0, margin=5.0, leverage=10, maintenance_margin_rate=0.005)


class _Host(ReconciliationMixin):
    def __init__(self, whitelist_keys):
        self._manual_override_positions = {k: {"symbol": k.split(":")[0], "side": k.split(":")[1]}
                                           for k in whitelist_keys}
        self._position_strategy_map = {}
        self._position_entry_time = {}
        self._stop_managers = {"grid": Mock(), "default": Mock()}
        self.sqlite_storage = Mock()
        self.sqlite_storage.get_all_open_records.return_value = []
        self.okx_client = Mock()
        self.okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q / 100.0)
        self.config = {}
        self.redis_cache = MagicMock()

    def _save_manual_override_positions(self):
        pass


def _pos_map():
    return {
        MANUAL_KEY: _position("AZTEC-USDT-SWAP", "long", 503.0),
        OWNED_KEY: _position("ETH-USDT-SWAP", "short", 0.19),
    }


class _Sink:
    def __init__(self):
        self.lines = []

    def __call__(self, message):
        self.lines.append(str(message))

    def count(self, needle):
        return sum(1 for line in self.lines if needle in line)


def _rounds(host, times):
    """跑 N 轮对账周期的止损补注册，收集这期间的日志。"""
    sink = _Sink()
    hid = logger.add(sink, level="DEBUG", format="{message}")
    try:
        for _ in range(times):
            asyncio.run(host._recover_stop_losses_after_restart(_pos_map()))
    finally:
        logger.remove(hid)
    return sink


def test_whitelist_skip_is_announced_once_not_every_round():
    """同一笔豁免仓跑 5 轮，只允许留 1 条 INFO（实盘是 2376 轮 2376 条）。"""
    host = _Host([MANUAL_KEY])
    sink = _rounds(host, 5)
    assert sink.count(SKIP_MARK) == 1, f"逐轮刷屏未消除：{sink.count(SKIP_MARK)} 条"


def test_skip_still_announced_on_first_round():
    """去重不等于静默：第一轮必须还能看到"本系统主动不碰"。"""
    host = _Host([MANUAL_KEY])
    sink = _rounds(host, 1)
    assert sink.count(SKIP_MARK) == 1


def test_each_symbol_gets_its_own_notice():
    """去重按 (symbol, side) 分键，不能第一笔把后面几笔的痕一起吃掉。"""
    host = _Host([MANUAL_KEY, "SOL-USDT-SWAP:long"])
    positions = _pos_map()
    positions["SOL-USDT-SWAP:long"] = _position("SOL-USDT-SWAP", "long", 3.0)

    sink = _Sink()
    hid = logger.add(sink, level="DEBUG", format="{message}")
    try:
        for _ in range(3):
            asyncio.run(host._recover_stop_losses_after_restart(positions))
    finally:
        logger.remove(hid)

    # 只数首次公告那一条（降级后的 debug 行里也带 symbol，不能按 symbol 全文匹配）
    assert sink.count(f"AZTEC-USDT-SWAP long 的止损注册——{SKIP_MARK}") == 1
    assert sink.count(f"SOL-USDT-SWAP long 的止损注册——{SKIP_MARK}") == 1


def test_dedup_does_not_change_adoption_behaviour():
    """零行为改动：跳过仍然只是跳过，自家仓仍然照常补注册。"""
    host = _Host([MANUAL_KEY])
    _rounds(host, 3)
    assert "AZTEC-USDT-SWAP" not in host._position_strategy_map
    assert host._position_strategy_map.get("ETH-USDT-SWAP") == "grid"


def test_real_registration_line_does_not_claim_restart():
    """真正补挂止损的那条不能被措辞污染：它在每轮都可能发生，也不再写 after restart。"""
    host = _Host([])
    sink = _rounds(host, 1)
    hits = [line for line in sink.lines if "补注册止损" in line]
    assert len(hits) == 1, sink.lines
    assert "after restart" not in hits[0].lower()


def test_silence_stays_silent_when_nothing_is_registered():
    """全部被跳过时不得伪造"补注册"证据——它是唯一的动手指纹。"""
    host = _Host([MANUAL_KEY, OWNED_KEY])
    sink = _rounds(host, 4)
    assert sink.count("补注册止损") == 0
    assert sink.count(SKIP_MARK) == 2  # 各标的各一条
