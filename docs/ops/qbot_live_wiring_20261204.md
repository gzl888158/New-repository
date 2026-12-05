# Qbot 实盘执行接线（2026-12-04，未签字/未启用）

回答 v1 边界里预留的那句话：「实盘写入一律不经本文件：live 段只读观察；实盘执行
需另行签字接线。」本次交付的正是这条接线——**代码就位、测试全绿、操作路径保持未签字**。

## 结论先行

- 接线完成：签字件 → 排他预检 → 硬上限下单 → 归属撤单 → 对账/全平，五段链路全部
  有单元测试（33 条）与一次真实 API 只读冒烟背书。
- 默认 OFF：`runtime/qbot/live_arm.json` **不存在**；没有它，`scripts/qbot_live.py`
  一律退出码 2（`arm_missing`），dry-run、预检、正式模式都一样。
- 为什么现在不该签字：纸面引擎 63 分钟实测 **REJECT**（2459 回合，净利 -15.02 USDT，
  费用 14.15，净利/成本 -1.06×，95% CI 整段在 0 以下，胜率 6.0%，触发日亏 1.5%
  纸面 L0）。签字实盘等于把已被证伪的费率结构搬上真钱；晋级判据（≥100 回合、
  CI 下界 >0、净利/成本 >1、1–2 周窗口）远未满足。

## 模块与契约

| 模块 | 职责 |
|---|---|
| `qbot/live_arm.py` | 签字件加载与校验：`enabled`、actor、request_id 格式、ISO 窗口 ≤7 天、令牌 SHA-256 比对（`hmac.compare_digest`）、限额 ≤ `HARD_CAPS` |
| `qbot/live_exec.py` | `LiveExecutor`：排他预检、下单（clOrdId `qbot` 前缀）、撤单（仅 qbot 前缀）、对账（半 lot 容差）、`reduceOnly` 全平；`dry_run` 零 POST |
| `qbot/live_runner.py` | `LiveRunner`：与纸面 runner 同构的循环；每 tick 复审签字、磁盘门禁、监督器门禁、对账、成交轮询入账 |
| `qbot/exchange.py` | OKX v5 私有 REST 客户端（HMAC 签名、代理、demo 头），不 import `core/`，repr 不含密钥 |
| `scripts/qbot_live_arm.py` | 签字件 CLI：`arm` / `revoke` / `show`；生成后立即用运行时同一套 `load_arm` 自检，失败即撤回 |
| `scripts/qbot_live.py` | 实盘入口：`--preflight-only` 只读预检、`--dry-run` 零 POST 试运行、正式模式需有效签字件 |

## 代码硬上限（签字只能收窄，不能放宽）

| 限额 | HARD_CAPS |
|---|---|
| 单笔名义 | ≤ 30 USDT |
| 频率 | ≤ 30 单/分钟、≤ 2000 单/日 |
| 日亏 | ≤ 1.5% |
| 标的 | 仅 BTC-USDT-SWAP、ETH-USDT-SWAP |
| tdMode / 杠杆 | cross 或 isolated / ≤ 3× |
| 权益地板 | ≥ 50 USDT（签字只能上调） |
| 签字窗口 | ≤ 7 天，过期即拒 |

## 预检（排他，fail-closed）

启动前任何一项不满足 → `LiveExecError` 拒绝启动（armed 模式）：

1. `data/kill_switch_state.json` 存在且 `enabled=false`（缺失即拒）；
2. `data/risk_status.json` 存在且 `is_paused=false`（缺失即拒）；
3. 账户 `posMode ∈ {net_mode, long_short_mode}`（net_mode 下单不传 posSide，long_short 传）；
4. 目标标的**零外仓**（主系统与 qbot 同标的，`foreign_position:{sym}`）；
5. 目标标的**零外挂单**（含 `okxqt` 前缀，`foreign_pending:{sym}`）；
6. 目标标的**零条件单**（`foreign_algo_pending:{sym}`）；
7. `usdt_balance.eq ≥ min_equity_usdt`。

运行中另有三道持续门禁：每 tick 复审签字有效期；L0/风控暂停一翻转即停；仓位对账
（交易所张数 vs 自记仓位，容差半 lot）。对账在成交入账**之后**执行，且同一标的
**连续 2 个 tick** 漂移才停机——这吸收成交回报比仓位端点慢一个 tick 的常态延迟，
又不放过持续漂移（例如主系统/人工在 qbot 标的上开了仓）。停机动作 = 撤掉全部
qbot 前缀挂单 + 按自记仓位 `reduceOnly` 市价全平 + 落 `halt.json`，**外部单一律不碰**。

