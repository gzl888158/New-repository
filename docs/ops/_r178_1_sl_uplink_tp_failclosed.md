# r178.1 后续候选落地：策略止损档位上报告＋TP 部分成交 fail-closed＋止盈后 SL 口径统一（move_stop 维持不启用）

- 轮次：r178.1（r178「后续候选（未实施）」实施轮；开发轮，代码**未装载**）
- 指令原文：「策略层本地止损（scalping state["stop_loss"]）上交易所复用 tighten_stop_loss 钩子；TP 段部分成交重挂同型治理；update_stop_loss_after_tp 净仓口径与手动仓兼容量；move_stop 维持不启用结论」
- 基线：HEAD b850d5f（r178 收口，12-14 19:02），工作树除本批改动外干净
- 运行态（开发时点，只读）：r177 Phase 1 影子窗口进行中（worker 实读 env `OKXQT_SHADOW_MIRROR=shadow`，观察至 ~12-15 12:07）；本轮零触达实盘
- 边界：零代下单/撤单/划转；不触碰手动仓/跟单仓/交易所条件单；不装载（装载须运营者单独发令）；r118 WIP 不触碰
- 提交：feat **31cda65**（代码＋测试＋复杂度基线 11 文件，+1025/−126；文档/证据/台账另随 docs 提交）

---

## 一、交付摘要

r178 的 4 项「后续候选」逐项落地（候选 1–3 代码级实现＋红证先行；候选 4 维持不启用仅文档确认），
并在实现过程中定位并修复 3 个资金安全级缺口（G6 clOrdId 51068 撞单裸仓、影子窗口条件单泄漏、节流源互抢）：

| 候选/发现 | 内容 | 处置 | 主要位置 |
|---|---|---|---|
| 候选 1 | 策略层本地止损（scalping `state["stop_loss"]` 动态 trailing / trend 族）上交易所未同步 | **已实现**：新增 `strategies/_sl_uplink.py`（42 行）统一上报口径 → `CM.tighten_stop_loss(..., source="strategy")`；策略注入链 `set_conditional_order_manager`；scalping 5 类＋trend 族 3 类站点接线 | `strategies/_sl_uplink.py` L17；`strategies/scalping/_positions.py` L102/162/166/185/190/397/402/426/433；`strategies/trend/_positions.py` L480/491；`strategies/donchian_breakout_strategy.py` L391；`strategies/sniper_strategy.py` L433 |
| 候选 2 | TP 段部分成交重挂为 cancel-first（旧 TP 先撤、新单失败即该档 TP 缺失） | **已实现**：`place_take_profit(..., replace_existing=False)` 新参数；`_partial_fill` TP 段改「先挂新数量 → 成功才撤旧单」，多档逐档独立、失败保留旧单 | `core/conditional_order_manager.py` L1105；`execution/order_executor/_partial_fill.py` L189/217 |
| 候选 3 | `update_stop_loss_after_tp` 按全净仓重挂 SL，把手动仓（never_touch，XRP 0.06 场景）并入 bot SL；另有 drift≤1% 静默 no-op、`side="net"`、无 side 过滤、兜底只取首张 algo 等缺陷 | **已实现**：重写——数量继承现存 bot SL 覆盖量 max（交易所恢复单 qty=0 时回退净仓）；`replace_existing=True` 绕同价/drift 短路；side 由 posSide/pos 符号推导＋过滤反向 SL；统一收集器；shadow/受保护守卫；取整后立即触发守卫；审计＋日志 | `core/conditional_order_manager.py::update_stop_loss_after_tp`（L2393 重写） |
| 候选 4 | 交易所侧 move_stop（callbackRatio）是否启用 | **维持不启用结论**（零调用方；与 r141 exit_arbiter 单一仲裁冲突），仅文档确认，代码零改动 | `core/conditional_order_manager.py::place_move_stop`（L2319，零调用）；§2.7 |
| G6（本轮发现） | `replace_existing=True` 同价换单时确定性 clOrdId 与在挂旧单碰撞 → OKX 51068 → `_handle_51068_duplicate` 返回 truthy「duplicate_handled」→ 调用方误判成功并撤旧单 → **裸仓/无 SL/无 TP** | **已修复**：`_gen_algo_cl_ord_id(..., nonce=None)`；replace 路径追加一次性 `uuid.uuid4().hex[:6]` 尾缀（基名截断至 `32-len`）；默认路径保持确定性（幂等重试语义不变） | `core/conditional_order_manager.py` L1886/1903–1906；L925、L1110、L1661、L1715、L2476 传 `replace_existing=True` |
| 影子窗口泄漏（本轮发现） | 条件单写入绕过提交层 `_execute_order` 的影子抑制；`update_stop_loss_after_tp` 仍可经 TP 动作在 shadow 窗口写交易所 | **已修复**：CM `__init__` 取 `load_shadow_mirror(config)`；`_shadow_suppressed()` 守卫 `tighten_stop_loss` 与 `update_stop_loss_after_tp`；`_sl_sync_stats["skipped_shadow"]` 计数 | `core/conditional_order_manager.py` L70/L158/L1560/L1601/L2406 |
| 节流源互抢（本轮发现） | `_sl_sync_last` 若按 `symbol:direction` 单键，引擎 5s tick 占满 60s 窗会把策略上报饿死 | **已修复**：键改 `symbol:direction:source`（engine/strategy 独立 60s 窗口）；无效 source 归一 engine；审计与日志带 source | `core/conditional_order_manager.py` L1599/L1611/L1671 |

