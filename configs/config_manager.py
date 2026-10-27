"""
配置管理器
支持配置热更新、配置验证、配置变更通知
"""
import os
import json
import yaml
import copy
import threading
import time
from datetime import datetime
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
from loguru import logger
import hashlib
import re


@dataclass
class ConfigChange:
    """配置变更记录"""
    key: str
    old_value: Any
    new_value: Any
    timestamp: datetime = field(default_factory=datetime.now)
    source: str = "unknown"


@dataclass
class ConfigValidationResult:
    """配置验证结果"""
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    
    def add_error(self, key: str, message: str):
        self.errors.append(f"[{key}] {message}")
        self.valid = False
    
    def add_warning(self, key: str, message: str):
        self.warnings.append(f"[{key}] {message}")


class ConfigValidator:
    """配置验证器（热重载辅助检查）。

    字段级规则的单一权威是 configs/settings.py 的 Pydantic v2 模型
    （生产启动 load_config() 强制执行，含 total_capital/max_drawdown/
    risk_per_trade/allocations 总和 == 1.0 等全部约束）。
    本类只保留 Pydantic 未覆盖的辅助检查，避免双轨规则漂移：
    - 通用 _ratio/_allocation 范围提示
    - monitoring latency / hardware memory 交叉字段约束
    - register_validator 注册的自定义验证器
    """

    def __init__(self):
        self._custom_validators: Dict[str, Callable] = {}

    def register_validator(self, key: str, validator: Callable[[Any], tuple]):
        """注册自定义验证器"""
        self._custom_validators[key] = validator

    def validate(self, config: Dict[str, Any]) -> ConfigValidationResult:
        """验证配置"""
        result = ConfigValidationResult(valid=True)

        self._validate_recursive(config, "", result)

        for key, validator in self._custom_validators.items():
            value = self._get_nested_value(config, key)
            if value is not None:
                try:
                    valid, msg = validator(value)
                    if not valid:
                        result.add_error(key, msg)
                except Exception as e:
                    result.add_error(key, f"Validation error: {e}")

        self._validate_cross_fields(config, result)

        return result

    def _validate_recursive(self, config: Dict[str, Any], prefix: str, result: ConfigValidationResult):
        """递归检查通用范围约束（字段级规则权威在 Pydantic，此处仅启发式提示）"""
        for key, value in config.items():
            full_key = f"{prefix}.{key}" if prefix else key

            if isinstance(value, dict):
                self._validate_recursive(value, full_key, result)
            else:
                if key.endswith("_ratio") or key.endswith("_allocation"):
                    if not (0 <= value <= 1):
                        result.add_warning(full_key, f"Value {value} is outside typical range [0, 1]")

    def _validate_cross_fields(self, config: Dict[str, Any], result: ConfigValidationResult):
        """验证跨字段约束（allocations 总和约束由 Pydantic TradingConfig.check_allocation_sum 权威执行）"""
        try:
            latency_warning = config.get("monitoring", {}).get("api_latency_warning_ms", 1500)
            latency_critical = config.get("monitoring", {}).get("api_latency_critical_ms", 5000)
            if latency_warning >= latency_critical:
                result.add_error("monitoring.latency", "api_latency_warning_ms must be less than api_latency_critical_ms")

            warning_threshold = config.get("hardware", {}).get("memory_warning_threshold_mb", 6144)
            max_memory = config.get("hardware", {}).get("max_memory_usage_mb", 8192)
            if warning_threshold >= max_memory:
                result.add_warning("hardware.memory", "memory_warning_threshold_mb should be less than max_memory_usage_mb")

        except Exception as e:
            result.add_warning("cross_field", f"Cross-field validation error: {e}")
    
    def _get_nested_value(self, config: Dict[str, Any], key: str) -> Any:
        """获取嵌套配置值"""
        keys = key.split(".")
        value = config
        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                return None
        return value


