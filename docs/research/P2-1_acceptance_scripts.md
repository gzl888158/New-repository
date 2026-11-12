# P2-1 验收脚本方案（E1 / E2 / E3 + 门禁汇总）

> 状态：**只出方案，不实施**。文中标注「已实现」的命令均已在当前 venv 实跑验证（见第 7 节）；
> 标注「待实现」的脚本只给出约定接口，尚未落代码。
> 运行环境：Windows PowerShell 5，仓库根 `e:\新建文件夹\okx_quant_trading`，
> 解释器统一用 `.\.venv\Scripts\python.exe`（Python 3.12），不使用系统 python。

---

## 1. 脚本清单与职责

| 编号 | 脚本（计划路径） | 职责 | 状态 |
|---|---|---|---|
| E1 | `tests/parity/parity_harness_m3.py` + `tests/parity/run_parity_report_m3.py` | 同一份行情驱动「开关关 / 开关开」两条真实路径，逐字段比对完整下单 payload | 已实现 |
| E1-基线 | `tests/parity/parity_harness.py` + `run_parity_report.py` | M2 口径：旧路径 vs 纯核函数，L1 意图序列比对 | 已实现（保留作回归锚点） |
| E1-驱动 | `backtest/decision_driver.py` | 1m bar 聚合为 1H 指标、构造 `GridDecisionContext`、`ctx_hash` | 已实现 |
| E1-探针 | `tests/parity/probe_offline_feasibility.py` | 验证真实 `GridStrategy` 能否完全脱网驱动（可行性门禁） | 已实现 |
| E2 | `live/shadow/signal_shadow.py`（计划） | 实盘影子采集：只读订阅信号与决策输入，落 JSONL，不下单 | 待实现 |
| E3 | `tests/parity/e3_cross_mode_parity.py`（计划） | 消费 E1 决策序列 + E2 影子记录，按 `(symbol, bar_ts)` 对齐跑五层断言 | 待实现 |
| 门禁入口 | `scripts/p2_acceptance_gate.py`（计划） | 串起 E1/E2/E3 + 复杂度门禁 + pytest，汇总退出码 | 待实现 |
| 复杂度门禁 | `scripts/complexity_freeze.py` | 生产 LOC/文件/函数长度冻结 | 已实现 |

### 1.1 CLI 约定

现状（已实现，无参数，直接跑）：

```powershell
.\.venv\Scripts\python.exe tests\parity\run_parity_report_m3.py
.\.venv\Scripts\python.exe tests\parity\run_parity_report.py
.\.venv\Scripts\python.exe tests\parity\probe_offline_feasibility.py
```

目标 CLI（E1 参数化后，默认值必须等于今天脚本里的常量）：

```text
python -m tests.parity.e1_replay \
  --symbol BTC-USDT-SWAP --start 2026-09-01 --end 2026-11-10 \
  --interval 1m --warmup-bars 120 --grid-step 0.005 --seed 20261112 \
  --max-bars 200000 --out data/parity/e1/
```

| 参数 | 含义 | 默认 |
|---|---|---|
| `--symbol` | 标的（可重复） | `BTC-USDT-SWAP` |
| `--start/--end` | UTC 时间窗（含端点） | 最近 90 天 |
| `--interval` | bar 周期 | `1m` |
| `--warmup-bars` | 预热 bar 数（只算指标不比对） | `120` |
| `--grid-step` | 网格间距（P32 门禁输入） | `0.005` |
| `--seed` | 合成行情种子（离线重放用） | `20261112` |
| `--max-bars` | 单次上限 | `200000` |
| `--out` | 输出目录 | `data/parity/e1/` |

E2：

```text
python -m live.shadow.signal_shadow --symbols BTC-USDT-SWAP,ETH-USDT-SWAP \
  --days 30 --flush-rows 500 --out data/parity/e2/
```

E3：