---

## 二、具体实现

### 2.1 策略层本地止损上报告（候选 1）

**统一上报口径** `strategies/_sl_uplink.py`（新文件，42 行）：

- `report_stop_to_exchange(strategy, symbol, direction, stop_price, stop_type)`：
  经 `getattr(strategy, "_conditional_order_manager", None)` 取 CM（未注入＝静默 no-op）；
  校验 `direction ∈ ("long","short")`、价格可转 float 且 >0；
  用 `get_price_precision(symbol)` 取整后调用 `cm.tighten_stop_loss(symbol, direction, trigger, stop_type=stop_type, source="strategy")`；
  全程 fail-open（任何异常仅 debug 日志，绝不阻断策略自身软件止损触发链）。
- 策略只上报「本地止损已收紧」的事实；是否真正换单、能否换单由 CM 侧统一守卫决定：
  只紧不松＋最小步长 0.0015＋立即触发守卫＋受保护仓跳过＋shadow 跳过＋无现存 SL 不新建（defer 心跳）
  ＋60s 按源节流＋先挂新后撤全旧 fail-closed（r178 既有）。

**策略注入链**：`core/strategy_loader.py` 的 `SETTER_INJECTORS` 已映射
`conditional_order_manager → set_conditional_order_manager`，`StrategyManager._inject_to_instance`
对存在 setter 的策略实例调用。本轮为两个策略基类补属性＋setter：

- `strategies/scalping/_config.py`：`self._conditional_order_manager = None`（L227）＋`set_conditional_order_manager`（L244）
- `strategies/_trend_base.py`：`self._conditional_order_manager = None`（L73）＋`set_conditional_order_manager`（L102）
  （覆盖 ema_trend / donchian / sniper / atr_trend_runner / bollinger / momentum_rotation / oscillation_harvest）

**站点接线**（11 组调用点，均为本地止损收紧之后立即上报）：

| 策略 | 触发点 | stop_type | 位置 |
|---|---|---|---|
| scalping | `_manage_positions` 波动率自适应收紧（`state["stop_loss"] != old_sl`） | `vol_adaptive` | `strategies/scalping/_positions.py` L102 |
| scalping | `_check_dynamic_trailing_stop` long / short 收紧 | `trailing` | L162 / L166 |
| scalping | `_check_atr_trailing_stop` long / short 收紧 | `atr_trailing` | L185 / L190 |
| scalping | `_check_multiple_take_profit` TP3 尾随 long / short | `tp3_trailing` | L397 / L402 |
| scalping | `_check_breakeven_stop` long / short 保本 | `breakeven` | L426 / L433 |
| trend（动态 trailing） | `_check_trailing_stop` long / short `tightened` 且未触发平仓（`elif tightened:`） | `trailing` | `strategies/trend/_positions.py` L480 / L491 |
| donchian | ATR 尾随 / TP1 保本后 `new_final_stop` 比 `orig_stop` 收紧（止损触发分支 `continue` 不报） | `donchian_trailing` | `strategies/donchian_breakout_strategy.py` L391 |
| sniper | hit_sl / hit_tp 检查之后 `stop_loss` 比 `orig_stop` 收紧（`elif`） | `sniper_trailing` | `strategies/sniper_strategy.py` L433 |

