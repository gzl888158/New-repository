"""信号漏斗声明：有序闸门表 + 计数跨重启持久化。

FUNNEL_STAGES / GATE_LAYERS 声明信号从候选到交易所落地的完整管线顺序；
SignalFlowStats 在进程内计数之上增加 JSON 原子落盘与启动回放，snapshot()
在原有字段上新增按声明顺序排列的 funnel 段（向后兼容，仅新增 key）。
落盘/回放异常一律静默降级：指标链路不得影响交易链路。

口径诚实化（第 78 轮 台账#325）：`_load()` 会把磁盘旧计数回放进 `self._totals`，
所以带 persist_path 的实例**不是**「本进程」口径，原先恒印 `scope:"current_process"`
是假字段——实盘反证见 `docs/ops/_r77_323_live_window_proof.txt` §3（本进程上线 2h32m
应持 ≈465 笔 candidate，盘上 30,800，差 66 倍）。现在：
  · `scope` 由模块常量声明，落盘实例 = `SCOPE_LABEL_REPLAYED`，纯内存 = `SCOPE_LABEL_PROCESS`；
  · `since_boot` 给出本进程窗口的增量（`replayed_from_disk` 标出是否回放过），
    存量与速率从此在磁盘上就可分——第 77 轮我正是把存量比当成了窗速率；
  · `writer_pid` / `persist_path` / `flush_threshold` 随读数一起落盘，
    读盘方才能判断「mtime 停更」意味着 < 阈值笔而不是链路死了（台账#337）。
"""

from collections import Counter, defaultdict
from datetime import datetime
import atexit
import json
import os
import sys
import threading
import time
from typing import Any, Dict, Optional

# 主干阶段的有序声明：候选 → 发布 → 接收 → 处理器闸门 → 执行器 → 交易所
FUNNEL_STAGES = (
    "candidate",              # 策略产生候选信号
    "source_rejected",        # 策略源头拒绝
    "published",              # 已发布到信号通道
    "publish_failed",         # 发布失败
    "received",               # SignalProcessor 收到
    "signal_rejected",        # 处理器闸门拒绝（细分见 GATE_LAYERS）
    "executor_queued",        # 已路由到执行器
    "order_rejected",         # 执行层拒绝（开仓）
    "order_rejected_close",   # 执行层拒绝（平仓）
    "exchange_open_accepted",  # 交易所接受开仓
)

# SignalProcessor 闸门 layer 的有序声明 = _process_signal 执行顺序
GATE_LAYERS = (
    "validation",            # 信号校验/归一化
    "dedup",                 # signal_id 幂等去重
    "high_value_equity",     # 高价值币种低权益拦截
    "blacklist",             # 低胜率黑名单
    "strategy_breaker",      # 策略级熔断
    "position_capacity",     # 仓位容量
    "correlation_risk",      # 同向高相关集中度
    "cooldown",              # 信号冷却
    "signal_conflict",       # 信号冲突仲裁
    "coordinator",           # 策略协调器
    "regime_gate",           # L0 市场状态门控
    "signal_quality",        # 信号质量评估
    "strategy_priority",     # 优先级阻塞
    "capital_allocation",    # 资金专一分配
    "decision_validation",   # 决策校验
    "threshold",             # 集成置信度阈值
    "meta_decision",         # 元决策（abstain/defer/emergency）
    "cost_benefit",          # 成本收益分析
    "pnl_projection",        # 盈亏投影门控
    "risk_gate",             # 五层风控（含 symbol_frozen/risk_gate_blocked）
    "order_executor",        # 执行器拒绝
    "signal_processor",      # 兜底（未归一 layer）
    "strategy_gate",         # 策略内部过滤器（source_rejected 细分）
)

_FLUSH_EVERY = 25      # 每 N 条记录触发一次落盘
_FLUSH_MIN_GAP = 10.0  # 两次落盘最小间隔（秒，monotonic）

# 口径词表（判据必须引用常量，不得在调用点重写第二把尺——常驻规则）
SCOPE_LABEL_REPLAYED = "cumulative_replayed_from_disk"  # 带 persist_path：跨重启累积
SCOPE_LABEL_PROCESS = "current_process"                 # 纯内存：真的只算本进程