```text
python -m tests.parity.e3_cross_mode_parity \
  --e1 data/parity/e1/decisions.jsonl --e2 data/parity/e2/shadow.jsonl \
  --out data/parity/e3/ --fail-on l1,l2,l3,l5
```

门禁入口：

```text
python scripts/p2_acceptance_gate.py --stage e1 --strict
python scripts/p2_acceptance_gate.py --stage e1,e2,e3 --days 30 --decisions 200000 --strict
```

### 1.2 依赖与输出目录

- 依赖：仅标准库 + 项目内模块（`loguru`/`numpy` 已在 venv）。E1/E3 不得连接交易所、不得下单、不得读写 `data/trading.db`。
- E1 输出：`decisions.jsonl`（每 bar 两条：legacy/core）、`parity_summary.json`、`report.md`、`divergences.jsonl`。
- E2 输出：`shadow.jsonl`（一行一次决策：输入快照摘要 + 输出 payload + 实际是否下单）、`shadow_daily_summary.json`。
- E3 输出：`cross_mode_summary.json`、`divergences.jsonl`、`report.md`。
- 目录约定：`data/parity/{e1,e2,e3}/`（不入库，`.gitignore` 已覆盖 `data/`）。

---

## 2. 数据与时间基准

1. **行情切片**：1m K 线，`[start, end]` 闭区间；按 `ts` 升序，`ts` 为 **bar 收盘时间**（与 `Bar.ts_ms` 一致）。
2. **预热**：前 `--warmup-bars`（默认 120）只推进状态（ATR/EMA/趋势偏置/网格层），不参与比对；预热不足 20 根时 ATR/趋势判定退化为 `sideways`，必须在报告中显式标注。
3. **决策点**：每个 bar 收盘时点做一次决策，`ctx.now_ms = ts_ms`；决策只允许读 `ts <= now` 的数据。
4. **指标口径**：1H ATR/EMA 只由「已收盘」的 1m bar 聚合得到（`aggregate_bars`），禁止使用当前 bar 之后的数据。
5. **乱序/重复**：按 `ts` 排序后去重（同一 `ts` 保留最后一条），乱序输入在报告中计数为 `reordered`。
6. **缺失 bar**：不做插值、不补 Synthetic bar；缺失处**不产生决策**，统计 `gap_ratio = 缺失分钟数 / 应有分钟数`。`gap_ratio > 0.5%` 视为数据质量不达标（退出码 20）。
7. **无未来函数**：三条硬约束——① 核内禁止 `now()`/`time`/`await`（AST 测试已强制）；② Adapter 的 `last_tick_price`、`trend_bias`、ATR 均为「上一根已收盘 bar」的值；③ E2 影子记录写入真实决策时刻，E3 对齐时只允许 `bar_ts` 相等，不允许「就近匹配」。
8. **确定性钉死**：时段风险叠加（UTC 高风险小时 +0.10）在离线比对中固定为 0；随机行情必须固定 `--seed`；任何墙钟依赖（信号节流/冷却）在 E1 中置 0（对应 Adapter 豁免项）。

---

## 3. 断言实现

五个比较器（E1 已实现于 `tests/parity/parity_harness_m3.py`，E3 复用同一份）：

| 层级 | 比较函数（现名/计划名） | 归一化规则 | 容差 |
|---|---|---|---|
| L1 意图序列 | `_payload_key` | `direction` 转小写；`price` 保留 8 位；`confidence` 保留 4 位 | 三元组完全相等 |
| L2 数量 | `_diff_fields` + `_relative_error` | 用双方较大值做分母 | 相对误差 ≤ 0.5% |
| L3 止损止盈 | `_diff_fields` | `stop_loss` / `take_profit` / `take_profit_levels[]` 逐项比较 | 绝对误差 ≤ 1e-6；`take_profit_levels` 长度必须相同 |
| L4 拒绝原因码 | `classify_reason`（旧路径日志）+ `GridRejection.reason_code` | 映射到同一套 reason code；无法映射归 `unknown` | 双方拒绝码集合相等 |
| L5 数值精度 | `_diff_fields` + `price_mismatch`/`confidence_mismatch` | 价格 8 位、置信度 4 位 | 价格严格相等；置信度差 ≤ 1e-4 |

