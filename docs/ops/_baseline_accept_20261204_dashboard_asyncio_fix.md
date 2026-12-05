# 基线重锚 2026-12-04 19:15（complexity_baseline）

## 触发

全量分片回归 `_regression_20261204_1914_chunked` 唯一失败：
`test_r74_census_predicate_gate_309.py::test_309_census_denominator_equals_the_frozen_baseline`
（实测 262053 行 vs 冻结 262059 行）。

## 变更归因（净 -6 行）

1. `dashboard_api.py`（本次修复 #488，-4 行）：删除主块里把 `socket.socket` 全局替换为
   工厂函数的 monkeypatch。实证后果：asyncio proactor 事件循环的
   `isinstance(conn, socket.socket)` 抛 `TypeError`，评估线程内 `asyncio.run(send_alert)`
   在 webhook 已配置、真正需要投递时永久挂起——回执不写、告警不外发、60s 评估循环停摆
   （2026-12-04 18:49:31 之后零评估）。SO_REUSEADDR 由 Werkzeug
   `BaseWSGIServer.allow_reuse_address=True` 在服务端设置，全局 patch 本就冗余。
2. 其余 -2 行：共享工作树上其他代理会话自 262059 锚点以来的小额删改（无新增复杂度，
   超长函数计数不变）。

## 判据

- `scripts/complexity_freeze.py --update` 重新生成：files=547，total_loc=262053，
  超长函数=101（与上锚一致）。
- 未新增超长函数、未放宽任何阈值；本重锚只接受分母变化。

## 结果

- 冻结基线：`scripts/complexity_baseline.json` @ 2026-12-04T19:15:19
- 随后全量分片回归（RUN 20261204_1920）应转绿；此前 1914 轮 8215 passed / 1 failed
  （即本条分母门禁），其余 15 片全绿、突变守卫 CLEAN。