**口径边界（明确不接）**：

- trend `_check_stop_loss` 的 adjusted / breakeven 档位不上报：该分支处于 P0-4 软件止损门控域
  （交易所条件单在位时由条件单兜底），本地调整不改变交易所 SL 管辖。
- `ema_trend` 无本地动态止损更新（仅注入链可达）。
- grid 维持 r178 G4 结论：本地软件止损链独立＋交易所冗余 SL 兜底，不入本轮同步（不接线）。

### 2.2 TP 段部分成交重挂 fail-closed（候选 2）

- `place_take_profit(self, symbol, side, quantity, trigger_price, leverage, replace_existing: bool = False)`
  （L1105）：新参数 `replace_existing` 跳过同价防重短路（原 `if self._has_active_order(symbol, side,
  "take_profit", trigger_price):` 改为 `... and not replace_existing`，L1124）；`replace_existing=True` 时
  clOrdId 追加一次性 nonce（见 §2.4）；默认 `False` 保持既有行为（测试钉住）。
- `execution/order_executor/_partial_fill.py::_adjust_tp_sl_after_partial_fill` TP 段（L189/L217）：
  逐档 `place_take_profit(..., replace_existing=True)` 先挂新数量，成功才撤旧单（`if oid != new_oid:
  cancel_conditional_order(symbol, oid)`），失败保留旧 TP 并 warning；多档（TP1/TP2/TP3）逐档独立，
  第二档失败只影响该档（不撤其旧单）；单档异常按单档捕获。与 r178 G2 的 SL 段（先挂后撤、多旧 SL 合并）
  同型，SL 段本轮未改。

### 2.3 `update_stop_loss_after_tp` 重写（候选 3，L2393）

止盈触发后 SL 上移口径统一为 bot 覆盖量＋fail-closed 替换：

1. **入口校验**：`tp_type ∈ ("tp1","tp2")`；`_shadow_suppressed()` 跳过（`skipped_shadow += 1`）；
   `is_protected_symbol(symbol, "止盈后止损上移")` ＋ `guard_skip_receipt` 跳过。
2. **持仓方向推导**：`posSide ∈ ("long","short")` 直接用；否则按 `float(pos) >= 0` 推 long/short
   （兼容 `side="net"` 账户口径）；`avgPx/markPx/lever` 缺失安全回退 0/1。
3. **SL 收集**：`_collect_sl_orders_for_sync(symbol, side)`——本地缓存按 symbol＋type=stop_loss＋
   side 过滤（排除反向 SL）；缓存缺失时向交易所 `get_algo_orders_async` 兜底恢复**全部**匹配 algo
   （不再只取第一张）；恢复单 `quantity=0`。
4. **数量口径**：`_inherit_sl_quantity(symbol, side, sl_orders)`——取现存 SL 已知 `quantity>0` 的
   **max**（bot 覆盖量）；仅当全部 SL 数量未知（交易所恢复单）时回退 `_get_net_position_for_symbol`
   净仓；仍无法确定返回 None fail-closed。**XRP 场景**：净仓 0.14（bot 0.07＋手动 0.06 never_touch）
   → 沿用 bot 0.07，不把手动仓并入 SL（单测 `test_after_tp_inherits_bot_sl_coverage_not_net`）。
5. **触发价公式**（不变）：tp1＝入场价 ± 保本缓冲（`TpSlMonitor.breakeven_buffer()`）；
   tp2＝入场价 ± (mark−avg)×0.6 的 TP1 估算价，long 取 `max(…, 保本缓冲价)`、short 取 `min(…)`；
   `round(new_sl_price, 4)` 后以取整值做立即触发守卫（`_check_immediate_trigger`）。
6. **fail-closed 替换**：`place_stop_loss(..., is_new_position=False, replace_existing=True)`；
   成功→撤全部旧 SL（`old_id != new_order_id`）＋审计 `update_stop_loss_after_tp`（tp_type/new/quantity/side）
   ＋info 日志；失败→保留旧 SL＋error 日志＋返回 None；外层异常返回 None。
