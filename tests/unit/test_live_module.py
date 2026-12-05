"""live 模块单元测试"""
import pytest
import math
import json
from datetime import datetime
from live._base import (
    safe_float, safe_int, safe_div, safe_finite,
    _sanitize_for_json, safe_json_dumps
)
from live.runner import PreflightCheck, LiveTradingRunner


class TestSafeFloat:
    """safe_float 函数测试"""
    
    def test_valid_float(self):
        """有效浮点数"""
        assert safe_float(3.14) == 3.14
        assert safe_float(0.0) == 0.0
        assert safe_float(-1.5) == -1.5
    
    def test_valid_int(self):
        """整数转浮点"""
        assert safe_float(42) == 42.0
        assert safe_float(0) == 0.0
        assert safe_float(-10) == -10.0
    
    def test_string_number(self):
        """字符串数字"""
        assert safe_float("3.14") == 3.14
        assert safe_float("42") == 42.0
        assert safe_float("-1.5") == -1.5
    
    def test_none_returns_default(self):
        """None 返回默认值"""
        assert safe_float(None) == 0.0
        assert safe_float(None, 1.0) == 1.0
    
    def test_nan_returns_default(self):
        """NaN 返回默认值"""
        assert safe_float(float('nan')) == 0.0
        assert safe_float(float('nan'), 2.0) == 2.0
    
    def test_inf_returns_default(self):
        """Inf 返回默认值"""
        assert safe_float(float('inf')) == 0.0
        assert safe_float(float('-inf'), 3.0) == 3.0
    
    def test_invalid_string_returns_default(self):
        """无效字符串返回默认值"""
        assert safe_float("not a number") == 0.0
        assert safe_float("abc", 1.5) == 1.5
    
    def test_invalid_type_returns_default(self):
        """无效类型返回默认值"""
        assert safe_float([]) == 0.0
        assert safe_float({}, 2.0) == 2.0


class TestSafeInt:
    """safe_int 函数测试"""
    
    def test_valid_int(self):
        """有效整数"""
        assert safe_int(42) == 42
        assert safe_int(0) == 0
        assert safe_int(-10) == -10
    
    def test_valid_float(self):
        """浮点数转整数"""
        assert safe_int(3.14) == 3
        assert safe_int(0.0) == 0
        assert safe_int(-1.5) == -1
    
    def test_string_number(self):
        """字符串数字"""
        assert safe_int("42") == 42
        assert safe_int("3.14") == 3
        assert safe_int("-10") == -10
    
    def test_bool(self):
        """布尔值"""
        assert safe_int(True) == 1
        assert safe_int(False) == 0
    
    def test_none_returns_default(self):
        """None 返回默认值"""
        assert safe_int(None) == 0
        assert safe_int(None, 5) == 5
    
    def test_invalid_string_returns_default(self):
        """无效字符串返回默认值"""
        assert safe_int("not a number") == 0
        assert safe_int("abc", 3) == 3


class TestSafeDiv:
    """safe_div 函数测试"""
    
    def test_normal_division(self):
        """正常除法"""
        assert safe_div(10, 2) == 5.0
        assert safe_div(1, 3) == pytest.approx(0.333333, rel=1e-5)
        assert safe_div(0, 5) == 0.0
    
    def test_division_by_zero(self):
        """除零返回默认值"""
        assert safe_div(10, 0) == 0.0
        assert safe_div(10, 0, 1.0) == 1.0
    
    def test_nan_numerator(self):
        """NaN 分子"""
        # safe_div 先将 NaN 转为 default，然后做除法
        assert safe_div(float('nan'), 2, 1.0) == 0.5  # 1.0 / 2 = 0.5
    
    def test_nan_denominator(self):
        """NaN 分母"""
        # safe_div 先将 NaN 转为 default，然后做除法
        assert safe_div(10, float('nan'), 2.0) == 5.0  # 10 / 2.0 = 5.0
    
    def test_inf_result(self):
        """Inf 结果返回默认值"""
        assert safe_div(10, 0.0001) != float('inf')  # 应该正常计算
        assert safe_div(float('inf'), 1) == 0.0  # Inf 分子返回默认值


