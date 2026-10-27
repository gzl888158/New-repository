"""纯量价扩展因子库（P1-②）：OHLCV 计算，与 factor_engine.factor_meta 对接，方向 1=大优/-1=小优。"""
from typing import Dict, Tuple

import numpy as np
import pandas as pd

FactorCategory = str  # 对齐 factor_engine.FactorCategory 的枚举值（字符串）

TECHNICAL_FACTOR_META: Dict[str, Tuple[str, int]] = {
    "momentum_5d": ("momentum", 1), "momentum_10d": ("momentum", 1),
    "momentum_60d": ("momentum", 1), "momentum_120d": ("momentum", 1),
    "reversal_5d": ("momentum", -1),          # 短期反转 = 近5日收益取负
    "volatility_5d": ("vol_price", -1), "volatility_10d": ("vol_price", -1),
    "volatility_60d": ("vol_price", -1), "volatility_120d": ("vol_price", -1),
    "idiosyncratic_vol": ("vol_price", -1),   # 去均值收益的残差波动
    "ma_ratio_5_20": ("momentum", 1),         # 5日均线 / 20日均线 - 1（趋势强度）
    "ma_ratio_10_60": ("momentum", 1),
    "macd_signal": ("momentum", 1),           # MACD 柱（DIF-DEA）
    "volume_ratio": ("vol_price", 1),         # 近5日均量 / 近20日均量
    "amplitude": ("vol_price", -1),           # 平均振幅 (high-low)/close
    "illiquidity": ("vol_price", -1),         # Amihud 非流动性 = mean(|ret| / 成交额)
    "turnover_5d": ("vol_price", -1), "turnover_20d": ("vol_price", -1),
    "turnover_volatility": ("vol_price", -1), # 换手率波动率
    "price_strength": ("momentum", 1),        # close / 60日均线 - 1
    "high_low_position": ("momentum", 1),     # close 在过去20日 (high,low) 区间的分位(0-1)
}


def _per_stock(group: pd.DataFrame) -> pd.Series:
    g = group.sort_index() if not group.index.is_monotonic_increasing else group
    close = g["close"].astype(float)
    high = g["high"].astype(float)
    low = g["low"].astype(float)
    vol = g["volume"].astype(float)
    n = len(close)
    out: Dict[str, float] = {}
    for w in (5, 10, 60, 120):
        out[f"momentum_{w}d"] = close.iloc[-1] / close.iloc[-w - 1] - 1.0 if n > w else np.nan
    out["reversal_5d"] = -out["momentum_5d"] if n > 5 else np.nan
    rets = close.pct_change().dropna()
    for w in (5, 10, 60, 120):
        out[f"volatility_{w}d"] = rets.tail(w).std() if len(rets) >= w else np.nan
    dem = rets - rets.mean()
    out["idiosyncratic_vol"] = dem.std() if len(dem) > 1 else np.nan
    def _ma(w): return close.rolling(w).mean().iloc[-1] if n >= w else np.nan
    ma20, ma60 = _ma(20), _ma(60)
    out["ma_ratio_5_20"] = (_ma(5) / ma20 - 1.0) if ma20 else np.nan
    out["ma_ratio_10_60"] = (_ma(10) / ma60 - 1.0) if ma60 else np.nan
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    out["macd_signal"] = float(dif.iloc[-1] - dea.iloc[-1]) if n >= 35 else np.nan
    out["price_strength"] = (close.iloc[-1] / ma60 - 1.0) if ma60 else np.nan
    v5, v20 = vol.tail(5).mean(), vol.tail(20).mean()
    out["volume_ratio"] = v5 / v20 if v20 and v20 > 0 else np.nan
    amp = ((high - low) / close.replace(0, np.nan)).tail(20).mean()
    out["amplitude"] = float(amp) if n >= 20 else np.nan
    amount = close * vol
    illiq = (rets.abs() / amount.replace(0, np.nan)).tail(20).mean()
    out["illiquidity"] = float(illiq) if len(rets) >= 20 else np.nan
    if "turnover" in g.columns:
        to = g["turnover"].astype(float)
        out["turnover_5d"] = float(to.tail(5).mean()) if n >= 5 else np.nan
        out["turnover_20d"] = float(to.tail(20).mean()) if n >= 20 else np.nan
        out["turnover_volatility"] = float(to.tail(20).std()) if n >= 20 else np.nan
    else:
        out["turnover_5d"] = out["turnover_20d"] = out["turnover_volatility"] = np.nan
    hi20, lo20 = high.tail(20).max(), low.tail(20).min()
    rng = hi20 - lo20
    out["high_low_position"] = (close.iloc[-1] - lo20) / rng if rng > 0 else np.nan
    return pd.Series(out)


def compute_technical_factors(price_data: pd.DataFrame) -> pd.DataFrame:
    """对每只股票计算全部技术因子，返回 index=stock 的 DataFrame。"""
    if price_data is None or price_data.empty:
        return pd.DataFrame()
    grouped = price_data.groupby(level=0, sort=False).apply(_per_stock)
    if isinstance(grouped, pd.Series):
        grouped = grouped.unstack()
    return grouped