7. **修复的旧缺陷**：全净仓数量并入手动仓；默认 `place_stop_loss` 在 drift≤1% 时静默 no-op、
   drift>1% 时走 cancel-first；`side="net"` 直接透传；无 side 过滤误换反向 SL；兜底只取首张 algo；
   缺 shadow/受保护守卫。

### 2.4 G6：替换语义 clOrdId 51068 撞单→伪成功→裸仓

- **根因**：`_gen_algo_cl_ord_id` 原为 `(order_type, symbol, side, price, session_salt)` 的确定性拼串
  （会话内幂等重试设计）。凡 `replace_existing=True` 在**同一触发价**换单（`update_stop_loss_after_tp`
  的保本价、小 drift 换单、partial fill 同价重挂数量），旧单尚未撤销，新单生成**相同 clOrdId** →
  OKX 返回 sCode **51068**（duplicate clOrdId）→ `_handle_51068_duplicate` 返回真值
  `"duplicate_handled"` → 调用方把其当作新单号/成功：`if new_order_id:` 成立，随后撤旧单
  （`old_id != new_order_id` 为真）→ 交易所只剩「未创建成功」的状态，**实际唯一旧单被撤** → 裸仓。
- **修复**（L1886）：`_gen_algo_cl_ord_id(..., nonce: Optional[str] = None)`——`nonce` 仅字母数字，
  基名截断至 `32-len(n)` 后拼接，总长 ≤32；`replace_existing=True` 的 5 个调用点
  （`place_stop_loss` L925、`place_take_profit` L1110、`update_stop_loss` L1715、`tighten_stop_loss` L1661
  经 place_stop_loss、`update_stop_loss_after_tp` L2476 经 place_stop_loss）传入
  `uuid.uuid4().hex[:6]`（一次性 6 hex，同价两次替换 ID 不同、且不等于默认确定性 ID）。
- 默认路径（`replace_existing=False`）不传 nonce，确定性幂等语义不变（单测钉住）。
- 单测 `test_replace_same_price_not_blocked_by_51068_duplicate` 模拟交易所对旧 clOrdId 返 51068、
  新 ID 返回 `NEW1`，断言返回 `NEW1` 而非伪成功。

### 2.5 影子窗口条件单写入守卫

- 条件单（algo）写入不经过提交层 `_execute_order` 的 shadow 抑制，r177 Phase 1 影子窗口实盘运行期间
  `update_stop_loss_after_tp`（经 `_handle_take_profit_action` 可达）与 `tighten_stop_loss` 会真实写交易所。
- 修复：CM `__init__`（L70）`self._shadow_mirror = load_shadow_mirror(config)`；
  `_shadow_suppressed()`（L1560）判 `shadow.is_shadow()`；`tighten_stop_loss`（L1601）与
  `update_stop_loss_after_tp`（L2406）命中即 `skipped_shadow += 1`＋info 日志＋返回 None（零交易所写入）。

### 2.6 每源独立节流窗口

- `_sl_sync_last` 键由 `symbol:direction` 改为 `symbol:direction:source`（L1611）；`source`
  非 `engine/strategy` 一律归一为 `engine`（L1599）防键空间膨胀；`_sl_sync_stats` 增 `skipped_shadow`（L158）。
- 动机：引擎 5s tick 以 source=engine 带同一 symbol/direction 进入会反复抢占单键 60s 窗口，
  策略侧（source=strategy）上报几乎永远处于节流内被饿死；分键后各自 60s 窗互不干扰。
- 审计 `tighten_stop_loss` 载荷新增 `"source"`（L1671）；日志 `[SL_SYNC] {symbol} {stop_type}({source}): ...`。

### 2.7 候选 4：move_stop 维持不启用（文档确认，零代码改动）

- `place_move_stop`（L2319）在生产代码中**零调用方**：仅存在自身定义、审计分支 `place_move_stop`（L2371）、
  `_active_orders` 兼容过滤（L2546／L2883）、对账统计（L2921–2943）与 `core/tp_sl_monitor.py` 只读归类。
- 不启用理由（维持 r178 G5 结论）：①交易所侧 move_stop（OKX callbackRatio 回调触发市价）由交易所
  服务器自行回撤触发，脱离 r141 `exit_arbiter` 单一出场仲裁（五级优先级＋60s 冷却＋审计链），
  形成平行出场权威；②与软件双层 trailing（EnhancedStopLoss / ProfitLock / 策略层动态 trailing，
  本轮候选 1 已把策略档位统一上报为交易所固定 SL 收紧）叠加会出现两套移动止损互相覆盖的权威冲突；
  ③固定触发价的 `tighten_stop_loss` 通道已覆盖同一需求且全程可审计、可风控门控。
