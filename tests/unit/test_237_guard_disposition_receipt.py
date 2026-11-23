"""#237: 豁免守卫逐条处置回执——16 处 guard exit 全部产生不限频 WARNING 回执。

#230 只收口 global_risk 一处正门（_disposition），其余 16 处豁免守卫出口只有
is_protected_symbol 的 300s 限频 CRITICAL，无逐条回执。#237 新增 guard_skip_receipt()
在每个 guard exit 的跳过分支显式调用，格式统一、不限频、WARNING 级别。
"""
import pytest
from loguru import logger


class _ListSink:
    """loguru sink 写入 list，用于测试断言。"""
    def __init__(self):
        self.messages = []

    def write(self, message):
        self.messages.append(str(message))

    def __str__(self):
        return "".join(self.messages)


@pytest.fixture
def loguru_sink():
    """临时替换 loguru 输出到 list，测试完恢复。"""
    logger.remove()
    sink = _ListSink()
    logger.add(sink, level="DEBUG", format="{level} | {message}")
    yield sink
    logger.remove()
    logger.add(lambda msg: None, level="WARNING")


# ── TestGuardSkipReceiptFunction ──────────────────────────────────────────────

class TestGuardSkipReceiptFunction:

    def test_receipt_logs_warning(self, loguru_sink):
        from kernel.manual_override_scope import guard_skip_receipt
        guard_skip_receipt("ETH-USDT-SWAP", "黑天鹅紧急全平")
        output = str(loguru_sink)
        assert "[guard-disposition]" in output
        assert "WARNING" in output

    def test_receipt_contains_symbol_and_context(self, loguru_sink):
        from kernel.manual_override_scope import guard_skip_receipt
        guard_skip_receipt("XRP-USDT-SWAP", "孤儿持仓保护性止损")
        output = str(loguru_sink)
        assert "XRP-USDT-SWAP" in output
        assert "孤儿持仓保护性止损" in output
        assert "manual_override" in output

    def test_receipt_not_throttled(self, loguru_sink):
        from kernel.manual_override_scope import guard_skip_receipt
        for _ in range(5):
            guard_skip_receipt("SOL-USDT-SWAP", "相关性超限减仓")
        output = str(loguru_sink)
        count = output.count("[guard-disposition]")
        assert count == 5, f"expected 5 receipt lines, got {count}"


# ── TestAllGuardExitsCallReceipt ──────────────────────────────────────────────

def _read_source(path: str) -> str:
    import pathlib
    return pathlib.Path(path).read_text(encoding="utf-8")


class TestAllGuardExitsCallReceipt:
    """静态分析：每个 is_protected_symbol / is_unowned_risk_order 调用点
    附近必须有 guard_skip_receipt 调用。"""

    GUARD_SITES = [
        ("core/account_manager.py", "账户总杠杆超限减仓"),
        ("core/conditional_order_manager.py", "条件单交易所侧同步认领"),
        ("core/conditional_order_manager.py", "条件单心跳补挂止损/止盈"),
        ("services/trading_recovery.py", "trading_recovery 减仓"),
        ("services/trading_recovery.py", "trading_recovery 全平"),
        ("orchestration/scheduler/_task_infra.py", "L5 紧急全平 close_all"),
        ("orchestration/scheduler/_signal_pipeline.py", "合约风险缩仓30%"),
        ("orchestration/scheduler/_risk_gate_sync.py", "黑名单强制平仓"),
        ("execution/order_executor/_signal_handling.py", "孤儿持仓止损/止盈循环"),
        ("core/position_manager.py", "回撤逐档减仓"),
        ("core/trading_session.py", "会话排空 close_session/drain"),
        ("risk/black_swan_protection.py", "黑天鹅紧急全平"),
        ("risk/correlation_risk.py", "相关性超限减仓"),
        ("risk/_adaptive_orphan_positions.py", "孤儿持仓保护性止损"),
        ("risk/_adaptive_orphan_positions.py", "孤儿持仓止损触发后兜底平仓"),
    ]

    @pytest.mark.parametrize("filepath,context", GUARD_SITES)
    def test_guard_skip_receipt_near_guard_check(self, filepath, context):
        """在每个 guard check 调用（is_protected_symbol / is_unowned_risk_order）
        附近（±8 行）必须同时出现 guard_skip_receipt 和该 context。"""
        src = _read_source(filepath)
        lines = src.split("\n")

        guard_line_idxs = []
        for i, line in enumerate(lines):
            if (("is_protected_symbol" in line or "is_unowned_risk_order" in line)
                    and "(" in line and not line.strip().startswith("#")):
                guard_line_idxs.append(i)

        found = False
        for gi in guard_line_idxs:
            window = "\n".join(lines[max(0, gi - 2):gi + 8])
            if context in window and "guard_skip_receipt" in window:
                found = True
                break

        assert found, (
            f"{filepath}: context {context!r} not found near any guard check call "
            f"(scanned {len(guard_line_idxs)} guard lines)"
        )

    def test_total_guard_exits_count(self):
        assert len(self.GUARD_SITES) == 15

    def test_all_files_import_guard_skip_receipt(self):
        files = {fp for fp, _ in self.GUARD_SITES}
        for filepath in files:
            src = _read_source(filepath)
            assert "guard_skip_receipt" in src, (
                f"{filepath} does not import guard_skip_receipt"
            )


# ── TestIsProtectedSymbolStillThrottled ───────────────────────────────────────

class TestIsProtectedSymbolStillThrottled:

    def test_throttled_critical(self, loguru_sink):
        from kernel.manual_override_scope import (
            is_protected_symbol, set_protected_symbols, _notice_ts,
        )
        set_protected_symbols(["TEST-USDT-SWAP"])
        _notice_ts.clear()
        try:
            is_protected_symbol("TEST-USDT-SWAP", "test")
            is_protected_symbol("TEST-USDT-SWAP", "test")
            output = str(loguru_sink)
            count = output.count("[manual-override-scope]")
            assert count == 1, f"expected 1 throttled CRITICAL, got {count}"
        finally:
            set_protected_symbols([])
            _notice_ts.clear()


# ── TestExecutorSubmitExitAlreadyHasReceipt ───────────────────────────────────

class TestExecutorSubmitExitAlreadyHasReceipt:

    def test_executor_has_existing_warning(self):
        src = _read_source("execution/order_executor/_executor.py")
        assert "Risk order dropped at submit exit" in src
        assert "manual_override" in src


# ── TestGuardSkipReceiptFunctionSignature ─────────────────────────────────────

class TestGuardSkipReceiptFunctionSignature:

    def test_function_exists_and_callable(self):
        from kernel.manual_override_scope import guard_skip_receipt
        assert callable(guard_skip_receipt)

    def test_function_returns_none(self, loguru_sink):
        from kernel.manual_override_scope import guard_skip_receipt
        assert guard_skip_receipt("BTC-USDT-SWAP", "test") is None
