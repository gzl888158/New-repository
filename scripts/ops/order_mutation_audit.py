"""#76 重启前预检：按 REST 动单出口**反查**所有下单/撤单/改单调用方。

为什么必须反查而不是正查：2026-11-16 13:49 那次重启前按「包名正查」枚举了
`okx_client` 断连撤单 + 启动同步两条路径，仍漏掉 `execution/stale_order_manager.py`
——它在 `order_executor` 包外、自带 30s 循环、无 `enabled` 开关、无归属判定，起栈 5 秒
就撤掉了用户的手动挂单（P0 #84）。教训：**任何按目录名的审计都必然漏**。

口径：
  1. 出口本体 = `core/okx_client.py` 里以 POST 打 `/api/v5/trade/*` 写接口的函数
     （direct），以及调用它们的复合函数（composite，如 `cancel_all_orders`）；
  2. 在全部生产包 + 根入口 + `scripts/`（操作员工具，单列 scope）里反查这些名字的调用点；
  3. 接收者判定：`*client*` 或 `self`（宿主是客户端族）→ REST 出口；同名本地方法 → shadow
     单列；其余 → `unresolved`，**fail-closed 报出而不静默丢弃**；
  4. 每个调用点必须落在基线里并带结论（own-scoped / engine-issued / operator-ack /
     unguarded），新增未登记或基线过期即退出码 1。

用法：
  python scripts/ops/order_mutation_audit.py            # 打印清单
  python scripts/ops/order_mutation_audit.py --check    # 重启前门禁：与基线比对
  python scripts/ops/order_mutation_audit.py --record   # 人工确认结论后刷新基线
"""
import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

REPO = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("order_mutation_baseline.json")
CLIENT_FILE = "core/okx_client.py"
BASELINE_VERSION = 1
READ_ONLY_HINTS = ("/api/v5/trade/orders-pending", "/api/v5/trade/orders-history",
                   "/api/v5/trade/orders-algo-pending", "/api/v5/trade/orders-algo-history")
VERDICTS = ("own-scoped", "engine-issued", "operator-ack", "not-rest", "unguarded")

# 与 scripts/complexity_freeze.py 的生产口径一致；dashboard 不进 LOC 基线但是活代码，
# 且看板的「一键撤单」直接打 cancel_all_orders——按目录名收窄审计正是 #76 的事故成因。
PRODUCTION_DIRS = [
    "analysis", "app", "backtest", "configs", "core", "dashboard", "data", "decision", "eval",
    "execution", "kernel", "live", "market_data", "monitoring", "orchestration",
    "review", "risk", "sandbox", "services", "strategies", "utils",
]
OPERATOR_DIRS = ["scripts"]
CLIENT_RECV_TOKENS = ("client", "okx")

# 动单对象的**来源**决定风险：ordId 只来自本地登记（引擎自己下的单）时，
# 归属天然成立；一旦来自交易所枚举（挂单列表/历史），就可能撞上用户手动单。
# 令牌一律不带括号：`run_in_executor(None, client.get_orders)` 这种引用式取单
# 曾被带括号的令牌漏成 local-registry（#93 就是这么藏住的）。
EXCHANGE_SOURCE_TOKENS = ("get_orders", "get_open_orders", "fetch_open_orders",
                          "orders-pending", "fetch_pending_orders", "get_pending_orders",
                          "list_open_orders", "get_order_history", "orders-history",
                          "get_algo_orders", "orders-algo-pending",
                          # #190: 减仓/全平不枚举挂单，它枚举**持仓**。缺这组令牌时
                          # `_action_reduce_positions` 这类"取交易所全量持仓再市价平"的站点
                          # 被判成 local-registry，机算结论直接给出 engine-issued——
                          # #96/#98/#115/#166/#190 全是这一类，门禁却一直是绿的。
                          "get_positions", "/account/positions")
# 注意口径：origin 是"函数体内出现过该令牌"，不是"被动的对象来自哪"。收紧后实测 5 处
# 误标（如 `_track_active_orders` 只读持仓簿核验成交，撤的单来自 `_active_orders`）——
# 多报比漏报安全，但结论 note 必须自己写清对象来源（#195 逐条复核）。
GUARD_TOKENS = ("ForeignOrderScope", "own_only", "is_own_order", "order_ownership",
                "ForeignAlgoScope", "own_algos", "algo_order_scope", "is_own_algo_id", "only_own",
                # #190: 手动开单豁免判据也是归属边界，之前只认"自有单前缀"那一族。
                "is_unowned_risk_order", "is_protected_symbol")
# 这两个出口自己在 okx_client 内部枚举交易所挂单再逐个撤，归属边界必须长在它们身上
SINKS_REQUIRING_GUARD = ("cancel_all_orders", "_cancel_all_orders_after_disconnect")


