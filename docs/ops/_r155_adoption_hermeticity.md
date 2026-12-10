# r155 Stage 1 v2 采纳＋窗口重置＋测试会话 shadow 环境密闭（不装载）

- 授权：用户「待签与遗留授权执行」（2026-12-10）——① v2 采纳签字；② 遗留项：12 用例环境密闭修复；③ scratch 清理。
- 提交：`4e8d59d` feat（5 files，+578/−2）：`tests/conftest.py`（会话级密闭）、`scripts/ops/shadow_paper_report_v2.py`（`--since-ts` 窗口过滤＋采纳元数据）、`tests/unit/test_r155_report_since_ts.py`（3 条）、`docs/ops/_r155_red_proof.txt`、`docs/ops/_r155_red_proof_since_ts.txt`。
- 生产净增 **0**（仅 tests/scripts 改动，不进复杂度冻结口径）。

## 1 v2 采纳（设计稿 §9 采纳记录）

- 判据切换：Stage 1 自此以 v2-L（限价触价主口径）九项 flags 判定；v1 降为历史对照（v1 首窗证据保留：`_r153_stage1_red_analysis.*`、`data/shadow_paper_report_v1_same_window.json`）。
- 窗口重置：100 笔计数与 ≥4 周窗口自 **2026-12-10T10:57:13（+08:00，采纳提交 `4e8d59d` 时刻）** 重起。
- 日常命令：`python scripts/ops/shadow_paper_report_v2.py --fetch --since-ts 2026-12-10T10:57:13`；不带 `--since-ts` 为全账本观测口径，不得用于判定。
- 预注册完整性：§1–§7 口径未改；`--since-ts` 仅过滤意图样本集，撮合/容量/指标逻辑零改动。

## 2 测试会话 shadow 环境密闭（遗留项 ①）

- 根因：`configs/settings.py::load_dotenv()` 把生产 `.env`（2026-12-10 01:40 起含 `OKXQT_SHADOW_MIRROR=shadow`）灌进测试进程，executor 被 `[shadow] suppressed live order` 静默拦单——契约 7＋terminal 3＋latency 1＋shadow-config 1 共 12 用例在隔离回归必红（r154 首跑实证，`_r154_regression_full_envleak.out`）。
- 修复：`tests/conftest.py` 会话启动即置 `OKXQT_SHADOW_MIRROR=""`（与 OKQUANT_LOG_DIR 同法：dotenv 不覆盖既有键；`load_shadow_mirror` 对空串按未设置处理；需要影子语义的用例自行 monkeypatch，不受影响）。实盘进程不读该变量，生产行为零影响。
- 红证：主树现状（`.env` 泄漏在场）4 文件 **12F/9P**（`_r155_red_proof.txt`）。
- 绿：同 4 文件＋r155 新测试＋r154/r148/r147 定向 **73P**。

## 3 `--since-ts` 窗口过滤（采纳的工程锚点）

- 行为：仅保留 `ts ≥ since` 的意图进入撮合与 `inputs.intents` 计数；`inputs.since_ts` 原样记录；坏日期解析失败时不筛（保持观测，不静默吞样本）。
- 红证：**3F**（缺参数/缺 `since_ts` 键，`_r155_red_proof_since_ts.txt`）。
- 绿：3P（缺省全账本 2 笔成交；窗口内 1 笔成交；坏值退化为不筛）。

## 4 回归与冻结

- 全量回归（起点 `4e8d59d`，隔离 worktree `_r155_verify`，主树 venv，**生产 `.env` 原样注入＋运行期 `data/` 按 r153 规格复制、环境零中和**——专门验证 conftest 密闭在泄漏条件下的有效性）：**4F/8,808P/3S，642.19s**（收集 8,815＝4+8,808+3），输出 `docs/ops/_r155_regression_full.out`。
  - 4F 与 r154/r153 基线同集合（零新增）：复杂度冻结 live 与基线不一致／r74 普查 566≠553／r77 普查 566≠553／r85 状态文件唯一写方。
  - 较 r154（4F/8,805P/3S）：**+3 用例全绿**（r155 窗口过滤 3 条）；此前 12 个 env 红在同一 `.env` 条件下全部转绿（conftest 密闭生效的直接证据）。
- 复杂度冻结：total_loc 维持 269,307（本批生产净增 0，不 `--update`）。

## 5 边界与回滚

- 边界：不装载、不重启；现场保持暂停＋L0＋shadow；零委托不变。v2 仍不进引擎；装载仍按用户指令独立执行。
- 回滚：`git revert 4e8d59d`（纯 tests/scripts 级，生产模块零改动）。