**NaN/Inf**：任一字段为 `NaN/Inf` 直接判失败（不允许用 `abs(nan-nan) <= tol` 绕过）。

**失败输出**（`divergences.jsonl`，一行一处分歧）：

```json
{
  "ts_ms": 1760009120000,
  "symbol": "BTC-USDT-SWAP",
  "ctx_hash": "9f2c…（16 位前缀用于人读，完整值在同字段）",
  "layer": "L2",
  "field_diff": {"quantity": {"legacy": 0.0099, "core": 0.0101}},
  "legacy_payload": {"direction": "sell", "price": 50758.83, "quantity": 0.0099, "stop_loss": 51570.97, "take_profit": 50187.79, "confidence": 0.4969},
  "core_payload":   {"direction": "sell", "price": 50758.83, "quantity": 0.0101, "stop_loss": 51570.97, "take_profit": 50187.79, "confidence": 0.4969},
  "repro": "python -m tests.parity.e1_replay --bars-file data/parity/e1/bars.jsonl --only-ts 1760009120000 --grid-step 0.005"
}
```

**最小复现片段**：E1 落盘时同步写 `bars.jsonl`（只含决策窗口所需 bar），`--only-ts` 可单独重放该 bar 并打印完整 ctx（`ctx_hash` 由 `backtest/decision_driver.py::ctx_hash` 计算）。

**对比函数命名约定**（E3 计划）：`compare_l1/compare_l2/compare_l3/compare_l4/compare_l5`，签名统一
`compare_xx(left: dict, right: dict, tol: Tolerance) -> DiffResult`，便于单测直接覆盖。

---

## 4. 通过标准与退出码

### 4.1 判定条件

| 场景 | 通过条件 |
|---|---|
| 单次 E1 比对 | L1 = 100%；L2 = 100%；L3 = 100%；L5 价格不一致 0 次、置信度不一致 0 次；幽灵 pending = 0；`gap_ratio ≤ 0.5%` |
| E1 场景矩阵 | 至少覆盖「正常间距 / 间距不足 / 单边上涨 / 单边下跌 / 震荡」5 个场景，全部通过 |
| E2 影子连续 30 交易日 | 每日 `decision_coverage ≥ 99.5%`（实盘决策被影子记录的比例）；无 `publish_failed`；影子记录条数 ≥ 实盘信号条数 |
| E3 20 万次决策门禁 | 对齐成功 ≥ 199,000（99.5%）；L1/L2/L3/L5 均为 100%；L4 拒绝码一致率 ≥ 99%（`unknown` 占比 < 1%） |
| 复杂度门禁 | `complexity_freeze.py` PASS |

### 4.2 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部通过 |
| 10 | L1 意图不一致 |
| 11 | L2 数量超差 |
| 12 | L3 止损止盈超差 |
| 13 | L5 精度超差 |
| 14 | L4 拒绝码不一致超阈 |
| 20 | 数据质量问题（gap/乱序超阈、字段缺失） |
| 30 | 环境问题（venv/依赖/输出目录不可写） |
| 40 | 通过率未达门槛（E2/E3 覆盖率或条数不足） |

### 4.3 接入方式

```powershell
# 本地
.\.venv\Scripts\python.exe tests\parity\run_parity_report_m3.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
.\.venv\Scripts\python.exe -m pytest tests\parity -q
.\.venv\Scripts\python.exe scripts\complexity_freeze.py

# CI（计划）：任一步退出码非 0 即失败
python scripts/p2_acceptance_gate.py --stage e1 --strict
```

---

## 5. 失败处置

