"""止血项2 回归：三个确定性 bug。

1. 超时消歧：get_order 支持 clOrdId 入参（历史 bug：本地 trade_records.id 与 clOrdId
   不同源，比对恒为假 → 消歧从未生效；修复后超时直接查交易所真实状态）。
2. loguru 不插值 printf 风格（%s/%.4f 会原样输出）→ 全量日志调用必须 {} 风格。
3. AGI lineage 的 alerts 计数必须读 report["diagnosis"]["alerts"]（原读顶层 report["alerts"]
   恒为 0，200 条溯源记录 alerts 全空）。
"""
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.okx_client import OKXClient
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


# ── bug①：get_order 的 clOrdId 消歧 ─────────────────────────────

def _client_with_request():
    client = object.__new__(OKXClient)
    calls = []

    def _request(method, path, *args, **kwargs):
        calls.append(path)
        return {"code": "0", "data": [{"state": "filled", "ordId": "ex-1"}]}

    client._make_request = _request
    return client, calls


def test_get_order_default_uses_ord_id():
    client, calls = _client_with_request()
    result = client.get_order("SUI-USDT-SWAP", "12345")
    assert result["state"] == "filled"
    assert "ordId=12345" in calls[0]
    assert "clOrdId" not in calls[0]


def test_get_order_supports_clordid():
    """超时消歧场景：只有 clOrdId 时必须走 clOrdId 查询参数。"""
    client, calls = _client_with_request()
    result = client.get_order("SUI-USDT-SWAP", "", "gridSUIabc123")
    assert result["state"] == "filled"
    assert "clOrdId=gridSUIabc123" in calls[0]
    assert "ordId=" not in calls[0]


# ── bug②：loguru printf 风格禁令 ────────────────────────────────

_PLACEHOLDER_RE = re.compile(r"%\.?\d*[sfd]")
_LOG_METHODS = {"info", "warning", "error", "debug", "critical"}

# 生产目录（与 scripts/complexity_freeze.py 口径一致）
_PROD_DIRS = [
    "analysis", "app", "backtest", "configs", "core", "data", "decision", "eval",
    "execution", "kernel", "live", "market_data", "monitoring", "review", "risk",
    "sandbox", "services", "strategies", "utils",
]


def test_no_printf_style_in_loguru_calls():
    """loguru 用 {} 插值：%s/%.4f 会原样打印占位符（日志失真），生产代码零容忍。

    AST 判定：logger.info/warning/... 的首个位置参数为含 printf 占位的字符串常量
    （隐式多行拼接在 AST 中已合并为单 Constant；f-string 是 JoinedStr 不误报）。
    """
    import ast

    root = Path(__file__).resolve().parents[2]
    offenders = []
    for dirname in _PROD_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _LOG_METHODS
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "logger"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and _PLACEHOLDER_RE.search(node.args[0].value)
                ):
                    offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert offenders == [], f"printf-style loguru calls: {offenders}"


# ── bug③：lineage alerts 字段路径 ───────────────────────────────

def test_lineage_alerts_count_reads_diagnosis_path(tmp_path):
    """report 的 alerts 实际挂在 diagnosis 下；顶层 alerts 缺失时不得再恒为 0。"""
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {"decision_lineage": {
        "enabled": True, "max_entries": 10, "path": str(tmp_path / "lineage.json"),
    }}})
    report = {
        "decision_id": "agi-dec-2", "cycle": 2, "timestamp": "t", "status": "ok",
        "decision": {"rationale": []},
        "reflection": {"health_grade": "A"},
        "perception": {},
        "actions": [],
        "diagnosis": {"alerts": [{"type": "a"}, {"type": "b"}]},
    }
    orch._append_decision_lineage(report)
    assert orch._decision_lineage[-1]["summary"]["alerts"] == 2
