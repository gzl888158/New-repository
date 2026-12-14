# r177（T2.2）Phase 1：影子装载验收与 24h 窗口开启

日期：2026-12-14　｜　阶段：2 第二子项 Phase 1　｜　依据：用户指令「立即按既定顺序执行：
停机窗 → config 备份+diff 并提交 → start.py → 验收（boot 指纹、shadow 生效证据、池读回
enabled、只读探针、零异常）→ 开启 24h 影子窗口」
　｜　方案：`docs/ops/_r177_t22_candidate_pool_plan.md` §四
　｜　状态：**装载完成，24h 影子窗口运行中**。窗口起点 **2026-12-14 12:07:07**，
终点 **2026-12-15 12:07:07**。

## 一、停机窗

- `scripts/ops/stop.py` exit 0：无残留 python 进程、8080 端口释放、`app.lock`/`heartbeat`/
  `startup_status` 清除（`docs/ops/_r177_phase1_stop.out`）。
- 停机窗时长约 1–2 分钟（stop ≈12:06 → boot 12:07），符合 ≤2 分钟约束。

## 二、config 变更（提交 `357d8d5`）

- 备份 `data/config.yaml.bak.r177_phase1`（12:06:38）；插入两键后 diff 仅 +7 行：
  `candidate_pool_mode: true`、`candidate_pool: [XRP, SUI, ARB]`
  （`docs/ops/_r177_phase1_config_diff.out`，段位 `focused_allocation` 顶层、
  `focus_switch_unproductive_sec` 之后）；其余 config 未动。

## 三、启动方式：shadow 以进程环境变量注入（偏离说明）

- `.env` 的 `OKXQT_SHADOW_MIRROR` 仍为 **off**（用户规则：`.env` 由用户自行编辑，未代改）。
- 本窗口采用**进程环境变量注入**：PowerShell 会话内 `$env:OKXQT_SHADOW_MIRROR="shadow"`
  后 `Start-Process` 启动；`start.py` 自带 `load_dotenv(override=False)`（已存在环境变量
  优先）→ 引擎进程内 `os.environ` 即为 shadow，`load_shadow_mirror` /
  `shadow_intent` 取值路径确定返回 shadow。
- **生效证据**：psutil 直读进程环境——engine PID 20872 与 main shim PID 20860
  均为 `OKXQT_SHADOW_MIRROR=shadow`。
- **限制**：该注入与本次进程链生命周期绑定；下次重启若不再注入则回到 off（届时按
  Phase 1 是否结束决定，或用户自行改 `.env` 一劳永逸）。本偏离已向用户报告。

## 四、boot 验收

| 项 | 值 |
|---|---|
| boot_fingerprint | commit `357d8d5` / tree_clean=true / dirty_count=0 / config_dirty=[] / pid 20872 |
| startup_status | main_ready=true、dashboard_ready=true |
| pid 一致性 | `app.lock`=20872、`heartbeat.json` pid=20872、日志 `pid=20872` 三处一致 |
| PID 链 | start.py 31392→26712；watchdog 31560→11852；main shim 20860→engine 20872；dashboard 21248→25956 |
| 8080 | HTTP 200 |
| risk_status | equity 30.7013 / effective_peak 30.7079 / dd 0.021% / is_paused=False |
| kill_switch | enabled=False（沿用 r150 operator_signed disable） |
| heartbeat | 12:08:48 持续刷新 |

## 五、影子生效证据

- 进程环境 `OKXQT_SHADOW_MIRROR=shadow`（见 §三，结论性）。
- **零交易所委托**：`orders.db` 三态计数自我后逐项不变——
  cancelled 572 / filled 1994 / rejected 14605（停机前后采样完全一致）；日志自 12:07
  零真实下单（7 条 "Subscribed to order_placed/order_rejected" 均为事件总线订阅行，非委托）。
- `data/shadow_intents.jsonl` 尚无 12:07 后新行：自 boot 起信号稀疏
  （allocator 决策 0 行），首笔意图出现后将自动落盘，属窗口内待观察项（非阻塞证据）。

