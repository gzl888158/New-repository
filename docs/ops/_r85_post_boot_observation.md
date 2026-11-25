# 第 85 轮·重启后装载证明与观察窗（原件）

- 停止：02:12:34 `stop.py` rc=0（端口 8080 已释放、`app.lock/heartbeat/startup_status` 清理）
- 台账轮转：02:12:41 `rotate_contaminated_ledgers.py` → `ok rotated=2 skipped=0`（`risk_events.jsonl`、`notification_log.jsonl` → `data/archive/ledger_pre_rotate_20261126_021241`）⇒ 此后每一行都可归因于新构建
- 启动：02:12:41–02:12:55 `start.py` rc=0，**`Git 提交: 3546b76`**（本轮收口件），耗时 13 s
- 备份：02:01:10 `backup_state.py --label pre_restart_r85`（`trading.db` 92,909,568 B、`orders.db` 10,756,096 B 双件 integrity=ok，48 个 json → `backup/pre_restart_r85_20261126_020110`，`VERIFY OK`）

## 一、装载证明（#368 口径，第一次拿到完整证明）

| 字段 | 值 |
|---|---|
| `commit` / `current_commit` | `3546b76` / `3546b76` |
| `pid` | 90016（venv 桩 66732；`start.py` 打印的即引擎真实 worker） |
| `tree_clean` / `tree_digest` / `dirty_count` | **true / `clean` / 0** |
| `config_dirty` | `[]` |
| `matches_head` / `tree_matches_boot` | **true / true** |
| **`load_proof_complete`** | **true**，`gaps=[]` |

这是本项目第一次出现 `load_proof_complete=true`：r83 立 #368 时该判据恒不可达，因为
`working_tree.py` 用 `clean = not entries`，而 125 条从未入库的取证探针把 `dirty_count`
钉在 147。本轮先收敛分母（`3525ea0`）再重启，才有这条真读数。**判据本身没被改动过。**

## 二、行为面读数（窗 02:12:50 → 02:23:55，只读）

| 项 | 读数 | 归因 |
|---|---|---|
| `[FUNNEL]` 事件 | 22 条 | 见下 |
| `ema_trend ETH-USDT-SWAP` | 9× `gate=risk_gate reason=risk_gate_blocked:L0_kill_switch` | **L0 仍是唯一的硬阻塞**；其余闸门全过 |
| `ema_trend BTC-USDT-SWAP` | 9× `gate=signal_processor reason=high_value_symbol_low_equity` | 小账户高价值标的闸（存量设计，非缺陷） |
| `spot_grid ETH-USDT/XRP-USDT` | 3× `gate=regime_gate reason=reversal`、1× `reason=breakout` | 聚焦策略被 regime 门否决；**#384 需改性质，见第四节** |
| `rule_risk_min_margin` | **0 条** | #378 装载后该拒绝在本窗不再出现（改前窗内 51 次） |
| `gate_regime=` / `regime_gate:...@...`（#382 新串） | **0 条** | **#382 装载但未被走到**，见 #387 |
| `[OKX-50110]` / 真 401 | 0 条（`401` 的 505 次裸命中经逐条复看全是 `815/201/395` 之类数字子串） | #361/#357 本窗无触发面，装载判据只能靠指纹 |
| `patrol_api_failed` / `position_sync_degraded` | 0 / 0 | 与 #361 一致 |
| `orders.db` | 今日 0 笔、自启动 0 笔 | 一致（L0 armed） |
| `data/risk_events.jsonl` | 轮转后 **0 行** | 归因基线干净 |
| `data/control_audit.jsonl` | 今日 **0 行** | 无人尝试解除 |
| `/api/positions` | `state=ok source=exchange exposure_verified=true last_answer_age_sec=0.0 gaps=[]` | **#377 的新字段在盘中生效**（`answer_age` 此前无处可取） |
| `/api/kill_switch/status` | `enabled=true`，reason 含 `#375 verdict=key_set` | **#375 的 fail-closed 在生产里挡住了那条手写解除** |
| stall 尺子 | 6 条，全部落在 02:12:53–02:15:34，`blocked_total=13.2s`；其后 11 分钟 0 条 | 与既有「进程启动/采集段成簇」结论一致 |
| watchdog | `ops_watchdog.log` 全文件 `"action": "restart"` 0 次；栈内日志 02:12:46 起 `PID=66732` 心跳到 02:22:51，`healthy=true port_8080=true` | 本次是栈外重启，不消耗 10 次/小时预算 |
| CRITICAL | 12 条：#129 正解A 对 7 个 symbol 经交易所连续确认无持仓后放开保护（合规动作）；`agi_alert_action 动作起效率偏低 0%（0/300）` + `CRITICAL 告警无投递通道（provider 未配置）` | **#340 仍然成立**：CRITICAL 只落盘不出口 |

