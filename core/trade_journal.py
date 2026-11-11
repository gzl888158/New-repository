"""兼容 shim：与 data.trade_journal 为同一模块对象（P2-3 解环）。"""
import sys as _sys

from data import trade_journal as _impl

_sys.modules[__name__] = _impl
