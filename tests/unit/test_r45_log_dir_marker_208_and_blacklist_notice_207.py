"""第45轮：#208 日志 sink 目录覆盖只认测试会话 + #207 黑名单强平的豁免留痕排在命中判定之后。

#208 的实盘证据（2026-11-20 第44轮自查自曝）：我给回归会话导出 `OKQUANT_LOG_DIR` 做隔离
（`tests/conftest.py` 其实早就自己设了，这次导出是多余的），而 `start.py` 继承调用方环境
⇒ 实栈 watchdog 55108 / 引擎 15508 / 看板 55236 三个进程的 sink 全指向
`%TEMP%\\qoder_r44_logs`，权威取证文件 `data/logs/system_2026-11-20.log` 停在 16:48:14。
"实盘进程不读本变量"这句注释（#196）从来没被代码保证过——本轮把它变成判据：
覆盖只对显式声明了 `OKQUANT_TEST_SESSION=1` 的进程生效，其余一律 `data/logs`。

#207 的实盘证据：`data/logs` 里 ETH-USDT-SWAP 的「黑名单强制平仓 已跳过」CRITICAL 一天内
出现 10 次，而 `data/intelligent_agent_state.json` 的黑名单只有
UNI|grid、AVAX|grid、IOST、MINA——ETH 根本没被拉黑。原因是
`_close_blacklisted_positions` 把归属门禁写在命中判定之前，任何在豁免表里的持仓
（哪怕与黑名单无关）都会先留一条 CRITICAL。假 CRITICAL 会进告警面（#149 家族），
也会让操作者把「强平跳过」读成真实处置意图——本轮把它挪到命中判定之后，语义不变：
真正「既被拉黑又被豁免」的仓位照旧留痕、照旧跳过。
"""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from loguru import logger

import kernel.manual_override_scope as mos
import kernel.unified_layer as ul

REPO_DATA_LOGS = os.path.normpath(os.path.abspath(os.path.join("data", "logs")))
SINK_NAME = "system_{time:YYYY-MM-DD}.log"


# ── 取证辅助 ─────────────────────────────────────────────

@pytest.fixture
def logs():
    """真实 loguru sink 抓行——不要用 patch.object(logger) ：#191 的教训是伪造的
    断言只能证明测试自己，证明不了生产路径真打了这行。"""
    lines = []

    def _sink(message):
        lines.append(message.record["level"].name + " | " + message.record["message"])

    sink_id = logger.add(_sink, level="DEBUG", enqueue=False)
    try:
        yield lines
    finally:
        logger.remove(sink_id)


def _capture_sink_paths(monkeypatch, *, log_dir=None, marker=None):
    """按给定环境调用一次 sink 注册，返回实际落盘目录列表。"""
    added = []
    monkeypatch.setattr(
        ul.logger, "add",
        lambda sink, **kw: added.append(sink) if isinstance(sink, str) else None,
    )
    monkeypatch.setattr(ul.StructuredLogger, "_registered_sinks", set())
    monkeypatch.delenv("OKQUANT_LOG_DIR", raising=False)
    monkeypatch.delenv("OKQUANT_TEST_SESSION", raising=False)
    if log_dir is not None:
        monkeypatch.setenv("OKQUANT_LOG_DIR", str(log_dir))
    if marker is not None:
        monkeypatch.setenv("OKQUANT_TEST_SESSION", str(marker))
    ul.StructuredLogger._register_file_sink()
    return [os.path.normpath(os.path.dirname(os.path.abspath(p))) for p in added]


# ═══════════════════════════════════════════════════════════════
# A. #208：非测试会话不得改写实盘日志目录
#    改前必红（HEAD 63e09cf）：A1 / A3 / A4 / A6 + B1
#    改前即绿（反向对照，证明判据没顺手放宽）：A2 / A5 / B2 / B3
# ═══════════════════════════════════════════════════════════════

def test_a1_inherited_log_dir_without_marker_is_ignored(tmp_path, monkeypatch):
    """改前红：只设 OKQUANT_LOG_DIR、没声明测试会话 ⇒ HEAD 会把实盘 sink 搬走。"""
    dirs = _capture_sink_paths(monkeypatch, log_dir=tmp_path / "temp_logs")
    assert dirs == [REPO_DATA_LOGS], (
        "#208 泄漏：非测试会话的环境变量改写了引擎日志目录 "
        f"sink={dirs[0]}（应为 {REPO_DATA_LOGS}）"
    )


def test_a2_test_session_marker_enables_override(tmp_path, monkeypatch):
    """改前即绿：显式测试会话仍然隔离（#196 的能力不能被本轮判据一并砍掉）。"""
    dirs = _capture_sink_paths(monkeypatch, log_dir=tmp_path / "temp_logs", marker=1)
    assert dirs == [os.path.normpath(os.path.abspath(str(tmp_path / "temp_logs")))]


def test_a3_conftest_declares_test_session():
    """改前红：conftest 只设目录不设标记 ⇒ 本轮判据要求测试会话显式自证。"""
    assert os.environ.get("OKQUANT_TEST_SESSION") == "1", (
        "tests/conftest.py 未声明 OKQUANT_TEST_SESSION，#196 的隔离在新判据下会失效"
    )


