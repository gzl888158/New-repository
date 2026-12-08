# 日报 2026-12-08

## 一、r127 启动同步成交张数崩溃修复（已提交 `add7384`，未装载）

- 指令「授权执行，JCT −203是手动仓位」：只授权修复 `OrderStartupSynchronizer` 崩溃点；整栈未拉起（自动交易恢复属运营者单独确认项）。
- 根因：12-07 13:15–13:17 三次启动崩溃循环 `AttributeError: 'OrderStartupSynchronizer' object has no attribute '_contracts_to_coins'`——该方法只在 `OrderPatrolService` 上。两处误调：run() 匹配分支（直接抛出）、`_resolve_missing_local()`（被 except 吞掉→dirty_orders 关闸）。触发条件＝非正常停机后的恢复路径（本地未完结单与交易所挂单匹配）。
- 修复（`execution/order_persistence.py` 两处各 1 行）：改用同文件 L944 既有模块级 `_contracts_to_coins_helper`；状态机/闸门/告警零改动；净增 0 行（4/4）。
- 红证：`docs/ops/_r127_startup_sync_red_proof.txt`（修复前 2 failed，实盘同款 AttributeError＋脏单关闸）；修复后定点 **33 passed**（新增 2＋相关 31）。
- 全量分片回归 `docs/ops/_regression_20261208_0914_chunked_final.txt`：**8417P / 3F / 0E / 0S**（起点 `add7384`、504 文件、20 桶、1278s、BelowNormal、guard **CLEAN**）。3F 全数归因：c01 freeze＋c13 census＝并行 r118 未提交 9 个 `orchestration/*` 净增 +415（numstat 逐文件 net 14/29/55/210/39/3/57/7/1 与门禁 [B] 一致，本轮零交集、未 `--update`）；c10＝常驻 #498。本轮测试在 c17 桶内 0 红。
- 边界：未动阈值/资金/杠杆/委托/`config.yaml`；未触碰用户手动仓位（ETH-USDT-SWAP 空 1.73 与 09:11 外部 reduce-only 单）与任何订单。
- 实况探针 `docs/ops/_r127_live_probe_20261208.txt`：本仓无引擎/看板进程；交易所仅 ETH 空 1.73（cross 50x）；JCT 已不在场；`risk_status.json` 已被改写为 `is_paused=false`（12-07 15:03）。

## 二、12-07 13:36 整栈停摆成因补证（只读，追加到 `docs/ops/_stack_outage_20261207_1336.txt` §6）

- 结论：**人为 hard-stop（start.py 菜单 2 / hard_stop() 路径）**，非崩溃、非关机、非计划任务。
- 证据：OS uptime 自 11-30（无重启）；System/Application 日志停栈时刻无关机/崩溃事件；13:35:54–13:36:0x PowerShell 控制台 5 秒内 10+ 密集启停＝四轮 `Stop-Process -Force` 循环特征；锁文件被清理（hard_stop 特有）；`data/stop_inflight.json` 无新记录（排除 stop.py）；两个 supervisor 计划任务 Disabled、`OKX_DailyCheck` 无关。
- 上下文：13:30:23 运营者干预置 paused；13:35:20–23 保证金率 33.8% 紧急告警、STRK −192.96%；停栈后 STRK 在交易所被手动平掉。无法从本机日志定位具体控制台/用户（无 4688/4104 审计）。

## 三、r128《核心交易模块深化》总体计划（只读分析＋文档，未启动引擎、未改交易代码）

- 交付：`docs/ops/_core_trading_deepening_plan.md`。模块地图（执行链/TP-SL 出场/风控对账/信号调度/监控告警/行情感知）＋逐模块现状盘点（台账债务归并）＋B1–B5 批次路线＋第一批（1a 全局趋势扫描＋1b 开单全链路验证）详细设计与验收指标＋待拍板 5 项。
- 新登记 **#520**（P2）：决策审计链因果回路断——`record_decision_execution`/`record_decision_outcome` 全仓零调用，6,060 条条目 `executed` 恒 false / `outcome` 恒 pending；条目无 trace_id；`trades.signal_id` 仅 16/266 非空。修法归入 B1/1b（context 增 trace_id＋事件侧回写）。
- 只读证据：`order_attempts` 210,981 行（signal_rejected 83,060／order_rejected 4,995／placed 1,632／filled 1,128／cancelled 348，18 层拒因）；`orders.db` filled 1,964 行中 1,520 行 `filled_quantity=0`（77%，#426/#432 仍活）；`fill_quality` 559；`trades` 266（trace_id 259 非空）；trace_id 实链正证（12-07 09:09 ETH 单 9 条事件同 evt id，经 `agi_order_context()` 透传）。
- 第一批验收要点：扫描 N=24 单轮 p95≤15s、周期 60s、覆盖率≥95%、30 天回放方向命中≥55%；验证 7 天窗≥99% 成交单有完整 trace 时间线、拒因 100% 可归因、页面 p95<1s；全量回归照常（外来 +415／#498 归因）。
- 边界：引擎不启动（运营者未点头）；不动 ETH-USDT-SWAP 手动空单 1.73 与外部挂单；不改策略/杠杆；密钥红线；r118 外来 WIP 不触碰；计划待运营者审核后再启动 B1。
