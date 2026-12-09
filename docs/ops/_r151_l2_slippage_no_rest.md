# r151 L2 延迟批次：滑点取价禁同步 REST（r133 §B2 L2）

- 口径（r133 §2.3 原文）：`_executor.py::_adjust_order_price`、`slippage_optimizer`，413s→≈0；强制消费 `prefetched_ticker`（失败则跳过优化、按信号价）；orderbook 深度判断改为「下单前一次性快照**或**按名义额豁免」。
- 原则：不改交易判定的经济含义（spread 阈值判定与深度判定口径不变；名义额豁免仅作用于低名义订单，超线行为不劣化）；观测/取价层改造，REST 失败一律按原路径兜底。本批**不装载**。

## 1 实现（提交 abda79e＋修正 ea026f9，生产 2 文件 +53/−6＝净 +47；测试 1 文件 +319）

1. `_executor.py::_determine_market_data`：ticker 预取上移至 order_type 判定之前，`_determine_order_type(order_data, prefetched_ticker=...)` 随行传递；预取失败传 None，各调用点按原 REST 兜底（`_adjust_order_price`/`_get_current_price`/`_check_price_freshness` 均已有 ticker 参数，既有实现已合规，本批仅锁定 AST 门禁）。
2. `_position_eviction.py::_determine_order_type` 新增 `prefetched_ticker` 形参：
   - 价差本地计算 `(askPx−bidPx)/bidPx`（bid/ask 均 >0 才有效，否则 0.0→落回 `_get_current_spread_pct` REST 兜底，与失败语义一致）；有快照时 **零 REST**；
   - 深度判断按名义额豁免：快照价（`last`，缺失回退 order price）有效且 `quantity×ref_price < execution.orderbook_depth_exempt_notional_usd`（默认 100.0）⇒ 直接放行；ref_price 缺失/0 **不豁免**（防误放行），三参调用 `_check_orderbook_depth` 保持原 REST 兜底与既有 stub 测试零扰动。
3. `_order_placement.py`：**零改动**（`_check_orderbook_depth` 保持 408 行基线——初版曾把豁免放其内部并新增 `ref_price` 形参，复杂度过闸显示该文件恰在基线 408 行、+17 将新增 [B] 违规条目；修正后豁免上移 `_determine_order_type`，违规集 52=52 零新增）。
4. 设计轨迹见 `docs/ops/_r151_l2_design.md` 末节「修订记录」。

## 2 红证（先行）

- 新用例 `tests/unit/test_r151_l2_slippage_no_rest.py` 14 条：A 组价差本地优先/REST 兜底；B 组豁免 5 条（小额零调 depth、大额调一次、无 ticker 三参兼容、阈值配置键、深度不足仍回市价）；C 组编排 2 条（prefetch 先于 determine 且传参、预取失败传 None）；D 组 `_adjust_order_price` 基线守卫 2 条；E 组 AST 门禁 3 条（prefetched_ticker 形参、豁免配置键在位、无同步取价 REST）。
- 父提交 a4e97ce 上 **8F/6P**（8 红＝A1/B 组 4/C1/E1/E2；6 绿＝A2 REST 兜底判定/B3 三参兼容/C2 预取失败/D 组 2/E3 无同步 REST），证据 `docs/ops/_r151_red_proof.txt`；ea026f9 上定向 **14P**。
- 相邻面加总：L2 套件＋兼容三件套＋order_type_optimization **45P**；执行器相邻 9 文件 **103P**。

## 3 回归与验收

- 全量回归（起点 ea026f9，隔离 worktree `_r151_verify`，生产 `.env` 注入＋运行期数据只读复制，工作树 mutation-guard CLEAN＝0 unexpected）：**4F/8,768P/3S/747.68s**（收集 8,775＝8768+4+3；`docs/ops/_r151_regression_full.out`）。4F 全为已知红：复杂度冻结 [A]／r74 普查 566≠553／r77 普查 566≠553／r85 `qbot/live_runner.py` 写方；**零新增可归因红**。较 r149 树 **+19 用例全绿**＝本批 14＋a4e97ce 补入 r148 paper matcher 5；r49 取证面 6 因 r146 两份证据已入库（a4e97ce）转绿。
- 环境归因补充（首轮回放，含 `OKXQT_SHADOW_MIRROR=shadow` 的完整 .env）：16F＝上述 4 已知红＋**12 条环境诱导红**——11 条契约/生命周期类（executor_contract 7＋r133_terminal 3＋r146_latency 1）因 shadow 全局抑制真实落单、1 条 r133_shadow_mirror 环境语义例要求该键未设；经 shadow=off/unset 对照复跑与 5×5 父子交替（全绿）确认与代码无关。正式回放按「.env 全对齐但排除影子开关」执行（影子开关由装载验收单独覆盖）；r146 latency 用例存在既有 1ms 容差边缘（enqueue→begin 的 loop 调度延迟不计入 queue_wait），重载下偶发、控制对照不可复现，非本批引入。
- 复杂度冻结（不 `--update`，计入已知红）：[A] 264,597→**268,831**＝累计 +4,234；L2 本批净 **+47** numstat 精确＝_executor +3／_position_eviction +44／_order_placement ±0（回退）；**违规集 52=52 零新增**（新增/移除条目均为空集，`_position_eviction`/`_executor` 数字平移）。
- 装载后验收（下批装载后观测）：`[LATENCY]` 分段中 prelude/pretrade 不再出现 ticker/books 取价 REST 段，413s 项归 ≈0；`order_attempts` 无新增 `P2-depth` 市价误切换（豁免仅为低名义放行，超线行为同前）；影子账本持续正常产出。

## 4 回滚

- `git revert ea026f9 abda79e`（先逆序回退修正再回退主批）；无 config.yaml 变更（豁免阈值走可选键默认值），回滚无配置面残留；`_r151_l2_design.md`/`_r151_red_proof.txt` 为文档证据，可不回退。
