# r152 / L3 设计稿：门禁期零 SQLite 阻塞（per-trace 串行落盘链）

- 上游：r133 §2.3 L3 行 —— `order_persistence.create_order/transition_status` 调用点，
  161s＋update_status 尾部 → ≤0.2s；执行器热路径统一 `asyncio.to_thread`；
  INIT 落盘与内存生命周期解耦（先入队、落盘异步化，失败补写）。
- 基线（r133 延迟表）：`order_persistence:create_order` 尾部（SQLite 同步写）
  50 笔 p50 2.7s / p95 6.4s / total 161s；`update_status` 尾部即 `_prelude`
  中 `update_status(EXECUTING)` 之后紧跟的 INIT 同步写。

## 1. 现状（改前）

全部 SQLite 写都在事件循环线程同步执行：

| 落点 | 方法 | 触发频次 |
|---|---|---|
| `_executor.py::_prelude:2095` | `_persist_order_init`（create_order） | 每笔过门禁的单 |
| `_executor.py::_record_successful_submit:1166` | `_persist_order_pending`（set_exchange_order_id＋transition PENDING） | 每笔受理 |
| `_executor.py` 10 处直调（1114/1509/1520/1542/1575/1663/1994/2104/2119/2132） | `_persist_order_rejected`（transition REJECTED） | 每笔门禁拒单 |
| `_order_tracking.py:986` | `_persist_order_terminal`（transition FILLED/CANCELLED） | 每笔终态 |
| `_post_only_requote.py:115` | `_persist_order_pending`（重挂单） | post_only 重挂 |

已异步化（保持）：`_executor.py:1005` `_persist_order_client_id`（to_thread 已 await）、
`_reject_order_async`（to_thread）。lifecycle 层（`OrderLifecycleManager`）纯内存＋hooks，无 SQLite。

## 2. 方案：per-trace FIFO 串行链（单消费者语义，零新文件）

不能简单把每处改成 `await asyncio.to_thread(...)` 各自并发执行：同 trace 的
INIT→REJECTED/PENDING→TERMINAL 存在**落库顺序依赖**——
`transition_status` 对行不存在直接 `warning + return False`（#206 语义），
INIT 未落地时先执行的 transition 会丢状态；INIT 解耦后这个竞态会真实发生。

因此在 `_dependency_setup.py`（已是 [B] 违规者，数字平移合规）增加：

```
_enqueue_persist(trace_id, fn, *args)
    - 无运行中事件循环（脚本/同步测试）：退化为直接调用 fn，旧语义不变；
    - 有循环：loop.create_task(_run_persist_node(prev, key, fn, args))，
      _persist_chains[key] 存链尾任务；句柄惰性初始化（不动 __init__）。

async _run_persist_node(prev, key, fn, args)
    - 先 await 前驱节点（同 trace 严格 FIFO）；
    - await asyncio.to_thread(fn, *args)（事件循环零 SQLite）；
    - fn 返回 False（INIT 写库异常）→ sleep 0.2s 补写一次（失败补写），
      再失败仅 warning（维持既有 fail-open 口径）；
    - 全部异常收敛在节点内；链尾自清理（仅当自己仍是链尾）。
```

async 包装（同文件）：

- `_persist_order_init_async(order_data)`：只入队**不等待**（INIT 与内存生命周期解耦，
  返回链任务供观测/测试）——`_prelude` 调用后立即继续，update_status 尾部归零；
- `_persist_order_pending_async / _persist_order_terminal_async / _persist_order_rejected_async`：
  入队并 await 该节点（不阻塞循环；保证调用方继续前本笔已落库，兼容既有
  「await 后立即断言 DB」的验收测试）。
- `_persist_order_init` 增加 True/False 返回值（补写判据；其余 persist 函数不动）。

调用面替换（全部单行替换，函数长度不增）：

- `_prelude:2095` → `_persist_order_init_async`（fire-and-forget）
- `_record_successful_submit:1166` → `return _enqueue_persist(trace, _persist_order_pending, ...)`
  （同步签名保留——`test_r47` 同步/异步两种宿主兼容；异步调用方模板更新为 await 返回值）
- 10 处拒单直调 → `await _persist_order_rejected_async(...)`
- `_reject_order_async` 内 to_thread 行 → `await _persist_order_rejected_async(...)`（走链，INIT 先行）
- `_order_tracking.py:986` → `await _persist_order_terminal_async(...)`
- `_post_only_requote.py:115` → `await _persist_order_pending_async(...)`

## 3. 不变式

1. 同 trace 落库顺序 = 调用顺序（INIT→REJECTED|PENDING→TERMINAL，重挂单同链追加）；
2. 事件循环线程零 SQLite（B1 AST 门禁固化：三文件不得出现裸同步 persist 调用）；
3. `_prelude` 不 await INIT（B2 AST 门禁固化）；
4. 无循环上下文（同步脚本/同步测试）行为与改前完全一致；
5. 落盘失败补写一次；仍失败只告警，不回滚交易分支（fail-open，沿用旧口径）；
6. lifecycle/队列/事件发布时序不动——只动落盘时机（磁盘 vs 内存解耦）。

## 4. 红证（父提交 c42b4f5 上 6F/2P）

- A1 `_prelude` INIT 慢盘（0.25s）不阻塞事件循环（耗时<0.15s、ticker 计步、落盘不在循环线程）；
- A2 同 trace FIFO：慢 INIT 先于 PENDING 落库；
- A3 失败补写一次（fn 首次 False→重试成功）；`_persist_order_init` 异常返回 False；
- B1 AST：`_executor/_order_tracking/_post_only_requote` 裸同步 persist 调用计数 0；
- B2 AST：`_prelude` 含 `_persist_order_init_async` 调用且无 await；
- 绿锚点：C1 同步上下文旧语义（真库 INIT→PENDING）；C2 `_reject_order_async`
  await 后 REJECTED＋reject_reason 可查（父树已绿，防新链破坏该契约）。

## 5. 回滚

功能提交单笔 revert 即回父树语义（纯调用面替换＋_dependency_setup 新增方法，
无 schema/配置/状态机变更）。
