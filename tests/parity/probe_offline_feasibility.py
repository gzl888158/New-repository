"""E1 离线可行性探针：脱网实例化真实 GridStrategy 并跑通一次 _process_tick。

目的（回测/实盘同源改造第一步）：
    验证在「不连 OKX、不连 Redis、不下单」的前提下，能否把生产 GridStrategy
    当作回测对照基准 —— 即实例化 + 一次 `await strategy._process_tick(symbol)`
    能否走到 `redis_cache.publish_signal(...)`。

约束：
    - 只替代外部依赖（okx_client / redis_cache），不替换 GridStrategy 的核心方法；
    - 缺失的运行期状态通过属性注入补齐；
    - 不修改任何既有文件、不执行真实下单、不连网络。

运行（仓库根目录）：
    .venv\\Scripts\\python.exe tests\\parity\\probe_offline_feasibility.py
"""
import asyncio
import json
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loguru import logger  # noqa: E402

logger.remove()
_LOG_HITS = []


def _log_sink(message):
    text = str(message).strip()
    low = text.lower()
    if any(k in low for k in ("reject", "skip", "blocked", "failed", "error", "拒绝", "熔断", "冷却", "不足")):
        if len(_LOG_HITS) < 40:
            _LOG_HITS.append(text)


logger.add(_log_sink, level="DEBUG", format="{message}")

from core.models import TickData  # noqa: E402
from strategies.grid_strategy import GridStrategy  # noqa: E402

SYMBOL = "BTC-USDT-SWAP"
CURRENT_PRICE = 50000.0      # 当前 tick 价
PREV_PRICE = 50300.0         # 上一 tick 价（> 网格价，满足 buy 触发几何）
GRID_PRICE = 50150.0         # 网格层价（PREV > GRID >= CURRENT）
ATR = 500.0                  # 1% of price，保证 "distance <= 6*ATR" 校验通过


# ─────────────────────────────────────────────────────────────
# 最小可用 config（内存 dict，结构对齐 config.yaml，不落盘）
# ─────────────────────────────────────────────────────────────
def build_config():
    return {
        "strategies": {
            "grid": {
                "enabled": True,
                "grid_count_min": 4,
                "grid_count_max": 6,
                "martingale_layers": 0,
                "martingale_coefficient": 1.0,
                "atr_period": 14,
                "atr_multiplier": 0.8,
                "volume_profile_period": 30,
                "stop_loss_pct": 0.015,
                "max_stop_loss_pct": 0.035,
                "min_signal_quality": 0.45,
                "min_signal_interval": 0.0,
                "signal_cooldown": 0.0,
                "post_exit_cooldown": 0.0,
                "trend_confirmation_mode": "regime_aware",
                "trend_mode_cooldown": 120.0,
                "tp1_ratio": 0.5,
                "tp1_pct": 0.5,
                "tp2_ratio": 0.4,
                "tp2_pct": 0.85,
                "tp3_ratio": 0.1,
                "tp3_trailing_pct": 0.015,
                "time_exit_after_hours": 48.0,
                "max_hold_hours": 72.0,
                "min_rr_ratio": 0.75,
            }
        },
        "currencies": {
            "tier1_settings": {
                "leverage_min": 2, "leverage_max": 5, "leverage_default": 3,
                "position_limit": 0.25, "grid_spacing_min": 0.005,
                "grid_spacing_max": 0.012, "slippage": 0.001,
            },
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_settings": {
                "leverage_min": 3, "leverage_max": 5, "leverage_default": 5,
                "position_limit": 0.25, "grid_spacing_min": 0.009,
                "grid_spacing_max": 0.018, "slippage": 0.0015,
            },
            "tier2_symbols": ["XRP", "ARB"],
            "tier3_settings": {
                "leverage_min": 2, "leverage_max": 5, "leverage_default": 3,
                "position_limit": 0.25, "grid_spacing_min": 0.009,
                "grid_spacing_max": 0.025, "slippage": 0.002,
            },
            "tier3_symbols": ["SUI"],
        },
        "trading": {
            "taker_fee_rate": 0.0005,
            "maker_fee_rate": 0.0002,
            "trading_capital_ratio": 0.95,
            "grid_allocation": 0.2,
            "min_notional_usd": 5.0,
        },
        "risk": {"max_symbol_position_ratio": 0.7},
        "adaptive_kelly": {},
    }


# ─────────────────────────────────────────────────────────────
# 假外部依赖（鸭子类型）
# ─────────────────────────────────────────────────────────────
def _kline_bars(limit: int, interval_ms: int):
    """平盘 K 线：TR 恒定、DM=0 → ADX≈0（regime_aware 下放行）。"""
    now_ms = int(time.time() * 1000)
    bars = []
    for i in range(limit):
        ts = now_ms - (limit - 1 - i) * interval_ms
        bars.append([str(ts), "50000", "50050", "49950", "50000", "1000", "100", "1"])
    return bars


