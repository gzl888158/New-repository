"""兼容 shim：与 kernel.apm_monitor 为同一模块对象（P2-3 解环）。"""
import sys as _sys

from kernel import apm_monitor as _impl

_sys.modules[__name__] = _impl
