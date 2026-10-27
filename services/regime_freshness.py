"""币种级行情新鲜度合入（D1-a）。

门控消费的 regime 可能来自基准币种或融合结果，其 ``data_stale`` 未必反映目标币种的
真实采集状况：目标币种采集失败时，其 regime 标签仍是上一次成功采集的陈旧读数，据此
放行的开仓信号会被下游（ADX / 单边行情判定）必然否决，形成「看似有信号、实际零成交」
的假象。本模块按币种粒度补齐新鲜度，只置位 ``data_stale``、不放松任何门控（fail-closed）。

独立成模块以遵守生产代码复杂度冻结门禁（存量文件不得变长）。
"""
from typing import Any, Dict, Optional

from loguru import logger


def apply_symbol_freshness(
    regime_info: Dict[str, Any],
    symbol: Optional[str],
    engine: Any,
    enabled: bool = True,
) -> Dict[str, Any]:
    """把币种级行情采集新鲜度合入 regime_info。

    仅在「引擎可查询币种新鲜度且判定为陈旧」时复制一份并置位 ``data_stale``，
    其余情况原样返回，保证既有门控语义零变化。
    """
    if not enabled or not symbol:
        return regime_info
    if not isinstance(regime_info, dict) or regime_info.get("data_stale") is True:
        return regime_info
    checker = getattr(engine, "is_symbol_data_fresh", None)
    if not callable(checker):
        return regime_info
    try:
        fresh = checker(symbol)
    except Exception as e:
        logger.debug(f"RegimeGate symbol freshness check failed for {symbol}: {e}")
        return regime_info
    if fresh is not False:
        return regime_info
    merged = dict(regime_info)
    merged["data_stale"] = True
    return merged
