#!/usr/bin/env python
"""规则引擎风控门活性检查（#143 B，只读观测）。

背景：决策侧 `RuleBasedEngine` 的 REJECT 规则在 `services.signal_processor._run_rule_gate`
里被 fail-open 守卫保护——规则条件引用的字段只要有一个缺失（None），该 REJECT 就被丢弃：

    services/signal_processor.py:589
    logger.debug(f"Rule {rule.rule_id} skipped (field missing, fail-open)")

这个守卫本身是对的（否则 `margin_after<50` 会因 None→0 把 `0<50` 误判为真、拒掉所有信号）。
但它的副作用是：条件字段从未被注入的 REJECT 规则会**永久失效**，分两种形态：

  类型 A（确认失效，可观测）：None→0 使条件为**真** ⇒ 规则匹配 ⇒ 被 fail-open 跳过，
         日志有 `skipped (field missing, fail-open)` 行（如 risk_min_margin 的 margin_after）。
  类型 B（疑似静默失效，零日志）：None→0 使条件为**假** ⇒ 规则根本不匹配，
         既无 REJECT 也无跳过行，完全不可观测（如 risk_daily_loss_limit 的 daily_loss_pct）。

本工具（只读）做三件事：
  1. 运行时聚合：扫描日志里 `skipped (field missing, fail-open)` 行，按 rule_id 聚合计数
     与时间范围 —— 「规则被 fail-open 跳过」的权威证据。
  2. 静态归因：对每条 REJECT 规则列出其条件字段，并标出哪些字段不在 `_run_rule_gate`
     的显式注入集合里（这些字段只能来自 signal_dict 透传；若上游从未写入即「从未注入」）。
  3. 活性判定：确认失效（跳过行）或疑似静默失效（字段未注入且无跳过）都记为问题。

退出码：0 = 无确认/疑似失效；2 = 检测到规则门活性问题（需人工查上游是否注入该字段）。
       本工具**不改任何拒绝语义**，不写日志、不碰 data/、不碰交易所。

用法：
  .\\.venv\\Scripts\\python.exe scripts/ops/rule_gate_liveness.py [--log LOG_PATH]
默认日志：logs/trading_YYYY-MM-DD.log（今天）。
"""
import argparse
import ast
import re
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterator, List, Set, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from decision.rule_based_engine import RuleActionType, RuleBasedEngine  # noqa: E402

# 日志行形如：
# 2026-11-18 00:00:26.597 | DEBUG    | - | services.signal_processor:_run_rule_gate:589 - Rule risk_min_margin skipped (field missing, fail-open)
_SKIP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}).*"
    r"Rule (\S+) skipped \(field missing, fail-open\)"
)


def _iter_log_lines(log_path: Path) -> Iterator[str]:
    """#238: 日志轮转后 .log 被压成 .log.zip，窗谓词必须同时读明文与 zip，否则跨轮转窗口静默漏读整段。"""
    if log_path.suffix == ".zip":
        with zipfile.ZipFile(log_path) as zf:
            for name in zf.namelist():
                with zf.open(name) as fh:
                    for raw in fh:
                        yield raw.decode("utf-8", errors="replace")
    else:
        with log_path.open(encoding="utf-8", errors="replace") as fh:
            yield from fh


def collect_condition_fields(condition: Any) -> Set[str]:
    """递归收集规则条件里引用的全部字段名（与 SignalProcessor._collect_condition_fields 同口径）。"""
    fields: Set[str] = set()
    if not isinstance(condition, dict):
        return fields
    if "field" in condition:
        fields.add(condition["field"])
    for key in ("and", "or", "not"):
        node = condition.get(key)
        if isinstance(node, list):
            for sub in node:
                fields |= collect_condition_fields(sub)
        elif isinstance(node, dict):
            fields |= collect_condition_fields(node)
    return fields


def gate_injected_fields() -> Set[str]:
    """从源码提取 `_run_rule_gate` 里显式注入进 `enriched` 的字段集合（自维护，防漂移）。"""
    path = _REPO_ROOT / "services" / "signal_processor.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fields: Set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "_run_rule_gate"):
            continue
        for sub in ast.walk(node):
            # enriched["x"] = ...
            if isinstance(sub, ast.Assign):
                for tgt in sub.targets:
                    if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name) \
                            and tgt.value.id == "enriched" \
                            and isinstance(tgt.slice, ast.Constant) \
                            and isinstance(tgt.slice.value, str):
                        fields.add(tgt.slice.value)
            # enriched.setdefault("x", ...)
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) \
                    and sub.func.attr == "setdefault" \
                    and isinstance(sub.func.value, ast.Name) \
                    and sub.func.value.id == "enriched" and sub.args:
                a0 = sub.args[0]
                if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                    fields.add(a0.value)
    return fields


