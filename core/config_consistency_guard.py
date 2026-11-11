"""兼容 shim：与 configs.config_consistency_guard 为同一模块对象（P2-3 解环）。"""
import sys as _sys

from configs import config_consistency_guard as _impl

_sys.modules[__name__] = _impl
