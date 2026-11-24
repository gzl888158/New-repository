# -*- coding: utf-8 -*-
"""#301：权威回归里的一次单测把 fixture 权益写进了**实盘** `data/risk_status.json`，
看板告警环把它当成实盘读数，10:24:29 自动暂停了开仓。

= 实盘取证（不是推测）=
11-24 10:54 单跑 `tests/unit/test_weekly_loss_circuit_breaker.py`（18 passed / 2.04 s），
0.4 s 采样器抓到实盘文件在约 14 s 内被改成测试形状、随后被引擎自己的导出恢复：

    CHANGED 10:54:09 eff_peak=30.028376772379342 cur_eq=29.96176859283409 paused=True
    CHANGED 10:54:14 eff_peak=100.0            cur_eq=96.5            paused=False

第二次采样（10:56:29→10:56:36）暴露窗口只有 **0.26 s**——引擎的导出节拍决定它多久消失，
所以「跑完再看一眼文件」这种读后检查必然假干净，只有窗内连续采样才算证据（#245/#289 同一课）。
同一次运行里 conftest 的 state-guard 也如实报了 `risk_status.json<-polluted_not_restored`
（宁可留脏也不倒退实盘状态）。

= 为什么这会暂停交易 =
`eval/alert_evaluator.py`（看板进程）的 `drawdown_pct` 取
`engine.get_risk_dashboard()["risk_metrics"]["current_drawdown"]`，而
`dashboard/engine.py:1174-1177` 的分母是 `risk_status.json` 的 `effective_peak`、
分子是**看板自己的**账户快照权益。分母换成 fixture 的 100.0、分子仍是实盘 29.93 时：

    (100.0 - 29.93) / 100.0 = 0.7007 ≥ 0.25  ⇒ global_pause

`intervention_history.json` 里 11-24 10:24:21 那条 `value=0.7007` 与实盘
`risk_status.json` 的 `current_drawdown=0.0015` 差约 450 倍，就是这么来的：
**同一个键名、两个进程、两个分母**（#298 登记的就是这个不可读出口）。

= 本文件的判据 =
* [正证·窗内采样] 跑真凶模块整份单测时，实盘文件必须**全程不出现 fixture 形状**
  （effective_peak / current_equity / weekly_pnl 任一项精确等于 fixture 值即失败）。
  不用 sha 相等做判据：引擎每 ~300 s 就会合法重写该文件，sha 变了≠被单测污染。
  采样器自带自证（样本数 × 间隔 ≥ 子进程时长），否则它只是"没采到"而不是"没发生"。
* [结构门禁] 真凶模块必须保留 autouse + `monkeypatch.chdir` 的沙箱夹具——运行时正证
  依赖采样运气，这条是确定性的，夹具被删就立刻变红。
* [判据空洞告警] 被测模块里没有任何 `_export_risk_status` 调用 ⇒ 判据退化成空跑，
  必须自己变红，而不是"绿得没有内容"（#132/#294 同一课）。
"""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CULPRIT = os.path.join("tests", "unit", "test_weekly_loss_circuit_breaker.py")
LIVE_PATH = os.path.join(ROOT, "data", "risk_status.json")

# `tests/unit/test_weekly_loss_circuit_breaker.py::_make_risk()` 的 fixture 形状
FIXTURE_VALUES = {"effective_peak": 100.0, "current_equity": 96.5, "weekly_pnl": -3.5}
POLL_INTERVAL_S = 0.02