def test_a4_leaked_env_is_loudly_noticed(tmp_path, monkeypatch, logs):
    """改前红：忽略泄漏变量必须留痕，否则运维只会看到日志凭空消失。

    #209 追加：本用例原来直接调用未打桩的 `_register_file_sink()`，于是 pytest 进程真的打开了
    `data/logs/system_*.log`——留痕判据没错，代价是把 2537 行测试签名写进了实盘取证面。
    现在和 A1/A2/A5 一样只桩化 sink 的打开动作：落盘目录由记录器证明，`#208` 那一条仍由
    真实 loguru sink（`logs` fixture）捕获，判据一字未松。
    """
    dirs = _capture_sink_paths(monkeypatch, log_dir=tmp_path / "temp_logs")
    assert dirs == [REPO_DATA_LOGS], f"泄漏变量被采纳了：sink={dirs}"
    assert any("#208" in l and "OKQUANT_LOG_DIR" in l for l in logs), (
        f"忽略泄漏变量时无任何告警行: {logs[-5:]}"
    )


def test_a5_default_engine_path_unchanged(monkeypatch):
    """改前即绿（反向对照）：无环境变量时目录仍是 data/logs，本轮不动引擎日志位置。"""
    assert _capture_sink_paths(monkeypatch) == [REPO_DATA_LOGS]


def test_a6_effective_log_dir_reports_the_real_target(tmp_path, monkeypatch):
    """改前红：start.py 的启动指纹要读同一个判据，HEAD 上没有这个解析入口。"""
    monkeypatch.delenv("OKQUANT_TEST_SESSION", raising=False)
    monkeypatch.setenv("OKQUANT_LOG_DIR", str(tmp_path / "temp_logs"))
    assert ul.StructuredLogger.effective_log_dir() == ul.StructuredLogger._default_log_dir


# ═══════════════════════════════════════════════════════════════
# B. #207：黑名单强平的豁免留痕只在真正命中黑名单时产生
#    改前必红（HEAD 实测）：B1
#    改前即绿（反向对照，证明跳过语义一字未动）：B2 / B3
# ═══════════════════════════════════════════════════════════════

BLACKLISTED = "AVAX-USDT-SWAP"
EXEMPT_ONLY = "ETH-USDT-SWAP"


def _pos(symbol, mark=25.0):
    return SimpleNamespace(symbol=symbol, side="long", quantity=1.0, avg_cost=mark,
                           mark_price=mark, margin=25.0, leverage=20, unrealized_pnl=0.0)


def _host(agent_symbols, positions, executor):
    from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin

    host = object.__new__(RiskGateSyncMixin)
    host.intelligent_agent = MagicMock()
    host.intelligent_agent.get_blacklist.return_value = {s: {"reason": "P2连亏"} for s in agent_symbols}
    host.intelligent_agent.get_global_blacklisted_symbols.return_value = set(agent_symbols)
    host.intelligent_agent.get_blacklisted_strategy_pairs.return_value = set()
    host.okx_client = MagicMock()
    host.okx_client.get_positions = Mock(return_value=[{"instId": p.symbol} for p in positions])
    host.okx_client._parse_position.side_effect = lambda raw: next(
        p for p in positions if p.symbol == raw["instId"])
    host.okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q)
    host.order_executor = executor
    host._blacklist_close_ts = {}
    host._blacklist_close_cooldown = 60
    return host


@pytest.fixture(autouse=True)
def _clean_registry():
    mos.set_protected_symbols(set())
    mos._notice_ts.clear()
    yield
    mos.set_protected_symbols(set())
    mos._notice_ts.clear()


def _notices(lines):
    return [l for l in lines if "黑名单强制平仓" in l and "已跳过" in l]


def test_b1_exempt_but_unblacklisted_symbol_emits_no_critical(logs):
    """改前红：ETH 既没被拉黑、也不会被平，却照样留下一条「强平已跳过」CRITICAL。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    host = _host([BLACKLISTED], [_pos(EXEMPT_ONLY)], executor)
    mos.set_protected_symbols({EXEMPT_ONLY})

    asyncio.run(host._close_blacklisted_positions())

    executor.handle_signal.assert_not_awaited()
    assert _notices(logs) == [], (
        f"#207 假 CRITICAL：与黑名单无关的豁免仓被记成「强平已跳过」 {_notices(logs)}"
    )


def test_b2_exempt_and_blacklisted_still_skips_and_notices(logs):
    """改前即绿：真命中黑名单的豁免仓——跳过 + 留痕，一个字都不能松。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    host = _host([EXEMPT_ONLY], [_pos(EXEMPT_ONLY)], executor)
    mos.set_protected_symbols({EXEMPT_ONLY})

    asyncio.run(host._close_blacklisted_positions())

    executor.handle_signal.assert_not_awaited()
    assert len(_notices(logs)) == 1, f"命中黑名单的豁免仓必须留一条跳过痕: {_notices(logs)}"


def test_b3_blacklisted_and_not_exempt_still_closes(logs):
    """改前即绿：没豁免就照旧平仓——本轮只是挪判定顺序，不得改变处置集合。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    host = _host([EXEMPT_ONLY], [_pos(EXEMPT_ONLY)], executor)

    asyncio.run(host._close_blacklisted_positions())

    symbols = [c.args[0]["symbol"] for c in executor.handle_signal.call_args_list]
    assert symbols == [EXEMPT_ONLY]
    assert _notices(logs) == []
