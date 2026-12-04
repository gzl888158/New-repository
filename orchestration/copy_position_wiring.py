"""在 orchestration 层组合带单持仓分析，保持 services 包依赖方向冻结。"""
from analysis.copy_position_metrics import build_position_metrics
from core.okx_copy_client import OkxCopyClient
from services.copy_position_analysis import CopyPositionAnalysisService


def build_copy_position_analysis(scheduler) -> CopyPositionAnalysisService:
    client = OkxCopyClient(scheduler.config, okx_client=scheduler.okx_client)
    return CopyPositionAnalysisService(
        scheduler.config, client=client, metrics_builder=build_position_metrics)