class SignalFlowStats:
    """Thread-safe process-local counters for the strategy-to-exchange signal path.

    persist_path 为 None 时纯内存（测试隔离）；生产单例落盘 data/signal_flow_stats.json，
    启动时回放历史计数（计数跨重启累积，started_at 仍为本进程起点）。
    """

    def __init__(self, persist_path: Optional[str] = None):
        self._lock = threading.RLock()
        self._started_at = datetime.now().isoformat()
        self._totals = Counter()
        self._by_strategy = defaultdict(Counter)
        self._rejects_by_layer = Counter()
        self._rejects_by_reason = Counter()
        self._rejects_by_strategy = defaultdict(Counter)
        self._reject_reasons_by_strategy = defaultdict(Counter)
        self._persist_path = persist_path
        self._dirty = 0
        self._last_flush = 0.0
        self._replayed = False
        self._replayed_started_at: Optional[str] = None
        self._boot_totals: Counter = Counter()
        if persist_path:
            self._load()
            self._boot_totals = Counter(self._totals)
            atexit.register(self.flush)

    def _load(self) -> None:
        """启动回放历史计数；文件缺失/损坏/类型错误一律从空计数开始。

        `replayed` 只在**真的解析成功**时置真：把「没有盘」和「读到了盘」混成一个状态，
        就等于让读盘方无法判断存量从哪来（#263/#265 同族病）。
        """
        try:
            with open(self._persist_path, encoding="utf-8") as f:
                data = json.load(f)
            self._replayed = True
            self._replayed_started_at = data.get("started_at")
            for k, v in data.get("totals", {}).items():
                self._totals[k] += int(v)
            for s, stages in data.get("by_strategy", {}).items():
                for k, v in stages.items():
                    self._by_strategy[s][k] += int(v)
            rej = data.get("rejections", {})
            for k, v in rej.get("by_layer", {}).items():
                self._rejects_by_layer[k] += int(v)
            for k, v in rej.get("by_reason", {}).items():
                self._rejects_by_reason[k] += int(v)
            for s, layers in rej.get("by_strategy", {}).items():
                for k, v in layers.items():
                    self._rejects_by_strategy[s][k] += int(v)
            for s, reasons in rej.get("by_strategy_reason", {}).items():
                for k, v in reasons.items():
                    self._reject_reasons_by_strategy[s][k] += int(v)
        except Exception:
            pass

    def record(self, stage: str, strategy: str = "", layer: str = "", reason: str = "") -> None:
        with self._lock:
            self._totals[stage] += 1
            if strategy:
                self._by_strategy[strategy][stage] += 1
            if layer:
                self._rejects_by_layer[layer] += 1
                if strategy:
                    self._rejects_by_strategy[strategy][layer] += 1
            if reason:
                normalized_reason = reason[:120]
                self._rejects_by_reason[normalized_reason] += 1
                if strategy:
                    self._reject_reasons_by_strategy[strategy][normalized_reason] += 1
            self._dirty += 1
            if (self._persist_path and self._dirty >= _FLUSH_EVERY
                    and time.monotonic() - self._last_flush >= _FLUSH_MIN_GAP):
                self._flush_locked()

    def flush(self) -> None:
        """立即落盘（停机/测试用）；无 persist_path 时为空操作。"""
        if self._persist_path:
            with self._lock:
                self._flush_locked()

    def _flush_locked(self) -> None:
        if self._dirty <= 0:
            # 本进程自上次落盘以来一笔没记 ⇒ 它的 payload 只是「启动那一刻回放到的存量」。
            # 无条件盖盘会让**只读进程**（如看板）在 atexit 时把引擎之后写的增量整份吃掉，
            # 这是真丢数（台账#325 第 2 条；改前红证 `docs/ops/_r78_pre_fix_red.txt` 丢 5 笔）。
            # 残留边界：两个都有增量的进程仍是后写覆盖前写，属 B2 写主收敛，本批不修。
            return
        try:
            payload = self._snapshot_locked()
            payload.pop("updated_at", None)
            tmp = self._persist_path + ".tmp"
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._persist_path)
            self._dirty = 0
            self._last_flush = time.monotonic()
        except Exception:
            pass

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> Dict[str, Any]:
        totals = dict(self._totals)
        funnel = [{"stage": s, "count": totals.get(s, 0)} for s in FUNNEL_STAGES]
        funnel += [{"stage": s, "count": c} for s, c in sorted(totals.items())
                   if s not in FUNNEL_STAGES]
        layers = [x for x in GATE_LAYERS if x in self._rejects_by_layer]
        layers += sorted(x for x in self._rejects_by_layer if x not in GATE_LAYERS)
        return {
            "scope": (SCOPE_LABEL_REPLAYED if self._persist_path else SCOPE_LABEL_PROCESS),
            "started_at": self._started_at,
            "updated_at": datetime.now().isoformat(),
            # 存量与本窗增量同框：totals 是跨重启累积，since_boot 才是本次启动的贡献
            "since_boot": {k: v - self._boot_totals.get(k, 0) for k, v in totals.items()},
            "since_boot_scope": "totals",     # 仅此维度；by_strategy/rejections 仍是存量
            "replayed_from_disk": self._replayed,
            "replayed_started_at": self._replayed_started_at,
            "persist_path": self._persist_path,
            "writer_pid": os.getpid(),
            "flush_threshold": _FLUSH_EVERY,   # mtime 停更只证明「少于这个笔数」（#337）
            "flush_min_gap_s": _FLUSH_MIN_GAP,
            "totals": totals,
            "by_strategy": {s: dict(c) for s, c in self._by_strategy.items()},
            "rejections": {
                "by_layer": {x: self._rejects_by_layer[x] for x in layers},
                "by_reason": dict(self._rejects_by_reason),
                "by_strategy": {s: dict(c) for s, c in self._rejects_by_strategy.items()},
                "by_strategy_reason": {s: dict(c) for s, c in self._reject_reasons_by_strategy.items()},
            },
            "funnel": funnel,
        }


def _default_persist_path() -> Optional[str]:
    """生产单例落盘到 data/；pytest 下返回 None，避免测试计数污染生产基线。"""
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo, "data", "signal_flow_stats.json")


_stats = SignalFlowStats(persist_path=_default_persist_path())


def record_signal_flow_event(stage: str, strategy: str = "", layer: str = "", reason: str = "") -> None:
    _stats.record(stage, strategy, layer, reason)


def get_signal_flow_stats() -> Dict[str, Any]:
    return _stats.snapshot()


def flush_signal_flow_stats() -> None:
    """立即落盘全局计数（停机钩子用）。"""
    _stats.flush()
