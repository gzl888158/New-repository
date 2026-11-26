"""#410：现货对的 regime 证据解析——同名 -SWAP 孪生只加拦截（纯收紧）。

引擎只 watch 7 个 -SWAP（#406），现货对永远拿不到币种级读数；14:49 实盘
`SUI-USDT-SWAP main=reversal` 持续 9 分钟而 A案闸该响没响（退全局 range_bound）。
本函数只返回「孪生给出的 breakout 类读数」；非 breakout 时返回空 dict，
调用方继续退全局——孪生不得用来撤销全局尺本来会给出的拦截。
"""
from typing import Any, Dict


def twin_breakout_evidence(engine, symbol: str,
                           breakout_regimes: set, regime_aliases: Dict[str, str]) -> Dict[str, Any]:
    if not symbol or symbol.endswith("-SWAP"):
        return {}
    try:
        twin = engine.get_symbol_regime(f"{symbol}-SWAP") or {}
    except Exception:
        return {}
    if not twin.get("symbol_specific") or twin.get("data_stale"):
        return {}
    raw = str(twin.get("regime") or "").strip().lower()
    return twin if regime_aliases.get(raw, raw) in breakout_regimes else {}