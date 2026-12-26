"""
生产级套利策略 (Production-Grade Arbitrage Strategy)
====================================================

三层套利体系：
  1. 资金费率套利 (Funding Rate Arbitrage) — 多空对冲赚取资金费率
  2. 基差套利 (Basis Arbitrage) — 期货/现货价差回归
  3. 统计套利 (Statistical/Correlation Arbitrage) — 高相关币种对价差偏离回归

生产级增强 (v2.0):
  - 凯利公式动态仓位管理
  - ATR动态止损止盈
  - 市场状态自适应检测
  - 成交量加权机会评分
  - 相关性矩阵缓存
  - AlertRegistry集成
  - 夏普比率/MDD性能追踪
  - 分批建仓/平仓
  - 五层风控拦截层联动
  - 原子对冲执行保障

方法实现按职责拆分至 strategies/arbitrage/ 下的 mixin 模块，本文件保留
类定义、常量与导入以维持 `from strategies.arbitrage_strategy import ArbitrageStrategy`
的既有契约。
"""

import asyncio
import numpy as np
import uuid
import time
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from collections import deque
from loguru import logger

from core.models import Signal
from core.enums import MarketRegime
from configs.settings import get_currency_tier
from strategies.state_persistence import PersistentStrategy
from risk.dynamic_allocator import AdaptiveKelly

# TWAP 执行器（生产级大单拆分）
try:
    from execution.algo_orders.twap_executor import TWAPExecutor, TWAPConfig
    from execution.algo_orders.algo_execution_engine import AlgoOrderConfig
    _TWAP_AVAILABLE = True
except ImportError:
    _TWAP_AVAILABLE = False
    logger.warning("TWAP executor not available, batch execution disabled")

from strategies.arbitrage._config import ArbitrageConfigMixin
from strategies.arbitrage._limited_mixin import LimitedArbitrageMixin
from strategies.arbitrage._scoring import ArbitrageScoringMixin
from strategies.arbitrage._monitor import ArbitrageMonitorMixin
from strategies.arbitrage._signals import ArbitrageSignalMixin
from strategies.arbitrage._positions import ArbitragePositionMixin
from strategies.arbitrage._reporting import ArbitrageReportingMixin


# ============================================================
# 生产级套利策略
# ============================================================

class ArbitrageStrategy(
    ArbitrageConfigMixin,
    LimitedArbitrageMixin,
    ArbitrageScoringMixin,
    ArbitrageMonitorMixin,
    ArbitrageSignalMixin,
    ArbitragePositionMixin,
    ArbitrageReportingMixin,
    PersistentStrategy,
):
    """生产级套利策略 v2.0

    核心改进：
    - 凯利公式仓位：f = (bp - q) / b，其中 b = avg_win/avg_loss，p = win_rate，q = 1-p
    - ATR动态止损：止损 = 入仓价 ± N * ATR（N根据市场状态自适应）
    - 市场状态检测：基于趋势强度、波动率、成交量判断当前市场状态
    - 成交量加权评分：将成交量纳入机会评分，过滤低流动性假信号
    - 分批执行：大单自动拆分为多个小单，降低滑点
    """

    # ---- 凯利公式默认参数 ----
    KELLY_FRACTION = 0.25          # 使用1/4凯利降低回撤
    KELLY_MIN_WIN_RATE = 0.45      # 最低胜率阈值（低于此值禁用凯利）
    KELLY_MIN_SAMPLES = 10         # 最少样本数（不足时使用固定仓位）

    # ---- ATR动态止损默认参数 ----
    ATR_PERIOD = 14                # ATR计算周期
    ATR_STOP_MULTIPLIER = 2.0      # 止损ATR倍数
    ATR_TAKE_PROFIT_MULTIPLIER = 3.0  # 止盈ATR倍数
    ATR_MAX_MULTIPLIER = 4.0       # 高波动下最大ATR倍数
    ATR_MIN_MULTIPLIER = 1.5       # 低波动下最小ATR倍数

    # ---- 市场状态检测参数 ----
    REGIME_EMA_FAST = 20           # 快速EMA周期
    REGIME_EMA_SLOW = 50           # 慢速EMA周期
    REGIME_VOL_LOOKBACK = 24       # 波动率回看周期
    REGIME_HIGH_VOL_THRESHOLD = 2.0  # 高波动阈值（标准差倍数）
    REGIME_TREND_ADX_THRESHOLD = 25  # 趋势判定ADX阈值

    # ---- 分批执行参数 ----
    BATCH_MIN_NOTIONAL = 500.0     # 超过此名义价值自动拆分
    BATCH_COUNT = 3                # 默认拆分为3批
    BATCH_INTERVAL_SEC = 30        # 批次间隔30秒

    # ---- 相关性矩阵缓存 ----
    CORRELATION_CACHE_TTL = 3600   # 相关性矩阵缓存1小时
    CORRELATION_LOOKBACK = 48      # 相关性回看K线数
    CORRELATION_KLINE_BAR = "1H"   # 相关性计算用K线周期
