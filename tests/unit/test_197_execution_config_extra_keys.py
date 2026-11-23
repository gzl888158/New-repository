"""
#197 测试：ExecutionConfig 开启 extra="allow"，YAML 键不再被静默丢弃

验证 config.yaml execution 段的 44 个键全部 survives model_dump()，
特别是 maker_fee/taker_fee（费率模型）、idempotency_prefix（归属判定）、
retry_*（重试策略）等关键配置。
"""
import pytest
from pathlib import Path
import yaml

from configs.settings import ExecutionConfig, load_config


def test_execution_config_allows_extra_keys():
    """验证 ExecutionConfig 开启 extra='allow'"""
    config = ExecutionConfig(
        order_priority=["reduce_order"],
        rate_limit={"rest_requests_per_second": 5, "websocket_requests_per_second": 10},
        reconciliation_interval=10,
        retry_attempts=3,
        slippage_tolerance=0.004,
        concurrent_strategies=8,
        max_parallel_tasks=16,
        thread_pool_size=8,
        asyncio_workers=4,
        batch_processing_size=10,
        # 未声明的键
        maker_fee=0.0002,
        taker_fee=0.0005,
        idempotency_prefix="okxqt",
    )
    
    # model_dump 应保留所有键
    dumped = config.model_dump()
    assert "maker_fee" in dumped, "maker_fee 应保留在 model_dump 输出中"
    assert "taker_fee" in dumped, "taker_fee 应保留在 model_dump 输出中"
    assert "idempotency_prefix" in dumped, "idempotency_prefix 应保留在 model_dump 输出中"
    assert dumped["maker_fee"] == 0.0002
    assert dumped["taker_fee"] == 0.0005
    assert dumped["idempotency_prefix"] == "okxqt"


def test_yaml_execution_keys_survive_model_dump():
    """验证 config.yaml execution 段的所有键都 survives model_dump"""
    config_dict = load_config()
    execution_config = ExecutionConfig(**config_dict["execution"])
    
    # 读取 config.yaml 原始内容
    config_path = Path(__file__).parent.parent.parent / "config.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        raw_yaml = yaml.safe_load(f)
    
    yaml_execution_keys = set(raw_yaml["execution"].keys())
    dumped_keys = set(execution_config.model_dump().keys())
    
    # YAML 中的所有键都应出现在 model_dump 输出中
    missing_keys = yaml_execution_keys - dumped_keys
    assert not missing_keys, f"以下 YAML 键被 model_dump 丢弃: {missing_keys}"


def test_fee_model_can_access_yaml_fees():
    """验证费率模型可以访问 YAML 中配置的 maker_fee 和 taker_fee"""
    config_dict = load_config()
    execution_config = ExecutionConfig(**config_dict["execution"])
    dumped = execution_config.model_dump()
    
    # 从 config.yaml 读取预期值
    config_path = Path(__file__).parent.parent.parent / "config.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        raw_yaml = yaml.safe_load(f)
    
    expected_maker_fee = raw_yaml["execution"]["maker_fee"]
    expected_taker_fee = raw_yaml["execution"]["taker_fee"]
    
    # 验证费率模型可以访问到正确的值
    assert "maker_fee" in dumped, "maker_fee 应在 model_dump 输出中"
    assert "taker_fee" in dumped, "taker_fee 应在 model_dump 输出中"
    assert dumped["maker_fee"] == expected_maker_fee, \
        f"maker_fee 应为 {expected_maker_fee}，实际为 {dumped['maker_fee']}"
    assert dumped["taker_fee"] == expected_taker_fee, \
        f"taker_fee 应为 {expected_taker_fee}，实际为 {dumped['taker_fee']}"


def test_critical_execution_keys_present():
    """验证关键执行器配置键都存在"""
    config_dict = load_config()
    execution_config = ExecutionConfig(**config_dict["execution"])
    dumped = execution_config.model_dump()
    
    # 关键键清单（从 #197 登记的问题中提取）
    critical_keys = [
        "maker_fee",  # 费率模型
        "taker_fee",  # 费率模型
        "idempotency_prefix",  # 归属判定
        "idempotency_enabled",  # 幂等开关
        "retry_base_delay_sec",  # 重试策略
        "retry_max_delay_sec",
        "retry_jitter_pct",
        "retry_multiplier",
        "partial_fill_enabled",  # 部分成交处理
        "partial_fill_action",
        "partial_fill_min_fill_ratio",
        "partial_fill_max_wait_sec",
        "orphan_take_profit_pct",  # 孤儿持仓止盈
        "no_trade_volatility_threshold",  # 无交易波动率阈值
        "leverage_cache_ttl_sec",  # 杠杆缓存 TTL
        "patrol_api_timeout",  # 巡检超时
        "funding_rate",  # 资金费率
        "funding_interval_hours",  # 资金费率间隔
    ]
    
    missing = [k for k in critical_keys if k not in dumped]
    assert not missing, f"关键执行器配置键缺失: {missing}"


def test_execution_config_backward_compatible():
    """验证开启 extra='allow' 后现有功能不受影响"""
    config_dict = load_config()
    execution = ExecutionConfig(**config_dict["execution"])
    
    # 已声明的字段应正常工作
    assert execution.order_priority == ["reduce_order", "conditional_order", "limit_order"]
    assert execution.reconciliation_interval == 10
    assert execution.retry_attempts == 3
    assert execution.slippage_tolerance == 0.004
    assert execution.concurrent_strategies == 8
    assert execution.max_parallel_tasks == 16
    assert execution.thread_pool_size == 8
    assert execution.asyncio_workers == 4
    assert execution.batch_processing_size == 10
    
    # 已声明的布尔字段
    assert execution.orphan_position_auto_close == False
    assert execution.orphan_stop_loss_enabled == True
    assert execution.orphan_stop_loss_failure_auto_close == False
    assert execution.residual_sweep_enabled == False
    
    # 已声明的浮点字段
    assert execution.orphan_stop_loss_pct == 0.01
    assert execution.stale_price_max_drift == 0.02


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
