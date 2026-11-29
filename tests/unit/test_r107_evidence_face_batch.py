# -*- coding: utf-8 -*-
"""r107 举证面一批：#474／#475（含 -b）／#476／#478。

四条都是「危害在举证面」的缺陷，改前证据见 docs/ops/_r107_pre_evidence_run2.txt：
- **#474** 开仓封锁状态三个持久面全不可见：stress_gate_result.json 只有 ts/result、
  state.json 无封锁表、prelaunch_allow 审计只印 checks（今日 13 条 prelaunch_allow 里
  含 opening_blocked 字样 0 条）；独立 dashboard 进程新建的 StrategyManager 恒空。
- **#475** 统一 sizing 拒绝判词今日 708 条**只有一种文本** `below_min_notional: 0.0000 < 5.00`，
  不带 allocation／price／balance ⇒ 无法区分「焦点配额 0／余额 0／价格 0」；
  708 条全 -SWAP、49 条 OK 全现货（#475-b：零名义是 swap 腿专属，不能读成钱不够）。
- **#476** 条件单本地账本只有 SL 主路径写 placed_ts；TP／move_stop／两条 51261 重试／
  重试队列／两处交易所认领全缺 ⇒ `.get('placed_ts', 0)` 渲染成 epoch 0（01-01 08:00:00）。
  活体样本：4 条 SUI-USDT-SWAP take_profit 无该键、2 条 stop_loss 有。
- **#478** 待授权队列标题「500 条在等」是假积压：queued 500 里新鲜（≤120 s）**0 条**、
  中位年龄 16977.9 s ⇒ 量级被放大，运营者无法据此判「开窗能放多少」。

**本轮不动**：任何阈值／节拍／超时／评级词表／drain 判据／下单与撤单时序。
新增字段一律**只增不改**；交易所侧认领用交易所自己的 cTime，缺失就不写该键（不伪造时刻）。
"""
import ast
import json
import os
import time
from pathlib import Path

import pytest

from core.strategy_manager import StrategyManager

ROOT = Path(__file__).resolve().parents[2]


def _tree(rel):
    return ast.parse((ROOT / rel).read_text(encoding="utf-8"))


