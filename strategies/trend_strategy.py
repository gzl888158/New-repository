"""趋势跟踪主策略：基于均线/突破等多周期确认信号开仓，支持分批加仓与移动止损。

方法实现按职责拆分至 strategies/trend/ 下的 mixin 模块，本文件保留类定义与导入，
以维持 `from strategies.trend_strategy import TrendStrategy` 的既有契约。
"""
import asyncio
import time
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_trailing_stop, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from strategies.state_persistence import PersistentStrategy
from risk.dynamic_allocator import AdaptiveKelly
from strategies.trend_sub_strategies import (
    evaluate_ma_trend,
    evaluate_donchian,
    macd_zero_axis,
    rolling_return,
)
from strategies.funding_rate_enhancer import FundingRateEnhancer
from services.trend_vote import compute_trend_vote

from strategies.trend._config import TrendConfigMixin
from strategies.trend._lifecycle import TrendLifecycleMixin
from strategies.trend._indicators import TrendIndicatorMixin
from strategies.trend._signals import TrendSignalMixin
from strategies.trend._entry import TrendEntryMixin
from strategies.trend._positions import TrendPositionMixin
from strategies.trend._analysis import TrendAnalysisMixin


class TrendStrategy(
    TrendConfigMixin,
    TrendLifecycleMixin,
    TrendIndicatorMixin,
    TrendSignalMixin,
    TrendEntryMixin,
    TrendPositionMixin,
    TrendAnalysisMixin,
    PersistentStrategy,
):
    """趋势跟踪主策略（方法实现见 strategies/trend/ 各 mixin）。"""
