"""成本模型单一事实源（P0-1）：回测与实盘共用 fee/滑点/资金费率，execution.* 优先、trading.* 兜底。"""
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

DEFAULT_TAKER_FEE = 0.0005          # OKX 永续 taker 0.05%
DEFAULT_MAKER_FEE = 0.0002          # OKX 永续 maker 0.02%
DEFAULT_FUNDING_RATE = 0.0001       # 资金费率 0.01% / 期
DEFAULT_FUNDING_INTERVAL_HOURS = 8  # OKX 资金费结算周期
DEFAULT_SLIPPAGE_PCT = 0.0005       # 滑点 5bps


@dataclass(frozen=True)
class CostModel:
    taker_fee: float = DEFAULT_TAKER_FEE
    maker_fee: float = DEFAULT_MAKER_FEE
    funding_rate: float = DEFAULT_FUNDING_RATE
    funding_interval_hours: int = DEFAULT_FUNDING_INTERVAL_HOURS
    slippage_pct: float = DEFAULT_SLIPPAGE_PCT

    @property
    def round_trip_fee(self) -> float:
        return self.taker_fee * 2

    def funding_cost(self, position_value: float, hold_hours: float) -> float:
        periods = int(hold_hours / self.funding_interval_hours) if self.funding_interval_hours > 0 else 0
        return position_value * self.funding_rate * max(0, periods)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_config(cls, config: Optional[Dict[str, Any]]) -> "CostModel":
        cfg = config or {}
        exe = cfg.get("execution", {}) if isinstance(cfg.get("execution"), dict) else {}
        trd = cfg.get("trading", {}) if isinstance(cfg.get("trading"), dict) else {}

        def pick(*keys, default):
            for section, key in keys:
                v = section.get(key)
                if v is not None:
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        continue
            return default

        return cls(
            taker_fee=pick((exe, "taker_fee"), (trd, "taker_fee_rate"), default=DEFAULT_TAKER_FEE),
            maker_fee=pick((exe, "maker_fee"), (trd, "maker_fee_rate"), default=DEFAULT_MAKER_FEE),
            funding_rate=pick((exe, "funding_rate"), (trd, "funding_rate"), default=DEFAULT_FUNDING_RATE),
            funding_interval_hours=int(pick((exe, "funding_interval_hours"), (trd, "funding_interval_hours"),
                                            default=DEFAULT_FUNDING_INTERVAL_HOURS)),
            slippage_pct=pick((exe, "backtest_slippage_rate"), (exe, "slippage_pct"),
                              (trd, "max_slippage_pct"), default=DEFAULT_SLIPPAGE_PCT),
        )
