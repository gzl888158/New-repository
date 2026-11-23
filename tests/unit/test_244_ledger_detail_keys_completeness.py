"""#244: LEDGER_DETAIL_KEYS 补全 volatility/drawdown/margin 三维缺失键。

问题：#163 只补了一半——白名单缺 symbols/drawdown_pct/margin_ratio/total_margin/unknown，
使 volatility/drawdown/margin 三维账本恒落 details={}，口径标记实盘不可见。

测试策略：
1. 直接构造三维的 details dict，验证 ledger_details() 能提取所有新增键
2. 验证 symbols dict 超过 _MAX_MAP_KEYS 时降级为计数摘要（防体积爆炸）
3. 验证 unknown=True（fail-closed 标记）能正确落盘
"""
import pytest
from core.risk_event_details import ledger_details, LEDGER_DETAIL_KEYS


class TestLedgerDetailKeysCompleteness:
    """验证 LEDGER_DETAIL_KEYS 包含所有三维的口径标记键。"""

    def test_volatility_keys_in_whitelist(self):
        """volatility 维度的 symbols 键必须在白名单里。"""
        assert "symbols" in LEDGER_DETAIL_KEYS, "#244: symbols 键缺失"

    def test_drawdown_keys_in_whitelist(self):
        """drawdown 维度的 drawdown_pct/unknown 键必须在白名单里。"""
        assert "drawdown_pct" in LEDGER_DETAIL_KEYS, "#244: drawdown_pct 键缺失"
        assert "unknown" in LEDGER_DETAIL_KEYS, "#244: unknown 键缺失"

    def test_margin_keys_in_whitelist(self):
        """margin 维度的 margin_ratio/total_margin/unknown 键必须在白名单里。"""
        assert "margin_ratio" in LEDGER_DETAIL_KEYS, "#244: margin_ratio 键缺失"
        assert "total_margin" in LEDGER_DETAIL_KEYS, "#244: total_margin 键缺失"
        assert "unknown" in LEDGER_DETAIL_KEYS, "#244: unknown 键缺失"


class TestVolatilityDetailsExtraction:
    """测试 volatility 维度的 details 提取。"""

    def test_small_symbols_dict_extracted(self):
        """symbols dict <= 8 键时原样提取。"""
        details = {
            "symbols": {"BTC-USDT-SWAP": 0.05, "ETH-USDT-SWAP": 0.08},
        }
        result = ledger_details(details)
        assert "symbols" in result
        assert result["symbols"] == {"BTC-USDT-SWAP": 0.05, "ETH-USDT-SWAP": 0.08}

    def test_large_symbols_dict_degraded_to_count(self):
        """symbols dict > 8 键时降级为计数摘要（防体积爆炸）。"""
        details = {
            "symbols": {f"SYM-{i}": 0.01 * i for i in range(10)},
        }
        result = ledger_details(details)
        assert "symbols" in result
        assert result["symbols"] == {"_keys": 10}

    def test_empty_symbols_dict_extracted(self):
        """空 symbols dict 也能提取（零持仓场景）。"""
        details = {"symbols": {}}
        result = ledger_details(details)
        assert "symbols" in result
        assert result["symbols"] == {}


class TestDrawdownDetailsExtraction:
    """测试 drawdown 维度的 details 提取。"""

    def test_drawdown_pct_extracted(self):
        """drawdown_pct 键能正确提取。"""
        details = {"drawdown_pct": 0.15}
        result = ledger_details(details)
        assert "drawdown_pct" in result
        assert result["drawdown_pct"] == 0.15

    def test_drawdown_unknown_flag_extracted(self):
        """unknown=True（查询失败 fail-closed）能正确提取。"""
        details = {"drawdown_pct": None, "unknown": True}
        result = ledger_details(details)
        assert "drawdown_pct" in result
        assert result["drawdown_pct"] is None
        assert "unknown" in result
        assert result["unknown"] is True

    def test_drawdown_normal_no_unknown(self):
        """正常场景（unknown 不存在）不报错。"""
        details = {"drawdown_pct": 0.05}
        result = ledger_details(details)
        assert "drawdown_pct" in result
        assert "unknown" not in result  # 不存在就不提取


class TestMarginDetailsExtraction:
    """测试 margin 维度的 details 提取。"""

    def test_margin_ratio_and_total_extracted(self):
        """margin_ratio 和 total_margin 都能正确提取。"""
        details = {"margin_ratio": 0.45, "total_margin": 1234.56}
        result = ledger_details(details)
        assert "margin_ratio" in result
        assert result["margin_ratio"] == 0.45
        assert "total_margin" in result
        assert result["total_margin"] == 1234.56

    def test_margin_unknown_flag_extracted(self):
        """margin 维度的 unknown=True 能正确提取。"""
        details = {"margin_ratio": None, "total_margin": 0.0, "unknown": True}
        result = ledger_details(details)
        assert "margin_ratio" in result
        assert result["margin_ratio"] is None
        assert "total_margin" in result
        assert result["total_margin"] == 0.0
        assert "unknown" in result
        assert result["unknown"] is True


class TestMixedDimensionsExtraction:
    """测试多维度 details 混合提取（模拟真实场景）。"""

    def test_all_three_dimensionsations_together(self):
        """三个维度的键同时存在时都能提取。"""
        details = {
            # volatility
            "symbols": {"BTC-USDT-SWAP": 0.05},
            # drawdown
            "drawdown_pct": 0.12,
            # margin
            "margin_ratio": 0.45,
            "total_margin": 1000.0,
            # 共用
            "unknown": False,
        }
        result = ledger_details(details)
        assert result["symbols"] == {"BTC-USDT-SWAP": 0.05}
        assert result["drawdown_pct"] == 0.12
        assert result["margin_ratio"] == 0.45
        assert result["total_margin"] == 1000.0
        assert result["unknown"] is False

    def test_non_whitelist_keys_filtered_out(self):
        """不在白名单里的键被过滤掉。"""
        details = {
            "symbols": {"BTC-USDT-SWAP": 0.05},
            "some_internal_debug_field": "should_not_appear",
            "another_non_whitelist_key": 12345,
        }
        result = ledger_details(details)
        assert "symbols" in result
        assert "some_internal_debug_field" not in result
        assert "another_non_whitelist_key" not in result


class TestEdgeCases:
    """边界场景测试。"""

    def test_empty_details_returns_empty_dict(self):
        """空 details 返回空 dict。"""
        result = ledger_details({})
        assert result == {}

    def test_non_dict_details_returns_empty_dict(self):
        """非 dict 的 details（历史回放、合成事件）返回空 dict。"""
        result = ledger_details(None)
        assert result == {}
        result = ledger_details("not a dict")
        assert result == {}
        result = ledger_details(123)
        assert result == {}

    def test_none_values_preserved(self):
        """None 值能正确保留（查询失败场景）。"""
        details = {"drawdown_pct": None, "margin_ratio": None}
        result = ledger_details(details)
        assert result["drawdown_pct"] is None
        assert result["margin_ratio"] is None