def _py_files(dirs: List[str]) -> List[Path]:
    out: List[Path] = []
    for name in dirs:
        base = REPO / name
        if base.is_dir():
            out += [p for p in sorted(base.rglob("*.py"))
                    if "__pycache__" not in p.parts and "archive" not in p.parts]
    return out


def _src(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def find_sinks() -> Tuple[Set[str], Dict[str, str]]:
    """出口本体：直接 POST 交易写接口的函数 + 调用它们的复合函数。"""
    src = _src(REPO / CLIENT_FILE)
    if src is None:
        raise SystemExit(f"找不到 {CLIENT_FILE}")
    tree = ast.parse(src)
    direct: Set[str] = set()
    callees: Dict[str, Set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = ast.get_source_segment(src, node) or ""
        if '"POST"' in body and "/api/v5/trade/" in body and not any(h in body for h in READ_ONLY_HINTS):
            direct.add(node.name)
        callees[node.name] = {c.func.attr for c in ast.walk(node)
                             if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}
    composite = {n for n, cs in callees.items() if n not in direct and cs & direct}
    return direct | composite, {**{n: "direct" for n in direct},
                                **{n: "composite" for n in composite}}


def _recv(val: ast.expr) -> str:
    if isinstance(val, ast.Name):
        return val.id.lower()
    if isinstance(val, ast.Attribute):
        return (val.attr or "").lower()
    if isinstance(val, ast.Call) and isinstance(val.func, ast.Attribute):
        return (val.func.attr or "").lower()
    return ""


def _owner_of(node: ast.AST, parents: Dict) -> Tuple[str, str, Optional[ast.AST]]:
    cls, fn, fn_node = "", "", None
    cur = node
    while cur is not None:
        if isinstance(cur, ast.ClassDef) and not cls:
            cls = cur.name
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)) and not fn:
            fn, fn_node = cur.name, cur
        cur = parents.get(cur)
    return cls or "<module>", fn or "<top-level>", fn_node


