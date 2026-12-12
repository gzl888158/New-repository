# r169/R1-1 子账户隔离与划转执行手册（qtengine21）

- 状态：**阻塞在用户网页操作**（创建子账户/密钥/划转）。代理侧只读探针已完成；未改 .env、未改配置、未动引擎。
- 决策（2026-12-12 用户确认）：划转路径「先划 36.5U」；交易预算「按 50U 全面重标定」；系统残仓「留在主账户」；子账户名 `qtengine21`。

## 一、已核实事实（2026-12-12 15:21–15:41，只读）

- 主账户 uid `120878257833914368`，`acctLv=2`（单币种保证金），`posMode=net_mode`，`is_master=True`，实盘（非模拟）。
- `.env` 共 7 组密钥（默认 + `_1/_2/_3/_6/_7/_8`），**全部同属主账户，权限仅 `read_only,trade`**，无「资金划转」「子账户管理」权限——故代理无法代创建子账户或划转。
- 子账户列表为空（`/api/v5/users/subaccount/list` 返回 0 条）。
- 资金账户 USDT：0。
- 交易账户 USDT：`eq=50.30`，`availBal=36.55`，`frozenBal=13.74`
  - 手动挂单保证金 `ordFrozen/imr=12.00`
  - 系统残仓保证金 ≈1.45
  - 费用/浮亏差额 ≈0.29
- 手动挂单（不碰）：`SUI-USDT-SWAP` 卖限价 1022 张 @0.5871，`clOrdId` 为空、非系统前缀，冻结 12.00U。
- 系统残仓（按决策留在主账户）：`SUI-USDT-SWAP` 空 -5 张，02:34:39 开仓，现价基准 0.5818，notional≈2.93U；交易所侧条件单 TP 0.569 / SL 0.6005（系统 clOrdId）。
- 运行态：引擎 pid 22788，`risk_status.is_paused=true`（EXTREME rapid_drawdown，02:42 起），装载后由新基线决定，恢复交易须用户发令。

## 二、用户网页步骤（代理不能代办；密钥不要发聊天）

1. **创建子账户**：OKX 网页 → 资产 → 子账户 → 创建子账户；登录名 `qtengine21`（普通子账户）。
2. **设置账户模式**（与主账户一致，否则下单报错）：`单币种保证金模式` + 持仓模式 `买卖模式(net_mode)`；子账户权限开启「交易/合约」。
3. **创建子账户 API Key**：权限只勾 `读取 + 交易`，**不要勾提币、不要勾资金划转**；IP 白名单与现有密钥保持一致（没有则留空）。
4. **划转 36.5 USDT**：主账户 → 子账户 `qtengine21`；来源选「交易账户」（当前 USDT 全在交易账户，资金账户为 0），到账选子账户「交易账户」；平台内划转零费用、即时。
5. 完成后告知代理（只报“完成”，不发 Key）。代理先用主账户密钥只读核验：
   - 子账户列表出现 `qtengine21`
   - `GET /api/v5/asset/subaccount/balances?subAcct=qtengine21` 到账≈36.5U
   - 子账户 `account/config`：uid≠主账户、acctLv=2、posMode=net_mode

## 三、.env 切换（用户自行编辑；密钥绝不进聊天/不入库）

1. 备份：`cp .env .env.bak.r169`（`.gitignore` 已覆盖 `.env.*`）。
2. 默认三件套改为子账户：
   - `OKX_API_KEY=<子账户 Key>`
   - `OKX_SECRET_KEY=<子账户 Secret>`
   - `OKX_PASSPHRASE=<子账户 Passphrase>`
3. 六组主账户编号密钥全部改名（保留值以便回滚）：
   - `OKX_API_KEY_1/2/3/6/7/8` → 前缀 `MASTER_`（及对应 `SECRET/PASSPHRASE`）
   - 效果：`load_config` 只装载子账户 1 组密钥；主账户密钥不再被引擎/看板使用。
4. 切换后代理用新密钥只读复验：`perm=read_only,trade`、uid=子账户、余额≈36.5、持仓 0、挂单 0。
5. 说明：7 密钥→1 密钥，REST 限流余量下降；观察窗若 429 频发，再在网页为子账户增配 2 组只读+交易密钥。

## 四、50U 配置重标定（装载窗口执行；当前不改盘）

