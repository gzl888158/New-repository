"""
统一抽象层 - Unified Abstraction Layer

功能：
1. 统一日志抽象（支持多输出、结构化日志）
2. 统一异常处理抽象（分类、分级、自动恢复）
3. 统一配置验证抽象（Schema验证、依赖检查）
4. 统一事件总线（解耦组件通信）
"""

import asyncio
import json
import os
import sys
import threading
import traceback
from typing import Dict, Any, Optional, List, Callable
from datetime import datetime
from enum import Enum
from abc import ABC, abstractmethod
from loguru import logger

from kernel.domain_events import EventType  # noqa: F401  唯一源：成员与取值和本模块历史定义完全一致


# ==================== 统一日志抽象 ====================

def writer_identity() -> Dict[str, Any]:
    """#298/#288: 落盘字段里「谁写的」这一块的标准形状——由所有写点共用。

    每个写点各写一份 fallback 形状的话，读侧就没法用同一个判据归因（#282/#283 的教训）。
    取不到身份 ⇒ `role="unknown" / claimed=False`，这是有效结论而不是缺省噪声。
    """
    try:
        return StructuredLogger.process_identity()
    except Exception as exc:  # pragma: no cover - 取证字段不得影响落盘本身
        logger.debug(f"#298 写主身份读取失败: {type(exc).__name__}: {exc}")
        return {"role": "unknown", "pid": 0, "claimed": False, "entry": None}


