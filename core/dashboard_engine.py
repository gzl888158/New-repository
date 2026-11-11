"""兼容 shim：展示层引擎已迁至 dashboard/engine.py（P1-3 分层修正）。

展示数据聚合不应放在 core 包（core 只承载基础设施与编排）。为保持既有
`from core.dashboard_engine import ...` 调用方（dashboard_api 入口、归档脚本）
零改动，这里仅做 re-export；新代码请直接 `from dashboard.engine import ...`。
"""

from dashboard.engine import *  # noqa: F401,F403
from dashboard.engine import DashboardEngine  # noqa: F401