| 差异类型 | 处置 |
|---|---|
| L5 精度差（≤1e-4 但非 0） | 告警，记录趋势；连续 3 日扩大即升级为阻断 |
| L4 拒绝码不同但「都无信号」 | 告警（门禁位置差异），不阻断 |
| L1/L2/L3 任一不一致 | 阻断，禁止打开 `decision_core_enabled` |
| L2 超差但 L1 一致 | 优先怀疑执行层参数注入（资金/杠杆/最小手数）差异，而非核缺陷 |
| 影子记录缺失 / 覆盖率不足 | 阻断 E2 通过，按环境问题处理 |
| E1/E2/E3 连续 3 日不过 | 触发回滚：`decision_core_enabled=false`；仍不过则 `git revert` 对应提交 |

**核内缺陷 vs 适配层口径差异**的判定顺序：

1. 看 `ctx_hash` 是否一致：**ctx 不同 → 适配层/数据口径问题**（取数、时间戳、缓存 TTL）；
2. `ctx` 相同但 `intents` 不同 → **核内缺陷**（纯函数可直接用最小片段单测复现）；
3. `intents` 相同但 payload 不同 → **执行层差异**（资金/参数注入），归 L2/L3；
4. 只有拒绝码不同 → 门禁顺序差异，归 L4 告警。

**回滚触发条件**（满足任一）：① 实盘信号数与影子预期偏差 > 20% 连续 2 小时；② 出现 `Ghost pending` 或网格层锁死告警；③ 重启后 10 分钟内出现同一条 ERROR/CRITICAL 高频复现。

---

## 6. 运行成本与频率

| 项 | 实测/估算 |
|---|---|
| E1 单次（1500 根 1m bar，双路径） | 约 3–5 秒，峰值内存 < 300 MB |
| E1 全量（20 万 bar，5 场景） | 约 10–15 分钟，磁盘输出 < 200 MB |
| E2 影子（常驻） | 每决策一次内存拷贝 + 一次 JSONL 追加；CPU < 1%，每日输出约 20–60 MB |
| E3 对齐（20 万条） | 约 1–2 分钟（纯内存比对） |

**影子常驻不影响实盘的约束**：

1. 只读钩子挂在信号发布之后（`publish_signal` 返回后），不阻塞主链路；写盘用 `flush_rows` 批量 + 后台线程；
2. 禁止在钩子里做网络/DB 查询，只序列化已有对象；
3. 钩子异常必须 `try/except` 吞掉并计数，绝不允许把异常抛回交易链路；
4. 采样率可配（`--sample 1.0`），高负载时降到 0.1 仍能满足统计口径。

频率建议：E1 每次改动后跑；E2 常驻；E3 每日收盘后跑；门禁入口在合并前跑一次 `--strict`。

---

## 7. 已实跑验证的命令与结果（2026-11-12，venv）

| 命令 | 结果 |
|---|---|
| `.\.venv\Scripts\python.exe tests\parity\probe_offline_feasibility.py` | exit 0；结论「GridStrategy 可完全脱网驱动，0 硬阻塞」 |
| `.\.venv\Scripts\python.exe tests\parity\run_parity_report.py` | exit 0；M2 报告重生成，L1 30/30 |
| `.\.venv\Scripts\python.exe tests\parity\run_parity_report_m3.py` | exit 0；L1 22/22、L2 22/22、L3 22/22，幽灵 pending 0 |
| `.\.venv\Scripts\python.exe -m pytest tests\parity tests\unit\test_grid_decision_core.py -q` | 101 passed |
| `.\.venv\Scripts\python.exe -m pytest tests -q` | 5326 passed |
| `.\.venv\Scripts\python.exe scripts\complexity_freeze.py` | PASS（223056 / 基线 223060） |

> 待实现脚本（E1 参数化、E2、E3、`p2_acceptance_gate.py`）不在本次范围内；上表命令可直接照跑。
