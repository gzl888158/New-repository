"""#129 正解A：豁免表的「时效」按**持仓身份是否仍在交易所**判定，不按年龄。

为什么必须有这条（也是本模块唯一不敢越界的理由）：

- 第 25 轮曾把「`registered_at` 超 30 天」直接当作放开保护的条件，结果实盘 70 分钟
  （11-19 09:35→10:46）把 25+ 条仍压在用户手动仓上的登记逐出保护集合，刷出 24360 条
  告警，已回退（`0323fe8`）。设计底线由此钉死：**年龄永远不是放开保护的条件**
  ——「删/放」的方向是削弱「不碰用户手动仓」这条铁律，比「多保护一个已平仓」危险。
- 但全量永久保留同样有实测代价：正是那批 2026-09 的陈旧登记，让引擎对自己的
  ETH/XRP 空单连续拒绝风控处置（实测 199 次/日跳过）。因为豁免粒度是 **symbol**
  （`kernel.manual_override_scope.is_protected_symbol`），一条已平仓的旧登记会让该
  symbol 上**将来任何**持仓（包括引擎自己开的）永久对全部自动处置失明（#166-c 同族）。

正解A 的判据（本模块是纯计算，零 I/O、零副作用；查询由调用方负责）：

1. 只有当交易所**确认**该 instId 当前无持仓时，该 symbol 才可判 `absent`；
2. `absent` 须连续 `min_absent_hits` 次成立才升级为放开（去抖，防单次抖动/部分响应；
   与第 34 轮 #126-b `emergency_stop_min_hits=2` 同一口径）；
3. 查询失败、返回 `None`、行数疑似被接口上限截断、或调用方根本没给数据 ⇒
   `cannot_ask` ⇒ **保留全部保护**（fail-closed，与回退批语义一致）；
4. 交易所重新出现该 instId 的持仓 ⇒ 立即回到保护集合、计数清零（在场优先）；
5. 本模块**不读 `registered_at`**，年龄不参与任何判定——这条是结构性的，
   不是"我们选择不看"，而是"接口里根本没有这个字段"。

上膛口径（与 #126-b `reduce_position_enabled` 同套路）：`enabled=false` 时一切照算、
只累计 `would_release` 并留一条限频日志，保护集合一个 symbol 都不放开；要放开须显式
改配置。理由：这条判据的作用就是"摘掉护盾"，在真钱上必须先用只读证据验判据，再开火。
"""

import time
from typing import Dict, FrozenSet, Iterable, List, Optional

from loguru import logger

# OKX /api/v5/account/positions 单页上限；命中即视为「问不全」，不作放开依据
_MAX_POSITION_ROWS = 100

# #181：判据结论**发生跃迁**时的日志下限（秒）。600s 限频会把「第 2 周期真正判出
# would_release」那一条压到第 11 周期才出现（实盘 09:21:29 → 09:32:16 隔了 10 分 47 秒），
# 运维看到的是延迟十分钟的结论，而不是结论发生的那一刻。跃迁必报，但仍设 60s 下限：
# 在场性抖动（一次查询漏返回某 instId）不该把日志刷爆。
_TRANSITION_LOG_FLOOR_SEC = 60.0


def inst_ids_with_position(positions: Optional[List[dict]]) -> FrozenSet[str]:
    """交易所持仓行 → 有非零持仓的 instId 集合。

    只看 `instId` 是否存在非零 `pos`，**不看方向、不看数量**：豁免本身就是 symbol 粒度，
    判据若比豁免面更严（按 side/qty 匹配）会在"用户仍持有该 symbol 另一方向"时误放开。

    `pos` 缺失/空串/读不出数值 ⇒ 当作**在场**。这条不是宽容，是方向选择：这份数据没告诉我们
    仓位，就不能拿它当"仓没了"的证据（fail-closed，与回退批 `0323fe8` 同一侧）。
    """
    present = set()
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        inst_id = str(row.get("instId") or "").strip()
        if not inst_id:
            continue
        raw_pos = row.get("pos")
        if raw_pos is None or str(raw_pos).strip() == "":
            present.add(inst_id)
            continue
        try:
            if abs(float(raw_pos)) > 0.0:
                present.add(inst_id)
        except (TypeError, ValueError):
            present.add(inst_id)
    return frozenset(present)


