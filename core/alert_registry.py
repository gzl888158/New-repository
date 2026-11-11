"""兼容 shim：与 monitoring.alert_registry 为同一模块对象（P2-3 解环）。"""
import sys as _sys

from monitoring import alert_registry as _impl

_sys.modules[__name__] = _impl
