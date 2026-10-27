"""
AgentBlacklistMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple, Set
from loguru import logger
from risk.blacklist_policy import (
    graded_blacklist_days,
)
from core._agent_shared import (
    _safe_float,
    _safe_int,
)


class AgentBlacklistMixin:

    # ========== P11-1: 币种×策略黑名单管理 ==========

    @staticmethod
    def _make_blacklist_key(symbol: str, strategy_name: str = None) -> str:
        """构造黑名单键。

        - strategy_name 为空 → 全局币种键（symbol），对所有策略生效
        - strategy_name 非空 → 复合键 symbol|strategy，仅对该策略生效
        """
        if strategy_name:
            return f"{symbol}|{strategy_name}"
        return symbol

    @staticmethod
    def _parse_blacklist_key(key: str) -> Tuple[str, Optional[str]]:
        """解析黑名单键，返回 (symbol, strategy_name)。

        全局键无 | → strategy_name 为 None；复合键含 | → 拆分为 symbol 与 strategy。
        """
        if "|" in key:
            symbol, strategy = key.split("|", 1)
            return symbol, strategy
        return key, None

    def _apply_p0_hard_blacklist(self):
        """P0 止血：对已确认负期望的符号实施确定性硬黑名单。

        数据依据 data/reports/daily_report_2026-08-17.json 及 trades 表近 7 天统计：
        - UNI-USDT-SWAP 13 笔 -0.071 USDT（网格负期望）
        - AVAX-USDT-SWAP 22 笔 -0.3584 USDT，胜率 9.1%（网格负期望）

        P2（近7天全亏，全局拉黑，对所有策略生效）：
        - SUI-USDT-SWAP scalping 11 笔 -1.77 USDT（含手续费）
        - IOST-USDT-SWAP short -1.11 USDT
        - MINA-USDT-SWAP short -0.34 USDT

        自动学习黑名单（_learn_from_history）因历史口径未及时覆盖这些符号，
        故在此直接写入，保证止血不依赖 6h 学习周期。待 P1 正期望白名单落地后
        移除本硬编码。
        """
        now = datetime.now()
        hard_stops = {
            "UNI-USDT-SWAP|grid": ("P0止血: 网格负期望 (8/17 13笔 -0.071 USDT)", 2),
            "AVAX-USDT-SWAP|grid": ("P0止血: 网格负期望 (近7天 22笔 -0.3584 USDT, 胜率9.1%)", 2),
            "SUI-USDT-SWAP": ("P2拉黑: 7天全亏 (scalping 11笔 -1.77 USDT)", 7),
            "IOST-USDT-SWAP": ("P2拉黑: 7天全亏 (short -1.11 USDT)", 7),
            "MINA-USDT-SWAP": ("P2拉黑: 7天全亏 (short -0.34 USDT)", 7),
        }
        applied = False
        for key, (reason, days) in hard_stops.items():
            if key in self._blacklist_overrides:
                continue  # 人工解禁豁免：不再重新拉黑
            existing = self._symbol_blacklist.get(key)
            if existing and existing.get("until") and existing["until"] > now:
                continue
            self._symbol_blacklist[key] = {
                "reason": reason,
                "until": now + timedelta(days=days),
                "added_at": now,
            }
            logger.warning(f"P0止血: {key} 硬黑名单 {days}d: {reason}")
            applied = True
        if applied:
            self._save_state()

    def add_symbol_to_blacklist(self, symbol: str, reason: str, days: int = None,
                                strategy_name: str = None):
        """将币种（或 币种×策略）加入黑名单"""
        if days is None:
            days = self._symbol_blacklist_days
        key = self._make_blacklist_key(symbol, strategy_name)
        if key in self._blacklist_overrides:
            return  # 人工解禁豁免：自动学习不得重新拉黑
        self._symbol_blacklist[key] = {
            "reason": reason,
            "until": datetime.now() + timedelta(days=days),
            "added_at": datetime.now(),
        }
        logger.warning(f"P11-1: {key} added to blacklist for {days}d: {reason}")
        self._save_state()

    def remove_symbol_from_blacklist(self, symbol: str, strategy_name: str = None):
        """手动移除黑名单（记为永久豁免，自动学习/P0 硬编码不再重新拉黑）"""
        key = self._make_blacklist_key(symbol, strategy_name)
        self._blacklist_overrides.add(key)
        if key in self._symbol_blacklist:
            del self._symbol_blacklist[key]
        logger.info(f"P11-1: {key} manually removed from blacklist (override recorded)")
        self._save_state()

    def is_symbol_blacklisted(self, symbol: str, strategy_name: str = None) -> bool:
        """检查币种（或 币种×策略）是否在黑名单中"""
        if strategy_name:
            key = self._make_blacklist_key(symbol, strategy_name)
            if key in self._symbol_blacklist:
                return self._symbol_blacklist[key]["until"] > datetime.now()
        # 全局键兜底
        if symbol in self._symbol_blacklist:
            return self._symbol_blacklist[symbol]["until"] > datetime.now()
        return False

    def get_blacklist(self) -> Dict[str, Dict]:
        """获取完整黑名单（键为 symbol 或 symbol|strategy）"""
        result = {}
        for key, info in self._symbol_blacklist.items():
            if info["until"] > datetime.now():
                symbol, strategy = self._parse_blacklist_key(key)
                result[key] = {
                    "symbol": symbol,
                    "strategy": strategy,
                    "reason": info["reason"],
                    "until": info["until"].isoformat(),
                    "remaining_hours": (info["until"] - datetime.now()).total_seconds() / 3600,
                }
        return result

    def get_global_blacklisted_symbols(self) -> set:
        """返回全局拉黑（对所有策略生效）的币种集合，供平仓兜底使用"""
        symbols = set()
        for key, info in self._symbol_blacklist.items():
            if info["until"] <= datetime.now():
                continue
            symbol, strategy = self._parse_blacklist_key(key)
            if strategy is None:
                symbols.add(symbol)
        return symbols

    def get_blacklisted_strategy_pairs(self) -> set:
        """返回被拉黑的 (symbol, strategy) 复合对集合"""
        pairs = set()
        for key, info in self._symbol_blacklist.items():
            if info["until"] <= datetime.now():
                continue
            symbol, strategy = self._parse_blacklist_key(key)
            if strategy is not None:
                pairs.add((symbol, strategy))
        return pairs

    def _init_symbol_blacklist_config(self) -> None:
        """#12: 币种黑名单配置初始化（抽离自 __init__，遵守复杂度冻结）。

        小账户发丝扳机修复——5 笔/-0.30U 旧规在 114U 账户上 1.3% 回撤即封唯一
        交易币一天。最小样本提至 20，亏损阈值按权益比例（默认 2%），时长分级冷却。
        """
        self._symbol_blacklist_threshold = self._config.get("symbol_blacklist_pnl_threshold", -100)
        self._symbol_blacklist_days = self._config.get("symbol_blacklist_days", 1)
        self._symbol_blacklist_min_trades = int(self._config.get("symbol_blacklist_min_trades", 20))
        self._symbol_blacklist_small_loss_pct = float(
            self._config.get("symbol_blacklist_small_account_loss_pct", 0.02)
        )
        _tier_cfg = self._config.get("symbol_blacklist_tier_hours", [2, 6, 24])
        try:
            self._symbol_blacklist_tier_hours = (
                tuple(float(x) for x in _tier_cfg)
                if isinstance(_tier_cfg, (list, tuple)) and len(_tier_cfg) == 3
                else (2.0, 6.0, 24.0)
            )
        except (TypeError, ValueError):
            self._symbol_blacklist_tier_hours = (2.0, 6.0, 24.0)

    def _resolve_blacklist_days(self, total_pnl: float, threshold: float,
                                is_small_account: bool) -> float:
        """#12: 拉黑时长裁决——小账户按亏损/阈值倍数分级（2h/6h/24h），大账户保留 1/2/3 天。"""
        if is_small_account:
            return graded_blacklist_days(
                total_pnl, threshold, self._symbol_blacklist_tier_hours)
        if total_pnl < -1000:
            return 3
        if total_pnl < -500:
            return 2
        return self._symbol_blacklist_days

    def get_active_blacklist_symbols(self) -> set:
        """#12: 返回当前生效黑名单涉及的全部合约 symbol（含全局键与 币×策略 键）。

        供 CapitalAdaptiveAllocator 在 AUTO 聚焦时递补避开，解开「唯一聚焦币被
        拉黑 → 其他币 symbol_not_focused → 全系统零开单」死锁。
        """
        now = datetime.now()
        return {
            str(key).split("|", 1)[0]
            for key, info in self._symbol_blacklist.items()
            if info.get("until", now) > now
        }

    # ========== P1: 正期望符号白名单管理 ==========

    def _apply_p1_initial_whitelist(self):
        """P1: 初始正期望符号白名单种子。

        数据依据 docs/enterprise_profit_strategy.md Section 5.5 与实盘统计：
        OP-USDT-SWAP 46 笔 +0.107 USDT 为当前唯一明确达标的正期望符号。
        6h 学习周期 rebuild_whitelist() 落地后会自动覆盖本种子。
        """
        now = datetime.now()
        seeds = {
            "OP-USDT-SWAP": {
                "reason": "P1种子: 46笔 +0.107 USDT 正期望",
                "updated_at": now,
                "stats": {
                    "count": 46,
                    "win_rate": None,
                    "total_pnl": 0.107,
                    "profit_factor": None,
                },
                "seeded": True,
            },
        }
        applied = False
        for symbol, info in seeds.items():
            if symbol in self._symbol_whitelist:
                continue
            self._symbol_whitelist[symbol] = info
            logger.info(f"P1: {symbol} 加入初始白名单种子")
            applied = True
        if applied:
            self._save_state()

    def get_whitelisted_symbols(self) -> Set[str]:
        """返回当前正期望白名单符号集合（供 RegimeGate 查询）。"""
        return set(self._symbol_whitelist.keys())

    def is_symbol_whitelisted(self, symbol: str) -> bool:
        """检查符号是否在正期望白名单中。"""
        return symbol in self._symbol_whitelist

    def get_whitelist(self) -> Dict[str, Dict]:
        """获取完整白名单信息。"""
        result = {}
        for symbol, info in self._symbol_whitelist.items():
            updated_at = info.get("updated_at")
            result[symbol] = {
                "reason": info.get("reason", ""),
                "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else updated_at,
                "stats": info.get("stats", {}),
                "seeded": info.get("seeded", False),
            }
        return result

    def rebuild_whitelist(self, trade_records: List[Dict]) -> Dict[str, Any]:
        """P1: 基于近 7 天交易记录重建正期望符号白名单。

        入榜条件（Section 5.5）：
            count >= whitelist_min_trades 且 total_pnl > 0 且
            (win_rate > whitelist_min_win_rate 或 profit_factor > whitelist_min_profit_factor)
        摘牌条件：
            total_pnl < 0 或 max_consecutive_losses >= whitelist_max_consecutive_losses

        Args:
            trade_records: get_recent_trades(limit=1000) 返回的交易记录列表。
        Returns:
            {"added": [...], "removed": [...], "whitelist": {...}}
        """
        now = datetime.now()
        cutoff_7d = now - timedelta(days=7)

        min_trades = _safe_int(self._config.get("whitelist_min_trades"), 5)
        min_win_rate = _safe_float(self._config.get("whitelist_min_win_rate"), 0.40)
        min_profit_factor = _safe_float(self._config.get("whitelist_min_profit_factor"), 1.2)
        max_consecutive_losses = _safe_int(self._config.get("whitelist_max_consecutive_losses"), 5)

        # 按 symbol 聚合近 7 天交易统计
        symbol_stats: Dict[str, Dict] = {}
        for tr in trade_records or []:
            try:
                exit_time = tr.get("exit_time")
                if isinstance(exit_time, str):
                    exit_time = datetime.fromisoformat(exit_time)
                if exit_time is None or exit_time < cutoff_7d:
                    continue
                symbol = tr.get("symbol", "")
                if not symbol:
                    continue
                pnl = _safe_float(tr.get("pnl_usdt"), 0.0)
                bool(tr.get("win", False))

                s = symbol_stats.setdefault(symbol, {
                    "count": 0, "wins": 0, "losses": 0,
                    "gross_profit": 0.0, "gross_loss": 0.0, "total_pnl": 0.0,
                    "consecutive_losses": 0, "max_consecutive_losses": 0,
                })
                s["count"] += 1
                s["total_pnl"] += pnl
                if pnl > 0:
                    s["wins"] += 1
                    s["gross_profit"] += pnl
                    s["consecutive_losses"] = 0
                else:
                    s["losses"] += 1
                    s["gross_loss"] += abs(pnl)
                    s["consecutive_losses"] += 1
                    s["max_consecutive_losses"] = max(
                        s["max_consecutive_losses"], s["consecutive_losses"]
                    )
            except (ValueError, TypeError):
                continue

        new_whitelist: Dict[str, Dict] = {}
        for symbol, s in symbol_stats.items():
            if s["count"] < min_trades:
                continue
            win_rate = s["wins"] / s["count"] if s["count"] > 0 else 0.0
            if s["gross_loss"] > 0:
                profit_factor = s["gross_profit"] / s["gross_loss"]
            elif s["gross_profit"] > 0:
                profit_factor = float("inf")
            else:
                profit_factor = 0.0

            qualifies = (
                s["total_pnl"] > 0
                and (win_rate > min_win_rate or profit_factor > min_profit_factor)
            )
            if qualifies and s["max_consecutive_losses"] < max_consecutive_losses:
                new_whitelist[symbol] = {
                    "reason": (
                        f"P1: 7d {s['count']}笔 pnl={s['total_pnl']:.4f} "
                        f"wr={win_rate:.2f} pf={profit_factor:.2f}"
                    ),
                    "updated_at": now,
                    "stats": {
                        "count": s["count"],
                        "win_rate": win_rate,
                        "total_pnl": s["total_pnl"],
                        "profit_factor": None if profit_factor == float("inf") else profit_factor,
                    },
                    "seeded": False,
                }

        # 摘牌：对已在白名单但近 7 天转负或连续亏损达标的符号移除
        added: List[str] = []
        removed: List[str] = []
        for symbol in list(self._symbol_whitelist.keys()):
            s = symbol_stats.get(symbol)
            if s is None:
                # 近 7 天无交易：保留，避免频繁抖动
                continue
            if s["total_pnl"] < 0 or s["max_consecutive_losses"] >= max_consecutive_losses:
                del self._symbol_whitelist[symbol]
                removed.append(symbol)

        # 入榜：合并新达标符号
        for symbol, info in new_whitelist.items():
            if symbol not in self._symbol_whitelist:
                self._symbol_whitelist[symbol] = info
                added.append(symbol)

        if added or removed:
            self._save_state()
            logger.info(
                f"P1: 白名单重排 +{len(added)} -{len(removed)}: "
                f"新增={added} 摘牌={removed}"
            )

        return {
            "added": added,
            "removed": removed,
            "whitelist": self.get_whitelist(),
        }

    def _init_blacklist_from_db(self):
        """P30: 从SQLite数据库初始化黑名单

        在系统重启后，从持久化的交易记录中分析各币种表现，
        自动将证明亏损的币种加入黑名单。
        这解决了重启后内存清空导致黑名单丢失的问题。
        """
        db_path = os.path.join("data", "trading.db")
        if not os.path.exists(db_path):
            logger.debug("P30: No trading database found, skipping blacklist init")
            return

        try:
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # 查询所有已平仓交易的 币种×策略 统计（trades.pnl_usdt 为扣除手续费后的净盈亏）
            # P0: 复合维度黑名单，排除持仓同步类非交易策略
            rows = conn.execute(
                "SELECT symbol, strategy_name, COUNT(*) as cnt, SUM(pnl_usdt) as total_pnl, "
                "SUM(fees) as total_fees, "
                "SUM(CASE WHEN pnl_usdt > 0 THEN 1 ELSE 0 END) as wins "
                "FROM trades WHERE strategy_name IS NOT NULL "
                "AND strategy_name NOT IN ('sync', 'unknown', '') "
                "GROUP BY symbol, strategy_name ORDER BY total_pnl ASC"
            ).fetchall()

            # P31: 查询近24小时各 币种×策略 表现，用于豁免近期恢复的币种
            recent_rows = conn.execute(
                "SELECT symbol, strategy_name, SUM(pnl_usdt) as recent_pnl, COUNT(*) as recent_cnt, "
                "SUM(CASE WHEN pnl_usdt > 0 THEN 1 ELSE 0 END) as recent_wins "
                "FROM trades "
                "WHERE replace(exit_time, 'T', ' ') > datetime('now', 'localtime', '-24 hours') "
                "AND strategy_name IS NOT NULL "
                "AND strategy_name NOT IN ('sync', 'unknown', '') "
                "GROUP BY symbol, strategy_name"
            ).fetchall()
            recent_stats = {}
            for r in recent_rows:
                rkey = self._make_blacklist_key(r['symbol'], r['strategy_name'])
                recent_stats[rkey] = {
                    'pnl': r['recent_pnl'] or 0,
                    'cnt': r['recent_cnt'] or 0,
                    'wins': r['recent_wins'] or 0
                }

            # 账户规模判断——用 total_capital 精确判定（<100 微账户 / <500 小账户）
            # P0: 原 total_abs_pnl<10 启发式会被单笔大额亏损（如 AVAX|scalping -12.88）误导，改用账户权益
            equity = self._config.get("total_capital", 100.0)
            if equity < 100.0:
                is_small_account = True
                pnl_threshold = -0.03
            elif equity < 500.0:
                is_small_account = True
                pnl_threshold = -0.30
            else:
                is_small_account = False
                pnl_threshold = self._symbol_blacklist_threshold

            # P31: 小账户降低最低交易笔数要求，从20降到5
            min_trade_count = 5 if is_small_account else 20

            blacklisted = []
            for row in rows:
                skey = self._eval_blacklist_db_row(
                    row, recent_stats, pnl_threshold, is_small_account, min_trade_count
                )
                if skey:
                    blacklisted.append(skey)

            conn.close()

            if blacklisted:
                logger.warning(
                    f"P30: Initialized blacklist from DB: {blacklisted} "
                    f"(small_account={is_small_account}, equity={equity:.2f})"
                )
                # 立即保存状态确保黑名单持久化
                self._save_state()
            else:
                logger.debug(f"P30: No symbol×strategy pairs qualify for blacklist from DB "
                            f"({len(rows)} pairs analyzed)")

        except Exception as e:
            logger.error(f"P30: Failed to init blacklist from DB: {e}")

    def _eval_blacklist_db_row(self, row, recent_stats, pnl_threshold,
                               is_small_account, min_trade_count):
        """P30/P31: 评估单个 币种×策略 是否应入黑名单；命中则拉黑并返回 skey，否则返回 None。"""
        symbol = row['symbol']
        strategy = row['strategy_name'] or 'unknown'
        cnt = row['cnt'] or 0
        total_pnl = row['total_pnl'] or 0
        total_fees = row['total_fees'] or 0
        win_rate = row['wins'] / cnt if cnt > 0 else 0
        skey = self._make_blacklist_key(symbol, strategy)

        if cnt < min_trade_count:
            return None

        # P31: 近期恢复豁免 - 近24h PnL>0且WR>50%的币种×策略暂不拉黑
        recent = recent_stats.get(skey, {})
        recent_pnl = recent.get('pnl', 0)
        recent_cnt = recent.get('cnt', 0)
        recent_wins = recent.get('wins', 0)
        recent_wr = recent_wins / recent_cnt if recent_cnt > 0 else 0
        if recent_pnl > 0 and recent_wr >= 0.50 and recent_cnt >= 2:
            logger.info(
                f"P31: {skey} exempted from blacklist - "
                f"recent 24h PnL={recent_pnl:.4f}, WR={recent_wr:.1%} ({recent_cnt} trades) "
                f"(all-time PnL={total_pnl:.4f}, WR={win_rate:.1%})"
            )
            return None

        # P31: 账户规模分档阈值（微账户 -0.03 / 小账户 -0.30 / 其余默认 -100）
        effective_threshold = pnl_threshold

        # 条件1: 累计亏损超过阈值
        if total_pnl < effective_threshold:
            days = self._symbol_blacklist_days
            if total_pnl < -1000:
                days = 3
            elif total_pnl < -500:
                days = 2
            self.add_symbol_to_blacklist(
                symbol,
                f"P31-DB: 累计亏损 {total_pnl:.4f} USDT ({cnt}笔, 胜率{win_rate:.1%})",
                days=days,
                strategy_name=strategy,
            )
            return skey

        # P31: 条件1b - 手续费效率检查（手续费吞噬利润）
        # 如果总手续费 > 5 * abs(总PnL) 且 PnL为负，说明该币种交易成本远高于收益
        elif total_pnl < 0 and total_fees > 0 and total_fees > abs(total_pnl) * 5:
            self.add_symbol_to_blacklist(
                symbol,
                f"P31-DB: 手续费蚕食利润 fees={total_fees:.4f} vs PnL={total_pnl:.4f} ({cnt}笔, 胜率{win_rate:.1%})",
                days=1,
                strategy_name=strategy,
            )
            return skey

        # P31: 条件1c - 小账户低胜率+亏损（5+笔，胜率<20%，PnL<-0.02）
        elif is_small_account and win_rate < 0.20 and cnt >= 5 and total_pnl < -0.02:
            self.add_symbol_to_blacklist(
                symbol,
                f"P31-DB: 小账户低胜率+亏损 {win_rate:.1%} ({cnt}笔, PnL={total_pnl:.4f})",
                days=1,
                strategy_name=strategy,
            )
            return skey

        # 条件2: 胜率<10%且50+笔
        elif win_rate < 0.1 and cnt >= 50:
            self.add_symbol_to_blacklist(
                symbol,
                f"P30-DB: 极低胜率 {win_rate:.1%} ({cnt}笔)",
                days=2,
                strategy_name=strategy,
            )
            return skey

        # 条件3: 小账户胜率<20%且30+笔且亏损
        elif is_small_account and win_rate < 0.20 and cnt >= 30 and total_pnl < -0.01:
            self.add_symbol_to_blacklist(
                symbol,
                f"P30-DB: 小账户低胜率 {win_rate:.1%} ({cnt}笔, PnL={total_pnl:.4f})",
                days=1,
                strategy_name=strategy,
            )
            return skey

        # P30增强: 胜率<35%且50+笔且累计亏损>0.1 USDT
        elif win_rate < 0.35 and cnt >= 50 and total_pnl < -0.1:
            self.add_symbol_to_blacklist(
                symbol,
                f"P30-DB: 持续低胜率 {win_rate:.1%} ({cnt}笔, PnL={total_pnl:.4f})",
                days=2,
                strategy_name=strategy,
            )
            return skey

        return None