| 配置键 | 现(21U) | 新(50U) | 说明 |
|---|---|---|---|
| `trading.total_capital` | 21.0 | **50.0** | 仓位/收益基准；到账 36.5 期间属过渡态 |
| `risk.max_single_order_usd` | 8 | **9** | 上限天花板 |
| `risk.max_single_order_absolute_usd` | 缺省 0（关闭） | **6.0** | 开仓端到端绝对帽（min 语义、平仓豁免）；`ratio 0.4→0.12` 仅到 8U，不达 6U |
| `risk.max_symbol_position_ratio` | 0.3 | **0.19** | 50×0.19×0.95≈9U |
| `adaptive_position_sizing.max_order_usdt` | 6.0 | **6.0（首发不动）** | R4：6→9 需新账户 20 笔达标后再发令；仅约束统一仓位器，**不约束 grid 自身路径** |
| `strategies.grid.max_order_notional_usdt` | 6.0（r171 缺省=adaptive 6.0） | **6.0 显式落盘** | grid 原单笔上限=`权益×0.3×0.95`，50U 时≈14.34U；绝对帽跨权益恒定，防止充值后无声放大 |
| `strategies.trend.max_position_usdt` | 3 | **4.5** | 保证金×2x=9U 天花板；受 adaptive 6U 约束 |
| `strategies.ema_trend.max_position_usdt` | 3 | **4.5** | 同上 |
| `strategies.donchian_breakout.max_position_usdt` | 3 | **4.5** | 同上 |
| `strategies.grid.max_daily_loss_usdt` | 0.4 | **1.0** | 50U×2% |
| `trading.min_notional_usd` / `adaptive.min_notional_usd` | 5.0 | 5.0 | 5–6U 有效名义带保持 |
| `trading.daily_max_loss/hourly/weekly/max_drawdown` | 0.02/0.007/0.05/0.10 | 不变 | 相对权益，自动缩放 |
| `trading.max_total_leverage` / `max_concurrent_positions` | 2.0 / 2 | 不变 | 2 仓×6U=12U≈33%×36.5U |

- **R4 证据（供装载发令时对照）**：最近 20 笔净 −1.59U、费用 1.82U、胜率 10/20，未达 6→9U 门槛；故首发维持 adaptive 6U 帽，仅把天花板调到 9U。
- **口径澄清（r171）**：50U 下 `risk.max_single_order_usd 8→9` 并非实际约束——risk_gate 单笔 cap=`max(max_single_order_usd, 权益×max_single_order_ratio 0.4)`≈20U；`max_symbol_position_ratio` 在 risk_gate 是**保证金**口径，而 grid 用它做**名义**比例帽。真正把 grid 单笔守在 5–6U 的是 r171 新增的 `strategies.grid.max_order_notional_usdt`（缺省取 adaptive 6U）。**没有它，50U 权益下 grid 会按 0.3×50×0.95≈14.34U 下单**（16:03–16:32 日志实测）。
- 到账 36.5U 与 50U 基准的过渡差：单笔 6U 占权益 16.4%（50U 时 12%），日亏 2% 按实时权益计算；补划至 ~50U 后回到设计口径。
- 后续补划（手动单了结后 ~13.5U）：到账会触发 baseline reset；按 r167 教训，effective_peak 未必随流入上移，需走签字 peak_repair 重锚，避免回撤口径失效。

## 五、装载窗口步骤（须用户发令；代理不自行重启）

1. 停引擎/看板（用户发令后执行，最小停机窗口）。
2. 归档（不删除，保留审计）：
   - `data/risk_status.json` → `data/archive/risk_status_pre_r11_<ts>.json`（清掉主账户峰值/暂停承接；新账户按首笔权益起峰）
   - `data/risk_gate_status.json` → 同上（启动后自动重建）
   - `data/manual_override_positions.json` → 归档后写回 `{}`（新账户无手动仓；防止旧白名单误豁免子账户币种）
3. 应用第四节配置表（逐项 diff，备份 config.yaml）。
4. 启动引擎（`start.py`，不重定向 stdin）→ 就绪/health 200。
5. 启动看板进程（可单独重启，不影响引擎）。
6. 验收：
   - `account/config` uid=子账户；引擎权益≈36.5、持仓 0、挂单 0
   - `risk_status`：初始权益=峰值≈36.5、DD≈0、暂停态符合发令（默认新基线不承接旧盘暂停）
   - `/api/intervention/status`：只读 gate 单源（r169 `pause_source/global_state` 字段生效）
   - 看板权益/保证金/浮盈亏不含主账户手动仓；熔断只对子账户
   - 首单进入 5–6U 名义带；费用/毛利、日笔数按观察窗记录
7. 观察窗：按用户指定时长；异常立即停手报用户。

## 六、回滚

1. 停引擎 → `cp .env.bak.r169 .env` → 恢复 config.yaml 备份 → 恢复 `manual_override_positions.json` 与 `risk_status.json` 归档 → 启动。
2. 子账户资金回主账户：需用户在 OKX 网页划转（子账户密钥无划转权限，代理不能代办）。
3. 主账户手动挂单/残仓全程不受代理触碰。

## 七、边界与已知遗留

- 本轮代理未改 .env、未改配置、未重启、未下单/撤单/划转；引擎维持 EXTREME 暂停。
- 切换后看板只显示子账户，主账户手动仓不再可见（需另设只读实例时另行讨论）。
- `profit_sweep` 依赖划转权限，子账户密钥同样无该权限，落袋路径保持现状（失败/跳过），观察窗确认无新增异常日志。
- 账本（trades/account_history）保留主账户历史；R1-1 验收以子账户账单口径为准，账本单源/去重仍归 R1-2。
