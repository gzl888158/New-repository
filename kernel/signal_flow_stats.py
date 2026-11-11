"""兼容 shim：实现已迁移至 kernel.signal_funnel（信号漏斗声明 + 持久化），本模块保留原导入路径。"""
from kernel.signal_funnel import (FUNNEL_STAGES, GATE_LAYERS, SignalFlowStats,
                                  flush_signal_flow_stats, get_signal_flow_stats,
                                  record_signal_flow_event)

__all__ = ["FUNNEL_STAGES", "GATE_LAYERS", "SignalFlowStats", "flush_signal_flow_stats",
           "get_signal_flow_stats", "record_signal_flow_event"]
