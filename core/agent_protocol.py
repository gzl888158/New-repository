"""Agent 协议层：统一所有 Agent 的可观测接口。

所有 Agent（IntelligentTradingAgent / AllocationAgent / TradingRLAgent /
IntelligentAnalysisAgent / TopLevelAGICoordinator）通过结构化协议
（typing.Protocol）实现多态可观测性，无需显式继承。

协议方法：
  - get_agent_status() -> Dict[str, Any]  统一状态快照
  - is_healthy() -> bool                  健康布尔值

生命周期 Agent（有后台任务的）额外实现：
  - start() / stop()

聚合函数：
  - collect_agent_health(agents) -> Dict  一次收集所有 Agent 健康状态
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from loguru import logger


@runtime_checkable
class AgentProtocol(Protocol):
    """所有 Agent 必须满足的最小可观测协议。"""

    def get_agent_status(self) -> Dict[str, Any]:
        """返回统一格式的状态快照。

        必须包含：
          - agent_name: str
          - healthy: bool
          - timestamp: str (ISO 8601)
        可选包含：
          - metrics: Dict[str, Any]
          - error: Optional[str]
        """
        ...

    def is_healthy(self) -> bool:
        """返回当前健康状态布尔值。"""
        ...


@runtime_checkable
class LifecycleAgentProtocol(AgentProtocol, Protocol):
    """有后台任务生命周期的 Agent 协议。"""

    async def start(self) -> None:
        """启动 Agent 后台任务。"""
        ...

    async def stop(self) -> None:
        """停止 Agent 后台任务并清理资源。"""
        ...


def collect_agent_health(
    agents: Dict[str, Any],
    *,
    timeout_per_agent: float = 2.0,
) -> Dict[str, Any]:
    """一次收集所有 Agent 的健康状态，返回聚合视图。

    Args:
        agents: name -> agent instance 映射
        timeout_per_agent: 单个 Agent 状态采集超时（秒）

    Returns:
        {
            "timestamp": str,
            "total": int,
            "healthy": int,
            "unhealthy": int,
            "agents": {name: status_dict, ...},
        }
    """
    from datetime import datetime, timezone

    results: Dict[str, Any] = {}
    healthy_count = 0
    unhealthy_count = 0

    for name, agent in agents.items():
        start = time.monotonic()
        try:
            if hasattr(agent, "get_agent_status"):
                status = agent.get_agent_status()
            elif hasattr(agent, "get_health_status"):
                raw = agent.get_health_status()
                status = {
                    "agent_name": name,
                    "healthy": raw.get("is_healthy", raw.get("health") == "healthy"),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "metrics": raw,
                }
            elif hasattr(agent, "get_stats"):
                raw = agent.get_stats()
                status = {
                    "agent_name": name,
                    "healthy": True,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "metrics": raw,
                }
            elif hasattr(agent, "get_status"):
                raw = agent.get_status()
                status = {
                    "agent_name": name,
                    "healthy": True,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "metrics": raw,
                }
            else:
                status = {
                    "agent_name": name,
                    "healthy": False,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "error": "no status interface",
                }

            elapsed = time.monotonic() - start
            if elapsed > timeout_per_agent:
                status["slow_response"] = True
                status["response_seconds"] = round(elapsed, 3)
                logger.warning(
                    f"Agent '{name}' status collection took {elapsed:.2f}s "
                    f"(threshold {timeout_per_agent}s)"
                )

            if status.get("healthy"):
                healthy_count += 1
            else:
                unhealthy_count += 1
            results[name] = status

        except Exception as exc:
            unhealthy_count += 1
            results[name] = {
                "agent_name": name,
                "healthy": False,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "error": str(exc),
            }
            logger.warning(f"Agent '{name}' health collection failed: {exc}")

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total": len(agents),
        "healthy": healthy_count,
        "unhealthy": unhealthy_count,
        "agents": results,
    }


__all__ = [
    "AgentProtocol",
    "LifecycleAgentProtocol",
    "collect_agent_health",
]