## 本次冒烟证据（2026-12-04 23:5x）

- 无签字件运行 `--dry-run` → `{"error":"arm_invalid","detail":"arm_missing:...live_arm.json"}`，rc=2。
- 临时冒烟签字件（**1 USDT 单笔、1 单/分钟、57 分钟窗口、令牌随机且仅存本会话**，
  位于 `%TEMP%\qbot_live_smoke\`，用完即删；操作路径 `runtime/qbot/live_arm.json`
  全程不存在）→ `--preflight-only` 对真实账户（is_testnet=false）只读预检：
  `{"preflight":"OK","pos_mode":"net_mode","equity":726.97,"foreign_positions":[],"account_pending_orders":0}`
  ——当时主引擎在 BTC/ETH 永续上恰好空仓，预检放行；若其持仓，预期 `foreign_position:BTC-USDT-SWAP` 拒绝。
- `--dry-run --max-ticks 20`：行情→策略→执行器全链路跑通，零 POST（`client.placed == []`
  由单元测试与实现双重保证：`dry_run` 分支直接返回、`_finish/_halt` 的撤单/全平均被
  `not self.dry_run` 拦下）。
- 单元测试：`tests/unit/test_qbot_live_wiring.py` 33 条全绿（签字件拒绝矩阵、预检拒绝
  矩阵、名义/频率上限、clOrdId 归属、撤单白名单、对账漂移 2-tick 去抖与成交回报
  单 tick 延迟容忍——后者在旧顺序下实测红：`position_drift ... streak=2`——dry-run
  零下单、runner 停机路径）。

## 签字流程（需要时，一步）

```bash
export QBOT_LIVE_ARM_TOKEN=$(python -c "import secrets;print(secrets.token_hex(24))")   # 只进环境，不进文件
.venv/Scripts/python.exe scripts/qbot_live_arm.py arm --actor <签字人> \
    --request-id live-exec-YYYYMMDD-01 --days 2 --max-order-usdt 20 \
    --max-orders-per-min 10 --max-orders-per-day 100 --lever 2 --min-equity-usdt 200
.venv/Scripts/python.exe scripts/qbot_live.py --preflight-only        # 先只读预检
.venv/Scripts/python.exe scripts/qbot_live.py --dry-run --duration 120 # 再零 POST 试跑
.venv/Scripts/python.exe scripts/qbot_live.py --duration 0            # 正式（=资金动作）
```

撤销：`scripts/qbot_live_arm.py revoke --actor <签字人>`（写 `enabled=false`，加载即拒）。

## 已知限制（如实记录）

- **25U 策略 × 25U 签字上限的取整摩擦**：ETH-USDT-SWAP（ctVal 0.1、lotSz 0.1）按
  25 USDT 取整可能落到 0.1 张 ≈ 30 USDT，会被 `order_notional_cap` 拒绝（fail-closed
  方向正确，但会产生废单日志）。签字时把 `max_order_usdt` 设 30 或把策略 `qty_usdt`
  降到 20 可消除。
- 条件单预检只查询 `ordType=conditional` 一类；若主系统使用 OCO/触发单等其他算法单
  类型，需扩展 `algo_pending_orders` 参数（当前宁缺勿滥，按类型逐个查）。
- 日单量/分钟频率以 qbot 本地计数为准（进程重启清零），不是交易所侧统计；重启后的
  第一分钟可能与交易所侧合并计算，签字限额应留余量。
- 成交轮询粒度为 1 tick（≈1–3s）；市价单成交价取 `avgPx`，费用按累计差记账，
  少量滑点/费用未被逐笔精确分摊；`cash_after/equity_after` 为近似值（metrics 不依赖）。
- 账户是真实盘（`is_testnet=false`）。预检的排他性正是为此设计：主系统持有同标的
  仓位/挂单时 qbot 拒绝启动，绝不与主系统混仓。
- 本次冒烟观察到主引擎当前在 BTC/ETH 永续空仓——这不是常驻状态；签字运行前必须
  重新预检，任何时刻出现外仓/外挂单都会被拒。

## 与主系统隔离边界

- clOrdId 前缀 `qbot`（主系统 `okxqt`），撤单/清场只认自己前缀（2026-11-16 事故教训）；
- `data/` 只读，绝不写实盘目录、不触发/解除 L0；
- qbot 包不 import `core/`、`risk/`、`execution/` 等交易核（有 AST 单元测试守着）；
- 引擎状态只在 `runtime/qbot/live/`（gitignored）。
