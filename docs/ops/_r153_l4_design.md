# r153 / L4 设计稿：风控/账户单次快照（每笔订单至多一次 account/positions REST）

- 上游：r133 §2.3 L4 行 —— `_run_risk_adjudication`、`_ensure_trading_balance`、
  `get_account_info`：650s 尾部的账户 REST → ≤0.3s；**每笔订单只取一次
  account/positions 快照（TTL 5s，fail-closed 上限 60s 已有）；裁决器输入全部来自快照**。
- 基线（r133 延迟表 / `daily_report_2026-12-08.md:82`）：B 段 113 笔 p50 19.87s；
  前五耗时项中 `update_status` 尾部 650s（88 笔 p50 5.0s / p90 18.2s）＝无埋点静默段，
  静默段内实际付费的是订单热路径上的 account/positions 同步 REST：
  网络劣化时每次至多 15s 超时（`core/okx_client.py` 全局超时），单笔被付三次即 45s+。

## 1. 现状（改前）：account REST 三站 + positions 一站 + 两个旁路

| 落点 | 方法 | 改前行为 | 缓存 |
|---|---|---|---|
| `_signal_handling.py:123`（`handle_signal` sizing） | `to_thread(okx_client.get_account_info)` | 每开仓信号一次 REST | 无 |
| `_dependency_setup.py:325`（`_get_min_notional`） | `okx_client.get_account_info()` | 私有 `_account_equity_cache` TTL 2s，常态 miss | 私有、与别处不共享 |
| `_capital_checks.py:210`（`_check_margin_sufficient`） | `okx_client.get_account_info()` | 每单一次；异常 → fail-closed False | 无 |
| `_capital_checks.py:290`（`_ensure_trading_balance` 首单） | `to_thread(okx_client.get_account_info)` | 进程首单一次（`_funds_transferred` 闸） | 无 |
| `_order_persistence_mixin.py:38`（`_log_account_diag`） | `okx_client.get_account_info_async()` | 仅 `acct_diag_enabled` | 无 |
| `_precheck_margin_and_positions:1869`（positions） | `to_thread(self._get_positions_checked)` | 每单一次 | `_positions_cache_ttl` **2s** |
| `_check_close_ghost_position`（positions 复检） | `to_thread(self._get_positions_checked)` | 平仓单再一次；慢网下距 precheck >2s 即 miss | 同上 |
| `core/risk_gate.py:2016` `get_active_position_count` | L1 缓存分支引用 `get_cached_positions`，**全仓无此定义（死代码）** | 每个开仓信号经 `signal_processor` 必落一次 positions REST | 死分支 |

既有可用件：`_get_account_info_cached`（`_position_eviction.py:102`，TTL 5s；
REST 失败时复用旧快照至 `_account_info_cache_max_stale_sec`=60s，超龄 fail-closed None）
——即 spec 所言「fail-closed 上限 60s 已有」，此前仅 `_get_dynamic_max_positions` 使用。

## 2. 方案：account 收敛到唯一快照入口 + 失败负缓存；positions 快照对齐 5s

### 2.1 account：五类消费者全部改读 `_get_account_info_cached`（TTL 5s）

- `handle_signal` sizing、`_get_min_notional`、`_check_margin_sufficient`、
  `_ensure_trading_balance`、`_log_account_diag` 统一走快照；阈值、判据、
  fail-closed 分支一字未动（`handle_signal` 保留 to_thread 卸载，同名换参）。
- `_get_min_notional` 删除私有 `_account_equity_cache`（`_executor.__init__`
  同步删两行字段）；`_executor` 不再存在第二套账户缓存。
- **负缓存（本批新增，L4 的 650s 修复核心）**：REST 失败后 1 个 TTL 窗内不再重试。
  改前网络故障时同一笔订单的 sizing/min_notional/margin 三个消费点会各付一次
  15s 超时；负缓存把「每单账户 REST 尝试」钉在 ≤1 次，失败窗内按既有 60s 宽限
  规则给旧快照（宽限内）或 None（超龄 → 各消费者既有 fail-closed 不变）。
- 读侧全部 `getattr(self, ..., 默认)`（partial host / 直测鸭子类型兼容），
  失败时间戳 `_account_info_last_fail_ts` 懒创建，不进 `__init__`。

### 2.2 positions：`_positions_cache_ttl` 2.0 → 5.0

- 契约对齐 spec 的「TTL 5s」；成交后 `_invalidate_positions_cache()` 语义不变
  （`_order_tracking.py:295`），下单旁路（止损/减仓）各自的取数不变。
- 收益：平仓单的 ghost 复检在慢网下（precheck 耗 2s+）仍复用同一份持仓快照，
  同一笔订单 positions REST 从最坏 2 次收敛为 1 次。

### 2.3 「裁决器输入全部来自快照」＝数据源层已达成（本批不碰 core/）

- 裁决链 `_run_risk_gate → RiskAdjudicator.adjudicate → RiskGate.validate`
  **零 REST**：L1/L2/L3/L5 全内存判定；L1 的 equity/avail 由
  `_risk_monitor.py:315` 5s 循环 `_sync_risk_gate_account_status` 注入，
  持仓由 `_sync_risk_gate_positions`（`get_positions_async`）5s 同频注入
  ——即「每 5 秒一次的账户/持仓快照」，与订单快照 TTL 5s 同频。
- `core/risk_gate.py` 为非违规冻结文件（行数不可增长）：本批**不改**任何
  L1-L5 判定面，新增的静态见证测试钉死 `validate` 内无 account REST /
  无 `get_active_position_count`（后者不在裁决链上，见 §3）。

## 3. 范围外观察（如实取证，本批不动）

- `RiskGate.get_active_position_count` 的 L1 缓存分支引用 `get_cached_positions`，
  全仓无定义（`daily_report_2026-11-26.md:1193` 已记死代码）⇒ 每个开仓信号的
  容量预检都实际打一次 `get_positions_checked`（信号阶段，非执行器 650s 尾巴）。
  修复需给 L1 增方法（`core/risk_gate.py` 冻结）或重排 fail-closed 语义
  （None→死信 `position_capacity_unknown`），两者都超出本批签字范围，另签。

## 4. fail-closed 语义矩阵（改前 → 改后）

| 场景 | 改前 | 改后 |
|---|---|---|
| 快照新鲜（<5s） | margin 每次 REST | 0 REST，直接命中 |
| REST 失败，快照 ≤60s | margin 异常 → False（**误杀**） | 复用旧快照（判据原样） |
| REST 失败，快照 >60s | False | None → False（不变） |
| 冷缓存 + 断网 | 每消费点各试一次（2-3 次） | 1 次/窗（负缓存），仍 fail-closed |
| 划转成功后的首单窗口 | 每单 REST | ≤5s 内用划转前快照（权益偏低＝更保守方向） |

## 5. 复杂度红线（不 `--update`）

- 可增长（基线违规文件）：`_position_eviction.py`（快照函数 +18/−8 净 +10）、
  `_dependency_setup.py`（删私有缓存 −6）、`_executor.py`（删字段 −4）、
  `_signal_handling.py`（同名换参 ±0）。
- 行数中性（非违规文件）：`_capital_checks.py` 374 行、`_order_persistence_mixin.py`
  156 行——所有编辑同数替换或就近同数改动。
- 禁止增长：`core/risk_gate.py`、`core/risk_adjudicator.py`、`core/profit_lock_engine.py`。
- 生产总 LOC 净增目标 = 0（腾挪闭环，[A] 维持累计 +4,335 不动）。
