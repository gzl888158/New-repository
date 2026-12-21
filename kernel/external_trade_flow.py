"""#497 跟单/框架外成交盈亏隔离（r116）。

背景（2026-12-05 运营者指令「跟单浮亏不算入，防止反复上锁」）：
账户里的跟单程序（非引擎下单，clOrdId 空串、15 张量级大仓）产生的成交与
浮亏全部体现在账户权益里，会直接推动引擎的时亏/日亏/周亏判据与回撤熔断
反复上锁（14:10 解除后 5s 即被 Hourly max loss 重锁，见 risk_status.json）。

归因口径（单向保守，宁可把可疑成交算成引擎的）：
- 只处理 SWAP 成交；现货跟单不在本版范围（残余登记在 #497）。
- clOrdId 以 okxqt 开头 ⇒ 引擎（#190 归属前缀，kernel/order_ownership.py）。
- 品种在引擎自己的持仓台账（data/position_state.json）里 ⇒ 引擎
  （引擎条件单触发后的成交 clOrdId 是空串，归属只能靠台账兜底；
  core/conditional_order_manager.py:492 已注明该事实）。r117d 起台账条目
  必须带策略归属才算数：strategy_name 为空/sync/unknown/manual_override
  的条目是同步收编的外部仓残影，不计入（#503）。
- 台账不可读 ⇒ 一律按引擎处理（fail-safe：不隔离，维持旧行为）。
- 其余 ⇒ 外部（跟单）。

消费方式（risk/global_risk.py）：
- 引擎权益 = 账户权益 − 框架外未实现盈亏 − 本次 boot 以来框架外已实现盈亏
  （`engine_attributed_equity`）。周期起始权益也锚在这个口径上 ⇒ 时/日/周
  盈亏自动只反映引擎自己的钱。
- CircuitBreakers 的权益基准通过 `set_equity_adjustment` 扣同一笔调整量。
- 残余：`_peak_equity/_effective_peak` 与阶梯回撤仍按账户原始权益计算
  （峰值改写需另行设计，见 #497 残余登记）。
"""
import json
import os
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set

from loguru import logger

ENGINE_CLORDID_PREFIX = "okxqt"
SWAP_SUFFIX = "-SWAP"
DEFAULT_POSITION_STATE_PATH = os.path.join("data", "position_state.json")


def _to_float(value: Any, default: float = 0.0) -> float:
    """OKX 的数值字段可能是 '' 或 None，统一折叠成 float。"""
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def net_fill_pnl(fill: Dict[str, Any]) -> float:
    """单笔成交对权益的净影响：已实现盈亏 + 手续费（fee 在 OKX 是负数）。"""
    return _to_float(fill.get("fillPnl")) + _to_float(fill.get("fee"))


def classify_fill(fill: Dict[str, Any],
                  engine_book_symbols: Optional[Set[str]]) -> str:
    """把一笔成交归为 engine / external / ignore（口径见模块头）。"""
    inst = str(fill.get("instId") or "")
    if not inst.endswith(SWAP_SUFFIX):
        return "ignore"
    clord = str(fill.get("clOrdId") or "")
    if clord.startswith(ENGINE_CLORDID_PREFIX):
        return "engine"
    if engine_book_symbols is None:
        # fail-safe：台账不可读 ⇒ 不隔离，维持旧行为
        return "engine"
    symbol = inst.split("-")[0] + "-" + inst.split("-")[1] if "-" in inst else inst
    # 台账按 instId 全名登记（如 BTC-USDT-SWAP），与 fill.instId 同形
    if inst in engine_book_symbols:
        return "engine"
    # 兼容按 symbol 短名登记的调用方
    if symbol in engine_book_symbols:
        return "engine"
    return "external"


def is_foreign_position(symbol: str,
                        engine_book_symbols: Optional[Set[str]]) -> bool:
    """#497：交易所持仓是否属于框架外（不在引擎台账里）。

    fail-safe 方向：台账不可读（None）⇒ 不判外，维持 #231 的旧行为。
    """
    if engine_book_symbols is None:
        return False
    return symbol not in engine_book_symbols


def engine_attributed_equity(raw_equity: float,
                             foreign_unrealized_pnl: float,
                             external_realized_since_boot: float) -> float:
    """引擎权益口径：剔除框架外未实现盈亏与本 boot 周期的框架外已实现盈亏。

    两项都是「外部对账户权益的贡献」；把它们减掉后，权益的变动只由引擎
    自己的成交驱动。累计项在周期起始锚点同口径平移时自动对消，因此不需要
    按日/时/周分别累计。
    """
    return (float(raw_equity)
            - float(foreign_unrealized_pnl)
            - float(external_realized_since_boot))