def filter_positions_for_manual_liveness(positions: Optional[List[dict]],
                                         *, registered_sides: Dict[str, Iterable[str]],
                                         engine_symbols: Optional[Iterable[str]]) -> Optional[List[dict]]:
    """r239：只从「手动豁免在场性」口径里排除**引擎自己的反向仓**。

    实盘 ARB 案例：文件仍留有 12-20 的 manual_override ``ARB:short`` 登记；
    引擎新开 ARB long 后，symbol 粒度 liveness 看到同 instId 有仓 → 把它重新
    装进保护集，随后引擎自己的 SL 同步/条件单对账被 manual_override 跳过。

    本函数只供 liveness 的在场性查询调用，不改变 symbol 级自动处置豁免语义：
    - 只有引擎持仓账本（engine_symbols）明确包含该 symbol、且交易所持仓行
      方向与该 symbol 已登记的手动方向**都不相同**时，才忽略这一行；
    - 真正同一方向的手动仓、双向同时存在的手动仓、方向读不出、引擎账本
      不可用（None）→ 原样保留（fail-closed，不放开保护）；
    - positions=None / 结构异常原样传回，由 OverrideLiveness 判 cannot_ask。

    残留边界：过期登记若与引擎新仓同一方向，单看交易所聚合持仓无法分离，
    仍按旧 symbol 级保守保护，须运营者清理登记或另设更细粒度归属证据。
    """
    if positions is None or not registered_sides or engine_symbols is None:
        return positions
    owned = {str(s).strip() for s in engine_symbols if str(s).strip()}
    if not owned:
        return positions
    kept: List[dict] = []
    for row in positions:
        if not isinstance(row, dict):
            kept.append(row)
            continue
        symbol = str(row.get("instId") or "").strip()
        sides = registered_sides.get(symbol)
        if not sides or symbol not in owned:
            kept.append(row)
            continue
        raw_side = str(row.get("posSide") or "").strip().lower()
        side = raw_side if raw_side in ("long", "short") else None
        if side is None and raw_side in ("", "net", "both"):
            try:
                value = float(row.get("pos"))
                side = "long" if value > 0 else ("short" if value < 0 else None)
            except (TypeError, ValueError):
                side = None
        if side is None or side.lower() in {str(s).lower() for s in sides}:
            kept.append(row)
        # else: engine-owned row of an unregistered side -> not manual presence
    return kept


