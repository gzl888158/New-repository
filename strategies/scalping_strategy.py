"""超短线剥头皮策略：基于 RSI/随机指标/MACD 等指标捕捉短期价格波动，快进快出并带移动止损。

方法实现按职责拆分至 strategies/scalping/ 下的 mixin 模块，本文件保留类定义与导入，
以维持 `from strategies.scalping_strategy import ScalpingStrategy, _build_scalping_symbols`
的既有契约。
"""
import asyncio
import math
import threading
import time
import numpy as np
from collections import deque
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_risk_reward_ratio, calculate_trailing_stop, calculate_scaled_take_profit, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, adjust_signal_thresholds, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from strategies.state_persistence import PersistentStrategy
from risk.dynamic_allocator import AdaptiveKelly

from strategies.scalping._config import ScalpingConfigMixin, _build_scalping_symbols
from strategies.scalping._lifecycle import ScalpingLifecycleMixin
from strategies.scalping._indicators import ScalpingIndicatorMixin
from strategies.scalping._signals import ScalpingSignalMixin
from strategies.scalping._risk import ScalpingRiskMixin
from strategies.scalping._entry import ScalpingEntryMixin
from strategies.scalping._recovery import ScalpingRecoveryMixin
from strategies.scalping._positions import ScalpingPositionMixin
from strategies.scalping._reporting import ScalpingReportingMixin


class ScalpingStrategy(
    ScalpingConfigMixin,
    ScalpingLifecycleMixin,
    ScalpingIndicatorMixin,
    ScalpingSignalMixin,
    ScalpingRiskMixin,
    ScalpingEntryMixin,
    ScalpingRecoveryMixin,
    ScalpingPositionMixin,
    ScalpingReportingMixin,
    PersistentStrategy,
):
    """超短线剥头皮策略（方法实现见 strategies/scalping/ 各 mixin）。"""