## 六、池读回 enabled

`CandidatePool.from_config(config.yaml focused_allocation)` 读回：
mode=True、pool=['XRP','SUI','ARB']、enabled=True；allows(XRP/SUI/ARB)=True、
allows(ETH)=False。boot `config_dirty=[]` 确认装载的就是提交态。

## 七、装载后只读探针 vs 停机前基线

`scripts/ops/_probe_api.py`（exit 0，12:08:39，`docs/ops/_r177_phase1_post_probe.out`）：

| 项 | 停机前 12:05:57 | 装载后 12:08:39 | 判读 |
|---|---|---|---|
| 仓位 | 2（SUI short -9 / XRP short -0.14） | 同 2 笔、规模未变 | ✓ 零变化 |
| 条件单 | 10 笔 live | 10 笔同 algoId 全部 live | ✓ 引擎未取消/重建（保护在） |
| 挂单 | 0 | 0 | ✓ |
| cashBal / frozen | 14.8527 / 8.0915 | 14.8527 / 8.1127 | 保证金随标记价微调，非新委托 |
| totalEq | 30.7034 | 30.6859 | MTM 波动 |
| orders.db 计数 | 572/1994/14605 | 完全相同 | ✓ 零新增委托 |

## 八、日志核查（自 12:07）

- Traceback：**0**。
- ERROR：**1 条** — `#169 Reconciliation fetch exchange orders TimeoutError`（代理网络瞬时
  超时，与 7 条 `order_persistence slow patrol I/O` 警告同源；只读拉单失败，下轮自愈）。
- WARNING 全部为已知安全类：guard-disposition 孤儿持仓止损循环 skipped ×7 + 条件单心跳
  补挂 skipped ×2（**never_touch 守卫在保护框架外持仓/手动仓，按设计跳过**）；
  RegimeArbiter 冲突 ×6；Emergency reserve replenish 0U ×2（小资金已知）；
  OOS grid 验证失败 ×2（优化器已知噪声）；启动重复注册 ×4（main+dashboard 双注册，无害）。
- `allocation_decisions.jsonl` 自 12:07 = 0 行（信号稀疏）；allow_pool 分布待窗口内积累。

## 九、风险与偏离

1. **框架外 2 仓位（SUI -9、XRP -0.14，今晨引擎开立）**：影子期内引擎不下单/不改单，
   两仓仅由交易所侧 10 笔条件单保护（algoId 已核对全部 live）；手动仓守卫按设计跳过
   其止损循环。若条件单被外部撤销将失去保护——窗口内以只读探针持续核对。
2. **shadow 依赖进程 env 注入**（§三）：重启即失效，需重注入或改 `.env`。
3. `engine_peak_equity 55.31` 仅诊断（effective_peak 30.71 才是回撤分母），维持原判。

## 十、24h 窗口验收 / 中止 / 回滚

- 窗口：2026-12-14 12:07:07 → 2026-12-15 12:07:07。
- 验收（方案 §四）：① `shadow_intents` 名义合规率 ≥95%（5–6U 口径）、0 笔 >8U；
  ② `allocation_decisions` 出现 `allow_pool` 且分布与重放基线方向一致
  （{XRP,SUI,ARB} 预期 +609 量级）；③ 零交易所委托、零 Traceback、无新增异常。
- **中止/回滚**：任何真实委托出现 / 条件单保护丢失 / 异常连环 → 立即停手报用户；
  回滚 = `candidate_pool_mode: false` + 最小停机窗重启（≤2 分钟）；影子取消 =
  去注入重启（env 不注入即回 off）。

## 十一、证据

`docs/ops/_r177_phase1_stop.out`、`_r177_phase1_config_diff.out`、
`_r177_phase1_pre_probe.out`、`_r177_phase1_post_probe.out`（本批入库）；
`data/boot_fingerprint.json`、`data/risk_status.json`、`data/kill_switch_state.json`、
`data/orders.db`（运行态）。