class OverrideLiveness:
    """按在场证据维护「哪些豁免 symbol 可以判为已失效」。"""

    def __init__(self, *,
                 enabled: bool = False,
                 min_absent_hits: int = 2,
                 log_interval_sec: float = 600.0,
                 clock=time.time) -> None:
        self.enabled = bool(enabled)
        self.min_hits = max(1, int(min_absent_hits))
        self.log_interval_sec = float(log_interval_sec)
        self._clock = clock
        self._absent_hits: Dict[str, int] = {}
        self._released: set = set()
        self._cannot_ask_cycles = 0
        self._asked_cycles = 0
        self._last_log_ts = 0.0
        self._last_receipt: Dict[str, object] = {}
        # #181：上一次**打过日志**的判据签名（None＝还没打过）。
        self._last_logged_signature = None

    # ── 核心：吃一次「交易所持仓查询结果」并更新判据 ─────────────────
    def observe(self, *, positions: Optional[List[dict]],
                symbols: Iterable[str]) -> Dict[str, object]:
        """positions=None ⇒ 问不到（fail-closed）；否则用 instId 在场性推进计数。

        返回本轮回执（供日志与测试断言），字段固定：
        cannot_ask / asked / universe / present / absent_pending / would_release / released。
        """
        universe = {str(s).strip().split(":")[0] for s in symbols if str(s).strip()}
        if positions is None:
            self._cannot_ask_cycles += 1
            receipt = self._receipt(cannot_ask=True, universe=universe, present=frozenset())
            self._maybe_log(receipt)
            return receipt

        if len(positions) >= _MAX_POSITION_ROWS:
            # 疑似被接口上限截断：这份数据不能证明任何 instId「无仓」
            self._cannot_ask_cycles += 1
            receipt = self._receipt(cannot_ask=True, universe=universe, present=frozenset(),
                                    reason="rows>=100 疑似截断")
            self._maybe_log(receipt)
            return receipt

        if any(not isinstance(row, dict) or not str(row.get("instId") or "").strip()
               for row in positions):
            # 连 instId 都对不上的行 ⇒ 这份回包不是我们以为的那个结构，拿它判「无仓」＝
            # 把结构变化读成「仓没了」，正是 #129 回退批要避免的那一类误放开。
            self._cannot_ask_cycles += 1
            receipt = self._receipt(cannot_ask=True, universe=universe, present=frozenset(),
                                    reason="持仓行结构异常（非 dict 或缺 instId）")
            self._maybe_log(receipt)
            return receipt

        present = inst_ids_with_position(positions)
        self._asked_cycles += 1
        would_release: set = set()
        absent_pending: set = set()

        for symbol in sorted(universe):
            if symbol in present:
                if self._absent_hits.pop(symbol, None):
                    logger.info(f"#129 正解A: {symbol} 交易所侧重新出现持仓 ⇒ 回到保护集合")
                self._released.discard(symbol)
                continue
            hits = self._absent_hits.get(symbol, 0) + 1
            self._absent_hits[symbol] = hits
            if hits >= self.min_hits:
                would_release.add(symbol)
                if self.enabled:
                    if symbol not in self._released:
                        logger.critical(
                            f"#129 正解A: 豁免 {symbol} 连续 {hits} 次经交易所确认无持仓 "
                            f"⇒ 已放开自动风险处置保护（登记仍留在文件里，未删除；"
                            f"该 symbol 若重新出现持仓会立即恢复保护）"
                        )
                    self._released.add(symbol)
            else:
                absent_pending.add(symbol)

        # 已从豁免集合消失的 symbol，别再留计数
        for stale_symbol in list(self._absent_hits):
            if stale_symbol not in universe and stale_symbol not in self._released:
                self._absent_hits.pop(stale_symbol, None)

        receipt = self._receipt(cannot_ask=False, universe=universe, present=present,
                                absent_pending=absent_pending, would_release=would_release)
        self._maybe_log(receipt)
        return receipt

    # ── 对外：调用方（豁免表发布点）只读这两个集合 ────────────────────
    def released_symbols(self) -> FrozenSet[str]:
        """当前被判失效、可放开保护的 symbol（enabled=false 时恒空）。"""
        return frozenset(self._released) if self.enabled else frozenset()

    def would_release_symbols(self) -> FrozenSet[str]:
        return frozenset(self._last_receipt.get("would_release") or set())

    def last_receipt(self) -> Dict[str, object]:
        return dict(self._last_receipt)

    # ── 内部 ──────────────────────────────────────────────────────
    def _receipt(self, *, cannot_ask: bool, universe: set, present: FrozenSet[str],
                 absent_pending: Optional[set] = None,
                 would_release: Optional[set] = None,
                 reason: str = "") -> Dict[str, object]:
        receipt = {
            "cannot_ask": cannot_ask,
            "reason": reason,
            "asked_cycles": self._asked_cycles,
            "cannot_ask_cycles": self._cannot_ask_cycles,
            "universe": set(universe),
            "present": set(present),
            "absent_pending": set(absent_pending or set()),
            "would_release": set(would_release or set()),
            "released": set(self._released) if self.enabled else set(),
            "enabled": self.enabled,
            "min_absent_hits": self.min_hits,
        }
        # 回执必须落进实例：last_receipt()/would_release_symbols() 是操作者唯一的
        # 「本轮判据算了什么」入口，也是「不上膛也能取证」的那半条链。
        self._last_receipt = receipt
        return receipt

    @staticmethod
    def _signature(receipt: Dict[str, object]):
        """判据结论签名：只有这几项变化才算「结论变了」。纯 asked 计数增长不算。"""
        return (
            bool(receipt.get("cannot_ask")),
            str(receipt.get("reason") or ""),
            tuple(sorted(receipt.get("released") or ())),
            tuple(sorted(receipt.get("would_release") or ())),
            tuple(sorted(receipt.get("absent_pending") or ())),
        )

    def _maybe_log(self, receipt: Dict[str, object]) -> None:
        now = self._clock()
        # #181：跃迁必报——限频只用来兜"什么都没变"的稳态心跳。600s 一窗会把
        # 「第 2 周期真正判出 would_release=23」那一条压到第 11 周期才出（实盘
        # 09:21:29 → 09:32:16），运维拿到的是延迟十分钟的结论而非结论发生的那一刻。
        signature = self._signature(receipt)
        transitioned = signature != self._last_logged_signature
        if self._last_logged_signature is not None:
            interval = _TRANSITION_LOG_FLOOR_SEC if transitioned else self.log_interval_sec
            if now - self._last_log_ts < interval:
                return
        self._last_log_ts = now
        self._last_logged_signature = signature
        msg = (
            "#129 正解A liveness 回执: changed={changed} enabled={enabled} "
            "released={released_n} "
            "would_release={would_n} present={present_n} absent_pending={pending_n} "
            "universe={universe_n} asked={asked} cannot_ask={cannot} "
            "min_absent_hits={hits}"
        ).format(
            changed=str(transitioned).lower(),
            enabled=receipt["enabled"], released_n=len(receipt["released"]),
            would_n=len(receipt["would_release"]), present_n=len(receipt["present"]),
            pending_n=len(receipt["absent_pending"]), universe_n=len(receipt["universe"]),
            asked=receipt["asked_cycles"], cannot=receipt["cannot_ask_cycles"],
            hits=receipt["min_absent_hits"],
        )
        if receipt.get("reason"):
            msg += f" reason={receipt['reason']}"
        logger.warning(f"{msg}（enabled=false 时保护集合一个 symbol 都不放开；"
                       f"年龄不参与判定，见 kernel/manual_override_liveness 模块 docstring）")


def liveness_from_config(config: Optional[dict]) -> "OverrideLiveness":
    """从 config 的 `risk_monitor.manual_override_liveness` 块构造（缺块＝默认不上膛，走更保守一侧）。"""
    block = ((config or {}).get("risk_monitor") or {}).get("manual_override_liveness") or {}
    return OverrideLiveness(
        enabled=bool(block.get("enabled", False)),
        min_absent_hits=int(block.get("min_absent_hits", 2)),
        log_interval_sec=float(block.get("log_interval_sec", 600.0)),
    )