def _func(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    pytest.fail(f"找不到函数 {name}")


def _calls(node, attr):
    return [n for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr]


def _joined_text(node):
    """把 f-string 展平成 (常量文本, 插值源变量名集合)。"""
    consts, names = [], set()
    for n in ast.walk(node):
        if isinstance(n, ast.JoinedStr):
            for v in n.values:
                if isinstance(v, ast.Constant):
                    consts.append(str(v.value))
                elif isinstance(v, ast.FormattedValue):
                    names.update(x.id for x in ast.walk(v) if isinstance(x, ast.Name))
                    names.update(x.attr for x in ast.walk(v) if isinstance(x, ast.Attribute))
    return "".join(consts), names


class _NullAudit:
    def log(self, *a, **k):
        return None


class _Recorder:
    def __init__(self):
        self.rows = []

    def log(self, event, name, reason=""):
        self.rows.append({"event": event, "name": name, "reason": reason})


class _Engine:
    def __init__(self, rating="poor", score=0.43):
        self.rating, self.score = rating, score

    def run_all_tests(self, initial_capital, positions):
        return {"summary": {"overall_score": self.score, "overall_rating": self.rating,
                            "failed": 4, "max_drawdown_all_scenarios": 2.954},
                "results": [], "recommendations": []}


@pytest.fixture()
def mgr(monkeypatch):
    monkeypatch.setattr("core.strategy_manager.get_strategy_audit_logger", lambda: _NullAudit())
    m = StrategyManager({"strategies": {"spot_grid": {"enabled": True}}})
    m._stress_test_engine = _Engine()
    m._get_equity_for_stress_test = lambda: 100.0
    m._get_positions_for_stress_test = lambda: [
        {"symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 1.0,
         "entry_price": 3000.0, "leverage": 5, "margin": 600.0}]
    m._persist_stress_gate_result = lambda result, ts: None
    m._stress_gate_cache = {"ts": 0.0, "result": None}
    return m


# ------------------------------------------------------------------ #474 三个持久面

def test_474_persist_state_carries_opening_blocks(mgr, monkeypatch, tmp_path):
    """① 主进程落盘的 state.json 必须带开仓封锁表（改前无此键）。"""
    mgr.check_prelaunch_gate("spot_grid")
    assert mgr.get_opening_blocks_snapshot(), "前置：本用例必须先造出真实封锁"
    monkeypatch.chdir(tmp_path)
    assert mgr.persist_state() is True
    data = json.loads((tmp_path / "data" / "strategy_manager" / "state.json").read_text(encoding="utf-8"))
    assert "stress_opening_blocks" in data, "#474①：state.json 无开仓封锁表"
    assert data["stress_opening_blocks"] == mgr.get_opening_blocks_snapshot()


def test_474_persist_state_ast_key():
    fn = _func(_tree("core/strategy_manager.py"), "persist_state")
    keys = [k.value for n in ast.walk(fn) if isinstance(n, ast.Dict)
            for k in n.keys if isinstance(k, ast.Constant)]
    assert "stress_opening_blocks" in keys


def test_474_prelaunch_allow_audit_mentions_opening_blocked(mgr, monkeypatch):
    """③ 放行审计必须写明「是否封锁新增开仓」，否则放行＝可开仓的误读无从纠正。"""
    rec = _Recorder()
    monkeypatch.setattr("core.strategy_manager.get_strategy_audit_logger", lambda: rec)
    result = mgr.check_prelaunch_gate("spot_grid")
    assert result["allowed"] is True and result["opening_blocked"] is True
    rows = [r for r in rec.rows if r["event"] == "prelaunch_allow"]
    assert rows, "前置：门禁放行必须落审计"
    assert "opening_blocked=True" in rows[-1]["reason"], "#474③：放行审计不带开仓封锁态"


def test_474_prelaunch_allow_reason_ast():
    fn = _func(_tree("core/strategy_manager.py"), "check_prelaunch_gate")
    text, _ = _joined_text(fn)
    assert "opening_blocked=" in text


def test_474_dashboard_helper_reads_persisted_blocks(monkeypatch, tmp_path):
    """② 独立 dashboard 进程必须能从落盘读回封锁表（本进程 manager 恒空）。"""
    from dashboard import risk_routes
    helper = getattr(risk_routes, "_load_persisted_opening_blocks", None)
    assert callable(helper), "#474②：dashboard 无跨进程读回开仓封锁的入口"
    (tmp_path / "data" / "strategy_manager").mkdir(parents=True)
    payload = {"timestamp": "2026-11-28T12:00:00",
               "stress_opening_blocks": {"spot_grid": {"reason": "评级=poor", "since": 1.0}}}
    (tmp_path / "data" / "strategy_manager" / "state.json").write_text(
        json.dumps(payload), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    got = helper()
    assert got is not None
    blocks, saved_at = got
    assert blocks == payload["stress_opening_blocks"]
    assert saved_at == payload["timestamp"]


def test_474_dashboard_helper_missing_file(monkeypatch, tmp_path):
    from dashboard import risk_routes
    monkeypatch.chdir(tmp_path)
    assert risk_routes._load_persisted_opening_blocks() is None


def test_474_dashboard_route_uses_persisted_fallback():
    fn = _func(_tree("dashboard/risk_routes.py"), "get_stress_gate_status")
    assert _calls(fn, "_load_persisted_opening_blocks") or [
        n for n in ast.walk(fn) if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name) and n.func.id == "_load_persisted_opening_blocks"], \
        "#474②：路由未接跨进程回退"
    subs = [n for n in ast.walk(fn) if isinstance(n, ast.Subscript)
            and isinstance(n.slice, ast.Constant) and n.slice.value == "opening_blocks"]
    assert any(isinstance(n.ctx, ast.Store) for n in subs), "路由未把回退值写回 opening_blocks"


# ------------------------------------------------------------------ #475 判词带入参

def test_475_reject_log_carries_inputs():
    fn = _func(_tree("orchestration/scheduler/_risk_monitor.py"), "_compute_unified_position_size")
    rejects = [c for c in _calls(fn, "debug")
               if "Unified sizing rejected" in _joined_text(c)[0]]
    assert len(rejects) == 1, "拒绝判词写点应唯一"
    text, names = _joined_text(rejects[0])
    assert "[inputs]" in text, "#475：判词仍不带入参"
    for required in ("dynamic_allocation", "account_balance", "price", "position_boost", "notional"):
        assert required in names, f"#475：判词缺 {required}，无法区分配额 0／余额 0／价格 0"


def test_475_ok_branch_unchanged():
    """边界钉子（改前即通过）：成功分支的口径不许顺手改。"""
    fn = _func(_tree("orchestration/scheduler/_risk_monitor.py"), "_compute_unified_position_size")
    oks = [c for c in _calls(fn, "info") if "Unified sizing OK:" in _joined_text(c)[0]]
    assert len(oks) == 1
    text, names = _joined_text(oks[0])
    for token in ("qty=", "notional=", "margin=", "boost="):
        assert token in text


# ------------------------------------------------------------------ #476 挂单时刻

def _com():
    from core.conditional_order_manager import ConditionalOrderManager
    return ConditionalOrderManager


def test_476_exchange_placed_ts_valid():
    f = _com()._exchange_placed_ts
    now = time.time()
    got = f({"cTime": str(int((now - 30) * 1000))})
    assert got == pytest.approx(now - 30, abs=1.0)


def test_476_exchange_placed_ts_missing_is_none():
    """缺失一律 None ⇒ 调用方不写该键；绝不拿本地 now 冒充挂单时刻。"""
    f = _com()._exchange_placed_ts
    assert f({}) is None
    assert f({"cTime": ""}) is None
    assert f({"cTime": "0"}) is None


def test_476_exchange_placed_ts_garbage_is_none():
    f = _com()._exchange_placed_ts
    assert f({"cTime": "abc"}) is None
    assert f({"cTime": None}) is None


def test_476_exchange_placed_ts_future_is_none():
    f = _com()._exchange_placed_ts
    assert f({"cTime": str(int((time.time() + 3600) * 1000))}) is None


def test_476_engine_placement_dicts_all_have_placed_ts():
    """引擎自己下的单（无 status 键＝非交易所认领）必须当场写 placed_ts。"""
    tree = _tree("core/conditional_order_manager.py")
    engine_dicts = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
        types = {v.value for k, v in zip(node.keys, node.values)
                 if isinstance(k, ast.Constant) and k.value == "type" and isinstance(v, ast.Constant)}
        if types & {"stop_loss", "take_profit", "move_stop"} and "status" not in keys:
            engine_dicts.append((types, keys))
    assert len(engine_dicts) >= 5, f"引擎挂单写点数异常：{len(engine_dicts)}"
    missing = [t for t, keys in engine_dicts if "placed_ts" not in keys]
    assert not missing, f"#476：这些挂单写点仍缺 placed_ts: {missing}"


def test_476_exchange_claim_sites_use_ctime():
    tree = _tree("core/conditional_order_manager.py")
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "_exchange_placed_ts"]
    assert len(calls) >= 2, "#476：两处交易所认领未用交易所 cTime"


