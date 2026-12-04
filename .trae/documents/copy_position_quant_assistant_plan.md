# 带单持仓分析辅助本地量化计划

## Context

现有 `core/okx_copy_client.py` 已能只读获取带单员当前持仓、历史带单、周收益及当前跟随关系，但这些数据只用于单次体检展示，尚未形成可持续、可追溯的本地量化证据。

本轮把带单持仓整理为按币种的方向共识、杠杆、集中度、仓龄和数据质量快照，并以 **shadow 附加证据**接入现有 AGI 逐信号上下文。首版不自动跟单、不生成订单、不改变仓位或杠杆，也不把带单员收益/胜率当作预测权重。

## 实施方案

### 1. 复用只读客户端，限定分析范围

- 直接复用 `OkxCopyClient.get_leader()` 与 `get_my()`，不新增 OKX 写接口，不修改现有 `_READ_PATHS`。
- 在 `config.yaml::okx_copy.analysis` 增加：`enabled:true`、`mode:shadow`、`leader_codes:[]`、`use_followed_if_empty:true`、`max_leaders:3`、300 秒采集间隔、900 秒过期阈值及快照目录/保留期。
- 优先分析人工配置的 uniqueCode；为空时只复用当前已跟随带单员，不按收益榜自动选人。每轮最多 3 人，顺序采集并限速。
- 定时采集使用 `refresh=True`；只有 `source=live` 的响应可生成新快照。网络失败或 `stale_cache` 不重新盖时间，旧证据按原 `observed_at` 自然过期。

### 2. 新增纯持仓指标与采集服务

新增 `analysis/copy_position_metrics.py`，输入已规范化持仓，输出 JSON-safe 指标：

- 各币种多空保证金、净方向分数、多空带单员人数和一致度；净方向分数仅是事实指标，不是概率。
- 保证金加权/最大杠杆、币种及带单员集中度 HHI、当前仓龄中位数/最大值。
- 同时持有多空、带单员方向分歧、非有限数、非法时间、零持仓等显式原因码；缺数据或冲突时方向为 `neutral`。
- 历史收益、胜率仅保留在带单员摘要中展示，不参与方向分数或权重。

新增 `services/copy_position_analysis.py`：

- `collect_once()` 顺序读取带单员数据并聚合；`run_loop()` 通过 `asyncio.to_thread` 执行阻塞 REST，信号链内零 REST。
- `latest.json` 使用 `utils.atomic_writer.atomic_write_json` 原子写入；按日 JSONL 保存紧凑的按币种快照，默认保留 7 天，目录独立为 `data/copy_analysis/`。
- `evidence_for(symbol, requested_direction, as_of=None)` 返回 `copy_position.v1` 证据：数据年龄、方向、与本地信号的一致/相反/冲突状态、保证金、杠杆、集中度和原因码。
- 指定 `as_of` 时只读取 `observed_at <= as_of` 的快照，并按当时时间重新判断时效，禁止未来数据；生产实时信号只读内存中的最新快照。

### 3. 以 shadow 附加证据接入现有 AGI 链

- 在 `services/agi_signal_wiring.py` 创建服务并注入 `AgiSignalContextService`，复用当前真实生产装配，不接实验 `DecisionCoordinator`。
- `services/agi_signal_context.py` 仅在非平仓信号的 `decision_context` 增加可选 `copy_position_evidence`。
- 该证据首版**不参与** 1H/4H 方向共识、校准概率、成本后 EV、`risk_flags`、仓位或杠杆计算；即使带单方向相反或数据过期，也不新增拦截。平仓路径保持原样。
- 在 `orchestration/scheduler/_scheduler.py` 通过现有 `_register_task` 注册唯一采集循环，随 Scheduler 停栈取消；保持存量文件行数与超长函数冻结约束。

### 4. 看板与只读查询

- 扩展 `dashboard/copy_routes.py`：新增 `/api/copy/analysis/latest` 和 `/api/copy/analysis/evidence`，只读取快照，不提供 refresh、下单或配置写入能力。
- 在 `static/dashboard_v2.html` 现有「策略跟单」页增加“带单持仓共识”面板，展示多空保证金、方向一致度、杠杆、集中度、仓龄、观测时间和 stale/neutral 原因；明确标注“只读辅助，不自动跟单”。

## 关键文件

- 新增：`analysis/copy_position_metrics.py`、`services/copy_position_analysis.py` 及对应单测。
- 修改：`config.yaml`、`services/agi_signal_wiring.py`、`services/agi_signal_context.py`、`orchestration/scheduler/_scheduler.py`、`dashboard/copy_routes.py`、`static/dashboard_v2.html`。
- 复用但不改交易行为：`core/okx_copy_client.py`、`orchestration/scheduler/_task_infra.py::_register_task`、`utils/atomic_writer.py`。

## 验证与发布边界

1. 纯指标测试：多空/冲突/零持仓、HHI、杠杆、仓龄、NaN/Inf、非法时间和 JSON 安全。
2. 采集测试：只调用现有白名单 GET、最多 3 人、无收益榜自动选人；stale cache 不盖新时间，失败不破坏最后成功快照。
3. PIT 测试：`as_of` 之后的数据不可见，历史查询按当时时间判 stale；保留期清理有效。
4. AGI 测试：证据正确贯穿上下文；缺数据/反向/冲突在 shadow 下零新增拒单，方向、概率、EV 和平仓行为不变，信号内无 REST。
5. 路由与看板测试：接口只读、字段和降级状态正确；全量 pytest、语法导入、复杂度及架构门禁按仓库命令执行。
6. 使用 1 个真实 uniqueCode 做一次只读实采，核对请求均为白名单 GET、快照时间和指标合理；不自动重启。装载与观察期验证须另行获得用户确认。

**不自动跟单、不复制带单员杠杆、不放宽任何风控、不宣称带单持仓具有已验证 alpha。** 上一 AGI 任务留下的复杂度基线重锚仍未获确认；本轮继续禁止 `--update`，如实单列门禁结果。