class TestSafeFinite:
    """safe_finite 函数测试"""
    
    def test_finite_value(self):
        """有限值"""
        assert safe_finite(3.14) == 3.14
        assert safe_finite(0.0) == 0.0
        assert safe_finite(-1.5) == -1.5
    
    def test_nan_returns_default(self):
        """NaN 返回默认值"""
        assert safe_finite(float('nan')) == 0.0
        assert safe_finite(float('nan'), 2.0) == 2.0
    
    def test_inf_returns_default(self):
        """Inf 返回默认值"""
        assert safe_finite(float('inf')) == 0.0
        assert safe_finite(float('-inf'), 3.0) == 3.0


class TestSanitizeForJson:
    """_sanitize_for_json 函数测试"""
    
    def test_none(self):
        """None"""
        assert _sanitize_for_json(None) is None
    
    def test_bool(self):
        """布尔值"""
        assert _sanitize_for_json(True) is True
        assert _sanitize_for_json(False) is False
    
    def test_int(self):
        """整数"""
        assert _sanitize_for_json(42) == 42
    
    def test_float_normal(self):
        """正常浮点数"""
        assert _sanitize_for_json(3.14) == 3.14
    
    def test_float_nan(self):
        """NaN 转 0.0"""
        assert _sanitize_for_json(float('nan')) == 0.0
    
    def test_float_inf(self):
        """Inf 转 0.0"""
        assert _sanitize_for_json(float('inf')) == 0.0
        assert _sanitize_for_json(float('-inf')) == 0.0
    
    def test_string(self):
        """字符串"""
        assert _sanitize_for_json("hello") == "hello"
    
    def test_dict(self):
        """字典"""
        result = _sanitize_for_json({"a": 1, "b": float('nan')})
        assert result == {"a": 1, "b": 0.0}
    
    def test_list(self):
        """列表"""
        result = _sanitize_for_json([1, float('nan'), "test"])
        assert result == [1, 0.0, "test"]
    
    def test_datetime(self):
        """datetime 转 isoformat"""
        dt = datetime(2026, 10, 22, 12, 0, 0)
        result = _sanitize_for_json(dt)
        assert result == "2026-10-22T12:00:00"


class TestSafeJsonDumps:
    """safe_json_dumps 函数测试"""
    
    def test_normal_object(self):
        """正常对象"""
        obj = {"a": 1, "b": "test"}
        result = safe_json_dumps(obj)
        assert json.loads(result) == obj
    
    def test_object_with_nan(self):
        """含 NaN 的对象"""
        obj = {"a": 1, "b": float('nan')}
        result = safe_json_dumps(obj)
        parsed = json.loads(result)
        assert parsed["a"] == 1
        assert parsed["b"] == 0.0
    
    def test_invalid_object_returns_null_or_empty(self):
        """无效对象返回 null 或空字典字符串"""
        # 创建一个无法序列化的对象
        class Unserializable:
            def __str__(self):
                raise ValueError("Cannot convert to string")
        
        result = safe_json_dumps(Unserializable())
        # _sanitize_for_json 返回 None，json.dumps(None) = "null"
        assert result in ("{}", "null")


class TestPreflightCheck:
    """PreflightCheck 类测试"""
    
    def test_init(self):
        """初始化"""
        check = PreflightCheck("test", True, "passed", {"detail": "value"})
        assert check.name == "test"
        assert check.passed is True
        assert check.message == "passed"
        assert check.detail == {"detail": "value"}
    
    def test_to_dict(self):
        """转字典"""
        check = PreflightCheck("test", False, "failed", float('nan'))
        result = check.to_dict()
        assert result["name"] == "test"
        assert result["passed"] is False
        assert result["message"] == "failed"
        assert result["detail"] == 0.0  # NaN 被清洗为 0.0


