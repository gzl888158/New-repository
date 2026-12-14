"""账户间划转识别与风险基准对齐（OKX asset/bills type 130/131）。

背景：小额划转（如 8.44/719≈1.17%）低于 5% 百分比阈值，会被引擎误计为交易盈亏，
污染 hourly_pnl 与 equity 峰值。账单流水是资金账户视角的 balChg：
  type=130 交易账户→资金账户（balChg 为正）→ 交易账户权益 -balChg
  type=131 资金账户→交易账户（balChg 为负）→ 交易账户权益 -balChg

职责：
  · fetch_asset_transfer_bills：`/api/v5/asset/bills` 只读拉取
  · ExternalTransferTracker：60s 节流轮询、billId 去重、首次只建基线、增量分发
  · ExternalFlowLedger（r139/E4）：全量账单 JSONL 账本（bill_id 去重、月度分片）、
    单调 watermark、`flows_since(ts)` 净流重放、断流 >10min 告警；为日对账与
    PeriodBaselineReanchor 消费切换提供单一流水源
  · PeriodBaselineReanchor：账单优先、百分比启发式兜底，平移 GlobalRisk 周期起始权益
"""
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

TRANSFER_BILL_TYPES = ("130", "131")

# r122：划转水位持久化（跨停机回放）。
# 12-06 事故：22:37 提现 298.95 发生在引擎重启前，旧实现首次轮询只建基线、
# 不回放停机期间流水 → stale 峰值 727.667 触发 15.98% 假回撤 TIER2 强平。
DEFAULT_FLOW_STATE_PATH = "data/external_flow_state.json"

# r139（E4）：外部流 v2 账本目录与阈值（r135 §2 E4 / r133 §2 口径）。
DEFAULT_FLOWS_DIR = "data/external_flows"
WATERMARK_SCHEMA = "external_flow_watermark.v1"
FRESH_MAX_AGE_S = 120.0      # reanchor 消费切换的新鲜窗口（60s cadence ×2 容差）
FETCH_GAP_ALARM_S = 600.0    # 断流 >10min → EXTERNAL_FLOW_STALE（critical）
FALLBACK_ALARM_DEDUPE_S = 300.0
TRANSFER_CLASSES = ("internal_transfer_out", "internal_transfer_in")


