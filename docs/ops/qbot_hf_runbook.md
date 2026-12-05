# Qbot 高频交易运行手册（纸面引擎 + 守护器 + 只读监督）

边界（先读）：Qbot 目前只做**纸面高频**——真实行情、真实延迟模型、真实费率口径、
纸面撮合与账本。实盘执行接线**已就位但默认未签字**：`qbot/live_arm.py`（签字件）、
`qbot/live_exec.py`（排他预检 + 硬上限）、`qbot/live_runner.py`（实盘循环）、
`scripts/qbot_live_arm.py` / `scripts/qbot_live.py`（操作入口），细节与冒烟证据见
`docs/ops/qbot_live_wiring_20261204.md`。没有 `runtime/qbot/live_arm.json` 时
一切实盘入口退出码 2（`arm_missing`）；`qbot.yaml` 的 live 段仍只是只读观察。

## 组件

| 组件 | 作用 |
|---|---|
| `qbot/` 包 | 引擎本体：公共行情 feed → 策略意向 → 监督门禁 → 延迟执行 → 纸面撮合/队列 → 账本 |
| `scripts/qbot_run.py` | 单次纸面会话（前台，`--duration 0` 直到 Ctrl+C 或熔断） |
| `scripts/qbot_daemon.py` | 持续运行守护器：崩溃/熔断后自动重启（冷却+滑窗上限，RED 停机） |
| `scripts/qbot_supervise.py` | 实盘只读观察（5s 一轮；GREEN/YELLOW=0，RED=1），只写 `runtime/qbot/` |
| `scripts/qbot_report.py` | 从 journal 生成报告（`--write` 落盘 report.json/md） |
| `scripts/qbot_live_arm.py` | 实盘签字件 CLI：`arm` / `revoke` / `show`（令牌只进环境变量） |
| `scripts/qbot_live.py` | 实盘入口：`--preflight-only` 只读预检、`--dry-run` 零 POST、正式需签字 |

运行目录一律 `runtime/qbot/`（gitignore），绝不写主引擎的 `data/`：

- `runs/<tag>/journal.jsonl`、`heartbeat.json`、`halt.json`、`report.{json,md}`
- `daemon_status.json`、`daemon_events.jsonl`、`logs/<tag>.{out,err}.log`
- `live_status.json`、`events.jsonl`、`live_supervisor_state.json`（只读观察侧）

## 日常操作

```bash
# 常驻纸面高频（推荐：由守护器托管，崩溃/熔断自动重启）
.venv/Scripts/python.exe scripts/qbot_daemon.py

# 观察
Get-Content runtime/qbot/daemon_status.json        # state / child_tag / heartbeat_age_s
Get-Content runtime/qbot/daemon_events.jsonl -Tail 20

# 中途出报告（不打断运行）
.venv/Scripts/python.exe scripts/qbot_report.py --run <tag>

# 实盘只读巡检（可与纸面并行）
.venv/Scripts/python.exe scripts/qbot_supervise.py --once

# 停止：Ctrl+C 守护器（进程树杀，含 shim 子进程）；或
taskkill /PID <daemon_pid> /T /F
```

## 熔断语义（fail-closed）

纸面门禁（`qbot.yaml → supervisor.paper`）任一命中即熔断：撤全部挂单、按对手价
全平、写 `halt.json`、停引擎。含：日亏 1.5%、杠杆 >3×、单标的敞口 >35% 权益、
可用保证金 <20%、60 单/分钟、2000 单/日、行情陈旧 15s、时钟超前 5s、行情缺失。

- 熔断是**设计中的正确行为**，不是 bug；先看 `halt.json` 的 breaches 再处置。
- 守护器策略：熔断冷却 120s 后换新 tag 重启；连续 3 次熔断或 1h 内 6 次终止
  → `stopped_red`（需人工介入，不会自动绕过）；
- 子进程存活但心跳 >90s → 进程树强杀并按 `stale_hang` 重启；每次终止后自动
  从 journal 重建 report（被强杀也有账）。

## 晋级判据（纸面 → 实盘签字的前提）

`qbot/metrics.py`：回合数 ≥100；每回合净利 95% bootstrap CI 下界 >0；
净利/成本 >1；并需 1–2 周连续窗口与人工复核。**当前结论：REJECT。**
首轮托管会话（hf_20261204_145239_r01_980，63 分钟）实测 2781 笔成交 /
2459 回合：毛利 -0.87、费用 14.15、净利 **-15.02 USDT**，每回合净利 95% CI
[-0.0065, -0.0057] 整段在 0 以下，净利/成本 **-1.06×**，胜率 6.0%，最终因
日亏 1.5% 触发纸面 L0 熔断（设计内行为）。费率吞噬边际的早期证伪信号成立，
禁止按短窗调参；签字实盘在晋级判据满足前不成立。

## 实盘执行（默认关闭，需签字）

```bash
# 1) 签字（令牌只进环境变量，绝不入文件；窗口 ≤7 天，限额只能 ≤ HARD_CAPS）
export QBOT_LIVE_ARM_TOKEN=$(python -c "import secrets;print(secrets.token_hex(24))")
.venv/Scripts/python.exe scripts/qbot_live_arm.py arm --actor <签字人> \
    --request-id live-exec-YYYYMMDD-01 --days 2 --max-order-usdt 20 --lever 2

# 2) 只读预检（L0/风控暂停/外仓/外挂单/条件单/权益地板；拒绝则退出码 3）
.venv/Scripts/python.exe scripts/qbot_live.py --preflight-only

# 3) 零 POST 试运行（行情→策略→执行器接线，dry_run 分支不触任何下单/撤单）
.venv/Scripts/python.exe scripts/qbot_live.py --dry-run --duration 120

# 4) 正式（=资金动作；主引擎持有 BTC/ETH 同标的仓位/挂单时预检会拒绝）
.venv/Scripts/python.exe scripts/qbot_live.py --duration 0

# 撤销
.venv/Scripts/python.exe scripts/qbot_live_arm.py revoke --actor <签字人>
```

排他约束：clOrdId 前缀 `qbot`（主系统 `okxqt` 永不互撤）；仓位对账先入账后对账、
同一标的连续 2 tick 漂移才停机（吸收成交回报延迟）；停机 = 撤全部 qbot 前缀挂单 +
按自记仓位 `reduceOnly` 全平。详见专项文档。

## 已知边界

- 本栈实测下单路径 p50 ≈2.08s（fetch_open_orders），`latency.floor_ms=1000`
  为保守下限：这里的高频 = 1s 级 tick 决策，不是亚毫秒 HFT；
- 轮询为公共 REST（经 127.0.0.1:7897 代理）；OKX 公共行情限频 20 req/2s/IP，
  当前 2 标的 × 2 端点 ≈ 8 req/2s，留有余量，勿盲目压 poll_interval；
- WebSocket 行情为 v2 候选（可去掉 REST RTT 抖动），未实施。