def parse_skip_lines(log_text: str) -> Dict[str, Dict[str, Any]]:
    """聚合日志里「Rule X skipped (field missing, fail-open)」行。

    返回 {rule_id: {"count": int, "first": ts, "last": ts}}。
    """
    agg: Dict[str, Dict[str, Any]] = {}
    for line in log_text.splitlines():
        m = _SKIP_RE.search(line)
        if not m:
            continue
        ts, rule_id = m.group(1), m.group(2)
        entry = agg.setdefault(rule_id, {"count": 0, "first": ts, "last": ts})
        entry["count"] += 1
        entry["last"] = ts
    return agg


def reject_rule_fields(engine: RuleBasedEngine) -> List[Tuple[str, Set[str]]]:
    """返回 [(rule_id, condition_fields)]，仅 REJECT 规则（生产仅加载默认模板）。"""
    return [
        (r.rule_id, collect_condition_fields(r.condition))
        for r in engine.load_default_templates()
        if r.action == RuleActionType.REJECT
    ]


def assess(
    rules: List[Tuple[str, Set[str]]],
    injected: Set[str],
    skips: Dict[str, Dict[str, Any]],
) -> Tuple[int, List[str]]:
    """活性判定。返回 (exit_code, 问题行列表)。

    确认失效 = 有跳过行；疑似静默失效 = 字段不在注入集合且无跳过行。
    """
    problems: List[str] = []
    for rule_id, fields in sorted(rules):
        skip = skips.get(rule_id)
        if skip:
            problems.append(
                f"[确认失效] {rule_id} 被 fail-open 跳过 {skip['count']} 次 "
                f"({skip['first']} → {skip['last']})，条件字段={sorted(fields)}")
            continue
        missing = fields - injected
        if missing:
            problems.append(
                f"[疑似静默失效] {rule_id} 条件字段 {sorted(missing)} 不在 "
                f"_run_rule_gate 注入集合（可能来自 signal_dict 透传，需确认上游是否写入）")
    return (2 if problems else 0), problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="规则引擎风控门活性检查（只读）")
    parser.add_argument("--log", default=None, help="日志路径；默认今天 logs/trading_YYYY-MM-DD.log")
    args = parser.parse_args(argv)

    log_dir = _REPO_ROOT / "logs"
    today_str = date.today().isoformat()
    if args.log:
        log_path = Path(args.log)
    else:
        # #238: 优先明文，若已被轮转压成 zip 则读 zip
        plain = log_dir / f"trading_{today_str}.log"
        zipped = log_dir / f"trading_{today_str}.log.zip"
        log_path = zipped if zipped.exists() else plain
    
    if not log_path.exists():
        print(f"日志不存在: {log_path}（可用 --log 指定）")
        return 2

    engine = RuleBasedEngine()
    rules = reject_rule_fields(engine)
    injected = gate_injected_fields()
    skips = parse_skip_lines("\n".join(_iter_log_lines(log_path)))

    print(f"日志: {log_path}")
    print(f"REJECT 规则数: {len(rules)}；_run_rule_gate 显式注入字段: {sorted(injected)}")
    print(f"运行时跳过聚合: {len(skips)} 条规则被跳过")
    for rule_id, agg in sorted(skips.items()):
        print(f"  - {rule_id}: {agg['count']} 次 ({agg['first']} → {agg['last']})")

    exit_code, problems = assess(rules, injected, skips)
    if problems:
        print("\n活性问题:")
        for line in problems:
            print(f"  {line}")
        print("\n结论: 规则风控门存在失效项（见上）。fail-open 守卫正确，勿当缺陷移除；"
              "修复 = 给对应字段注入真实值（须先只读试算命中率，见 #143 方案 A）。")
    else:
        print("\n结论: 无确认/疑似失效。所有 REJECT 规则的条件字段均已注入且未被跳过。")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