- 本轮不改代码；保留只读监控归类（`TpSlMonitor` 对历史/外部 move_stop 的识别仍有效）。

---

## 三、复杂度基线与门禁

1. **复杂度冻结基线刷新**：`python scripts/complexity_freeze.py --update` 后随 feat 提交：
   - `file_count` 574→575（+1＝新文件 `strategies/_sl_uplink.py` 42 LOC）
   - `total_loc` 271,270→271,393（**+123**）
   - 逐文件净增：`core/conditional_order_manager.py` 3404→3427（+23）、
     `execution/order_executor/_partial_fill.py` 466→472（+6）、`strategies/_trend_base.py` 663→668（+5）、
     `strategies/donchian_breakout_strategy.py` 441→454（+13）、`strategies/scalping/_config.py` 433→438（+5）、
     `strategies/scalping/_positions.py` 540→553（+13）、`strategies/sniper_strategy.py` 463→471（+8）、
     `strategies/trend/_positions.py` 1044→1052（+8）、`strategies/_sl_uplink.py` 0→42（+42）＝合计 +123 精确。
   - 超长函数 [C] 残留 1 处：`strategies/scalping/_config.py::__init__` 184→185（+1 行，`_conditional_order_manager`
     属性行含注释，已接受）；`place_stop_loss` / `place_take_profit` 的 clOrdId 传参压缩为单行，
     [C] 增长已消除。
   - 基线 diff 随 feat 提交作审计痕迹。
2. **阻塞 REST 守卫基线**：本轮无新增阻塞调用点，`test_blocking_rest_guard.py` 12P 原基线直接通过，
   未执行 `--update`（`docs/ops/_r178_1_gates.out`）。
3. **依赖/架构门**：`test_dependency_guard.py` 6P＋`test_r71_tooling_gates_222_223_236_262.py` 23P＝29P
   （`docs/ops/_r178_1_depguard.out`）；新文件 `strategies/_sl_uplink.py` 依赖 utils/helpers＋loguru，无新增跨包边。

---

## 四、验证

### 4.1 红证语义（测试先行）

新增 `tests/unit/test_r178_1_sl_uplink_tp_failclosed.py`（43 用例），在基线 b850d5f 的修复前代码上运行：
**32 failed / 11 passed**（输出 `docs/ops/_r178_1_red.out`）。11 个通过项为基础语义/兼容钉
（helper 基础行为、默认 `place_stop_loss` 确定性 clOrdId、默认 `place_take_profit` 同价拦截、
交易所恢复单回退净仓、无 SL 委托、无管理器不破坏 scalping、donchian 未收紧不上报、sl_sync 配置钉），
32 个失败项为行为级红（新旧代码差异所在：shadow/节流 source、replace nonce/51068、TP fail-closed、
after_tp 口径与守卫、策略上报站点与注入链）。

覆盖矩阵：
- A `TestTightenGuardSource`（5）：shadow 跳过（config/属性覆盖）、engine/strategy 独立节流窗、strategy 二次节流、审计带 source
- B `TestReplaceClOrdId`（3）：replace 两次不同 clOrdId、模拟 51068 仍返回 NEW1、默认路径确定性不变
- C `TestPlaceTakeProfitReplace`（2）：默认同价拦截、replace_existing 新 clOrdId 且旧单留待调用方撤
- D `TestPartialFillTpFailClosed`（4）：先挂后撤顺序、失败保旧、多档全替换、第二档失败保该档旧单
- E `TestUpdateStopLossAfterTp`（9）：bot 覆盖量 0.07 非净仓 0.14、小 drift 真实先挂后撤、失败保旧、
  受保护仓跳过、shadow 跳过、交易所恢复回退净仓、side 过滤排除反向 SL、tp2 移到 TP1 估算（1.06）、无 SL 委托
- F `TestUplinkHelper`（4）：取整与 source、无管理器 no-op、CM 异常 fail-open、非法方向/价格跳过
- G `TestScalpingUplink`（7）：breakeven、dynamic trailing（仅收紧时上报 / 放宽不上报）、atr_trailing、
  tp3_trailing、manage_positions vol_adaptive、无管理器不破坏检查链