def _sha(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return hashlib.sha1(fh.read()).hexdigest()


def _fixture_shaped_fields(payload):
    """返回等于 fixture 的字段——实盘写入方永远发不出这些值，命中即单测污染。"""
    return {k: payload.get(k) for k, v in FIXTURE_VALUES.items() if payload.get(k) == v}


def _writer_call_sites():
    """真凶模块里到底有没有调用落盘出口——没有则该用例是空跑，判据不成立。"""
    with open(os.path.join(ROOT, CULPRIT), encoding="utf-8") as fh:
        src = fh.read()
    return src.count("_export_risk_status(")


def _culprit_has_cwd_sandbox():
    with open(os.path.join(ROOT, CULPRIT), encoding="utf-8") as fh:
        src = fh.read()
    return "autouse=True" in src and "monkeypatch.chdir" in src


def test_301_culprit_module_actively_writes_risk_status():
    """[判据不空转] 被测模块必须真的调用导出出口，否则下面两条判据毫无意义。"""
    assert _writer_call_sites() >= 1, (
        f"#301 判据空洞：{CULPRIT} 里找不到 _export_risk_status() 调用，"
        f"隔离判据已失去被测对象"
    )


def test_301_culprit_module_keeps_cwd_sandbox_fixture():
    """[结构门禁] 真凶模块的 `./data/...` 相对写必须有 chdir 沙箱夹具守着。

    运行时正证只能证明"这次没采到"，采样间隔之外的暴露窗口会漏；这条是确定性的：
    夹具被删/改成非 autouse，立刻红。
    """
    assert _culprit_has_cwd_sandbox(), (
        f"#301 复现：{CULPRIT} 缺 autouse 的 monkeypatch.chdir 沙箱夹具，"
        "它会把 fixture 权益写进实盘 data/risk_status.json 与 data/risk_control.json"
    )


def test_301_live_risk_status_never_shows_fixture_shape_during_unit_run():
    """[正证·窗内采样] 真凶模块整份跑完，实盘文件全程不得是测试形状。"""
    if not os.path.exists(LIVE_PATH):
        pytest.skip("实盘 data/risk_status.json 不存在（非文件库部署），隔离正证不适用")

    samples = []
    stop = threading.Event()

    def _poll():
        while not stop.is_set():
            try:
                with open(LIVE_PATH, encoding="utf-8") as fh:
                    samples.append(json.load(fh))
            except (OSError, ValueError):
                pass  # 写入瞬间的撕裂读，不算样本
            time.sleep(POLL_INTERVAL_S)

    before = _sha(LIVE_PATH)
    thread = threading.Thread(target=_poll, daemon=True)
    thread.start()
    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "pytest", CULPRIT, "-q", "--no-header",
             "-p", "no:cacheprovider"],
            cwd=ROOT, capture_output=True, text=True, timeout=600,
            # #223：`text=True` 不写 encoding ⇒ 判词按 cp936 解码，中文断言行崩在读取侧
            # 而不是断言侧，坏门禁伪装成「有结论」。
            encoding="utf-8", errors="replace",
        )
    finally:
        duration = time.time() - started
        stop.set()
        thread.join(timeout=5)

    assert proc.returncode == 0, (
        f"子进程回归未通过（判据无从谈起）:\n{proc.stdout[-1200:]}\n{proc.stderr[-600:]}"
    )
    # 采样器自证：样本数必须覆盖整段窗，否则"没采到"会被读成"没发生"（#245）
    coverage = len(samples) * POLL_INTERVAL_S
    assert coverage >= duration * 0.6, (
        f"#301 判据空洞：{duration:.1f} s 窗内只拿到 {len(samples)} 个样本"
        f"（覆盖 {coverage:.1f} s），无法证明实盘文件未被改写"
    )

    hits = [(i, _fixture_shaped_fields(s)) for i, s in enumerate(samples)
            if _fixture_shaped_fields(s)]
    after = _sha(LIVE_PATH)
    assert not hits, (
        f"#301 实盘状态文件在单测窗内被写成 fixture 形状：{len(hits)} 个样本命中"
        f"（首个 idx={hits[0][0]} 字段={hits[0][1]}），窗 {duration:.1f} s / "
        f"sha {before[:12]} → {after[:12]}；"
        "看板告警环会把 fixture 分母读成实盘回撤并下发 global_pause"
    )


def test_301_state_guard_still_owns_the_file_as_snapshot():
    """[口径] `risk_status.json` 必须留在守护快照口径内（不能靠"不快照"躲开污染）。

    放进 `_NEVER_TOUCH` 只是让守护不再回写，fixture 形状照样会留在实盘文件里过夜——
    正解是让写入方压根碰不到实盘路径（见上一条正证）。
    """
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    import conftest

    assert "risk_status.json" not in conftest._NEVER_TOUCH, (
        "#301 反向风险：把实盘运行态文件放进 _NEVER_TOUCH 会让污染永不清理"
    )