def scan(sinks: Set[str], kinds: Dict[str, str]) -> Tuple[List[Dict], List[Dict]]:
    """反查调用点：既抓 `x.place_order(...)` 直接调用，也抓
    `asyncio.to_thread(self.okx_client.place_order, ...)` 这类**函数引用**传参——
    执行器与 stale_order_manager 全部走后者，只认 Call 会重演 #76 的漏检。"""
    found: Dict[str, Dict] = {}
    shadows: List[Dict] = []
    scopes = [("production", _py_files(PRODUCTION_DIRS) + [p for p in sorted(REPO.glob("*.py"))
                                                           if not p.name.startswith("_")]),
              ("operator", _py_files(OPERATOR_DIRS))]
    for scope, files in scopes:
        for path in files:
            rel = path.relative_to(REPO).as_posix()
            if rel == CLIENT_FILE:
                continue
            src = _src(path)
            if src is None:
                continue
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
            local_defs = {c.name: {f.name for f in c.body
                                   if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
                          for c in ast.walk(tree) if isinstance(c, ast.ClassDef)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute) or node.attr not in sinks:
                    continue
                name = node.attr
                parent = parents.get(node)
                via = "call" if isinstance(parent, ast.Call) and parent.func is node else "reference"
                cls, fn, fn_node = _owner_of(node, parents)
                recv = _recv(node.value)
                if recv == "self" and name in local_defs.get(cls, set()) and "Client" not in cls:
                    shadows.append({"file": rel, "line": node.lineno, "sink": name,
                                    "owner": f"{cls}.{fn}", "via": via})
                    continue
                if any(tok in recv for tok in CLIENT_RECV_TOKENS):
                    resolve = "client-attr"
                elif recv == "self" and ("client" in cls.lower() or "okx" in cls.lower()):
                    resolve = "self-client"
                elif recv == "self":
                    resolve = "self-nonclient"
                else:
                    resolve = "unresolved"
                seg = (ast.get_source_segment(src, fn_node) or "") if fn_node else ""
                origin = "exchange-enumerated" if any(t in seg for t in EXCHANGE_SOURCE_TOKENS) \
                    else "local-registry"
                guard_fn = any(t in seg for t in GUARD_TOKENS)
                guard_file = any(t in src for t in GUARD_TOKENS)
                key = f"{rel}::{cls}.{fn}::{name}"
                hit = found.setdefault(key, {"id": key, "file": rel, "line": node.lineno,
                                             "sink": name, "sink_kind": kinds.get(name, "direct"),
                                             "receiver": recv, "resolve": resolve,
                                             "via": via, "scope": scope, "count": 0,
                                             "origin": origin, "guard": "fn" if guard_fn
                                             else ("file" if guard_file else "none")})
                hit["count"] += 1
                if hit["resolve"] == "unresolved" and resolve != "unresolved":
                    hit["resolve"] = resolve
    return sorted(found.values(), key=lambda s: s["id"]), shadows


def suggest_verdict(site: Dict) -> str:
    """机算建议，最终结论由人工在基线里确认（note 写理由）。"""
    if site["scope"] == "operator":
        return "operator-ack"
    if site["guard"] != "none":
        return "own-scoped"
    if site["origin"] == "exchange-enumerated":
        return "unguarded"
    return "engine-issued"


def client_internal_guards(sinks: Set[str]) -> Dict[str, bool]:
    """出口本体自身的归属边界（`_cancel_all_orders_after_disconnect` 这类在
    okx_client 内部枚举交易所挂单的路径，外部反查看不到，必须单独报）。"""
    src = _src(REPO / CLIENT_FILE) or ""
    tree = ast.parse(src)
    out: Dict[str, bool] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in sinks:
            seg = ast.get_source_segment(src, node) or ""
            out[node.name] = out.get(node.name, False) or any(t in seg for t in GUARD_TOKENS)
    return out


def load_baseline() -> Dict:
    if not BASELINE.exists():
        return {"version": BASELINE_VERSION, "sites": []}
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="按 REST 动单出口反查调用方（#76）")
    ap.add_argument("--check", action="store_true", help="与基线比对，新增未登记即失败")
    ap.add_argument("--record", action="store_true", help="把当前扫描写成基线（结论需人工填）")
    args = ap.parse_args()

    sinks, kinds = find_sinks()
    sites, shadows = scan(sinks, kinds)
    registered = {v["id"]: v for v in load_baseline().get("sites", [])}

    if args.record:
        payload = {"version": BASELINE_VERSION, "sinks": sorted(sinks),
                   "sites": [{"id": s["id"], "file": s["file"], "sink": s["sink"],
                              "sink_kind": s["sink_kind"], "resolve": s["resolve"],
                              "via": s["via"], "count": s["count"], "origin": s["origin"],
                              "guard": s["guard"], "scope": s["scope"], "line": s["line"],
                              "verdict": registered.get(s["id"], {}).get(
                                  "verdict", suggest_verdict(s)),
                              "note": registered.get(s["id"], {}).get("note", "")}
                             for s in sites]}
        BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[order-mutation-audit] 已记录 {len(sites)} 个调用点 -> {BASELINE.name}"
              f"（verdict 为机算建议，须逐条确认 note）")
        return 0

    internal = client_internal_guards(sinks)
    need_guard = [n for n in SINKS_REQUIRING_GUARD if not internal.get(n, False)]
    print(f"[order-mutation-audit] 出口本体 {len(sinks)}: {', '.join(sorted(sinks))}")
    for s in sites:
        v = registered.get(s["id"], {})
        print(f"  {s['file']}:{s['line']} {s['sink']}({s['sink_kind']}/{s['via']}×{s['count']})"
              f" origin={s['origin']} guard={s['guard']} [{v.get('verdict', 'UNREGISTERED')}]"
              f" {s['scope']}")
    if shadows:
        print(f"  本地同名方法遮蔽（已排除，须人工确认）{len(shadows)} 处:")
        for sh in shadows:
            print(f"    {sh['file']}:{sh['line']} {sh['sink']} in {sh['owner']} ({sh['via']})")
    pending = [s for s in sites
               if registered.get(s["id"], {}).get("verdict", "unguarded") == "unguarded"]
    print(f"  结论分布: 有结论 {len(sites) - len(pending)} / 待处置(unguarded) {len(pending)}")

    if not args.check:
        return 0
    cur, base = {s["id"] for s in sites}, set(registered)
    for i in sorted(cur - base):
        print(f"  [FAIL] 新增动单出口未登记: {i}")
    for i in sorted(base - cur):
        print(f"  [FAIL] 基线出口已消失（清单过期）: {i}")
    if cur - base or base - cur:
        print("[order-mutation-audit] FAIL 复核后填写 verdict/note 再 --record")
        return 1
    bad_verdicts = [s["id"] for s in sites
                    if registered[s["id"]]["verdict"] not in VERDICTS]
    for i in bad_verdicts:
        print(f"  [FAIL] 结论取值非法: {i}")
    if need_guard:
        print(f"[order-mutation-audit] FAIL 交易所枚举型出口缺归属边界: {', '.join(need_guard)}")
        return 2
    if pending:
        print(f"[order-mutation-audit] FAIL {len(pending)} 个出口仍是 unguarded："
              f"无归属边界，重启后可能动到用户手动单")
        for s in pending:
            print(f"    {s['id']}")
        return 2
    if bad_verdicts:
        return 1
    print(f"[order-mutation-audit] PASS {len(sites)} 个调用点全部登记且有结论")
    return 0


if __name__ == "__main__":
    sys.exit(main())
