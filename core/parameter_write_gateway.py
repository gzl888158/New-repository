"""参数写入单一入口：白名单 + 幂等 + 冷却 + 强制基线快照 + 审计。

解决架构评审中"5 条写入路径无单一入口 / 9.4h 内 leverage 写 413 次(386 次空写 1.0)"。
审计 JSONL 每行一条，进程重启后可回放冷却戳与基线：
    {"ts":..., "strategy":"grid", "param":"leverage", "value":2.0,
     "baseline":{"value":1.0,"ts":...}, "source":"agi", "result":"applied"}
"""
import copy
import json
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

DEFAULT_AUDIT_PATH = "./data/parameter_write_audit.jsonl"
DEFAULT_COOLDOWN = 300.0

# 允许运行时写入的参数白名单（从 config schema 派生的可安全调参键）。
# 策略名不限制——只要参数键在白名单内即放行，避免每新增策略都改代码。
DEFAULT_PARAM_WHITELIST = frozenset({
    "leverage", "hedge_leverage",
    "stop_loss_pct", "take_profit_pct", "max_stop_loss_pct",
    "take_profit_enabled", "dynamic_take_profit", "take_profit_decay",
    "grid_spacing", "grid_spacing_min", "grid_spacing_max",
    "min_grid_spacing", "max_grid_spacing", "grid_levels",
    "position_size", "max_position", "max_notional",
    "trend_threshold", "kelly_fraction_cap",
})

_write_lock = threading.Lock()


def _value_equal(old: Any, new: Any) -> bool:
    """参数值等价：数值按浮点相对容差，其余按 ==（供幂等短路）。"""
    try:
        return abs(float(old) - float(new)) <= 1e-9 * max(1.0, abs(float(old)))
    except (TypeError, ValueError):
        return old == new


class ParameterWriteGateway:
    """单参数写入网关：白名单 + 幂等 + 冷却 + 强制基线 + 审计。

    cooldown_seconds 应与 strategy_manager._param_cooldown_seconds 一致
    （双闸门：网关先拦，hot_reload_config 再兜底）。
    """

    def __init__(self, strategy_manager, audit_path: str = DEFAULT_AUDIT_PATH,
                 cooldown_seconds: float = DEFAULT_COOLDOWN,
                 whitelist: Optional[frozenset] = None):
        self._mgr = strategy_manager
        self._audit_path = audit_path
        self._cooldown = cooldown_seconds
        self._whitelist = whitelist or DEFAULT_PARAM_WHITELIST
        self._write_ts: Dict[Tuple[str, str], float] = {}
        self._baselines: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._replay()

    def _replay(self) -> None:
        """从审计日志回放冷却时间戳 + 最近基线，跨重启保持冷却与可回滚。"""
        try:
            if not os.path.exists(self._audit_path):
                return
            with open(self._audit_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    s, p, ts = rec.get("strategy"), rec.get("param"), rec.get("ts")
                    if not (s and p and isinstance(ts, (int, float))):
                        continue
                    key = (s, p)
                    self._write_ts[key] = float(ts)
                    if rec.get("result") == "applied" and rec.get("baseline"):
                        self._baselines[key] = rec["baseline"]
        except OSError:
            pass

    def _current_value(self, strategy: str, param: str) -> Any:
        if not self._mgr:
            return None
        return self._mgr.get_strategy_config(strategy).get(param)

    def _append_audit(self, record: Dict[str, Any]) -> None:
        try:
            with _write_lock:
                with open(self._audit_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    async def write(self, strategy: str, param: str, value: Any,
                    request_id: Optional[str] = None,
                    source: str = "unknown") -> Dict[str, Any]:
        """单参数写入主入口。status: applied|skipped|rejected|failed。"""
        now = time.time()
        key = (strategy, param)
        current = self._current_value(strategy, param)
        # 1. 白名单
        if param not in self._whitelist:
            rec = {"ts": now, "strategy": strategy, "param": param, "value": value,
                   "source": source, "request_id": request_id, "result": "rejected_whitelist"}
            self._append_audit(rec)
            return {"status": "rejected", "reason": "not_whitelisted", "record": rec}
        # 2. 幂等：值未变跳过（不产审计/不戳冷却/不重置验证窗）
        if _value_equal(current, value):
            return {"status": "skipped", "reason": "value_unchanged", "current": current}
        # 3. 冷却
        with self._lock:
            last = self._write_ts.get(key, 0.0)
        if now - last < self._cooldown:
            rec = {"ts": now, "strategy": strategy, "param": param, "value": value,
                   "source": source, "request_id": request_id, "result": "rejected_cooldown",
                   "cooldown_remaining": round(self._cooldown - (now - last), 3)}
            self._append_audit(rec)
            return {"status": "rejected", "reason": "cooldown", "record": rec}
        # 4. 强制基线快照（写入前）
        baseline = {"value": copy.deepcopy(current), "ts": now}
        with self._lock:
            self._baselines[key] = baseline
        # 5. 委托 strategy_manager 执行实际写入（hot_reload_config 内仍有双闸门兜底）
        ok = await self._mgr.hot_reload_config(
            strategy, {param: value}, reason=source, trigger_validation=True
        )
        # 6. 审计 + 冷却戳（仅成功时戳冷却）
        result = "applied" if ok else "failed"
        rec = {"ts": now, "strategy": strategy, "param": param, "value": value,
               "baseline": baseline, "source": source, "request_id": request_id,
               "result": result}
        self._append_audit(rec)
        if ok:
            with self._lock:
                self._write_ts[key] = now
        return {"status": result, "record": rec}

    async def rollback(self, strategy: str, param: str,
                       request_id: Optional[str] = None,
                       source: str = "rollback") -> Dict[str, Any]:
        """从最近一次基线快照回滚单个参数（不受冷却，trigger_validation=False）。"""
        key = (strategy, param)
        with self._lock:
            baseline = self._baselines.get(key)
        if baseline is None:
            return {"status": "rejected", "reason": "no_baseline"}
        value = baseline["value"]
        ok = await self._mgr.hot_reload_config(
            strategy, {param: value}, reason=f"{source}_rollback", trigger_validation=False
        )
        rec = {"ts": time.time(), "strategy": strategy, "param": param, "value": value,
               "source": source, "request_id": request_id,
               "result": "rollback_applied" if ok else "rollback_failed"}
        self._append_audit(rec)
        return {"status": "rolled_back" if ok else "failed", "record": rec}

    def cooldown_remaining(self, strategy: str, param: str) -> float:
        with self._lock:
            last = self._write_ts.get((strategy, param), 0.0)
        return max(0.0, self._cooldown - (time.time() - last))

    def has_baseline(self, strategy: str, param: str) -> bool:
        with self._lock:
            return (strategy, param) in self._baselines
