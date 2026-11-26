"""#410 签字件：A案现货对 regime 谓词必须查同名 swap 孪生。

实盘反例（2026-11-26 14:49:03–14:58）：
  `data/regime_arbiter/conflicts.jsonl` 显示 SUI-USDT-SWAP 币种级 main=reversal 持续 9 分钟，
  而 `is_spot_grid_regime_blocked("SUI-USDT")` 查的现货对没有币种级读数（引擎只 watch 7 个
  -SWAP，见 #406）⇒ 退全局 range_bound ⇒ [SPOT_GRID_REGIME_BLOCK] 0 条＝该响没响（fail-open）。

修法（签字）：币种级缺失时先查 `f"{symbol}-SWAP"`（须 symbol_specific 且新鲜），再退全局。
纯收紧：只在多拿到「该币自己的证据」时增加拦截，绝不减少任何现有拦截。
"""
from core._agent_market import AgentMarketMixin


class _Engine:
    def __init__(self, per_symbol=None, global_info=None):
        self._per = per_symbol or {}
        self._global = global_info or {}

    def get_symbol_regime(self, symbol):
        return self._per.get(symbol)

    def get_regime(self):
        return self._global


class _Host(AgentMarketMixin):
    pass


def _host(engine):
    h = object.__new__(_Host)
    h._regime_engine = engine
    return h


def test_swap_twin_reversal_blocks_spot_symbol():
    """实盘反例同参：现货对无自己的读数，孪生 -SWAP 报 reversal ⇒ 必须拦。"""
    engine = _Engine(
        {
            "SUI-USDT": {"regime": "range_bound", "symbol_specific": False, "data_stale": False},
            "SUI-USDT-SWAP": {"regime": "reversal", "symbol_specific": True, "data_stale": False},
        },
        {"regime": "range_bound"},
    )
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is True


def test_spot_symbol_own_reading_wins_over_twin():
    engine = _Engine(
        {
            "SUI-USDT": {"regime": "trending", "symbol_specific": True, "data_stale": False},
            "SUI-USDT-SWAP": {"regime": "reversal", "symbol_specific": True, "data_stale": False},
        },
        {"regime": "range_bound"},
    )
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is False


def test_global_breakout_still_blocks_when_no_symbol_readings():
    engine = _Engine({}, {"regime": "breakout"})
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is True


def test_global_range_bound_passes_when_no_symbol_readings():
    engine = _Engine({}, {"regime": "range_bound"})
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is False


def test_twin_cannot_cancel_global_block():
    """签字口径＝纯收紧：孪生非 breakout 不得撤销全局尺本来会给出的拦截。"""
    engine = _Engine(
        {"SUI-USDT-SWAP": {"regime": "range_bound", "symbol_specific": True, "data_stale": False}},
        {"regime": "breakout"},
    )
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is True


def test_stale_twin_not_used():
    """陈旧孪生读数不算该币证据：退全局（range_bound ⇒ 不拦），与币种级同一口径。"""
    engine = _Engine(
        {"SUI-USDT-SWAP": {"regime": "reversal", "symbol_specific": True, "data_stale": True}},
        {"regime": "range_bound"},
    )
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT") is False


def test_swap_symbol_uses_own_reading():
    engine = _Engine(
        {"SUI-USDT-SWAP": {"regime": "breakout", "symbol_specific": True, "data_stale": False}},
        {"regime": "range_bound"},
    )
    assert _host(engine).is_spot_grid_regime_blocked("SUI-USDT-SWAP") is True


def test_missing_engine_fail_open():
    h = object.__new__(_Host)
    h._regime_engine = None
    assert h.is_spot_grid_regime_blocked("SUI-USDT") is False