# r117d（#503）：没有策略归属的台账条目不算引擎仓。position_manager 的
# sync_from_exchange 会把交易所全量持仓同步进 data/position_state.json，
# 空 strategy_name 的条目实际是跟单/外部仓被「收编」后的残影（12-05
# ETH-USDT-SWAP short strategy_name='' 即跟单仓）。若把它算进引擎台账，
# is_foreign_position/classify_fill 会把外部仓当引擎自己人 ⇒ 风控对它
# 出手。'manual_override' 同义：白名单保护仓，绝不由归属判据放行。
NON_ENGINE_STRATEGIES = frozenset({"", "sync", "unknown", "manual_override"})


class EngineBookReader:
    """读引擎持仓台账（core/position_manager.py::_save_state 写出的 JSON）。

    - 只取 status != 'closed' 的持仓品种（closed 的会在 PositionManager 里被
      弹出，但文件里可能短暂残留）。
    - r117d：strategy_name 落在 NON_ENGINE_STRATEGIES 的条目跳过——它们没有
      策略归属，是同步收编的外部仓，不是引擎自己的仓。
    - 任何读取/解析失败 ⇒ 返回 None（调用方按 fail-safe 处理），并缓存失败
      ttl 秒，避免 5s 循环反复打盘。
    """

    def __init__(self, path: str = DEFAULT_POSITION_STATE_PATH, ttl: float = 30.0):
        self._path = path
        self._ttl = ttl
        self._cached_at = None
        self._cached: Optional[Set[str]] = None

    def symbols(self, now: Optional[float] = None) -> Optional[Set[str]]:
        now = time.monotonic() if now is None else now
        if self._cached_at is not None and (now - self._cached_at) < self._ttl:
            return self._cached
        try:
            with open(self._path, encoding="utf-8") as f:
                state = json.load(f)
            out: Set[str] = set()
            for pos in (state.get("positions") or {}).values():
                status = str((pos or {}).get("status") or "").lower()
                if status == "closed":
                    continue
                strategy = str((pos or {}).get("strategy_name") or "").strip().lower()
                if strategy in NON_ENGINE_STRATEGIES:
                    continue
                sym = (pos or {}).get("symbol")
                if sym:
                    out.add(str(sym))
            self._cached = out
        except (OSError, ValueError, TypeError) as e:
            logger.warning(f"[#497] 引擎持仓台账不可读，按 fail-safe 不隔离: {e}")
            self._cached = None
        self._cached_at = now
        return self._cached


class ExternalTradeLedger:
    """框架外已实现盈亏台账：billId 去重，按 ts 窗口求和，容量有界。"""

    def __init__(self, retention_days: int = 8, max_entries: int = 5000):
        self._retention = max(1, int(retention_days)) * 86400
        self._max_entries = max(100, int(max_entries))
        self._seen: Set[str] = set()
        self._entries: List[Dict[str, Any]] = []  # {ts, symbol, net, bill_id}

    def ingest_fills(self, fills: List[Dict[str, Any]],
                     engine_book_symbols: Optional[Set[str]],
                     now: Optional[float] = None) -> int:
        """吸收一页成交；返回新增条数。"""
        now = time.time() if now is None else now
        added = 0
        for fill in fills or []:
            kind = classify_fill(fill, engine_book_symbols)
            if kind != "external":
                continue
            bill_id = str(fill.get("billId") or fill.get("tradeId") or "")
            if not bill_id or bill_id in self._seen:
                continue
            ts_ms = _to_float(fill.get("ts"))
            ts = ts_ms / 1000.0 if ts_ms > 1e12 else ts_ms
            self._seen.add(bill_id)
            self._entries.append({
                "ts": ts,
                "symbol": str(fill.get("instId") or ""),
                "net": net_fill_pnl(fill),
                "bill_id": bill_id,
            })
            added += 1
        self._prune(now)
        return added

    def _prune(self, now: float) -> None:
        # /trade/fills 按「最新在前」返回，先按时间排序再按窗口/容量裁剪。
        cutoff = now - self._retention
        self._entries.sort(key=lambda e: e["ts"])
        while self._entries and self._entries[0]["ts"] < cutoff:
            self._entries.pop(0)
        while len(self._entries) > self._max_entries:
            self._entries.pop(0)
        self._seen = {e["bill_id"] for e in self._entries}

    def sum_since(self, ts: float) -> float:
        return sum(e["net"] for e in self._entries if e["ts"] >= ts)

    def count_since(self, ts: float) -> int:
        return sum(1 for e in self._entries if e["ts"] >= ts)


