"""因子计算引擎：价值/质量/动量/规模/量价/事件六大类 + P1-② 纯量价扩展因子。"""
import warnings
from datetime import timedelta
from enum import Enum
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

try:
    import akshare as ak
except ImportError:
    ak = None
    warnings.warn("AKShare not installed. Run: pip install akshare", stacklevel=2)

from loguru import logger

from analysis.multi_factor.technical_factors import TECHNICAL_FACTOR_META, compute_technical_factors


class FactorCategory(Enum):
    VALUE = "value"           # 价值因子
    QUALITY = "quality"       # 质量因子
    MOMENTUM = "momentum"     # 动量因子
    SIZE = "size"             # 规模因子
    VOLUME_PRICE = "vol_price"  # 量价因子
    EVENT = "event"           # 事件因子


class FactorEngine:
    def __init__(
        self,
        momentum_window: int = 20,
        volatility_window: int = 20,
        min_data_days: int = 60,
    ):
        if ak is None:
            logger.warning(
                "AKShare not installed. Data fetching disabled. "
                "Provide data directly to compute_all_factors()."
            )

        self.momentum_window = momentum_window
        self.volatility_window = volatility_window
        self.min_data_days = min_data_days

        self.factor_meta: Dict[str, Tuple[FactorCategory, int]] = {
            "ep": (FactorCategory.VALUE, 1),           # E/P, 越大越便宜
            "bp": (FactorCategory.VALUE, 1),           # B/P, 越大越便宜
            "roe": (FactorCategory.QUALITY, 1),        # ROE, 越大越好
            "debt_ratio": (FactorCategory.QUALITY, -1), # 资产负债率, 越小越好
            "momentum_20d": (FactorCategory.MOMENTUM, 1),  # 20日动量
            "ln_market_cap": (FactorCategory.SIZE, -1),    # 对数市值, 小市值效应
            "turnover_rate": (FactorCategory.VOLUME_PRICE, -1),  # 换手率, 低换手优选
            "volatility_20d": (FactorCategory.VOLUME_PRICE, -1), # 波动率, 低波动优选
            "earnings_surprise": (FactorCategory.EVENT, 1),  # 业绩超预期
        }
        for name, (cat_val, direction) in TECHNICAL_FACTOR_META.items():
            self.factor_meta[name] = (FactorCategory(cat_val), direction)

    def compute_all_factors(
        self,
        stock_list: List[str],
        date: str,
    ) -> pd.DataFrame:
        logger.info(f"[FactorEngine] Computing factors for {len(stock_list)} stocks on {date}")

        price_data = self._get_price_data(stock_list, date)
        fundamental_data = self._get_fundamental_data(stock_list, date)

        if price_data.empty or fundamental_data.empty:
            logger.warning("[FactorEngine] No data available")
            return pd.DataFrame()

        factors = pd.DataFrame(index=stock_list)
        factors[["ep", "bp"]] = self._compute_value_factors(fundamental_data, price_data)
        factors[["roe", "debt_ratio"]] = self._compute_quality_factors(fundamental_data)
        factors["momentum_20d"] = self._compute_momentum_factors(price_data)
        factors["ln_market_cap"] = self._compute_size_factors(fundamental_data, price_data)
        factors[["turnover_rate", "volatility_20d"]] = self._compute_volume_price_factors(price_data)
        factors["earnings_surprise"] = self._compute_event_factors(stock_list, date)
        factors = pd.concat([factors, compute_technical_factors(price_data)], axis=1)
        factors = self._winsorize_and_standardize(factors)

        logger.info(f"[FactorEngine] Computed {len(factors.columns)} factors")
        return factors

    def _get_price_data(self, stock_list: List[str], date: str) -> pd.DataFrame:
        end_date = pd.to_datetime(date)
        start_date = end_date - timedelta(days=self.min_data_days * 2)

        all_data = []
        for stock in stock_list:
            try:
                df = ak.stock_zh_a_hist(
                    symbol=stock,
                    period="daily",
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                    adjust="qfq"  # 前复权
                )
                if df.empty:
                    continue

                df["stock"] = stock
                df["date"] = pd.to_datetime(df["日期"])
                df = df.rename(columns={
                    "开盘": "open",
                    "收盘": "close",
                    "最高": "high",
                    "最低": "low",
                    "成交量": "volume",
                    "换手率": "turnover",
                })
                all_data.append(df[["stock", "date", "open", "close", "high", "low", "volume", "turnover"]])
            except Exception as e:
                logger.warning(f"[FactorEngine] Failed to get price data for {stock}: {e}")
                continue

        if not all_data:
            return pd.DataFrame()

        return pd.concat(all_data, ignore_index=True).set_index(["stock", "date"])

    def _get_fundamental_data(self, stock_list: List[str], date: str) -> pd.DataFrame:
        try:
            all_data = []
            for stock in stock_list:
                try:
                    fin_df = ak.stock_financial_analysis_indicator(symbol=stock)
                    if fin_df.empty:
                        continue

                    latest = fin_df.iloc[0]
                    all_data.append({
                        "stock": stock,
                        "roe": latest.get("净资产收益率(%)", np.nan),
                        "debt_ratio": latest.get("资产负债率(%)", np.nan),
                        "eps": latest.get("基本每股收益(元)", np.nan),
                        "bvps": latest.get("每股净资产(元)", np.nan),
                        "market_cap": latest.get("总市值", np.nan),
                    })
                except Exception as e:
                    logger.warning(f"[FactorEngine] Failed to get fundamental for {stock}: {e}")
                    continue

            if not all_data:
                return pd.DataFrame()

            return pd.DataFrame(all_data).set_index("stock")
        except Exception as e:
            logger.error(f"[FactorEngine] Failed to get fundamental data: {e}")
            return pd.DataFrame()

    def _compute_value_factors(
        self,
        fundamental: pd.DataFrame,
        price_data: pd.DataFrame,
    ) -> pd.DataFrame:
        latest_prices = price_data.groupby(level=0)["close"].last()

        eps = fundamental["eps"]
        bvps = fundamental["bvps"]

        ep = eps / latest_prices
        bp = bvps / latest_prices

        return pd.DataFrame({"ep": ep, "bp": bp}).reindex(fundamental.index)

    def _compute_quality_factors(self, fundamental: pd.DataFrame) -> pd.DataFrame:
        roe = fundamental["roe"]
        debt_ratio = fundamental["debt_ratio"]

        return pd.DataFrame({"roe": roe, "debt_ratio": debt_ratio})

    def _compute_momentum_factors(self, price_data: pd.DataFrame) -> pd.Series:
        def calc_momentum(group):
            if len(group) < self.momentum_window:
                return np.nan
            returns = group["close"].pct_change(self.momentum_window).iloc[-1]
            return returns

        momentum = price_data.groupby(level=0).apply(calc_momentum)
        return momentum

    def _compute_size_factors(
        self,
        fundamental: pd.DataFrame,
        price_data: pd.DataFrame,
    ) -> pd.Series:
        market_cap = fundamental["market_cap"]
        ln_market_cap = np.log(market_cap.replace(0, np.nan))
        return ln_market_cap

    def _compute_volume_price_factors(self, price_data: pd.DataFrame) -> pd.DataFrame:
        def calc_factors(group):
            avg_turnover = group["turnover"].mean()

            returns = group["close"].pct_change().dropna()
            if len(returns) < self.volatility_window:
                vol = np.nan
            else:
                vol = returns.tail(self.volatility_window).std() * np.sqrt(252)

            return pd.Series({"turnover_rate": avg_turnover, "volatility_20d": vol})

        factors = price_data.groupby(level=0).apply(calc_factors)
        return factors

    def _compute_event_factors(self, stock_list: List[str], date: str) -> pd.Series:
        return pd.Series(np.nan, index=stock_list)

    def _winsorize_and_standardize(self, factors: pd.DataFrame) -> pd.DataFrame:
        result = factors.copy()

        for col in result.columns:
            series = result[col].dropna()
            if len(series) < 10:
                continue

            median = series.median()
            mad = (series - median).abs().median()
            mad_e = 1.4826 * mad
            upper = median + 3 * mad_e
            lower = median - 3 * mad_e
            series = series.clip(lower, upper)

            mean = series.mean()
            std = series.std()
            if std > 0:
                result[col] = (series - mean) / std
            else:
                result[col] = 0.0

        return result

    def get_factor_direction(self, factor_name: str) -> int:
        if factor_name not in self.factor_meta:
            return 1
        return self.factor_meta[factor_name][1]

    def get_factor_category(self, factor_name: str) -> FactorCategory:
        if factor_name not in self.factor_meta:
            return FactorCategory.VALUE
        return self.factor_meta[factor_name][0]