- H `TestTrendFamilyUplink`（5）：trend long/short trailing、donchian 收紧/未收紧、sniper trailing
- I `TestStrategyInjectionChain`（3）：ScalpingConfigMixin/TrendStrategyBase setter、StrategyManager 注入 scalping
- J `TestConfigPins`（1）：config `sl_sync` 块不变

### 4.2 绿证执行记录

- 新用例单独：43 passed
- 条件单相关合跑 5 文件（新 43＋r178 19＋test_conditional_order_manager 40＋
  test_conditional_order_validation 37＋test_219 11）：**150 passed**（`docs/ops/_r178_1_green.out`）
- 定向回归 20 文件（策略族 scalping/scalping_di_fix/trend_core/sniper/strategy_loader/strategy_base＋
  order_executor 4 件＋r141/r142/r143＋r126＋r172×2＋r173＋architecture_metrics＋auto_strategy_mode＋
  adaptive_updates）：**406 passed**（`docs/ops/_r178_1_targeted.out`）
- 门禁面（test_complexity_freeze 13＋test_blocking_rest_guard 12）：**25 passed**（`docs/ops/_r178_1_gates.out`）
- 依赖/r71 工具门（6＋23）：**29 passed**（`docs/ops/_r178_1_depguard.out`）
- `py_compile` 9 个改动/新增模块：OK

### 4.3 全量回归

- 终树（feat 31cda65，工作树仅本批文档/证据待提交）全量 `python -X utf8 -m pytest tests/unit -q`：
  **1 failed, 8681 passed, 80 warnings in 702.31s**——唯一红为 r85 已知红
  `tests/unit/test_r85_killswitch_disk_proof_375.py::test_only_the_kill_switch_class_writes_the_state_file`
  （`qbot/live_runner.py` 额外写 L0 状态文件，r178/r160 同项记载，不代修）；
  对比 r178 终树 1F/8638P：**+43P 全为本批新用例，零新增不可归因红**。
  输出 `docs/ops/_r178_1_full_regression.out`（rc=1 仅因该已知红）。

---

## 五、装载后验收（本轮不装载）与回滚

1. 装载须运营者单独发令（r177 Phase 1 影子窗口观察至 ~12-15 12:07 结束，不得混轮）。
2. 影子窗口内：CM 侧 `_shadow_suppressed()` 对 `tighten_stop_loss` / `update_stop_loss_after_tp` 显式
   跳过（`_sl_sync_stats.skipped_shadow` 增长），条件单零交易所写入。
3. 装载后（实盘态）验收观测：
   - 日志 `[SL_SYNC] <symbol> <stop_type>(strategy): exchange SL a -> b (algoId=...)` 与
     `data/conditional_orders.json` 审计 `tighten_stop_loss` 条目出现 `source: "strategy"`（引擎侧 source=engine）；
   - `_sl_sync_stats`：`placed` 增长、`skipped_shadow` 归零（实盘）、`skipped_throttle`/`skipped_step` 稳态计数；
   - 交易所侧每 symbol/direction 在收紧后仅一张新 SL（旧单已撤），无 51068 重复/裸仓；
   - 手动仓共存符号（如 XRP 0.06 手动 never_touch）：SL 数量保持 bot 覆盖量，不随净仓扩大；
   - 部分成交 TP 重挂路径日志出现 `fail-closed` 且失败时旧 TP 保留。
4. 回滚：`config.yaml sl_sync.enabled: false` 即关闭 `tighten_stop_loss`（策略上报变为 no-op），
   `update_stop_loss_after_tp` 与 TP 重挂 fail-closed 修复独立保留；完整回滚＝revert feat 31cda65
   （无数据迁移、无配置结构变更）。

---

## 六、遗留说明

- `strategies/scalping/_config.py::__init__` 行数 184→185（+1）为 [C] 软上限观测项，已随基线接受。
- trend `_check_stop_loss` 的 adjusted/breakeven 档位不纳入策略上报（P0-4 门控域，见 §2.1 口径边界）；
  若未来需要覆盖，须先解决交易所条件单与软件止损的管辖权归属。
- move_stop 若未来重新评估启用，必须先纳入 r141 exit_arbiter 单一仲裁（当前结论：不启用）。