class FakeOKXClient:
    """只读行情/账户的假客户端，任何方法都不发起网络请求。"""

    def __init__(self):
        self.calls = []

    def _ticker(self):
        return {
            "instId": SYMBOL,
            "last": str(CURRENT_PRICE),
            "bidPx": str(CURRENT_PRICE - 10),
            "askPx": str(CURRENT_PRICE + 10),
            "bidSz": "10",
            "askSz": "10",
            "vol24h": "100000",
            "ts": str(int(time.time() * 1000)),
        }

    async def get_ticker_async(self, symbol):
        self.calls.append(("get_ticker_async", symbol))
        return self._ticker()

    def get_ticker(self, symbol):
        self.calls.append(("get_ticker", symbol))
        return self._ticker()

    async def get_kline_async(self, symbol, bar="1H", limit=100):
        self.calls.append(("get_kline_async", symbol, bar, limit))
        interval_map = {"1m": 60_000, "15m": 900_000, "1H": 3_600_000, "1h": 3_600_000}
        return _kline_bars(int(limit), interval_map.get(bar, 3_600_000))

    def get_kline(self, symbol, interval="1H", limit=100):
        self.calls.append(("get_kline", symbol, interval, limit))
        return _kline_bars(int(limit), 3_600_000)

    async def get_account_info_async(self):
        return self.get_account_info()

    def get_account_info(self):
        self.calls.append(("get_account_info",))
        return {
            "totalEq": "1000",
            "availBal": "1000",
            "details": [{"ccy": "USDT", "eq": "1000", "availBal": "1000"}],
        }

    async def get_positions_async(self):
        return self.get_positions()

    def get_positions(self):
        self.calls.append(("get_positions",))
        return []

    async def get_orderbook_async(self, symbol, depth=5):
        return self.get_orderbook(symbol, depth)

    def get_orderbook(self, symbol, depth=5):
        self.calls.append(("get_orderbook", symbol, depth))
        return {
            "asks": [[str(CURRENT_PRICE + 10 * (i + 1)), "5", "0"] for i in range(depth)],
            "bids": [[str(CURRENT_PRICE - 10 * (i + 1)), "5", "0"] for i in range(depth)],
            "ts": str(int(time.time() * 1000)),
        }

    async def get_instrument_info_async(self, symbol):
        return self.get_instrument_info(symbol)

    def get_instrument_info(self, symbol):
        self.calls.append(("get_instrument_info", symbol))
        # lotSz 取小值，避免"最小手数保证金 > 单层预算"把信号拦掉
        return {"instId": symbol, "ctVal": "0.01", "lotSz": "0.0001",
                "minSz": "0.0001", "tickSz": "0.1", "state": "live"}

    async def get_funding_rate_async(self, symbol):
        self.calls.append(("get_funding_rate_async", symbol))
        return {"instId": symbol, "fundingRate": "0.0001",
                "nextFundingTime": str(int((time.time() + 4 * 3600) * 1000))}

    def get_funding_rate(self, symbol):
        return {"instId": symbol, "fundingRate": "0.0001",
                "nextFundingTime": str(int((time.time() + 4 * 3600) * 1000))}

    def round_price_to_tick(self, symbol, price):
        return round(float(price), 4)

    def is_network_degraded(self):
        return False


class FakeRedisCache:
    """内存缓存：提供 tick 读 + publish_signal 捕获；无 redis_client 属性。"""

    def __init__(self):
        self.signals = []
        self.store = {}
        self._tick = TickData(
            symbol=SYMBOL,
            price=CURRENT_PRICE,
            volume=5000.0,
            bid_price=CURRENT_PRICE - 10,
            bid_volume=10.0,
            ask_price=CURRENT_PRICE + 10,
            ask_volume=10.0,
            timestamp=datetime.now(),
        )

    def get_tick(self, symbol, max_age_seconds=None):
        if symbol != SYMBOL:
            return None
        return self._tick

    def publish_signal(self, payload):
        self.signals.append(payload)
        return True

    def set(self, key, value, ttl=None):
        self.store[key] = value
        return True

    async def set_async(self, key, value, ttl=None):
        return self.set(key, value, ttl)

    def get(self, key):
        return self.store.get(key)

    async def get_async(self, key):
        return self.get(key)

    def delete(self, key):
        self.store.pop(key, None)
        return True


# ─────────────────────────────────────────────────────────────
# 探针主体
# ─────────────────────────────────────────────────────────────
RESULT = {
    "instantiated": False,
    "signal_captured": False,
    "signal_payload": None,
    "blockers": [],
    "patched_objects": [],
    "injected_state": [],
    "soft_gaps": [],
    "notes": [],
}