class ConfigManager:
    """配置管理器"""
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance
    
    @classmethod
    def _reset_for_testing(cls):
        """重置单例（仅用于测试）"""
        with cls._lock:
            cls._instance = None
    
    def __init__(
        self,
        config_path: str = "./config.yaml",
        env_prefix: str = "OKX_",
        watch_interval: float = 5.0,
    ):
        if not hasattr(self, '_initialized'):
            self.config_path = config_path
            self.env_prefix = env_prefix
            self.watch_interval = watch_interval
            
            self._config: Dict[str, Any] = {}
            self._original_config: Dict[str, Any] = {}
            self._validator = ConfigValidator()
            self._change_history: List[ConfigChange] = []
            self._listeners: Dict[str, List[Callable]] = {}
            self._file_hash: Optional[str] = None
            self._last_modified: Optional[float] = None
            self._watch_task: Optional[threading.Thread] = None
            self._running = False
            self._config_lock = threading.RLock()
            
            # 版本历史 + 回滚（从 core/config_manager.py 合并）
            self._version_history: List[Dict[str, Any]] = []
            self._config_version: int = 0
            self._max_history: int = 50
            
            # 全局回调 + 键级回调（兼容 core/config_manager.py API）
            self._callbacks: List[Callable] = []
            self._key_callbacks: Dict[str, List[Callable]] = {}
            
            self._initialized = True
            
            self.load()
    
    def load(self) -> bool:
        """加载配置文件（带版本历史记录）"""
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw_content = f.read()
            
            content = self._substitute_env_vars(raw_content)
            
            config = yaml.safe_load(content)
            
            if config is None:
                config = {}
            
            result = self._validator.validate(config)
            if not result.valid:
                logger.error(f"Config validation failed: {result.errors}")
                return False
            
            if result.warnings:
                for warning in result.warnings:
                    logger.warning(f"Config validation warning: {warning}")
            
            with self._config_lock:
                old_config = self._deep_copy(self._config) if self._config else {}
                
                self._original_config = self._deep_copy(config)
                self._config = self._deep_copy(config)
                self._file_hash = self._compute_hash(raw_content)
                self._last_modified = os.path.getmtime(self.config_path)
                
                # 版本历史追踪
                self._config_version += 1
                if old_config:
                    diff = self._compute_diff(old_config, self._config)
                    self._version_history.append({
                        "version": self._config_version,
                        "timestamp": datetime.now().isoformat(),
                        "diff": diff,
                        "snapshot": copy.deepcopy(self._config),
                    })
                    if len(self._version_history) > self._max_history:
                        self._version_history = self._version_history[-self._max_history:]
            
            logger.info(f"Config loaded from {self.config_path} (version {self._config_version})")
            return True
            
        except FileNotFoundError:
            logger.error(f"Config file not found: {self.config_path}")
            return False
        except yaml.YAMLError as e:
            logger.error(f"YAML parse error: {e}")
            return False
        except Exception as e:
            logger.error(f"Failed to load config: {e}")
            return False
    
    def _substitute_env_vars(self, content: str) -> str:
        """替换环境变量"""
        pattern = r'\$\{([^}]+)\}'
        
        def replace(match):
            var_name = match.group(1)
            
            if self.env_prefix:
                prefixed_name = f"{self.env_prefix}{var_name}"
                value = os.environ.get(prefixed_name) or os.environ.get(var_name, "")
            else:
                value = os.environ.get(var_name, "")
            
            return value
        
        return re.sub(pattern, replace, content)
    
    def _compute_hash(self, content: str) -> str:
        """计算文件哈希"""
        return hashlib.md5(content.encode()).hexdigest()
    
    def _deep_copy(self, obj: Any) -> Any:
        """深拷贝"""
        if isinstance(obj, dict):
            return {k: self._deep_copy(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._deep_copy(item) for item in obj]
        else:
            return obj
    
    def get(self, key: str, default: Any = None) -> Any:
        """获取配置值"""
        with self._config_lock:
            keys = key.split(".")
            value = self._config
            
            for k in keys:
                if isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    return default
            
            return value
    
    def set(self, key: str, value: Any, notify: bool = True) -> bool:
        """设置配置值"""
        with self._config_lock:
            keys = key.split(".")
            target = self._config
            
            for k in keys[:-1]:
                if k not in target:
                    target[k] = {}
                target = target[k]
            
            old_value = target.get(keys[-1])
            
            if old_value != value:
                target[keys[-1]] = value
                
                change = ConfigChange(
                    key=key,
                    old_value=old_value,
                    new_value=value,
                    source="manual"
                )
                self._change_history.append(change)
                
                if notify:
                    self._notify_listeners(key, old_value, value)
                
                logger.info(f"Config updated: {key} = {value}")
                return True
            
            return False
    
    def validate_current(self) -> ConfigValidationResult:
        """验证当前配置"""
        with self._config_lock:
            return self._validator.validate(self._config)
    
    def reset(self, key: Optional[str] = None):
        """重置配置到原始值"""
        with self._config_lock:
            if key is None:
                self._config = self._deep_copy(self._original_config)
                logger.info("Config reset to original")
            else:
                keys = key.split(".")
                source = self._original_config
                target = self._config
                
                for k in keys[:-1]:
                    if k in source:
                        source = source[k]
                        target = target[k]
                    else:
                        return
                
                if keys[-1] in source:
                    target[keys[-1]] = self._deep_copy(source[keys[-1]])
                    logger.info(f"Config key '{key}' reset to original")
    
    def save(self, path: Optional[str] = None) -> bool:
        """保存配置到文件（并记录版本快照）"""
        save_path = path or self.config_path
        
        try:
            with self._config_lock:
                old_config = copy.deepcopy(self._config)
                content = yaml.dump(self._config, default_flow_style=False, allow_unicode=True)
            
            os.makedirs(os.path.dirname(save_path) if os.path.dirname(save_path) else ".", exist_ok=True)
            
            with open(save_path, "w", encoding="utf-8") as f:
                f.write(content)
            
            # 保存时也记录版本历史
            with self._config_lock:
                self._config_version += 1
                diff = self._compute_diff(old_config, self._config) if old_config else []
                self._version_history.append({
                    "version": self._config_version,
                    "timestamp": datetime.now().isoformat(),
                    "diff": diff,
                    "snapshot": copy.deepcopy(self._config),
                })
                if len(self._version_history) > self._max_history:
                    self._version_history = self._version_history[-self._max_history:]
            
            logger.info(f"Config saved to {save_path} (version {self._config_version})")
            return True
            
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
            return False
    
    def register_listener(self, key_pattern: str, callback: Callable[[ConfigChange], None]):
        """注册配置变更监听器"""
        if key_pattern not in self._listeners:
            self._listeners[key_pattern] = []
        self._listeners[key_pattern].append(callback)
    
    def _notify_listeners(self, key: str, old_value: Any, new_value: Any):
        """通知监听器"""
        change = ConfigChange(key=key, old_value=old_value, new_value=new_value)
        
        for pattern, callbacks in self._listeners.items():
            if self._match_pattern(key, pattern):
                for callback in callbacks:
                    try:
                        callback(change)
                    except Exception as e:
                        logger.error(f"Config listener error: {e}")
    
    def _match_pattern(self, key: str, pattern: str) -> bool:
        """匹配键模式"""
        if pattern == "*":
            return True
        
        regex_pattern = pattern.replace(".", r"\.").replace("*", ".*")
        return bool(re.match(f"^{regex_pattern}$", key))
    
    def start_watching(self):
        """开始监视配置文件变化"""
        if self._running:
            return
        
        self._running = True
        self._watch_task = threading.Thread(target=self._watch_loop, daemon=True)
        self._watch_task.start()
        logger.info("Config file watching started")
    
    def stop_watching(self):
        """停止监视配置文件"""
        self._running = False
        if self._watch_task:
            self._watch_task.join(timeout=2)
        logger.info("Config file watching stopped")
    
    def _watch_loop(self):
        """监视循环"""
        while self._running:
            try:
                if os.path.exists(self.config_path):
                    current_modified = os.path.getmtime(self.config_path)
                    
                    if self._last_modified is None or current_modified > self._last_modified:
                        with open(self.config_path, "r", encoding="utf-8") as f:
                            content = f.read()
                        
                        current_hash = self._compute_hash(content)
                        
                        if current_hash != self._file_hash:
                            logger.info("Config file changed, reloading...")
                            self.load()
                            self._notify_reload()
                
                time.sleep(self.watch_interval)
                
            except Exception as e:
                logger.error(f"Config watch error: {e}")
                time.sleep(self.watch_interval * 2)
    
    def _notify_reload(self):
        """通知配置重新加载"""
        change = ConfigChange(
            key="__reload__",
            old_value=None,
            new_value=None,
            source="file_reload"
        )
        
        for pattern, callbacks in self._listeners.items():
            if pattern == "*" or pattern == "__reload__":
                for callback in callbacks:
                    try:
                        callback(change)
                    except Exception as e:
                        logger.error(f"Config reload listener error: {e}")
    
    def get_change_history(self, limit: int = 100) -> List[ConfigChange]:
        """获取配置变更历史"""
        return self._change_history[-limit:]
    
    def get_all(self) -> Dict[str, Any]:
        """获取所有配置"""
        with self._config_lock:
            return self._deep_copy(self._config)
    
    def export_json(self) -> str:
        """导出配置为JSON"""
        with self._config_lock:
            return json.dumps(self._config, indent=2, ensure_ascii=False, default=str)
    
    def import_json(self, json_str: str) -> bool:
        """从JSON导入配置"""
        try:
            config = json.loads(json_str)
            
            result = self._validator.validate(config)
            if not result.valid:
                logger.error(f"Import validation failed: {result.errors}")
                return False
            
            with self._config_lock:
                self._config = config
            
            logger.info("Config imported from JSON")
            return True
            
        except Exception as e:
            logger.error(f"Failed to import config from JSON: {e}")
            return False
    
    def get_version_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """获取配置版本历史"""
        return self._version_history[-limit:]
    
    def get_version_info(self) -> Dict[str, Any]:
        """获取配置版本信息"""
        return {
            "version": self._config_version,
            "last_modified": datetime.fromtimestamp(self._last_modified).isoformat() if self._last_modified else None,
            "path": self.config_path,
        }
    
    def rollback(self, target_version: Optional[int] = None) -> bool:
        """回滚到指定版本
        
        Args:
            target_version: 目标版本号，默认为上一版本
        
        Returns:
            是否成功
        """
        if not self._version_history:
            logger.warning("No version history available for rollback")
            return False
        
        if target_version is None:
            target_version = self._config_version - 1
        
        if target_version < 1:
            logger.warning(f"Invalid target version: {target_version}")
            return False
        
        target_entry = None
        for entry in reversed(self._version_history):
            if entry["version"] <= target_version:
                target_entry = entry
                break
        
        if target_entry is None:
            logger.warning(f"No snapshot found for version <= {target_version}")
            return False
        
        snapshot = target_entry.get("snapshot")
        if snapshot is not None:
            with self._config_lock:
                self._config = copy.deepcopy(snapshot)
        else:
            for entry in reversed(self._version_history):
                if entry["version"] <= target_version:
                    break
                for change in reversed(entry.get("diff", [])):
                    if change["type"] == "changed":
                        self.set(change["key"], change["old"], notify=False)
                    elif change["type"] == "added":
                        self._delete_key(change["key"])
                    elif change["type"] == "removed":
                        self.set(change["key"], change["old"], notify=False)
        
        self._config_version = target_version
        try:
            self._write_file()
        except Exception as e:
            logger.error(f"Failed to write rolled-back config to file: {e}")
        logger.warning(f"Config rolled back to version {target_version}")
        self._notify_reload()
        return True
    
    def _delete_key(self, key: str) -> None:
        """删除配置键"""
        keys = key.split(".")
        config = self._config
        for k in keys[:-1]:
            if k not in config:
                return
            config = config[k]
        if keys[-1] in config:
            del config[keys[-1]]
    
    def _write_file(self) -> None:
        """将当前内存配置写回文件（不改变版本号，供回滚落盘复用）"""
        with self._config_lock:
            content = yaml.dump(self._config, default_flow_style=False, allow_unicode=True)
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write(content)
    
    def _compute_diff(self, old: Dict[str, Any], new: Dict[str, Any],
                      prefix: str = "") -> List[Dict[str, Any]]:
        """计算配置差异（递归）"""
        diffs = []
        all_keys = set(old.keys()) | set(new.keys())
        
        for key in sorted(all_keys):
            full_key = f"{prefix}.{key}" if prefix else key
            old_val = old.get(key)
            new_val = new.get(key)
            
            if key not in old:
                diffs.append({"key": full_key, "type": "added", "new": new_val})
            elif key not in new:
                diffs.append({"key": full_key, "type": "removed", "old": old_val})
            elif isinstance(old_val, dict) and isinstance(new_val, dict):
                diffs.extend(self._compute_diff(old_val, new_val, full_key))
            elif old_val != new_val:
                diffs.append({
                    "key": full_key, "type": "changed",
                    "old": old_val, "new": new_val,
                })
        
        return diffs
    
    # ── 兼容 core/config_manager.py API ──
    
    def load_config(self) -> Dict[str, Any]:
        """加载配置文件（兼容别名）"""
        self.load()
        return self._config
    
    def register_callback(self, callback: Callable) -> None:
        """注册全局配置变更回调"""
        self._callbacks.append(callback)
    
    def notify_callbacks(self) -> None:
        """通知所有全局回调 + 键级回调"""
        for callback in self._callbacks:
            try:
                callback(self._config)
            except Exception as e:
                logger.error(f"Config callback error: {e}")
        self._notify_key_callbacks()
    
    def register_key_callback(self, key_prefix: str, callback: Callable) -> None:
        """注册键级回调 —— 仅当指定键变化时触发"""
        if key_prefix not in self._key_callbacks:
            self._key_callbacks[key_prefix] = []
        self._key_callbacks[key_prefix].append(callback)
    
    def unregister_key_callback(self, key_prefix: str, callback: Callable) -> None:
        """注销键级回调"""
        if key_prefix in self._key_callbacks:
            self._key_callbacks[key_prefix] = [
                cb for cb in self._key_callbacks[key_prefix] if cb != callback
            ]
    
    def _notify_key_callbacks(self) -> None:
        """触发键级回调"""
        for key_prefix, callbacks in self._key_callbacks.items():
            value = self.get(key_prefix)
            if value is not None:
                for callback in callbacks:
                    try:
                        callback(value, self._config)
                    except Exception as e:
                        logger.error(f"Key callback error for '{key_prefix}': {e}")
    
    def get_last_diff(self) -> Optional[Dict[str, Any]]:
        """获取最后一次配置变更差异"""
        if self._version_history:
            return self._version_history[-1]
        return None