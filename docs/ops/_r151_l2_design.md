# r151 L2 设计稿：滑点取价禁止同步 REST（先行，窗口结束后实施）

- 口径：r133 §2.3 L2 —— `_executor.py::_adjust_order_price`/`slippage_optimizer` 强制消费 `prefetched_ticker`（失败跳过优化、按信号价）；orderbook 深度判断改「下单前一次性快照**或**按名义额豁免」；目标 413s→≈0。
- 现状核查（a4e97ce）：
  1. `_adjust_order_price`（execution/order_executor/_executor.py:585）已只消费 prefetched_ticker，`slippage_optimizer` 纯内存零 REST，无 ticker 时按信号价本地计算——**已合规，红证锁定防回退**。
  2. 热路径残留 REST 两处（`_position_eviction.py::_determine_order_type`，664）：
     - 708：`_get_current_spread_pct` → `get_ticker_async`（每单一次 ticker REST）；
     - 712：`_check_orderbook_depth`（_order_placement.py:32）→ `_async_make_request("/api/v5/market/books")`（每单一次 books REST）。
  3. 编排：`_determine_market_data`（_executor.py:1939）**先** determine_order_type（1946）**后** prefetch ticker（1948）——顺序需反转。
- 方案（选择「按名义额豁免」，spec 允许二选一，零管道改动、本账户 100% 生效）：
  1. `_determine_market_data`：ticker prefetch 上移至 determine 之前；`_determine_order_type(order_data, prefetched_ticker=...)`。
  2. `_determine_order_type`：spread 优先由 prefetched bidPx/askPx 本地算 `(ask-bid)/bid`（缺失→0.0，与 REST 失败语义一致）；ticker 缺失才落回 `_get_current_spread_pct`（REST 兜底）；depth 调用传 `ref_price`（order_data.price，缺失用 ticker.last）。
  3. `_check_orderbook_depth(symbol, quantity, side, ref_price=None)` 首部豁免：`config.execution.orderbook_depth_exempt_notional_usd`（默认 100 USD）>0 且 `quantity*ref_price < 阈值` ⇒ True（零 REST）；ref_price 缺失/0 不豁免（防误放行）→ 原 REST 兜底保留（大资金不劣化）。
  4. 不动 `_check_no_trade_volatility`（L5 域：24h 字段复用 prefetch＋门禁并行化）。
- 红证用例（tests/unit/test_r151_l2_slippage_no_rest.py，父提交 a4e97ce 上预期 A/B/C 组红）：
  A. spread 本地优先：prefetched 在场且 `_get_current_spread_pct` 替换为爆炸函数 → 正常定 order_type；缺 ticker → 走兜底（计数 1）。
  B. depth 豁免：小名义额（qty×ref<100）零 REST 返回 True（`_async_make_request` 爆炸不触发）；大名义额仍走 REST（深/浅盘两断言）；ref_price 缺失不豁免。
  C. 编排：patch `_determine_order_type` 记录实参 → prefetched_ticker 传入且 prefetch 先于 determine；prefetch 异常→None 传入（fail-open）。
  D. `_adjust_order_price` 行为锁定：prefetched 在场消费 update_market_data；ticker=None 不触网按信号价返回（基线守卫，父提交亦绿）。
  E. AST 门禁：`_determine_order_type` 源码含 `prefetched_ticker` 形参且 spread 分支无 `await self._get_current_spread_pct` 无条件调用（条件化）。
- 兼容：既有 `test_grid_maker_only_entry.py` / `test_p0_slippage_and_fifo.py` 的 stub（方法级替换）不受影响；默认参数保持原调用面。
- 边界：不改任何交易判定语义（spread/depth 仅数据来源变化；深度语义在豁免线内变「一律允许限价」——14U 账户名义 ≤70U<100U 恒豁免；超线单行为与现状一致）；不装载，红证＋全量回归后待令。
- 回滚：revert 单提交（3 文件小改＋测试），无配置面/数据面残留。

## 修订记录（实施期）

- v1（abda79e）：按原方案将豁免放 `_check_orderbook_depth` 内部（新增 `ref_price` 形参，depth 调用按 ticker 在场性三/四参分支兼容）。实测复杂度冻结门禁：`_order_placement.py` 恰在基线 408 行，+17 行将新增 [B]「文件膨胀」违规条目（52→53），违背批次「违规集零新增」纪律。
- v2（ea026f9，最终）：豁免上移 `_determine_order_type` 内联（该文件已在违规集中，+44 仅数字平移）；`_check_orderbook_depth` 完全回退零改动、保持三参调用——既有方法级 stub 测试天然零扰动，无需分支兼容。红证同步重生成：父提交 8F/6P（新增 E2 改为「豁免配置键在 determine 源码在位」门禁）。违规集 52=52 零新增，[A] 累计 +4,234（本批净 +47）。
- 回滚口径相应改为 `git revert ea026f9 abda79e`（两提交）。