class ExternalTradeTracker:
    """节流轮询 /trade/fills，把框架外成交累计进台账。

    - 拉取失败（None/异常）⇒ 不改台账、记 last_error（fail-safe：不隔离新成交，
      已有累计保持不动）。
    - enabled=False ⇒ 与旧行为完全一致（不轮询、不隔离）。
    """

    def __init__(self, client, boot_ts: float,
                 book_provider: Optional[Callable[[], Optional[Set[str]]]] = None,
                 poll_interval: float = 20.0,
                 retention_days: int = 8,
                 enabled: bool = True,
                 limit: int = 100,
                 max_observed_ids: int = 5000):
        self.client = client
        self._boot_ts = float(boot_ts)
        self._book_provider = book_provider
        self._poll_interval = max(5.0, float(poll_interval))
        self._enabled = bool(enabled)
        self._limit = int(limit)
        self._ledger = ExternalTradeLedger(retention_days=retention_days)
        # r202：/trade/fills 每轮返回最近一页（同一批成交会反复出现）。一笔成交的归属
        # 必须在首次观测时定案并记住，不能等引擎品种离开宽限尾后把旧成交重新判成外部。
        self._observed_fill_ids: Set[str] = set()
        self._observed_order: deque = deque()
        self._max_observed_ids = max(100, int(max_observed_ids))
        self._last_poll_mono: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_new_count = 0
        self.last_poll_wall: Optional[float] = None
        self.poll_count = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    def maybe_poll(self, now: Optional[float] = None) -> int:
        """到点才拉；返回本次新增条数（节流窗内返回 0）。"""
        if not self._enabled:
            return 0
        now = time.monotonic() if now is None else now
        if self._last_poll_mono is not None and \
                (now - self._last_poll_mono) < self._poll_interval:
            return 0
        self._last_poll_mono = now
        self.poll_count += 1
        self.last_poll_wall = time.time()
        try:
            page = self.client.get_fills(limit=self._limit) if self.client else None
        except Exception as e:  # noqa: BLE001 —— 任何异常都不许打断风控循环
            self.last_error = f"get_fills_error: {e}"
            logger.warning(f"[#497] 框架外成交拉取失败（不隔离新成交）: {e}")
            return 0
        if page is None:
            self.last_error = "get_fills_none"
            logger.warning("[#497] 框架外成交拉取返回 None（不隔离新成交）")
            return 0
        self.last_error = None
        book = None
        if self._book_provider is not None:
            try:
                book = self._book_provider()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[#497] 持仓台账读取异常，按 fail-safe 不隔离: {e}")
                book = None
        fresh: List[Dict[str, Any]] = []
        fresh_ids: List[str] = []
        for fill in page or []:
            if not isinstance(fill, dict):
                continue
            key = str(fill.get("billId") or fill.get("tradeId") or "")
            if key and key in self._observed_fill_ids:
                continue
            fresh.append(fill)
            if key:
                fresh_ids.append(key)
        added = self._ledger.ingest_fills(fresh, book)
        for key in fresh_ids:
            if key in self._observed_fill_ids:
                continue
            self._observed_fill_ids.add(key)
            self._observed_order.append(key)
        while len(self._observed_order) > self._max_observed_ids:
            expired = self._observed_order.popleft()
            self._observed_fill_ids.discard(expired)
        self.last_new_count = added
        if added:
            logger.info(
                f"[#497] 新增框架外成交 {added} 笔，"
                f"boot 以来累计净盈亏 {self.external_realized_since_boot():+.4f} USDT"
            )
        return added

    def external_realized_since_boot(self) -> float:
        return self._ledger.sum_since(self._boot_ts) if self._enabled else 0.0

    def diagnostics(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "realized_since_boot": round(self.external_realized_since_boot(), 6),
            "fills_since_boot": self._ledger.count_since(self._boot_ts) if self._enabled else 0,
            "poll_interval": self._poll_interval,
            "poll_count": self.poll_count,
            "last_poll_wall": self.last_poll_wall,
            "last_error": self.last_error,
            "last_new_count": self.last_new_count,
        }
