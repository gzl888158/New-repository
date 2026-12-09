# r152 L3 延迟批次：门禁期零 SQLite 阻塞（r133 §B2 L3）

- 口径（r133 §2.3 原文）：`order_persistence.create_order/transition_status` 调用点，161s＋update_status 尾部→≤0.2s；执行器热路径统一 `asyncio.to_thread`；INIT 落盘与内存生命周期解耦（先入队、落盘异步化，失败补写）。
- 原则：不改交易判定与状态机语义（`can_transition` 矩阵、#206 None 语义、fail-open 口径全部不动）；只改落盘时机与执行线程——磁盘 vs 内存解耦。本批**不装载**。

## 1 实现（提交 a555619，生产 4 文件 numstat 净 +101；测试 4 文件；设计稿 `_r152_l3_design.md`）

1. `_dependency_setup.py`（+98）：新增 **per-trace 串行落盘链**——
   - `_enqueue_persist(trace_id, fn, *args)`：同 trace 严格 FIFO（节点先 await 前驱），`loop.create_task` 入队即返；无运行中事件循环（脚本/同步测试）退化为直接调用，旧语义不变；
   - `_run_persist_node`：`asyncio.to_thread` 执行同步落盘（SQLite 零在环）；`fn` 返回 False（INIT 写库异常）补写一次（0.2s 退避），再失败仅告警；异常全收敛、链尾自清理；
   - async 包装：`_persist_order_init_async`（**只入队不等待**——与内存生命周期解耦）、`_persist_order_pending/terminal/rejected_async`（入队并 await 节点，不阻塞循环）；`drain_persist_chains`（停机/取证排空）；
   - `_persist_order_init` 返回 True/False（补写判据）；`_reject_order_async` 改走链（INIT 先行）。
2. `_executor.py`（+3）：`_prelude:2095` INIT → `_persist_order_init_async`（fire-and-forget，`update_status` 尾部归零）；`_record_successful_submit` PENDING 走链（同步签名保留，返回链任务）；10 处直调拒单 → `await _persist_order_rejected_async`（拒因原样透传，2119 带 reason）。
3. `_order_tracking.py`（±0）：终态落盘 → `await _persist_order_terminal_async`（排在 PENDING/REJECTED 之后）。
4. `_post_only_requote.py`（±0，行数中性保基线）：重挂 PENDING → `await asyncio.to_thread(self._persist_order_pending, ...)`——该 mixin 可独立组装（`PostOnlyRequoteMixin()` 鸭子类型直测），不依赖落盘链方法。
5. `scripts/init_residue_guard.py`：终态标记纳入 `_persist_order_rejected_async`/`_persist_order_terminal_async`（守卫语义扩面，非豁免；基线仍 0）。
6. 测试适配（语义变更的必然面）：`test_r47` `_record_submit` 返回并 await 链任务；`test_order_executor_rejection` keep-open 断言前 `drain_persist_chains()`；`test_submit_error_codes_r96` `_Shim` 补 async 包装直连桩。

## 2 红证（先行）

- 新用例 `tests/unit/test_r152_l3_persist_async.py` 8 条：A 组 4（`_prelude` 慢盘 0.25s 不阻塞循环：耗时<0.15s＋ticker 计步＋落盘线程非循环线程；同 trace FIFO；失败补写一次；INIT 异常返回 False）；B 组 2（AST 门禁：三文件裸同步 persist 调用计数 0——父树精确列出 14 处；`_prelude` 含 `_persist_order_init_async` 且无 await）；C 组 2 绿锚点（同步上下文旧语义；`_reject_order_async` await 后 REJECTED＋拒因可查）。
- 父提交 c42b4f5 上 **6F/2P**，证据 `docs/ops/_r152_red_proof.txt`（A1 红因＝`_prelude` 耗时 0.250s 慢盘被同步执行）；a555619 上定向 **8P**。

## 3 回归与验收

- 定向相邻（主树，非 shadow 族）：12 文件 **114P**（r152＋r47＋manual_override＋requote＋terminal 单元＋reject_reason＋cl_ord_id＋init_residue＋rejection＋spot_ghost＋vol_gate＋slippage_no_rest＋r96）。
- 全量回归（起点 a555619，隔离 worktree `_r152_verify`，生产 `.env` 注入排除 `OKXQT_SHADOW_MIRROR`＋运行期数据只读复制；单进程 pytest，工作树 mutation-guard CLEAN＝0 unexpected）：**4F/8,776P/3S/779.38s**（收集 8,783＝8776+4+3；`docs/ops/_r152_regression_full.out`，untracked 惯例）。4F 全为已知红：复杂度冻结 [A]／r74 普查 566≠553／r77 普查 566≠553／r85 `qbot/live_runner.py` 写方；**零新增可归因红**。用例数闭合：r149 树 8,756＋r151 14＋a4e97ce 5＝8,775（r151 实测），＋本批 8＝8,783。
- 环境说明：主树直跑时生产 `.env` 的 `OKXQT_SHADOW_MIRROR` 会全局抑制 fake exchange 落单（shadow 族 6 例：r133_terminal 3／r146_latency 1／r133_shadow 1，另有 executor_contract 7）——与 L2 已归因一致，隔离 worktree 全量回归中全部转绿（8776P 覆盖），非本批引入。
- 复杂度冻结（不 `--update`）：[A] 264,597→**268,932**＝累计 +4,335（a4e97ce 268,784＋L2 +47＋L3 **+101**，numstat 精确闭合＝_dependency_setup +98／_executor +3／_order_tracking ±0／_post_only_requote ±0）；**违规集 52=52 零新增**（B/C 条目集合差分一致，`_dependency_setup`/`_executor` 数字平移）；scripts/ 与 tests/ 不计入。
- 不变式验收（代码面）：同 trace 落库顺序＝调用顺序（INIT→REJECTED|PENDING→TERMINAL）；SQLite 永不在事件循环线程；INIT 失败补写一次后仅告警；无循环上下文行为与改前一致；lifecycle/队列/事件发布时序未动。
- 装载后验收（下批装载后观测）：`[LATENCY]` prelude 段归 ≈0（161s 项消失）；`order_attempts` 无新增「INIT 行缺失/非法迁移」告警；orders.db 写入延迟（WAL 单写）无堆积。

## 4 回滚

- `git revert a555619`：纯调用面替换＋`_dependency_setup` 新增方法，无 schema/配置/状态机变更；`_r152_l3_design.md`/`_r152_red_proof.txt` 为文档证据，可不回退。
