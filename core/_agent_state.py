"""
AgentStateMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import json
import threading
from datetime import datetime
from typing import Any, Dict
from loguru import logger
from core._agent_shared import AgentHealth


class AgentStateMixin:

    # ========== P12: 状态持久化 ==========

    def _save_state(self) -> bool:
        """持久化智能体状态到磁盘

        保存内容：
        - 黑名单 (symbol_blacklist)
        - 策略暂停 (strategy_pause)
        - 学习参数 (learned_params)
        - 学习周期计数 (learning_epoch)
        - 符号详细统计 (symbol_detailed_stats)
        - 策略表现 (strategy_performance)
        - 时段风险配置 (high_risk_hours, medium_risk_hours)
        - 决策统计 (decision_stats)
        - 健康状态 (health)
        """
        try:
            state = {
                "version": self.STATE_VERSION,
                "saved_at": datetime.now().isoformat(),
                "blacklist": {
                    symbol: {
                        "reason": info["reason"],
                        "until": info["until"].isoformat(),
                        "added_at": info["added_at"].isoformat() if isinstance(info["added_at"], datetime) else info["added_at"],
                    }
                    for symbol, info in self._symbol_blacklist.items()
                    if info.get("until") and info["until"] > datetime.now()
                },
                "blacklist_overrides": sorted(self._blacklist_overrides),
                "whitelist": {
                    symbol: {
                        "reason": info.get("reason", ""),
                        "updated_at": info["updated_at"].isoformat() if isinstance(info.get("updated_at"), datetime) else info.get("updated_at"),
                        "stats": info.get("stats", {}),
                        "seeded": info.get("seeded", False),
                    }
                    for symbol, info in self._symbol_whitelist.items()
                },
                "strategy_pause": {
                    name: {
                        "reason": info["reason"],
                        "until": info["until"].isoformat(),
                        "paused_at": info["paused_at"].isoformat() if isinstance(info["paused_at"], datetime) else info["paused_at"],
                    }
                    for name, info in self._strategy_pause.items()
                },
                "learned_params": dict(self._learned_params),
                "learning_epoch": self._learning_epoch,
                "last_learning_time": self._last_learning_time.isoformat() if self._last_learning_time != datetime.min else None,
                "high_risk_hours": sorted(list(self._high_risk_hours)),
                "medium_risk_hours": sorted(list(self._medium_risk_hours)),
                "decision_stats": {
                    "total_audits": self._decision_stats.total_audits,
                    "approved": self._decision_stats.approved,
                    "rejected": self._decision_stats.rejected,
                    "reduced": self._decision_stats.reduced,
                    "delayed": self._decision_stats.delayed,
                    "consecutive_rejections": self._decision_stats.consecutive_rejections,
                    "rejection_rate_1h": self._decision_stats.rejection_rate_1h,
                    "rejection_reasons": dict(self._decision_stats.rejection_reasons),
                },
                "health": self._health.value,
                "last_reset_time": self._last_reset_time.isoformat() if self._last_reset_time != datetime.min else None,
                "last_market_update": self._last_market_update.isoformat() if self._last_market_update != datetime.min else None,
                # P2-12: 策略退出状态
                "strategy_exit": {
                    name: {
                        "reason": info["reason"],
                        "exited_at": info["exited_at"].isoformat(),
                        "cumulative_pnl": info["cumulative_pnl"],
                        "recovery_count": info["recovery_count"],
                    }
                    for name, info in self._strategy_exit.items()
                },
                "strategy_recovery_count": dict(self._strategy_recovery_count),
                # P2-12: 恢复观察期（grace 期），仅持久化未过期项
                "reinstate_grace_until": {
                    name: until.isoformat()
                    for name, until in self._reinstate_grace_until.items()
                    if until > datetime.now()
                },
            }

            # 确保目录存在
            self._state_path.parent.mkdir(parents=True, exist_ok=True)

            # 原子写入：先写临时文件，再重命名
            tmp_path = self._state_path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, ensure_ascii=False, default=str)
            tmp_path.replace(self._state_path)

            logger.debug(f"P12: Agent state saved ({len(self._symbol_blacklist)} blacklist, "
                         f"{len(self._strategy_pause)} paused, "
                         f"{len(self._strategy_exit)} exited, "
                         f"{len(self._learned_params)} learned params)")
            return True
        except Exception as e:
            logger.error(f"P12: Failed to save agent state: {e}")
            return False

    def _deferred_save_state(self) -> None:
        """P2b: 非阻塞状态持久化 —— 在后台守护线程中执行 _save_state，避免阻塞调用方。

        使用 _save_in_progress 标志防止多个 deferred save 并发堆积（文件原子写入本身是安全的，
        但序列化大字典会浪费 CPU）。上一次 save 仍在运行时直接跳过，下次 audit_signal 触发时会重试。
        """
        if self._save_in_progress:
            return
        self._save_in_progress = True

        def _bg_save():
            try:
                self._save_state()
            except Exception as e:
                logger.debug(f"Deferred save_state failed (non-critical): {e}")
            finally:
                self._save_in_progress = False

        t = threading.Thread(target=_bg_save, daemon=True, name="agent-deferred-save")
        t.start()

    def _migrate_state(self, state: Dict[str, Any], saved_version: int) -> Dict[str, Any]:
        """将旧版本持久化状态升级到当前 STATE_VERSION。

        采用顺序增量迁移：每一步补齐该版本引入的默认键，避免旧文件缺失字段时
        在 _load_state 中触发 KeyError。任何异常都回退为原始 state（保持向后兼容），
        绝不因迁移失败而使加载崩溃。
        """
        if not isinstance(state, dict):
            return {}

        migrated = dict(state)
        try:
            version = int(saved_version)
        except (TypeError, ValueError):
            version = 0

        while version < self.STATE_VERSION:
            if version < 1:
                # v0 -> v1: 基础容器键
                migrated.setdefault("blacklist", {})
                migrated.setdefault("strategy_pause", {})
                migrated.setdefault("learned_params", {})
                migrated.setdefault("learning_epoch", 0)
                migrated.setdefault("high_risk_hours", [])
                migrated.setdefault("medium_risk_hours", [])
            if version < 2:
                # v1 -> v2: P2-12 策略退出/恢复相关键 + 正期望白名单
                migrated.setdefault("whitelist", {})
                migrated.setdefault("strategy_exit", {})
                migrated.setdefault("strategy_recovery_count", {})
                migrated.setdefault("reinstate_grace_until", {})
            version += 1

        migrated["version"] = self.STATE_VERSION
        return migrated

    def _load_state(self) -> bool:
        """从磁盘加载持久化状态"""
        try:
            if not self._state_path.exists():
                logger.info("P12: No saved state found, starting fresh")
                return False

            with open(self._state_path, "r", encoding="utf-8") as f:
                state = json.load(f)

            saved_version = state.get("version", 0)
            if saved_version < self.STATE_VERSION:
                state = self._migrate_state(state, saved_version)
                logger.info(
                    f"P12: State migrated from v{saved_version} to v{self.STATE_VERSION}"
                )

            saved_at = state.get("saved_at", "unknown")
            logger.info(f"P12: Loading agent state saved at {saved_at}")

            # 恢复人工解禁豁免集
            self._blacklist_overrides = set(state.get("blacklist_overrides", []) or [])

            self._restore_blacklists(state, saved_at)
            self._restore_strategy_pause(state, saved_at)
            self._restore_learning_state(state)
            self._restore_risk_hours(state)
            self._restore_decision_stats(state)
            self._restore_health_and_times(state)
            self._restore_exit_state(state, saved_at)

            logger.info(f"P12: State loaded: {len(self._symbol_blacklist)} blacklist, "
                        f"{len(self._strategy_pause)} paused, "
                        f"{len(self._strategy_exit)} exited, "
                        f"{len(self._learned_params)} learned params, "
                        f"epoch={self._learning_epoch}, health={self._health.value}")

            # P30: 如果黑名单为空，从数据库初始化黑名单
            if not self._symbol_blacklist:
                self._init_blacklist_from_db()

            return True
        except json.JSONDecodeError as e:
            logger.warning(f"P12: Corrupted state file, starting fresh: {e}")
            # P30: 即使状态文件损坏，也从数据库初始化黑名单
            self._init_blacklist_from_db()
            return False
        except Exception as e:
            logger.error(f"P12: Failed to load agent state: {e}")
            # P30: 即使状态加载失败，也从数据库初始化黑名单
            self._init_blacklist_from_db()
            return False

    def _restore_blacklists(self, state, saved_at) -> None:
        # 恢复黑名单
        for symbol, info in state.get("blacklist", {}).items():
            try:
                until = datetime.fromisoformat(info["until"])
                if until > datetime.now():
                    self._symbol_blacklist[symbol] = {
                        "reason": info.get("reason", "saved"),
                        "until": until,
                        "added_at": datetime.fromisoformat(info.get("added_at", saved_at)) if info.get("added_at") else datetime.now(),
                    }
            except (ValueError, KeyError):
                pass

        # 恢复正期望白名单
        for symbol, info in state.get("whitelist", {}).items():
            try:
                updated_at = info.get("updated_at")
                if isinstance(updated_at, str):
                    updated_at = datetime.fromisoformat(updated_at)
                self._symbol_whitelist[symbol] = {
                    "reason": info.get("reason", ""),
                    "updated_at": updated_at if isinstance(updated_at, datetime) else datetime.now(),
                    "stats": info.get("stats", {}),
                    "seeded": info.get("seeded", False),
                }
            except (ValueError, KeyError):
                pass

    def _restore_strategy_pause(self, state, saved_at) -> None:
        # 恢复策略暂停
        for name, info in state.get("strategy_pause", {}).items():
            try:
                until = datetime.fromisoformat(info["until"])
                if until > datetime.now():
                    self._strategy_pause[name] = {
                        "reason": info.get("reason", "saved"),
                        "until": until,
                        "paused_at": datetime.fromisoformat(info.get("paused_at", saved_at)) if info.get("paused_at") else datetime.now(),
                    }
            except (ValueError, KeyError):
                pass

    def _restore_learning_state(self, state) -> None:
        # 恢复学习参数
        self._learned_params = state.get("learned_params", {})
        self._learning_epoch = state.get("learning_epoch", 0)
        # P0: 加载后立即纠正跌破硬约束的历史坏值（如 scalping=0.12 / grid=0.3）
        self._clamp_learned_signal_quality()

        # 恢复学习时间
        last_lt = state.get("last_learning_time")
        if last_lt:
            try:
                self._last_learning_time = datetime.fromisoformat(last_lt)
            except ValueError:
                self._last_learning_time = datetime.min

    def _restore_risk_hours(self, state) -> None:
        # 恢复时段风险
        high_risk = state.get("high_risk_hours", [])
        if high_risk:
            self._high_risk_hours = set(high_risk)
        medium_risk = state.get("medium_risk_hours", [])
        if medium_risk:
            self._medium_risk_hours = set(medium_risk)

    def _restore_decision_stats(self, state) -> None:
        # 恢复决策统计
        ds = state.get("decision_stats", {})
        if ds:
            self._decision_stats.total_audits = ds.get("total_audits", 0)
            self._decision_stats.approved = ds.get("approved", 0)
            self._decision_stats.rejected = ds.get("rejected", 0)
            self._decision_stats.reduced = ds.get("reduced", 0)
            self._decision_stats.delayed = ds.get("delayed", 0)
            self._decision_stats.consecutive_rejections = ds.get("consecutive_rejections", 0)
            self._decision_stats.rejection_rate_1h = ds.get("rejection_rate_1h", 0.0)
            rr = ds.get("rejection_reasons", {})
            if isinstance(rr, dict):
                self._decision_stats.rejection_reasons = rr

    def _restore_health_and_times(self, state) -> None:
        # 恢复健康状态
        health_val = state.get("health", "healthy")
        try:
            self._health = AgentHealth(health_val)
        except ValueError:
            self._health = AgentHealth.HEALTHY

        # 恢复重置时间
        last_reset = state.get("last_reset_time")
        if last_reset:
            try:
                self._last_reset_time = datetime.fromisoformat(last_reset)
            except ValueError:
                pass

        # 恢复市场更新时间
        last_mu = state.get("last_market_update")
        if last_mu:
            try:
                self._last_market_update = datetime.fromisoformat(last_mu)
            except ValueError:
                pass

    def _restore_exit_state(self, state, saved_at) -> None:
        # P2-12: 恢复策略退出状态
        for name, info in state.get("strategy_exit", {}).items():
            try:
                self._strategy_exit[name] = {
                    "reason": info.get("reason", "saved"),
                    "exited_at": datetime.fromisoformat(info.get("exited_at", saved_at)),
                    "cumulative_pnl": info.get("cumulative_pnl", 0.0),
                    "recovery_count": info.get("recovery_count", 0),
                }
            except (ValueError, KeyError):
                pass

        # P2-12: 恢复自动恢复计数
        self._strategy_recovery_count = state.get("strategy_recovery_count", {})

        # P2-12: 恢复观察期（grace 期），仅加载未过期项
        for name, until_str in state.get("reinstate_grace_until", {}).items():
            try:
                until = datetime.fromisoformat(until_str)
                if until > datetime.now():
                    self._reinstate_grace_until[name] = until
            except (ValueError, TypeError):
                pass
