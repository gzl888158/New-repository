"""兼容 shim：与 kernel.event_id 为同一模块对象（P0-4 依赖解耦）。"""
import sys as _sys

from kernel import event_id as _impl

_sys.modules[__name__] = _impl
