"""第42轮：#158 配置 schema 吞键、#196 测试日志隔离、#191 残仓清尾走正门。

三组都必须"改前红"：
- #158：`system.data_dir` 能活过 `model_dump(exclude_none=True)`，实盘解析不再走 CWD 兜底；
- #196：日志 sink 目录可由 `OKQUANT_LOG_DIR` 注入，且测试会话真的注入了（否则单测写进实盘 app log）；
- #191：清尾调用的是生产里真存在的正门，带 okxqt 归属前缀，且默认关。
"""
import asyncio
import inspect
import os

import pytest

import execution.order_executor._close_qty_guard as guard
import kernel.unified_layer as ul
from configs.settings import SystemConfig, load_config
from execution.order_executor import OrderExecutor
from loguru import logger
from utils.helpers import resolve_data_dir

_SINK_PATTERN = "system_{time:YYYY-MM-DD}.log"


def _capture_warnings(fn):
    """跑 fn，顺带收集期间写出的 WARNING 文本。"""
    seen = []
    handler_id = logger.add(
        lambda message: seen.append(message.record["message"]), level="WARNING"
    )
    try:
        result = fn()
    finally:
        logger.remove(handler_id)
    return result, seen


class _Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args):
        self.calls.append(args)
        return {"sCode": "0", "ordId": "sweep-1"}


def _executor(positions, sweep_enabled=True, idempotency=True, rate=0.01):
    ex = object.__new__(OrderExecutor)
    ex.config = {"execution": {"residual_sweep_enabled": sweep_enabled}}
    ex._idempotency_enabled = idempotency
    ex._pos_lookup_called = False

    def _get_positions_checked():
        ex._pos_lookup_called = True
        return positions

    ex._get_positions_checked = _get_positions_checked
    ex._contracts_to_coins_checked = lambda symbol, contracts: float(contracts) * rate
    ex._submit_order = _Recorder()
    return ex


# ═══════════════════════════════════════════════════════════════
# A. #158：schema 声明 data_dir，YAML 的值不再被静默丢弃
# ═══════════════════════════════════════════════════════════════
def test_system_config_keeps_declared_data_dir():
    dumped = SystemConfig(
        name="t", version="1", timezone="Asia/Shanghai",
        log_level="INFO", data_dir="./data",
    ).model_dump()
    assert dumped["data_dir"] == "./data"


def test_system_config_data_dir_is_optional():
    dumped = SystemConfig(
        name="t", version="1", timezone="Asia/Shanghai", log_level="INFO",
    ).model_dump(exclude_none=True)
    assert "data_dir" not in dumped


def test_live_config_keeps_system_data_dir():
    # 改前红：load_config() 出来的 system 段里根本没有 data_dir，YAML 那行注释一直在说谎。
    cfg = load_config()
    declared = cfg.get("system", {}).get("data_dir")
    assert declared, "system.data_dir 被 schema 丢弃，#147 兜底仍在生效"
    assert str(declared).replace("\\", "/").rstrip(".") in ("./data", "data")


def test_resolve_data_dir_uses_declared_value_and_stays_silent():
    resolved, warnings = _capture_warnings(
        lambda: resolve_data_dir({"system": {"data_dir": "./data"}}, component="T")
    )
    assert resolved == "./data"
    assert not [w for w in warnings if "#147" in w]


def test_resolve_data_dir_fail_loud_when_missing():
    resolved, warnings = _capture_warnings(lambda: resolve_data_dir({}, component="T"))
    assert resolved == "data"
    assert any("#147" in w for w in warnings)


@pytest.mark.xfail(
    strict=True,
    reason="#197：ExecutionConfig 未开 extra='allow'，config.yaml 的 execution 键被 model_dump 丢弃，"
           "改了 YAML 从来不生效。逐键补进 schema 后本条会 xpass 并强制摘掉标记。",
)
def test_execution_keys_declared_in_yaml_survive_schema():
    cfg = load_config()
    execution = cfg.get("execution", {})
    for key in ("maker_fee", "taker_fee", "idempotency_prefix",
                "orphan_take_profit_pct", "no_trade_volatility_threshold"):
        assert key in execution, f"execution.{key} 被 schema 静默丢弃"


# ═══════════════════════════════════════════════════════════════
# B. #196：日志 sink 目录可注入；测试会话必须隔离
# ═══════════════════════════════════════════════════════════════
def _capture_sink_paths(tmp_path, monkeypatch, env=None):
    added = []
    monkeypatch.setattr(
        ul.logger, "add",
        lambda sink, **kw: added.append(sink) if isinstance(sink, str) else None,
    )
    monkeypatch.setattr(ul.StructuredLogger, "_registered_sinks", set())
    if env is None:
        monkeypatch.delenv("OKQUANT_LOG_DIR", raising=False)
    else:
        monkeypatch.setenv("OKQUANT_LOG_DIR", str(env))
        # #208：覆盖只对显式声明的测试会话生效，本文件的用例代表测试会话自己。
        monkeypatch.setenv("OKQUANT_TEST_SESSION", "1")
    ul.StructuredLogger._register_file_sink()
    return added


def test_sink_dir_honours_env_override(tmp_path, monkeypatch):
    added = _capture_sink_paths(tmp_path, monkeypatch, env=tmp_path / "logs")
    assert len(added) == 1
    assert os.path.isabs(added[0]) or added[0].startswith(str(tmp_path))
    assert os.path.basename(added[0]) == _SINK_PATTERN


def test_sink_dir_default_unchanged_for_engine(monkeypatch):
    # 实盘进程不读 OKQUANT_LOG_DIR：默认目录必须仍是历史的 data/logs，本轮不改引擎写日志的位置。
    # #208 起这条前提由判据保证，不再只靠"调用方环境恰好干净"。
    monkeypatch.delenv("OKQUANT_TEST_SESSION", raising=False)
    added = _capture_sink_paths(None, monkeypatch)
    assert len(added) == 1
    parent = os.path.normpath(os.path.dirname(os.path.abspath(added[0])))
    assert parent == os.path.normpath(os.path.abspath(os.path.join("data", "logs")))
    assert os.path.basename(added[0]) == _SINK_PATTERN


def test_sink_registration_is_idempotent_per_path(tmp_path, monkeypatch):
    added = []
    monkeypatch.setattr(
        ul.logger, "add",
        lambda sink, **kw: added.append(sink) if isinstance(sink, str) else None,
    )
    monkeypatch.setattr(ul.StructuredLogger, "_registered_sinks", set())
    monkeypatch.setenv("OKQUANT_TEST_SESSION", "1")
    monkeypatch.setenv("OKQUANT_LOG_DIR", str(tmp_path / "logs"))
    ul.StructuredLogger._register_file_sink()
    ul.StructuredLogger._register_file_sink()
    assert len(added) == 1


def test_test_session_log_dir_is_isolated_from_live_logs():
    # 改前红：conftest 没有设 OKQUANT_LOG_DIR，单测直接追加进实盘 data/logs/system_*.log。
    isolated = os.environ.get("OKQUANT_LOG_DIR")
    assert isolated, "测试会话未隔离 loguru 文件 sink（#196）"
    repo_data_logs = os.path.abspath(os.path.join("data", "logs"))
    assert os.path.abspath(isolated) != repo_data_logs