def test_476_retry_order_refreshes_placed_ts():
    fn = _func(_tree("core/conditional_order_manager.py"), "_retry_order")
    hits = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name) and n.func.id == "dict"
            and any(k.arg == "placed_ts" for k in n.keywords)]
    assert hits, "#476：重试挂单未刷新 placed_ts（新 algoId＝新挂单时刻）"


# ------------------------------------------------------------------ #478 新鲜度分层

def _queue(tmp_path, **kw):
    from core.deferred_signal_queue import DeferredSignalQueue
    return DeferredSignalQueue(path=str(tmp_path / "deferred.jsonl"),
                               audit=lambda **k: None, **kw)


def test_478_stats_splits_fresh_and_stale(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    q.push({"symbol": "SUI-USDT", "signal_id": "fresh-1"}, verdict="no_window", now=now - 5)
    q.push({"symbol": "XRP-USDT", "signal_id": "old-1"}, verdict="no_window", now=now - 900)
    q.push({"symbol": "ETH-USDT", "signal_id": "old-2"}, verdict="no_window", now=now - 20000)
    st = q.stats()
    assert st["pending"] == 3
    assert st.get("fresh_pending") == 1, "#478：stats 未分层，标题会把陈旧积压当可执行"
    assert st.get("stale_pending") == 2


def test_478_pending_identity(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    for i, age in enumerate((1, 60, 121, 5000)):
        q.push({"symbol": "SUI-USDT", "signal_id": f"s{i}"}, verdict="no_window", now=now - age)
    st = q.stats()
    assert st["fresh_pending"] + st["stale_pending"] == st["pending"]


def test_478_split_uses_same_ruler_as_drain(tmp_path):
    """新分层必须与 due() 用的是同一把尺（age > max_age_s 即陈旧），不许另立阈值。"""
    q = _queue(tmp_path)
    now = time.time()
    q.push({"symbol": "A", "signal_id": "a"}, verdict="no_window", now=now - 10)
    q.push({"symbol": "B", "signal_id": "b"}, verdict="no_window", now=now - 119)
    q.push({"symbol": "C", "signal_id": "c"}, verdict="no_window", now=now - 121)
    st = q.stats()
    due = q.due(limit=10, now=now)
    assert st["fresh_pending"] == len(due) == 2
    assert st["stale_pending"] == 1
    assert q.stats()["by_state"].get("expired") == 1


def test_478_idle_notice_reports_split():
    fn = _func(_tree("orchestration/scheduler/_authorization_chain.py"), "_throttled_idle_notice")
    text, names = _joined_text(fn)
    assert "新鲜" in text and "陈旧" in text, "#478：告警标题仍只报总量"
    assert "fresh" in names or "fresh_pending" in names
    keys = [k.value for n in ast.walk(fn) if isinstance(n, ast.Dict)
            for k in n.keys if isinstance(k, ast.Constant)]
    assert "fresh_pending" in keys and "stale_pending" in keys


def test_478_thresholds_and_drain_predicate_unchanged(tmp_path):
    """边界钉子：120 s 阈值与 drain 严格「大于」判据不许动。"""
    from core.deferred_signal_queue import DeferredSignalQueue, DEFAULT_MAX_AGE_S
    assert DEFAULT_MAX_AGE_S == 120.0
    tree = _tree("core/deferred_signal_queue.py")
    expire = _func(tree, "_expire_stale_locked")
    strict = [n for n in ast.walk(expire) if isinstance(n, ast.Compare)
              and isinstance(n.left, ast.Name) and n.left.id == "age"
              and len(n.ops) == 1 and isinstance(n.ops[0], ast.Gt)
              and len(n.comparators) == 1 and isinstance(n.comparators[0], ast.Attribute)
              and n.comparators[0].attr == "_max_age_s"]
    assert strict, "陈旧判据必须保持严格 age > self._max_age_s"
    drain = _func(tree, "due")
    assert any(len(call.args) >= 2 and isinstance(call.args[1], ast.Constant)
               and call.args[1].value is None for call in _calls(drain, "_expire_stale_locked")), \
        "due 必须复用同一判据并以 limit=None 清理全部陈旧项"

    q = DeferredSignalQueue(path=tmp_path / "queue.jsonl", audit=_NullAudit())
    base = 1_700_000_000.0
    boundary = q.push({"signal_id": "boundary", "symbol": "X-USDT-SWAP",
                       "side": "buy", "strategy": "test"}, verdict="no_window", now=base)
    stale = q.push({"signal_id": "stale", "symbol": "X-USDT-SWAP",
                    "side": "buy", "strategy": "test"}, verdict="no_window", now=base - 0.1)
    due = q.due(limit=10, now=base + DEFAULT_MAX_AGE_S)
    assert [entry["entry_id"] for entry in due] == [boundary]
    assert q._index[stale]["state"] == "expired"