class LogLevel(Enum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class LogField:
    """结构化日志字段"""

    def __init__(self, **kwargs):
        self.fields = kwargs

    def to_dict(self) -> Dict[str, Any]:
        return self.fields


class AbstractLogger(ABC):
    """日志抽象接口"""

    @abstractmethod
    def debug(self, message: str, **kwargs):
        pass

    @abstractmethod
    def info(self, message: str, **kwargs):
        pass

    @abstractmethod
    def warning(self, message: str, **kwargs):
        pass

    @abstractmethod
    def error(self, message: str, **kwargs):
        pass

    @abstractmethod
    def critical(self, message: str, **kwargs):
        pass

    @abstractmethod
    def log(self, level: LogLevel, message: str, **kwargs):
        pass


class StructuredLogger(AbstractLogger):
    """结构化日志实现"""

    # 已注册的文件 sink 路径（类级别，防止多次实例化重复添加 sink 导致日志重复输出）
    _registered_sinks: set = set()
    _sinks_lock = threading.Lock()
    # #196: sink 目录可被 OKQUANT_LOG_DIR 覆盖——单测会话必须指到隔离目录，否则测试日志追加进
    # 实盘 app log（data/logs/system_*.log），运维取证就分不出哪一行是真引擎写的。
    # 默认保持历史路径 data/logs：引擎侧行为零变化。
    _default_log_dir = "data/logs"
    # #208: "实盘进程不读本变量"过去只是注释里的假设。第44轮调用方 shell 残留的这个变量被
    # 整栈继承 ⇒ 实盘日志整整一窗写进 %TEMP%，data/logs 停在 16:48:14。现在覆盖必须与
    # 测试会话标记成对出现，孤身一个目录变量不再被承认。
    _TEST_SESSION_MARKER = "OKQUANT_TEST_SESSION"
    # #288（第71轮）：入口脚本认领过身份就不得被后续实例化抹掉。
    # 实盘取证（11-24 08:10:59 起 17,471 行）：`main.py:setup_logging()` 已按 #210 配好
    # role=engine，但任何一个子系统第一次 `StructuredLogger(...)` 就把 extra 重置回
    # `unknown/0`——于是引擎每一行都无主，#282/#283 想按写主归因时无从下手。
    # 身份是进程的既有事实，不是「谁最后初始化了 logger」的竞态产物。
    _identity_claimed: bool = False
    # #298: 身份需要可被读出来落盘/上报，而不是只存在于 loguru 的进程内 extra 里。
    # 未认领＝unknown/0，让"这条数据是谁写的"在磁盘上诚实可见。
    _identity_role: str = "unknown"
    _identity_pid: int = 0

    def __init__(self, service_name: str = "trading_system"):
        self._service_name = service_name
        self._context: Dict[str, Any] = {}

        # #210: 配置 loguru extra 字段默认值——进程身份与 PID。
        # 未显式配置时落 `unknown` / `0`，使多写入者场景的归属失败可见而非静默。
        if StructuredLogger._identity_claimed:
            # #288：已认领 ⇒ 保留入口给的身份，实例化不得改写整进程归属。
            logger.debug(
                "#288 进程身份已由入口认领，StructuredLogger 初始化不再重置为 unknown/0"
            )
        else:
            logger.configure(extra={"proc_role": "unknown", "pid": 0})
        self._register_file_sink()
        logger.info(f"StructuredLogger initialized for {service_name}")

    @classmethod
    def _log_dir_override(cls, environ: Optional[Dict[str, str]] = None) -> Optional[str]:
        """测试会话的 sink 目录覆盖；非测试会话一律 None（= 用 `_default_log_dir`）。"""
        env = os.environ if environ is None else environ
        if env.get(cls._TEST_SESSION_MARKER) != "1":
            return None
        return env.get("OKQUANT_LOG_DIR") or None

    @classmethod
    def effective_log_dir(cls, environ: Optional[Dict[str, str]] = None) -> str:
        """本轮生效的日志目录——启动器用它打指纹，运维据此确认实盘日志落在哪儿。"""
        return cls._log_dir_override(environ) or cls._default_log_dir

    @classmethod
    def configure_process_identity(cls, role: str, pid: Optional[int] = None):
        """#210: 配置当前进程的身份标识——日志行据此归属到具体角色。

        Args:
            role: 进程角色（如 "engine", "dashboard", "watchdog", "test"）
            pid: 进程 ID，缺省取 os.getpid()
        """
        if pid is None:
            pid = os.getpid()
        # loguru 的 extra 字段是全局的，configure 会合并而非覆盖
        logger.configure(extra={"proc_role": role, "pid": pid})
        # #298: 同一份事实也记到类属性，供落盘字段/只读审计端点取用。
        cls._identity_role = role
        cls._identity_pid = pid
        # #288：认领过＝本进程身份是已断言的事实，此后任何 StructuredLogger 实例化
        # 都不得把它退回 unknown/0（否则 #210 的归属链在第一个子系统初始化时就断了）。
        cls._identity_claimed = True
        logger.info(f"#210 进程身份已配置: role={role}, pid={pid}")

    @classmethod
    def process_identity(cls) -> Dict[str, Any]:
        """#298/#288: 只读出本进程当前对外声明的身份——写盘字段据此归属写主。

        `claimed=False` 且 `role="unknown"` 是有效结论而不是缺省噪声：入口脚本没调
        `claim_process_identity`（#288 的引擎即是），此时任何按写主归因的读数都不可信，
        运维必须能看到"这个文件不知道是谁写的"。
        """
        return {
            "role": cls._identity_role,
            "pid": cls._identity_pid or os.getpid(),
            "claimed": cls._identity_claimed,
            "entry": os.path.basename(sys.argv[0] or "") or None,
        }

    @classmethod
    def claim_process_identity(cls, role: str, entry_script: str,
                               pid: Optional[int] = None) -> bool:
        """#256: 仅当 `entry_script` 确实是本进程的入口脚本时才认领该角色身份，否则返回 False。

        loguru 的 `extra` 是**整进程**全局的：`logger.configure(...)` 写在模块级，任何人
        `import` 这个模块就会替整个进程改身份。引擎正是这样踩到的——
        `orchestration/scheduler/_config_builder.py` 惰性 `from dashboard_api import ...`
        之后，引擎每一行日志都被标成 `dashboard`（实盘 pid=64316：2933 行 dashboard、
        0 行 engine），#210 建起来的进程身份取证当场失效。
        身份是「谁在写日志」的断言，不能在 import 期白送，必须由入口判据担保。
        """
        argv0 = os.path.basename(sys.argv[0] or "") if sys.argv else ""
        if argv0.lower() != os.path.basename(entry_script).lower():
            logger.debug(
                f"#256 进程身份认领被拒: role={role} 入口={argv0 or '<none>'} "
                f"≠ {entry_script}（模块被导入，不代表它就是本进程）"
            )
            return False
        cls.configure_process_identity(role, pid)
        return True

    @classmethod
    def _register_file_sink(cls):
        """注册文件 sink（幂等：同一路径只添加一次，避免日志重复输出）。"""
        leaked = os.environ.get("OKQUANT_LOG_DIR")
        sink_path = os.path.join(
            cls.effective_log_dir(),
            "system_{time:YYYY-MM-DD}.log",
        )
        with cls._sinks_lock:
            if sink_path in cls._registered_sinks:
                return
            # #210: 日志行加进程身份——多写入者（engine/dashboard/watchdog/test）共文件时，
            # 事后取证靠 `{extra[proc_role]}` 与 `{extra[pid]}` 归属，不再靠猜。
            # 缺省 `unknown` / `0`：未配置身份的写入者显式可见，不被静默当成合法源。
            logger.add(
                sink_path,
                format="{time} | {level} | {extra[proc_role]:<9} | pid={extra[pid]:<5} | {message}",
                rotation="1 day",
                retention="30 days",
                compression="zip"
            )
            cls._registered_sinks.add(sink_path)
        # 每个进程一行：日志到底写在哪儿，取证时不该靠猜。
        logger.info(f"StructuredLogger 文件 sink: {sink_path}")
        if leaked and cls._log_dir_override() is None:
            # 忽略得无声无息 = 日志"凭空消失"，下次照样再踩；这里必须留一条能查到的线。
            logger.warning(
                f"#208 已忽略非测试会话注入的 OKQUANT_LOG_DIR={leaked}"
                f"（{cls._TEST_SESSION_MARKER}!=1），日志仍写 {sink_path}"
            )

    def set_context(self, **kwargs):
        """设置日志上下文（全局）"""
        self._context.update(kwargs)

    def _format_message(self, message: str, **kwargs) -> str:
        """格式化结构化日志消息"""
        context = {**self._context, **kwargs}

        if context:
            structured = json.dumps(context, ensure_ascii=False, default=str)
            return f"{message} | {structured}"

        return message

    def debug(self, message: str, **kwargs):
        logger.debug(self._format_message(message, **kwargs))

    def info(self, message: str, **kwargs):
        logger.info(self._format_message(message, **kwargs))

    def warning(self, message: str, **kwargs):
        logger.warning(self._format_message(message, **kwargs))

    def error(self, message: str, **kwargs):
        logger.error(self._format_message(message, **kwargs))

    def critical(self, message: str, **kwargs):
        logger.critical(self._format_message(message, **kwargs))

    def log(self, level: LogLevel, message: str, **kwargs):
        getattr(logger, level.value.lower())(self._format_message(message, **kwargs))

    def log_trade(self, trade_data: Dict[str, Any]):
        """记录交易日志"""
        self.info("Trade executed", **trade_data)

    def log_signal(self, signal_data: Dict[str, Any]):
        """记录信号日志"""
        self.info("Signal generated", **signal_data)

    def log_risk_event(self, risk_event: Dict[str, Any]):
        """记录风控事件"""
        self.warning("Risk event", **risk_event)


# ==================== 统一异常处理抽象 ====================

class ExceptionSeverity(Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ExceptionCategory(Enum):
    NETWORK = "network"
    API = "api"
    DATABASE = "database"
    VALIDATION = "validation"
    BUSINESS = "business"
    SYSTEM = "system"


class RecoveryResult(Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


class AbstractExceptionHandler(ABC):
    """异常处理抽象接口"""

    @abstractmethod
    def handle(self, exception: Exception, context: Dict[str, Any] = None) -> RecoveryResult:
        pass

    @abstractmethod
    def register_recovery_handler(self, exception_type: type, handler: Callable):
        pass

    @abstractmethod
    def get_exception_stats(self) -> Dict[str, Any]:
        pass


class UnifiedExceptionHandler(AbstractExceptionHandler):
    """统一异常处理器"""

    def __init__(self, logger: AbstractLogger = None):
        self._logger = logger or StructuredLogger()
        self._recovery_handlers: Dict[type, Callable] = {}
        self._exception_stats: Dict[str, int] = {}
        self._recovery_attempts: Dict[str, int] = {}

        # 注册默认恢复处理器
        self._register_default_handlers()

    def _register_default_handlers(self):
        """注册默认恢复处理器"""
        from requests.exceptions import RequestException

        def network_recovery(exception: RequestException):
            self._logger.warning(f"Network error recovery attempt: {exception}")
            return RecoveryResult.PARTIAL

        self.register_recovery_handler(RequestException, network_recovery)

    def handle(self, exception: Exception, context: Dict[str, Any] = None) -> RecoveryResult:
        """处理异常"""
        exception_type = type(exception)
        context = context or {}

        # 记录异常
        self._logger.error(
            f"Exception: {exception_type.__name__}: {str(exception)}",
            category=ExceptionCategory.SYSTEM.value,
            severity=ExceptionSeverity.MEDIUM.value,
            **context
        )

        # 更新统计
        key = f"{exception_type.__name__}"
        self._exception_stats[key] = self._exception_stats.get(key, 0) + 1

        # 尝试恢复
        recovery_result = RecoveryResult.FAILED
        if exception_type in self._recovery_handlers:
            try:
                recovery_result = self._recovery_handlers[exception_type](exception)
                self._recovery_attempts[key] = self._recovery_attempts.get(key, 0) + 1

                if recovery_result == RecoveryResult.SUCCESS:
                    self._logger.info(f"Recovery successful for {exception_type.__name__}")
                elif recovery_result == RecoveryResult.PARTIAL:
                    self._logger.warning(f"Partial recovery for {exception_type.__name__}")
            except Exception as e:
                self._logger.error(f"Recovery failed: {e}")

        return recovery_result

    def register_recovery_handler(self, exception_type: type, handler: Callable):
        """注册恢复处理器"""
        self._recovery_handlers[exception_type] = handler
        self._logger.info(f"Registered recovery handler for {exception_type.__name__}")

    def get_exception_stats(self) -> Dict[str, Any]:
        """获取异常统计"""
        return {
            "exception_counts": self._exception_stats,
            "recovery_attempts": self._recovery_attempts
        }


# ==================== 统一配置验证抽象 ====================

class ValidationResult:
    """验证结果"""

    def __init__(self, valid: bool, errors: List[str] = None, warnings: List[str] = None):
        self.valid = valid
        self.errors = errors or []
        self.warnings = warnings or []

    def __bool__(self):
        return self.valid

    def add_error(self, error: str):
        self.errors.append(error)
        self.valid = False

    def add_warning(self, warning: str):
        self.warnings.append(warning)


class AbstractConfigValidator(ABC):
    """配置验证抽象接口"""

    @abstractmethod
    def validate(self, config: Dict[str, Any]) -> ValidationResult:
        pass

    @abstractmethod
    def validate_schema(self, config: Dict[str, Any], schema: Dict[str, Any]) -> ValidationResult:
        pass

    @abstractmethod
    def validate_dependencies(self, config: Dict[str, Any]) -> ValidationResult:
        pass


class UnifiedConfigValidator(AbstractConfigValidator):
    """统一配置验证器"""

    def __init__(self, logger: AbstractLogger = None):
        self._logger = logger or StructuredLogger()
        self._schemas: Dict[str, Dict[str, Any]] = {}

    def register_schema(self, name: str, schema: Dict[str, Any]):
        """注册验证Schema"""
        self._schemas[name] = schema

    def validate(self, config: Dict[str, Any]) -> ValidationResult:
        """完整配置验证"""
        result = ValidationResult(True)

        # Schema验证
        for schema_name, schema in self._schemas.items():
            schema_result = self.validate_schema(config, schema)
            if not schema_result:
                result.errors.extend(schema_result.errors)
                result.valid = False
            result.warnings.extend(schema_result.warnings)

        # 依赖验证
        dep_result = self.validate_dependencies(config)
        if not dep_result:
            result.errors.extend(dep_result.errors)
            result.valid = False
        result.warnings.extend(dep_result.warnings)

        return result

    def validate_schema(self, config: Dict[str, Any], schema: Dict[str, Any]) -> ValidationResult:
        """Schema验证"""
        result = ValidationResult(True)

        def validate_field(path: str, field_schema: Dict[str, Any], value: Any):
            path.split('.')[-1]

            # 必填检查
            if field_schema.get("required") and value is None:
                result.add_error(f"Missing required field: {path}")
                return

            if value is None:
                return

            # 类型检查
            expected_type = field_schema.get("type")
            if expected_type and not isinstance(value, expected_type):
                result.add_error(
                    f"Type mismatch for {path}: expected {expected_type.__name__}, got {type(value).__name__}"
                )
                return

            # 范围检查（仅对数值类型比较，避免 str/int 比较抛 TypeError）
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if "min" in field_schema and value < field_schema["min"]:
                    result.add_error(f"{path} {value} is less than minimum {field_schema['min']}")

                if "max" in field_schema and value > field_schema["max"]:
                    result.add_error(f"{path} {value} is greater than maximum {field_schema['max']}")

            # 枚举检查
            if "enum" in field_schema and value not in field_schema["enum"]:
                result.add_error(f"{path} {value} not in allowed values: {field_schema['enum']}")

            # 子对象检查
            if isinstance(value, dict) and "properties" in field_schema:
                for sub_field, sub_schema in field_schema["properties"].items():
                    validate_field(f"{path}.{sub_field}", sub_schema, value.get(sub_field))

            # 列表检查
            if isinstance(value, list) and "items" in field_schema:
                for i, item in enumerate(value):
                    validate_field(f"{path}[{i}]", field_schema["items"], item)

        # 遍历Schema验证
        for field_name, field_schema in schema.items():
            validate_field(field_name, field_schema, config.get(field_name))

        return result

    def validate_dependencies(self, config: Dict[str, Any]) -> ValidationResult:
        """依赖验证"""
        result = ValidationResult(True)

        # 检查交易配置依赖
        trading = config.get("trading", {})

        # 资金分配总和检查
        allocation_fields = [
            "scalping_allocation", "trend_allocation", "grid_allocation",
            "arbitrage_allocation", "spot_grid_allocation", "spot_martingale_allocation"
        ]
        total_allocation = sum(trading.get(f, 0) for f in allocation_fields)
        if abs(total_allocation - 1.0) > 0.01:
            result.add_error(f"Strategy allocation sum {total_allocation:.4f} != 1.0")

        # 资本比例总和检查
        trading_ratio = trading.get("trading_capital_ratio", 0)
        risk_reserve = trading.get("risk_reserve_ratio", 0)
        profit_reserve = trading.get("profit_reserve_ratio", 0)
        capital_sum = trading_ratio + risk_reserve + profit_reserve
        if abs(capital_sum - 1.0) > 0.01:
            result.add_error(f"Capital ratio sum {capital_sum:.4f} != 1.0")

        # 检查策略启用依赖
        strategies = config.get("strategies", {})
        for strategy_name, strategy_config in strategies.items():
            if strategy_config.get("enabled"):
                allocation_key = f"{strategy_name}_allocation"
                if trading.get(allocation_key, 0) == 0:
                    result.add_warning(
                        f"Strategy {strategy_name} is enabled but has 0 allocation"
                    )

        # 检查Redis配置依赖
        redis = config.get("redis", {})
        if redis.get("password") and not redis.get("password").startswith("${"):
            result.add_warning("Redis password is hardcoded, consider using environment variable")

        return result


# ==================== 统一事件总线 ====================

# 事件 ID 单调计数器（保证同类型事件在同一时刻仍唯一）
_event_id_counter = 0
_event_id_counter_lock = threading.Lock()


class Event:
    """事件对象"""

    def __init__(self, event_type: EventType, data: Dict[str, Any], timestamp: datetime = None):
        self.event_type = event_type
        self.data = data
        self.timestamp = timestamp or datetime.now()
        self.event_id = self._generate_event_id(event_type, self.timestamp)

    @staticmethod
    def _generate_event_id(event_type: EventType, timestamp: datetime) -> str:
        """生成唯一事件 ID：微秒时间戳 + 单调计数器，避免同秒事件 ID 冲突。"""
        global _event_id_counter
        with _event_id_counter_lock:
            _event_id_counter += 1
            seq = _event_id_counter
        return f"{event_type.value}_{int(timestamp.timestamp() * 1_000_000)}_{seq:06d}"


class AbstractEventBus(ABC):
    """事件总线抽象接口"""

    @abstractmethod
    def subscribe(self, event_type: EventType, handler: Callable):
        pass

    @abstractmethod
    def unsubscribe(self, event_type: EventType, handler: Callable):
        pass

    @abstractmethod
    async def publish(self, event: Event):
        pass

    @abstractmethod
    def publish_sync(self, event: Event):
        pass


class LocalEventBus(AbstractEventBus):
    """本地事件总线实现"""

    def __init__(self):
        self._subscribers: Dict[EventType, List[Callable]] = {}
        self._lock = threading.RLock()
        self._logger = StructuredLogger("event_bus")
        # P1: 可选持久化事件存储（默认 None = 不持久化，保持向后兼容）
        self._event_store = None

        logger.info("LocalEventBus initialized")

    def subscribe(self, event_type: EventType, handler: Callable):
        """订阅事件（线程安全）"""
        with self._lock:
            if event_type not in self._subscribers:
                self._subscribers[event_type] = []

            if handler not in self._subscribers[event_type]:
                self._subscribers[event_type].append(handler)
                self._logger.info(f"Subscribed to {event_type.value}")

    def unsubscribe(self, event_type: EventType, handler: Callable):
        """取消订阅（线程安全）"""
        with self._lock:
            if event_type in self._subscribers and handler in self._subscribers[event_type]:
                self._subscribers[event_type].remove(handler)
                self._logger.info(f"Unsubscribed from {event_type.value}")

    async def publish(self, event: Event):
        """异步发布事件"""
        self._persist(event)
        # 在锁内取订阅者快照，避免遍历期间并发修改订阅列表导致 RuntimeError
        with self._lock:
            handlers = list(self._subscribers.get(event.event_type, []))
        if not handlers:
            return

        for handler in handlers:
            try:
                if asyncio.iscoroutinefunction(handler):
                    await handler(event)
                else:
                    handler(event)
            except Exception as e:
                self._logger.error(f"Event handler error: {e}\n{traceback.format_exc()}")

    def publish_sync(self, event: Event):
        """同步发布事件"""
        self._persist(event)
        with self._lock:
            handlers = list(self._subscribers.get(event.event_type, []))
        if not handlers:
            return

        for handler in handlers:
            try:
                if asyncio.iscoroutinefunction(handler):
                    # 同步发布无法执行协程 handler，直接调用只会产生未等待的协程对象
                    self._logger.error(
                        f"Coroutine handler {handler} cannot run in publish_sync; "
                        f"use publish() or a sync handler"
                    )
                    continue
                handler(event)
            except Exception as e:
                self._logger.error(f"Event handler error: {e}\n{traceback.format_exc()}")

    def set_event_store(self, event_store) -> None:
        """P1: 注入持久化事件存储（可选）。注入后，所有 publish 的事件将追加落盘。"""
        self._event_store = event_store

    def _persist(self, event: Event) -> None:
        """P1: 将事件持久化到 EventStore（若已注入）。持久化失败不阻断发布主流程。"""
        if self._event_store is None:
            return
        try:
            symbol = event.data.get("symbol", "") if isinstance(event.data, dict) else ""
            self._event_store.append(
                event_type=event.event_type.value,
                data=event.data,
                event_id=event.event_id,
                timestamp=event.timestamp,
                source="event_bus",
                symbol=symbol,
            )
        except Exception as e:
            self._logger.error(f"Event persistence failed: {e}")

    def _dispatch_async(self, event: Event):
        """调度异步发布；无运行中的事件循环时降级为同步发布，避免 create_task 抛 RuntimeError。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.publish_sync(event)
            return

        task = loop.create_task(self.publish(event))
        # 捕获 publish 内部未处理的意外异常，避免 "Task exception was never retrieved"
        def _on_done(t):
            try:
                t.result()
            except Exception as e:
                self._logger.error(f"Event publish failed: {e}\n{traceback.format_exc()}")
        task.add_done_callback(_on_done)

    def publish_signal(self, signal_data: Dict[str, Any]):
        """便捷方法：发布信号事件"""
        event = Event(EventType.SIGNAL_GENERATED, signal_data)
        self._dispatch_async(event)

    def publish_order(self, order_data: Dict[str, Any]):
        """便捷方法：发布订单事件"""
        event_type = EventType.ORDER_PLACED if order_data.get("status") == "pending" else EventType.ORDER_FILLED
        event = Event(event_type, order_data)
        self._dispatch_async(event)

    def publish_cancel(self, order_data: Dict[str, Any]):
        """便捷方法：发布撤单事件（P3：撤单事件统一经事件总线投递并落盘）。"""
        event = Event(EventType.ORDER_CANCELLED, order_data)
        self._dispatch_async(event)

    def publish_risk_event(self, risk_data: Dict[str, Any]):
        """便捷方法：发布风控事件"""
        event = Event(EventType.RISK_EVENT, risk_data)
        self._dispatch_async(event)


# ==================== 统一抽象层入口 ====================

class UnifiedAbstractionLayer:
    """统一抽象层入口"""

    def __init__(self, config: Dict[str, Any] = None):
        self._logger = StructuredLogger("unified_layer")
        self._exception_handler = UnifiedExceptionHandler(self._logger)
        self._config_validator = UnifiedConfigValidator(self._logger)
        self._event_bus = LocalEventBus()

        # 注册默认配置Schema
        if config:
            self._register_default_schemas()

        logger.info("UnifiedAbstractionLayer initialized")

    def _register_default_schemas(self):
        """注册默认配置Schema"""
        trading_schema = {
            "total_capital": {
                "type": float,
                "required": True,
                "min": 10,
                "max": 1000000
            },
            "risk_per_trade": {
                "type": float,
                "required": True,
                "min": 0.001,
                "max": 0.1
            },
            "max_total_leverage": {
                "type": int,
                "required": True,
                "min": 1,
                "max": 125
            },
            "max_drawdown": {
                "type": float,
                "required": True,
                "min": 0.01,
                "max": 0.5
            }
        }

        self._config_validator.register_schema("trading", trading_schema)

    @property
    def logger(self) -> AbstractLogger:
        return self._logger

    @property
    def exception_handler(self) -> AbstractExceptionHandler:
        return self._exception_handler

    @property
    def config_validator(self) -> AbstractConfigValidator:
        return self._config_validator

    @property
    def event_bus(self) -> AbstractEventBus:
        return self._event_bus

    def validate_and_load_config(self, config: Dict[str, Any]) -> ValidationResult:
        """验证并加载配置"""
        result = self._config_validator.validate(config)

        if result:
            self._logger.info("Config validation passed", warnings=result.warnings)
        else:
            self._logger.error("Config validation failed", errors=result.errors)

        return result

    async def start(self):
        """启动统一抽象层"""
        self._logger.info("UnifiedAbstractionLayer starting")

    async def shutdown(self):
        """关闭统一抽象层"""
        self._logger.info("UnifiedAbstractionLayer shutting down")


# 全局单例
_unified_layer: Optional[UnifiedAbstractionLayer] = None
_unified_layer_lock = threading.Lock()


def get_unified_layer(config: Dict[str, Any] = None) -> UnifiedAbstractionLayer:
    """获取统一抽象层单例（线程安全）"""
    global _unified_layer

    if _unified_layer is None:
        with _unified_layer_lock:
            if _unified_layer is None:
                _unified_layer = UnifiedAbstractionLayer(config)

    return _unified_layer


def get_event_bus(config: Dict[str, Any] = None) -> AbstractEventBus:
    """获取事件总线单例
    
    从 UnifiedAbstractionLayer 获取事件总线实例，支持 DI 容器集成。
    
    Args:
        config: 可选配置，仅在首次调用时生效
        
    Returns:
        AbstractEventBus: 事件总线单例
        
    Example:
        >>> event_bus = get_event_bus()
        >>> event_bus.subscribe(EventType.ORDER_PLACED, handler)
        >>> event_bus.publish_sync(Event(EventType.ORDER_PLACED, {...}))
    """
    return get_unified_layer(config).event_bus
