# r149 L1 延迟批次：杠杆设置/验证完全缓存化（r133 §B2 L1）

- 口径（r133 §2.3 原文）：`_position_eviction.py::_set_leverage`，506s→≈0；启动后按 symbol×posSide 预热；成交后异步 verify；REST 失败不阻塞（下单前只读缓存，缺失才同步设一次并限时 2s）。
- 原则：不改任何交易判定分支、不改下单尺寸；观测/缓存层改造，失败一律 fail-open（降级记账）。本批**不装载**。

## 1 实现（提交 838e343，4 文件 +288/−14）

1. `_set_leverage` 重构（`_position_eviction.py`）：
   - 缓存只读优先（key=symbol×posSide，TTL=`leverage_cache_ttl_sec` 默认 1800s，命中且杠杆一致零 REST）；
   - 缺失才同步设一次：`timeout = min(exchange_api_timeout, leverage_set_timeout_sec=2.0)`；
   - REST 返回 None/异常/超时 → **降级不阻塞**：写 `_leverage_degraded[key]={leverage,ts,error}`＋ERROR 日志，返回 True 放行（由交易所按订单 lever 参数裁决）；仅非法入参（leverage≤0/空 symbol）返回 False 中止（原中止分支保留，触发面收窄到编程错误）。
2. 预热 `_prewarm_leverage()`：按 `execution.leverage_prewarm` 显式清单 `[{symbol,pos_side,leverage}]` 逐项填缓存；失败静默计数；`start()` 仅在清单非空时后台派发。
   - **安全差异（相对 spec）**：默认清单为空＝启动不写交易所。装载窗口为暂停＋shadow＋零委托，预热会触发真实 `set_leverage` 写操作，故改为显式开启；建议恢复交易前的装载批一并填清单。
3. 成交后异步 verify `_verify_leverage_after_fill()`：仅开仓成交单触发，幂等重设＋刷新缓存，同 key 限流 `leverage_verify_ttl_sec=300s`；失败仅 WARNING，不影响交易。接线 `_order_tracking.py` 成交确认块（`_invalidate_positions_cache()` 之后）。
   - 说明：客户端无 `/account/leverage-info` 读取方法，verify 用幂等 `set_leverage` 复核并纠偏；未新增交易所读端点。
4. 计数器暴露：`_leverage_degraded`（降级次数/原因）可直接在诊断脚本/面板读取；本批未新增上报通道。

## 2 红证（先行）

- 新用例 `tests/unit/test_r149_leverage_cache.py` 15 条：缓存命中/杠杆不一致/过期/写回、失败降级、限时（协程内计时）、非法入参中止、预热解析/填缓存/跳过命中/失败不抛、verify 刷新/静默/限流。
- 父提交 afd6fba 上 **11F/4P**（4 绿＝既有缓存行为的基线守卫：命中跳过/缺失写回/不一致重设/过期重设），证据 `docs/ops/_r149_red_proof.txt`；838e343 上定向 **15P**。

## 3 回归与验收

- 全量回归（起点 838e343，隔离 worktree `_r149_verify`，生产 `.env` 注入＋运行期数据只读复制）：**8,743P/10F/3S/819.49s**（收集 8,756＝8743+10+3；`docs/ops/_r149_regression_full.out`）。10F 与 r147 同族、零新增不可归因红：已知红 4＝复杂度冻结（[A] 264,597→268,773＝累计 +4,176；L1 本批净 **+113** numstat 精确＝_position_eviction +103−14／_executor +10／_order_tracking +14；不 `--update`）／r74 普查 565≠553／r77 普查 565≠553／r85 `qbot/live_runner.py` 写方；r49 取证面 6＝同根因（两份 r146 证据未入库，worktree 必红；本批 docs 入库后主树 28P 闭合）。较 r147 树 **+29 用例全绿**（r148 14＋r149 15）。
- 定向加总（r147+r148+r149+执行器相邻）：**118P**（4.84s，含初始化残留/执行位置/配置普查）。
- 装载后验收：`[LATENCY]` 分段中杠杆 REST 不应出现在 prelude/pretrade 热路径（缓存命中）；`data/trading.db.order_attempts` 不再出现 `LEVERAGE_SETUP_FAILED` 中止；`_leverage_degraded` 计数与 REST 失败率同量级；预热清单开启后启动 60s 内相关 symbol 首单无杠杆 REST 段。

## 4 回滚

- `git revert 838e343`（恢复旧 `_set_leverage` 同步失败即中止语义）；`_order_tracking.py` 挂钩与 `start()` 预热派发随 revert 一并移除；无 config.yaml 变更（全部走代码默认值/可选键），回滚无配置面残留。