def _blocker(stage, exc):
    tb = traceback.extract_tb(exc.__traceback__)
    last = tb[-1] if tb else None
    attr = getattr(exc, "name", None) if isinstance(exc, AttributeError) else None
    owner = None
    if attr:
        owner = "okx_client/redis_cache" if attr in ("get_ticker_async", "get_kline_async",
                                                     "get_instrument_info_async", "get_funding_rate_async",
                                                     "get_account_info", "get_positions", "publish_signal") else "strategy_state"
    RESULT["blockers"].append({
        "stage": stage,
        "error_type": type(exc).__name__,
        "error_line1": (str(exc).splitlines() or [""])[0],
        "at": f"{last.filename}:{last.lineno} in {last.name}" if last else "",
        "missing_attribute": attr,
        "owner": owner,
    })


async def main():
    cfg = build_config()
    okx = FakeOKXClient()
    cache = FakeRedisCache()

    strategy = None
    try:
        strategy = GridStrategy(cfg, okx, cache)
        RESULT["instantiated"] = True
        RESULT["notes"].append("GridStrategy.__init__ 成功（无网络调用）")
    except Exception as exc:  # noqa: BLE001
        _blocker("instantiate", exc)

    if strategy is None:
        return

    # ── 注入运行期状态（不替换方法） ──
    now = time.time()
    strategy._grids[SYMBOL] = [
        {"price": GRID_PRICE, "side": "buy", "filled": False, "layer": 0,
         "quantity": 0, "density_factor": 1.0, "adjusted_spacing": 0.01},
        {"price": 49500.0, "side": "sell", "filled": False, "layer": 0,
         "quantity": 0, "density_factor": 1.0, "adjusted_spacing": 0.01},
    ]
    strategy._last_tick_price[SYMBOL] = PREV_PRICE
    strategy._atr_cache[SYMBOL] = ATR
    strategy._atr_cache_ts[SYMBOL] = now
    strategy._trend_bias_cache[SYMBOL] = {"direction": 0, "strength": 0.0,
                                          "ema20": CURRENT_PRICE, "ema50": CURRENT_PRICE}
    strategy._trend_bias_cache_ts[SYMBOL] = now
    strategy._actual_grid_spacing[SYMBOL] = 0.01
    strategy._market_data_freshness[SYMBOL] = {
        "latest_bar_ts": now * 1000.0, "bar_seconds": 3600.0, "updated": now,
    }
    strategy._position_side[SYMBOL] = "buy"
    strategy._extreme_vol_until.pop(SYMBOL, None)
    strategy._coin_paused[SYMBOL] = False
    RESULT["injected_state"] = [
        f"_grids[{SYMBOL}] (1 buy @ {GRID_PRICE} + 1 sell)",
        f"_last_tick_price[{SYMBOL}] = {PREV_PRICE}",
        f"_atr_cache/_atr_cache_ts[{SYMBOL}] = {ATR}",
        f"_trend_bias_cache/_ts[{SYMBOL}] = neutral(0, 0.0)",
        f"_actual_grid_spacing[{SYMBOL}] = 0.01",
        f"_market_data_freshness[{SYMBOL}] = fresh",
        f"_position_side[{SYMBOL}] = buy",
    ]

    try:
        ret = await strategy._process_tick(SYMBOL)
        RESULT["notes"].append(f"_process_tick 返回 {ret!r}（未抛异常）")
    except Exception as exc:  # noqa: BLE001
        _blocker("_process_tick", exc)

    if cache.signals:
        RESULT["signal_captured"] = True
        RESULT["signal_payload"] = cache.signals[-1]
    else:
        grid = strategy._grids.get(SYMBOL, [])
        RESULT["notes"].append(
            "未捕获信号；grid 状态="
            + json.dumps([{"price": g.get("price"), "side": g.get("side"), "filled": g.get("filled")} for g in grid])
        )
        RESULT["notes"].append(
            f"阈值 buy={strategy._effective_buy_threshold(SYMBOL)!r}, "
            f"_last_signal_time={strategy._last_signal_time.get(SYMBOL)}, "
            f"_grid_pending_at={strategy._grid_pending_at.get(SYMBOL)}"
        )

    if _LOG_HITS:
        RESULT["notes"].append("loguru 关键日志(最多10条): " + json.dumps(_LOG_HITS[:10], ensure_ascii=False))
    if any("sqlite_storage" in h for h in _LOG_HITS):
        RESULT["soft_gaps"].append(
            "_check_cost_viability 因 GridStrategy 无 sqlite_storage 属性而 fail-open"
            "（orchestration 也未向 grid 注入该属性 → 生产环境该门禁同样空转）；"
            "非阻塞：若不注入，E1 与生产实际行为一致；若需评估该门禁，可注入 fake storage.execute_query()->[]"
        )
    RESULT["notes"].append(f"fake okx_client 调用: {sorted({c[0] for c in okx.calls})}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:  # noqa: BLE001
        _blocker("asyncio.run", exc)
    print(json.dumps(RESULT, ensure_ascii=False, indent=2, default=str))