class TestLiveTradingRunner:
    """LiveTradingRunner 类测试"""
    
    def test_init_with_none(self):
        """None 配置初始化"""
        runner = LiveTradingRunner(None)
        assert runner._config == {}
    
    def test_init_with_empty_dict(self):
        """空字典配置初始化"""
        runner = LiveTradingRunner({})
        assert runner._config == {}
    
    def test_init_with_config(self):
        """带配置初始化"""
        config = {"key": "value", "nested": {"a": 1}}
        runner = LiveTradingRunner(config)
        assert runner._config == config
        # 验证是深拷贝
        config["key"] = "changed"
        assert runner._config["key"] == "value"
    
    def test_cfg_simple_key(self):
        """简单键访问"""
        runner = LiveTradingRunner({"a": 1, "b": 2})
        assert runner._cfg("a") == 1
        assert runner._cfg("b") == 2
        assert runner._cfg("c", default=3) == 3
    
    def test_cfg_nested_key(self):
        """嵌套键访问"""
        runner = LiveTradingRunner({"a": {"b": {"c": 42}}})
        assert runner._cfg("a", "b", "c") == 42
        assert runner._cfg("a", "b", "d", default=0) == 0
        assert runner._cfg("x", "y", "z", default="missing") == "missing"
    
    def test_cfg_invalid_path(self):
        """无效路径"""
        runner = LiveTradingRunner({"a": 1})
        assert runner._cfg("a", "b", "c", default=None) is None
    
    def test_check_api_credentials_missing(self, monkeypatch):
        """API 凭证缺失"""
        monkeypatch.delenv("OKX_API_KEY", raising=False)
        monkeypatch.delenv("OKX_SECRET_KEY", raising=False)
        monkeypatch.delenv("OKX_PASSPHRASE", raising=False)
        
        runner = LiveTradingRunner({})
        check = runner._check_api_credentials()
        assert check.passed is False
        # 消息可能是中文"未配置"或英文"missing"/"empty"
        assert len(check.message) > 0
    
    def test_check_api_credentials_placeholder(self, monkeypatch):
        """API 凭证为占位符"""
        monkeypatch.setenv("OKX_API_KEY", "your_api_key")
        monkeypatch.setenv("OKX_SECRET_KEY", "your_secret_key")
        monkeypatch.setenv("OKX_PASSPHRASE", "your_passphrase")
        
        runner = LiveTradingRunner({})
        check = runner._check_api_credentials()
        assert check.passed is False
    
    def test_check_api_credentials_valid(self, monkeypatch):
        """API 凭证有效"""
        monkeypatch.setenv("OKX_API_KEY", "real_api_key_123")
        monkeypatch.setenv("OKX_SECRET_KEY", "real_secret_key_456")
        monkeypatch.setenv("OKX_PASSPHRASE", "real_passphrase_789")
        
        runner = LiveTradingRunner({})
        check = runner._check_api_credentials()
        assert check.passed is True

    def test_check_alert_delivery_missing_fails(self):
        """无外部告警通道 ⇒ 实盘预检 fail-closed。"""
        runner = LiveTradingRunner({
            "notifications": {"enabled": True, "providers": ["webhook", "telegram"]},
            "monitoring": {"alert_webhook": ""},
            "telegram": {"bot_token": "", "chat_id": ""},
        })
        check = runner._check_alert_delivery()
        assert check.passed is False
        assert "allow_live_without_delivery" in check.message

    def test_check_alert_delivery_webhook_passes(self):
        runner = LiveTradingRunner({
            "notifications": {"enabled": True, "providers": ["webhook"]},
            "monitoring": {"alert_webhook": "https://example.com/hook"},
        })
        assert runner._check_alert_delivery().passed is True

    def test_check_alert_delivery_telegram_passes(self):
        runner = LiveTradingRunner({
            "notifications": {"enabled": True, "providers": ["telegram"]},
            "telegram": {"bot_token": "123:abc", "chat_id": "456"},
        })
        assert runner._check_alert_delivery().passed is True

    def test_check_alert_delivery_placeholder_fails(self):
        """未解析的 ${ENV} 占位符不能当成有效凭证。"""
        runner = LiveTradingRunner({
            "notifications": {"enabled": True, "providers": ["telegram"]},
            "telegram": {"bot_token": "${TELEGRAM_BOT_TOKEN}", "chat_id": "${TELEGRAM_CHAT_ID}"},
        })
        assert runner._check_alert_delivery().passed is False

    def test_check_alert_delivery_override_passes(self):
        runner = LiveTradingRunner({
            "notifications": {"enabled": True, "providers": ["webhook"],
                              "allow_live_without_delivery": True},
            "monitoring": {"alert_webhook": ""},
        })
        check = runner._check_alert_delivery()
        assert check.passed is True
        assert check.detail == {"override": True}