## 三、#382 的诚实结论：装载了，但没走到（新登记 #387）

本轮把 `_check_strategy_priority` 的 regime 尾检改成 `regime_gate:<策略>@<闸门regime><因子|main=<主regime>>`
并新增 `_main_regime_name()`，红证 8 条（`_r85_382_red.txt`）、真值表 3 条改前即绿。重启后窗内
该串 **0 次命中**，而实际否决发生在更上游的 `_run_perception_and_regime_gate`：
`services/signal_processor.py:1293`（感知闭环 `reject_gate`）与 `:1339`（`RegimeGate.evaluate`），
它们的 `reason_code` 直接取门控返回的 regime 名（`reversal`/`breakout`），到不了我改的尾检。
⇒ 登记 **#387**：归因面要挪到真正开火的出口（`:1293`/`:1339` 处补 `main_regime` 与因子，
并让 `[FUNNEL]` 的 reason 带上「闸门口径 vs 主口径」），`#382` 保留但不等于已见效。
这条只能由行为面证明，指纹证明不了「走没走到」。

## 四、#384 的性质要改：不是 symbol=None 的越权否决

`data/regime_arbiter/conflicts.jsonl` 自启动 28 行（02:12:50→02:25）逐行读：
`resolved` **全部是 `breakout`**，`strategy=weighted`，`main_conf` 0.63–0.95 对 `det_conf` 0.37–0.41；
`symbol=None` 的历史行 817 条里 resolved 分布为 range_bound 527 / extreme_volatility 226 / reversal 63 / breakout 1。
即：**聚焦策略被否决时，融合仲裁给该标的/全局的判决就是 breakout，而 `RegimeGate.evaluate`
对 breakout/reversal/breakdown 这一族本就拒绝网格与均值回归开仓**（`services/regime_gate.py:366+`）。
这不是 r84 猜的「`symbol=None` 的 `detector_reversal_override` 越权否决」——那个 override 属于
`get_position_adjustment` 那条 `adjustment<0.7` 的路（#382 尾检），本窗没有开火。
所以 **#384 从「待修缺陷」改记为「当前市况下按设计否决」**：只要仲裁维持在 breakout，
`spot_grid` 就不会出单；要出单只有两条路——等 regime 变，或换聚焦策略。我不动阈值、不动聚焦策略（运营者判）。

## 五、还差一步才「开始交易」

`/api/kill_switch/status` `enabled=true`，而窗内 9 条 ETH ema_trend 信号已经走完所有其他闸门、
只被 `risk_gate_blocked:L0_kill_switch` 挡住。运营者现行令是 **`KillSwitch 不得由人解除`**，
`KILLSWITCH_DISABLE_TOKEN` 已于 11-25 23:59:44 存在于 `.env`（我只读键存在性与长度 48，未取值、未自造），
所以这条门是我能验证、但不能替他推开的。若运营者下令解除，`#386` 会让磁盘 `authorization.request_id`
与 `control_audit.jsonl` 行的 rid 同源，`#375` 会给出 `applied:proof_verified` 或 verdict 之一，
我随后即可用这两个出口证明「谁、经哪条通道、用什么凭证」。