def _load_flow_state(state_path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not state_path:
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_flow_state(state_path: Optional[str], last_bill_ts: int,
                     recent_ids: List[str]) -> None:
    if not state_path:
        return
    try:
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({
                "last_bill_ts": int(last_bill_ts),
                "recent_ids": recent_ids[-200:],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, f, ensure_ascii=False, indent=1)
    except OSError as e:
        logger.debug(f"Save external flow state failed: {e}")


def fetch_asset_transfer_bills(client, limit: int = 50) -> Optional[List[Dict[str, Any]]]:
    """读取资金账户账单（充值/提现/账户间划转）。

    r122：失败返回 None（与“成功但无流水”的 [] 区分）。首次安装时若把失败
    当成空结果置 baseline_ready，下一次成功会把全部历史流水误当新划转回放。
    """
    try:
        path = f"/api/v5/asset/bills?limit={min(limit, 100)}"
        data = client._make_request("GET", path)
        if data and data["code"] == "0":
            return data["data"]
        logger.error(f"Failed to get asset bills: {data}")
        return None
    except Exception as e:
        logger.error(f"Error getting asset bills: {e}")
        return None


def _append_jsonl(path: str, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.debug(f"Append external flow jsonl failed ({path}): {e}")


def load_ledger_rows(dir_path: str) -> List[Dict[str, Any]]:
    """重放全部月度 JSONL；坏行/坏文件跳过（账本是审计源，读取必须容错）。"""
    rows: List[Dict[str, Any]] = []
    try:
        names = sorted(os.listdir(dir_path))
    except OSError:
        return rows
    for name in names:
        if not (name.startswith("external_flows_") and name.endswith(".jsonl")):
            continue
        try:
            with open(os.path.join(dir_path, name), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("bill_id"):
                        rows.append(row)
        except OSError as e:
            logger.debug(f"Read external flow jsonl failed ({name}): {e}")
    return rows


def net_flow_between(rows: List[Dict[str, Any]], t0_ms: int,
                     t1_ms: Optional[int] = None) -> float:
    """交易账户权益口径净流：Σ −amount（130 流出为负、131 流入为正）。"""
    total = 0.0
    for row in rows:
        if str(row.get("class") or "") not in TRANSFER_CLASSES:
            continue
        try:
            ts = int(float(row.get("ts") or 0))
            amount = float(row.get("amount") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= t0_ms:
            continue
        if t1_ms is not None and ts > t1_ms:
            continue
        total += -amount
    return total


def append_flow_alarm(dir_path: str, code: str, severity: str, detail: str,
                      reason: str = "", source: str = "external_flow") -> None:
    """外部流告警落盘（data/external_flows/alarms.jsonl）＋日志。"""
    row = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "code": code,
        "severity": severity,
        "reason": reason,
        "detail": detail,
        "source": source,
    }
    _append_jsonl(os.path.join(dir_path, "alarms.jsonl"), [row])
    if severity == "critical":
        logger.critical(f"[{code}] {reason}: {detail}")
    else:
        logger.warning(f"[{code}] {reason}: {detail}")


def _classify_bill(btype: str, amount: float) -> tuple:
    """(class, direction)。仅 130/131 改变交易账户权益；其余原样留痕、delta=0。"""
    if btype == "130":
        return "internal_transfer_out", "out"
    if btype == "131":
        return "internal_transfer_in", "in"
    return "other", ("in" if amount >= 0 else "out")


class ExternalFlowLedger:
    """r139（E4）外部流 v2：全量账单 JSONL＋bill_id 去重＋单调 watermark。

    - 采集：AccountManager 账户 tick 内 60s 节流轮询（/api/v5/asset/bills，只读）；
    - 落盘：`data/external_flows/external_flows_YYYYMM.jsonl`（按账单 ts 月度分片，
      全量留痕；bill_id 跨重启去重，重复行=0）；
    - 水位：`data/external_flows/watermark.json` 单调只增；无 v2 水位时可用 r122
      tracker 状态（`data/external_flow_state.json`）作迁移种子，保证装载后首次
      轮询仍回放停机期间流水；
    - 净流：`flows_since(ts)` 从 JSONL 重放（跨月、坏行容错、幂等）；
    - 告警：成功拉取间断流 >10min → `EXTERNAL_FLOW_STALE`（critical，每 episode
      一次，恢复后重置）；reanchor 新鲜度过期回退 → 同码 warning。
    """

    def __init__(self, okx_client, poll_interval: float = 60.0,
                 dir_path: Optional[str] = None,
                 legacy_state_path: Optional[str] = None):
        self._okx_client = okx_client
        self._poll_interval = float(poll_interval)
        self._dir = dir_path or DEFAULT_FLOWS_DIR
        self._watermark_path = os.path.join(self._dir, "watermark.json")
        self._legacy_state_path = legacy_state_path
        self._seen_bill_ids: set = set()
        self._last_ts = 0
        self._last_bill_id = ""
        self._last_success_at = 0.0
        self._last_fetch_ts = 0.0
        self._baseline_ready = False
        self._state_loaded = False
        self._flow_delta = 0.0
        self._fetch_gap_alarmed = False
        self._last_fallback_alarm_ts = 0.0

    # -- 状态 ---------------------------------------------------------------
    def _ensure_state_loaded(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        state = _load_flow_state(self._watermark_path)
        own_ts = 0
        if state:
            try:
                own_ts = int(state.get("last_ts") or 0)
            except (TypeError, ValueError):
                own_ts = 0
        # 迁移种子：v2 水位缺失**或为零水位**（无任何账单信息）时沿用 r122 tracker
        # 状态。零水位若挡住 legacy 种子，装载后首次轮询会把停机期间流水只当基线，
        # 而 reanchor 又因新鲜清空 tracker 增量 → 提现丢失（12-06 事故复现面）。
        if (not state or own_ts <= 0) and self._legacy_state_path:
            legacy = _load_flow_state(self._legacy_state_path)
            legacy_ts = 0
            if legacy:
                try:
                    legacy_ts = int(legacy.get("last_ts")
                                    or legacy.get("last_bill_ts") or 0)
                except (TypeError, ValueError):
                    legacy_ts = 0
            if legacy and legacy_ts > 0:
                merged = dict(legacy)
                if state:
                    try:
                        merged["last_success_at"] = max(
                            float(state.get("last_success_at") or 0.0),
                            float(legacy.get("last_success_at") or 0.0))
                    except (TypeError, ValueError):
                        pass
                    ids = set()
                    for src in (state.get("recent_ids"),
                                legacy.get("recent_ids")):
                        if isinstance(src, list):
                            ids.update(str(x) for x in src if x)
                    merged["recent_ids"] = sorted(ids)
                state = merged
        if not state:
            return
        try:
            self._last_ts = int(state.get("last_ts") or state.get("last_bill_ts") or 0)
        except (TypeError, ValueError):
            self._last_ts = 0
        self._last_bill_id = str(state.get("last_bill_id") or "")
        try:
            self._last_success_at = float(state.get("last_success_at") or 0.0)
        except (TypeError, ValueError):
            self._last_success_at = 0.0
        recent = state.get("recent_ids")
        if isinstance(recent, list):
            self._seen_bill_ids.update(str(x) for x in recent if x)

    def _month_path(self, ts_ms: int) -> str:
        try:
            dt = datetime.fromtimestamp(int(ts_ms) / 1000.0)
        except (TypeError, ValueError, OSError):
            dt = datetime.now()
        return os.path.join(self._dir, f"external_flows_{dt.strftime('%Y%m')}.jsonl")

    def _save_watermark(self) -> None:
        payload = {
            "schema": WATERMARK_SCHEMA,
            "last_ts": int(self._last_ts),
            "last_bill_id": self._last_bill_id,
            "last_success_at": round(float(self._last_success_at), 3),
            "recent_ids": sorted(self._seen_bill_ids)[-500:],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        tmp_path = None
        try:
            os.makedirs(self._dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=self._dir, prefix=".watermark.",
                                            suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self._watermark_path)
            tmp_path = None
        except OSError as e:
            logger.debug(f"Save external flow watermark failed: {e}")
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def watermark(self) -> Dict[str, Any]:
        self._ensure_state_loaded()
        return {
            "schema": WATERMARK_SCHEMA,
            "last_ts": int(self._last_ts),
            "last_bill_id": self._last_bill_id,
            "last_success_at": float(self._last_success_at),
            "fresh": self.is_fresh(),
        }

    def stale_seconds(self, now: Optional[float] = None) -> float:
        self._ensure_state_loaded()
        if self._last_success_at <= 0:
            return float("inf")
        return max(0.0, (now or time.time()) - self._last_success_at)

    def is_fresh(self, max_age_s: float = FRESH_MAX_AGE_S,
                 now: Optional[float] = None) -> bool:
        return self.stale_seconds(now) <= max_age_s

    def emit_stale_alarm(self, reason: str, severity: str = "warning",
                         detail: str = "") -> None:
        now = time.time()
        if (reason == "reanchor_fallback"
                and now - self._last_fallback_alarm_ts < FALLBACK_ALARM_DEDUPE_S):
            return
        if reason == "reanchor_fallback":
            self._last_fallback_alarm_ts = now
        append_flow_alarm(self._dir, "EXTERNAL_FLOW_STALE", severity,
                          detail or f"watermark stale ({self.stale_seconds(now):.0f}s)",
                          reason=reason, source="external_flow_ledger")

    # -- 采集 ---------------------------------------------------------------
    async def poll(self) -> None:
        now = time.time()
        if now - self._last_fetch_ts < self._poll_interval:
            return
        self._last_fetch_ts = now
        self._ensure_state_loaded()
        # 断流告警：成功拉取间隔 >10min（含停机后首次恢复）。每 episode 一次。
        if (self._last_success_at > 0
                and now - self._last_success_at > FETCH_GAP_ALARM_S
                and not self._fetch_gap_alarmed):
            self._fetch_gap_alarmed = True
            self.emit_stale_alarm(
                "fetch_gap", "critical",
                detail=f"外部流采集断流 {now - self._last_success_at:.0f}s "
                       f"(>10min) — 账单 API 失败/停机")
        try:
            bills = await asyncio.to_thread(
                fetch_asset_transfer_bills, self._okx_client, 100)
        except Exception as e:
            logger.debug(f"External flow ledger poll failed: {e}")
            return
        if not isinstance(bills, list):
            return
        max_ts = self._last_ts
        newest_id = self._last_bill_id
        new_rows: List[Dict[str, Any]] = []
        for bill in bills:
            try:
                bill_ts = int(float(bill.get("ts") or 0))
            except (TypeError, ValueError):
                bill_ts = 0
            bill_id = str(bill.get("billId") or "")
            if not bill_id or bill_id in self._seen_bill_ids:
                continue
            self._seen_bill_ids.add(bill_id)
            if bill_ts > max_ts:
                max_ts, newest_id = bill_ts, bill_id
            try:
                amount = float(bill.get("balChg") or 0.0)
            except (TypeError, ValueError):
                amount = 0.0
            btype = str(bill.get("type") or "")
            cls, direction = _classify_bill(btype, amount)
            new_rows.append({
                "bill_id": bill_id,
                "ts": bill_ts,
                "type": btype,
                "subType": str(bill.get("subType") or ""),
                "ccy": str(bill.get("ccy") or ""),
                "amount": amount,
                "direction": direction,
                "class": cls,
                "source": "asset_bills",
                "recorded_at": datetime.now().isoformat(timespec="seconds"),
            })
            # 首次安装（无任何水位）只建基线：历史流水不回放（r122 语义）。
            if not self._baseline_ready and self._last_ts <= 0:
                continue
            # 水位之前的流水已入账/不在本窗口语义内，跳过防重复计数。
            if self._last_ts > 0 and bill_ts and bill_ts <= self._last_ts:
                continue
            if cls in TRANSFER_CLASSES and amount != 0:
                self._flow_delta += -amount
                logger.info(
                    f"[r139] external flow: {cls} {amount:+.4f} USDT "
                    f"(billId={bill_id}, ts={bill_ts}, equity_delta={-amount:+.4f})")
        if new_rows:
            by_path: Dict[str, List[Dict[str, Any]]] = {}
            for row in new_rows:
                by_path.setdefault(self._month_path(row["ts"]), []).append(row)
            for path, rows in by_path.items():
                _append_jsonl(path, rows)
        self._baseline_ready = True
        self._last_ts = max_ts
        self._last_bill_id = newest_id
        self._last_success_at = time.time()
        self._fetch_gap_alarmed = False
        self._save_watermark()

    # -- 消费/重放 ----------------------------------------------------------
    def consume_delta(self) -> float:
        """取走并清零待消费净流（PeriodBaselineReanchor 切换后的独家通道）。"""
        delta, self._flow_delta = self._flow_delta, 0.0
        return delta

    def flows_since(self, ts_ms: int, t1_ms: Optional[int] = None) -> float:
        return net_flow_between(load_ledger_rows(self._dir), ts_ms, t1_ms)

    def status(self) -> Dict[str, Any]:
        wm = self.watermark()
        return {
            "dir": self._dir,
            "watermark": wm,
            "stale_seconds": self.stale_seconds(),
            "delta_pending": self._flow_delta,
            "baseline_ready": self._baseline_ready,
        }


class ExternalTransferTracker:
    """账户间划转流水追踪：增量分发给 EquityMonitor 与 GlobalRisk。

    r122：水位（last_bill_ts + 最近 billId）落盘。重启后首次轮询不再无条件
    跳过全部历史流水，而是回放「水位之后」的流水 —— 覆盖停机期间发生的提现。
    无水位（首次安装）时保持旧行为：只建基线。
    """

    def __init__(self, okx_client, poll_interval: float = 60.0,
                 state_path: Optional[str] = None):
        self._okx_client = okx_client
        self._poll_interval = poll_interval
        self._state_path = state_path
        self._seen_bill_ids: set = set()
        self._last_fetch_ts = 0.0
        self._baseline_ready = False  # 首次轮询后置 True（回放/建基线完成）
        self._last_bill_ts_ms = 0     # 跨 boot 水位（billTs 毫秒）
        self._state_loaded = False
        self._risk_delta = 0.0        # 待 GlobalRisk 消费（平移周期起始权益）
        self._equity_delta = 0.0      # 待 EquityMonitor 消费（重锚回撤基准）

    @property
    def baseline_ready(self) -> bool:
        """首次轮询（含跨停机回放）是否已完成。GlobalRisk 启动宽限据此解除。"""
        return self._baseline_ready

    def _ensure_state_loaded(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        state = _load_flow_state(self._state_path)
        if not state:
            return
        try:
            self._last_bill_ts_ms = int(state.get("last_bill_ts") or 0)
        except (TypeError, ValueError):
            self._last_bill_ts_ms = 0
        recent = state.get("recent_ids")
        if isinstance(recent, list):
            self._seen_bill_ids.update(str(x) for x in recent if x)

    async def poll(self) -> None:
        now = time.time()
        if now - self._last_fetch_ts < self._poll_interval:
            return
        self._last_fetch_ts = now
        self._ensure_state_loaded()
        try:
            bills = await asyncio.to_thread(
                fetch_asset_transfer_bills, self._okx_client, 50)
        except Exception as e:
            logger.debug(f"External transfer bill poll failed: {e}")
            return
        if not isinstance(bills, list):
            return
        max_ts = self._last_bill_ts_ms
        for bill in bills:
            try:
                bill_ts = int(float(bill.get("ts") or 0))
            except (TypeError, ValueError):
                bill_ts = 0
            max_ts = max(max_ts, bill_ts)
            bill_id = str(bill.get("billId") or "")
            if not bill_id or bill_id in self._seen_bill_ids:
                continue
            self._seen_bill_ids.add(bill_id)
            # 首次安装（无水位）只建基线：历史流水不回放。
            if not self._baseline_ready and self._last_bill_ts_ms <= 0:
                continue
            # r122：水位之前的流水已入账/不在本窗口语义内，跳过防重复。
            if self._last_bill_ts_ms > 0 and bill_ts and bill_ts <= self._last_bill_ts_ms:
                continue
            # 对交易账户权益的变化统一为 -balChg（130 流出、131 流入）。
            if str(bill.get("type") or "") not in TRANSFER_BILL_TYPES:
                continue
            try:
                bal_chg = float(bill.get("balChg") or 0.0)
            except (TypeError, ValueError):
                continue
            delta = -bal_chg
            if delta == 0:
                continue
            self._risk_delta += delta
            self._equity_delta += delta
            logger.info(
                f"External transfer bill detected: type={bill.get('type')} "
                f"balChg={bal_chg:+.4f} → trading equity delta={delta:+.4f} USDT "
                f"(billTs={bill_ts}, replayed={self._last_bill_ts_ms > 0 and not self._baseline_ready})"
            )
        self._baseline_ready = True
        self._last_bill_ts_ms = max_ts
        _save_flow_state(self._state_path, self._last_bill_ts_ms,
                         sorted(self._seen_bill_ids))

    def consume_risk_delta(self) -> float:
        delta, self._risk_delta = self._risk_delta, 0.0
        return delta

    def consume_equity_delta(self) -> float:
        delta, self._equity_delta = self._equity_delta, 0.0
        return delta


class PeriodBaselineReanchor:
    """外部划转（充值/提现/账户间划转）后平移日/时/周起始权益。

    双通道：①账单流水精确认领小额划转；②百分比启发式兜底。
    同一笔划转两通道都识别到时只记一次（账单为准，启发式已平移的额度只补差额）。
    """

    def __init__(self, threshold: float, dedupe_window: float = 300.0):
        self._threshold = threshold
        self._dedupe_window = dedupe_window
        self._heuristic_flow = 0.0
        self._heuristic_ts = 0.0

    def apply(self, risk, equity: float, upl: float) -> None:
        # r139（E4）消费切换：ledger 水印新鲜（≤120s）→ 用 v2 净流并清空旧 tracker
        # 待消费增量（同源流水，防双计）；过期 → EXTERNAL_FLOW_STALE 告警并回退旧
        # 账单通道＋启发式；无 ledger 接口（装载前/旧装配）→ r122 行为原样。
        bill_flow = 0.0
        ledger_fresh = False
        try:
            am = getattr(risk, "_account_manager", None)
            if am is not None:
                ledger = None
                get_ledger = getattr(am, "get_external_flow_ledger", None)
                if callable(get_ledger):
                    try:
                        ledger = get_ledger()
                    except Exception:
                        ledger = None
                if ledger is not None:
                    try:
                        # fail-closed：只有显式 bool True 才视为新鲜。MagicMock/
                        # 鸭子类型垃圾接口的 is_fresh() 真值不算——否则会劫持
                        # legacy 通道并清空未消费的 tracker 增量（r231 测试面）。
                        ledger_fresh = ledger.is_fresh() is True
                    except Exception:
                        ledger_fresh = False
                    if ledger_fresh:
                        try:
                            delta = ledger.consume_delta()
                            if (isinstance(delta, (int, float))
                                    and not isinstance(delta, bool)):
                                bill_flow = float(delta)
                                # 防双计：数值增量已由 ledger 记账，清空 legacy
                                # tracker 增量（同源流水）。消费异常/非法类型时
                                # 不清空，保持回退通道完整。
                                try:
                                    am.consume_external_flow_delta()
                                except Exception:
                                    pass
                        except Exception as e:
                            logger.debug(f"Consume ledger flow delta failed: {e}")
                    else:
                        try:
                            ledger.emit_stale_alarm(
                                "reanchor_fallback", "warning",
                                detail="ledger watermark 超过 120s 未刷新，"
                                       "周期基线回退旧账单通道＋启发式")
                        except Exception:
                            pass
                if not ledger_fresh:
                    delta = am.consume_external_flow_delta()
                    if (isinstance(delta, (int, float))
                            and not isinstance(delta, bool)):
                        bill_flow = float(delta)
        except Exception as e:
            logger.debug(f"Consume external transfer delta failed: {e}")

        last_equity = risk._last_known_equity
        heuristic_flow = 0.0
        if last_equity > 0:
            non_pnl_change = (equity - last_equity) - (upl - risk._last_known_upl)
            if abs(non_pnl_change) / last_equity >= self._threshold:
                heuristic_flow = non_pnl_change

        if bill_flow != 0:
            already_applied = 0.0
            if time.time() - self._heuristic_ts <= self._dedupe_window:
                already_applied = self._heuristic_flow
                self._heuristic_flow = 0.0
                self._heuristic_ts = 0.0
            transfer_flow = bill_flow - already_applied
        else:
            transfer_flow = heuristic_flow
            if heuristic_flow != 0:
                self._heuristic_flow += heuristic_flow
                self._heuristic_ts = time.time()

        if transfer_flow == 0:
            return
        logger.warning(
            f"External transfer detected: equity {last_equity:.2f} -> {equity:.2f} "
            f"(flow {transfer_flow:+.2f} USDT), re-anchoring daily/hourly/weekly baseline"
        )
        # r122：净流出必须同步下移三处峰值，否则提现会被记成回撤。
        # 12-06 事故：出金 298.95 后引擎峰值仍停在 727.667，重启即 15.98% 假回撤。
        # floor 到当前权益：下移幅度再大也不把峰值压到权益以下（避免制造负回撤）。
        if transfer_flow < 0:
            # r175（T1.2）：EquityMonitor 回调可能已同步下移过同一笔；用单次标记去重，
            # 防止两通道各下移一次（会二次压低峰值）。
            seen = getattr(risk, "_peak_flow_seen", None)
            already_synced = bool(seen(transfer_flow)) if callable(seen) else False
            shifted = {}
            if not already_synced:
                for attr in ("_peak_equity", "_effective_peak", "_engine_peak_equity"):
                    cur = getattr(risk, attr, None)
                    if (isinstance(cur, (int, float)) and not isinstance(cur, bool)
                            and cur > 0):
                        new = max(float(cur) + transfer_flow, float(equity))
                        if abs(new - float(cur)) > 1e-9:
                            setattr(risk, attr, new)
                            shifted[attr] = (round(float(cur), 4), round(new, 4))
            if shifted:
                note = getattr(risk, "_note_peak_flow", None)
                if callable(note):
                    note(transfer_flow)
                logger.critical(
                    f"[r122] 外部净流出 {transfer_flow:+.2f} USDT：峰值按额下移 "
                    f"{shifted}（floor=当前权益 {equity:.2f}）——提现不计入回撤")
            elif already_synced:
                logger.info(
                    f"[r175] 外部净流出 {transfer_flow:+.2f} 已由 EquityMonitor "
                    f"回调同步峰值，跳过重复下移（防双计）")
        for attr in ("_daily_start_equity", "_hourly_start_equity", "_weekly_start_equity"):
            cur = getattr(risk, attr)
            if cur is not None:
                setattr(risk, attr, cur + transfer_flow)
