"""#131 第一交付物 `agi_judgment_scoreboard.py` 的契约测试。

这些用例的存在理由不是「覆盖率高」，而是把三件已经被实盘证伪的事钉成断言：
1. **常数判断不能被算成能力**——2026-11-17 lineage 与引擎 `[REGIME]` 帧流都几乎是
   单一 `trend_bearish`（引擎侧 637/668 帧、全天 1 次切换），而引擎自报
   `[REGIME_ACCURACY] accuracy=100.00% (43/43)`。第十六轮证伪更正了归因：那句 100%
   **不是**和判据对不上，而是判据链的形状决定的——`trend_bearish 且 Δ<−2%` 不成立时
   引擎不算错，而是一路落到无条件兜底 `abs(Δ)<10%`（`engine_live_replay` 复刻），
   平静行情上恒为真 ⇒ 自报指标与判断质量无关，只能证伪；
2. **无方向含义的标签不许进兜底分支刷命中率**；
3. **问不到 ≠ 干净**（#129/#75 同一条 fail-closed 口径）。
"""
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))

import agi_judgment_scoreboard as sb  # noqa: E402

H = 3_600_000


def candles(start_ms, prices):
    """[(开盘 ms, close)]，每小时一根。"""
    return [(start_ms + i * H, p) for i, p in enumerate(prices)]


def judgments(labels, start_ms, step_h=1):
    return [{"decision_id": f"j{i}", "cycle": i, "ts_ms": start_ms + i * step_h * H,
             "timestamp": datetime.fromtimestamp((start_ms + i * step_h * H) / 1000).isoformat(),
             "regime": lb, "health_grade": "A", "equity": 100.0,
             "decision_quality": 0.5, "alerts": 1, "actions": 0,
             "confidence": None, "strength": None}
            for i, lb in enumerate(labels)]


def _recent(days_ago: int = 1, hour: int = 0, minute: int = 0) -> datetime:
    """走 `main()` 的夹具必须锚在「现在」：`--days`（默认 7）在 main :627 按 now 裁窗，
    写死日期一过期 ⇒ `assert rc == 1` 必红、`assert rc == 2` 反成恒真（#227 同族）。"""
    return (datetime.now() - timedelta(days=days_ago)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


# ── 1. 常数判断＝没有判断 ─────────────────────────────────────────────────
def test_constant_label_is_zero_variance():
    start = int(datetime(2026, 11, 17, 0, 0).timestamp() * 1000)
    # 价格一路平稳微跌（复刻 11-17 的实际形态：单小时最大跌幅 0.687%）
    px = [65000 - i * 20 for i in range(40)]
    out = sb.score(judgments(["trend_bearish"] * 30, start), {"BTC-USDT-SWAP": candles(start, px)},
                   horizons=(1,), theta_1h=0.008)
    assert out["judgment_variance"]["distinct_labels"] == 1
    assert out["judgment_variance"]["modal_share"] == 1.0
    assert out["verdict"] == "zero_variance"
    assert "不存在会变化的判断" in out["verdict_reason"]


# ── 2. 复刻「100% 不可能」：平稳行情里的看跌判断两判据都不给分 ─────────────
def test_flat_market_never_validates_a_bearish_call():
    start = int(datetime(2026, 11, 17, 0, 0).timestamp() * 1000)
    px = [65000 + (i % 3) * 15 for i in range(40)]          # |Δ| < 0.05%
    js = judgments(["trend_bearish"] * 25, start)
    out = sb.score(js, {"BTC-USDT-SWAP": candles(start, px)}, horizons=(1,), theta_1h=0.008)
    h = out["by_horizon"]["1h"]
    assert h["scored"] >= 20
    assert h["judgment_hit_rate"] == 0.0          # 严格判据：方向没兑现
    assert h["engine_rule_replay"]["hit_rate"] == 0.0  # 收紧对照版：说跌没跌＝算错
    # 第十六轮证伪更正：引擎**真实**判据是 elif 链——`trend_bearish 且 Δ<−2%` 不成立时并不算错，
    # 而是一路落到兜底 `abs(Δ)<10%` ⇒ 恒为真。日志那句 100.00% 就是这么来的：
    # 不是「和判据对不上」，而是「这条判据在平静行情上永远不会说错」。
    assert h["engine_live_replay"]["n"] == h["scored"]
    assert h["engine_live_replay"]["hit_rate"] == 1.0
    # ⇒ 引擎自报的 accuracy 与判断质量无关，本表只认「严格判据 + 常数基线对照」
    assert h["baseline_hit_rates"]["always_range"] == 1.0
    assert h["margin_vs_best_baseline"] < 0


@pytest.mark.parametrize("label", ["trend_bullish", "trend_bearish", "breakout", "breakdown",
                                   "range_bound", "reversal", "funding_crush", "quantum_flux"])
@pytest.mark.parametrize("delta", [0.005, -0.005, 0.019, -0.0199])
def test_engine_live_criterion_cannot_lose_on_a_quiet_market(label, delta):
    """引擎口径的真缺陷（复刻自 `_validate_regime_predictions` 的 elif 链）：

    六个带条件的分支全是「标签 **且** 走势」的合取，合取不成立时**不是判错**，
    而是继续往下落，最终落到无条件的 `else: abs(Δ)<10%` ⇒ 任何标签配任何小幅
    走势都被判对。除 extreme_volatility（要求 |Δ|>5%）之外，能判错的路径只剩
    |Δ|≥10%——那是 20–73 分钟窗口里不会发生的走势。所以那句 100.00% 不是异常，
    是这段代码的**正常输出**。
    """
    assert sb.engine_live_replay(label, delta) is True


def test_engine_live_criterion_only_extreme_moves_can_be_wrong():
    """反向钉住兜底：引擎口径要说错，得靠 10% 级走势；extreme_volatility 是唯一不落兜底的分支。"""
    assert sb.engine_live_replay("trend_bullish", -0.15) is False    # 看涨遇到 −15% ⇒ 兜底判错
    assert sb.engine_live_replay("trend_bearish", -0.15) is True     # 看跌遇到 −15% ⇒ 走自己的分支
    assert sb.engine_live_replay("range_bound", 0.15) is False       # 区间遇到 +15%
    assert sb.engine_live_replay("extreme_volatility", 0.005) is False  # 标签独占分支，不落兜底
    # 收紧对照版与之相反：方向没兑现就算错——这才是给人看的数
    assert sb.engine_rule_replay("trend_bearish", -0.15) is True
    assert sb.engine_rule_replay("trend_bearish", 0.005) is False
    assert sb.engine_live_replay("trend_bearish", 0.005) is True


def test_engine_rule_replay_is_documented_as_the_strict_variant():
    """口径诚实性：`engine_rule_replay` 不是引擎原样复刻，注释与渲染都不许再这么宣称。"""
    doc = (sb.engine_rule_replay.__doc__ or "").strip()
    assert doc.splitlines()[0].startswith("**收紧对照版**")
    assert "不是" in doc and "原样复刻" in doc      # 必须明确否认，不许留歧义
    txt = sb.render(_mk_scoreboard(Path(".")))
    assert "判据回放(严格)" in txt
    assert "引擎口径(含兜底) 100.0%" in txt
    assert "与本表「引擎判据回放」同源" not in txt


def test_engine_rule_catch_all_would_have_been_100_percent():
    """兜底分支的形状缺陷：无方向标签若被放行，`abs(Δ)<10%` 会恒真＝空指标。

    这里直接验证判据函数本身，锁死「为什么记分板不许走兜底」。
    """
    assert sb.engine_rule_replay("reversal", 0.0001) is True     # 引擎会给 100%
    assert sb.engine_rule_replay("unknown", 0.0) is True
    assert sb.strict_verdict(None, 0.0001, 0.008) is None        # 本记分板：不计


# ── 3. 无方向含义标签：不进命中，但基线分母不能缩 ──────────────────────────
def test_indeterminate_labels_are_never_scored():
    start = int(datetime(2026, 11, 17, 0, 0).timestamp() * 1000)
    px = [65000 - i * 600 for i in range(40)]      # 每小时 −0.92%，确实越过 ±0.8% 阈值
    js = judgments(["trend_bearish"] * 20 + ["reversal"] * 10, start)
    out = sb.score(js, {"BTC-USDT-SWAP": candles(start, px)}, horizons=(1,), theta_1h=0.008)
    assert out["unscored_indeterminate"] == {"reversal": 10}
    assert "reversal" not in out["by_label"] or out["by_label"]["reversal"]["direction"] is None
    if "reversal" in out["by_label"]:
        assert out["by_label"]["reversal"]["scored"] == 0
    # 基线分母＝全部已成熟判断，与判断命中率同分母才可比
    assert out["by_horizon"]["1h"]["scored"] == 30
    assert out["by_horizon"]["1h"]["baseline_hit_rates"]["always_down"] == 1.0


def test_unknown_new_label_is_flagged_not_fallbacked():
    start = int(datetime(2026, 11, 17, 0, 0).timestamp() * 1000)
    px = [65000 + i for i in range(40)]
    out = sb.score(judgments(["quantum_flux"] * 22, start), {"BTC-USDT-SWAP": candles(start, px)},
                   horizons=(1,), theta_1h=0.008)
    assert out["unknown_labels"] == {"quantum_flux": 22}
    h = out["by_horizon"]["1h"]
    assert h["judgment_hit_rate"] in (None, 0)          # 本记分板：认不出的标签不配得分
    # 引擎判据会把它塞进 abs(Δ)<10% 的兜底分支 ⇒ 命中率被刷成 100%。
    # 这条断言钉的是「反差确实存在」，也就是引擎那个 100% 为什么不能当证据。
    assert h["engine_rule_replay"]["n"] == 22
    assert h["engine_rule_replay"]["hit_rate"] == 1.0
    assert "quantum_flux" in out["by_label"]            # 且仍然可见，不被静默丢掉


# ── 4. 阈值必须随窗口缩放（固定阈值配短窗口＝原缺陷形态） ──────────────────
def test_theta_scales_with_sqrt_horizon():
    assert sb.theta_for(1, 0.008) == pytest.approx(0.008)
    assert sb.theta_for(4, 0.008) == pytest.approx(0.016)
    assert sb.theta_for(24, 0.008) == pytest.approx(0.008 * math.sqrt(24))
    assert sb.theta_for(0, 0.008) == pytest.approx(0.008)           # 窗口下限保护


# ── 5. 未成熟样本不许被当成「没有样本」或静默丢弃 ──────────────────────────
def test_unmatured_counts_as_pending_not_dropped():
    now = datetime.now()
    start = int(now.timestamp() * 1000) - 3 * H
    px = [65000 - i * 30 for i in range(6)]
    js = judgments(["trend_bearish"] * 3, start)
    out = sb.score(js, {"BTC-USDT-SWAP": candles(start, px)}, horizons=(24,), theta_1h=0.008)
    h = out["by_horizon"]["24h"]
    assert h["scored"] == 0
    assert h["pending_unmatured"] == 3
    assert h["judgment_hit_rate"] is None
    assert out["verdict"] == "insufficient_samples"                  # 样本不足≠有问题≠没问题


# ── 6. fail-closed：解析不出/取不到，一律「问不到」，不许装成结论 ──────────
def test_load_lineage_unknown_shape_is_not_empty_ok(tmp_path):
    p = tmp_path / "lineage.json"
    p.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
    with pytest.raises(sb.DataUnavailable):
        sb.load_lineage(p)


def test_load_lineage_missing_file_is_not_empty_ok(tmp_path):
    with pytest.raises(sb.DataUnavailable):
        sb.load_lineage(tmp_path / "nope.json")


def test_load_lineage_records_without_timestamp_are_not_silently_zero(tmp_path):
    p = tmp_path / "lineage.json"
    p.write_text(json.dumps([{"decision_id": "a", "inputs": {"regime": "trend_bearish"}}]),
                 encoding="utf-8")
    with pytest.raises(sb.DataUnavailable):
        sb.load_lineage(p)


def test_cannot_ask_is_never_reported_as_clean(tmp_path, capsys, monkeypatch):
    """行情不可达时：退出码 2，且 stdout 不得出现任何「结论性」字样。"""
    lineage = tmp_path / "lineage.json"
    lineage.write_text(json.dumps([
        {"decision_id": f"d{i}", "cycle": i, "timestamp": (_recent(1, i % 24, 0)).isoformat(),
         "inputs": {"regime": "trend_bearish", "equity": 121.0, "health_grade": "A"},
         "summary": {"alerts": 1, "actions": 1, "decision_quality": 0.5}} for i in range(30)]),
        encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("proxy refused")

    monkeypatch.setattr(sb, "_load_edc", boom)
    rc = sb.main(["--lineage", str(lineage), "--no-write", "--out-dir", str(tmp_path)])
    assert rc == 2
    txt = capsys.readouterr().out
    assert txt == ""                                       # 拿不到数据就不该打印任何分数
    assert "beats_baseline" not in txt


def test_cannot_ask_via_dataunavailable_is_rc2(tmp_path, capsys, monkeypatch):
    lineage = tmp_path / "lineage.json"
    lineage.write_text(json.dumps([
        {"decision_id": f"d{i}", "timestamp": _recent(1, 1, i).isoformat(),
         "inputs": {"regime": "trend_bearish"}, "summary": {}} for i in range(25)]), encoding="utf-8")

    class FakeOkx:
        def get(self, path, auth=True, timeout=20.0):
            return {"code": "50011", "data": []}

    class FakeEdc:
        Okx = staticmethod(lambda *a, **k: FakeOkx())
        _load_settings = staticmethod(lambda: {})

    monkeypatch.setattr(sb, "_load_edc", lambda: FakeEdc)
    rc = sb.main(["--lineage", str(lineage), "--no-write", "--out-dir", str(tmp_path)])
    assert rc == 2


# ── 7. 工件：一天一条历史行，重跑覆盖不重复 ────────────────────────────────
def _mk_scoreboard(tmp_path):
    start = int(datetime(2026, 11, 16, 0, 0).timestamp() * 1000)
    px = [65000 - i * 60 for i in range(60)]
    out = sb.score(judgments(["trend_bearish"] * 40, start), {"BTC-USDT-SWAP": candles(start, px)},
                   horizons=(1,), theta_1h=0.008)
    out["generated_at"] = "2026-11-16T09:00:00"
    return out


def test_history_rollup_is_one_line_per_day(tmp_path):
    for _ in range(3):                                  # 同日重跑三次
        sb.write_artifacts(_mk_scoreboard(tmp_path), tmp_path)
    lines = [l for l in (tmp_path / "agi_judgment_scoreboard_history.jsonl")
             .read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0])["verdict"] == "zero_variance"
    assert (tmp_path / "agi_judgment_scoreboard_2026-11-16.json").exists()
    assert (tmp_path / "agi_judgment_scoreboard_2026-11-16.md").exists()


def test_history_keeps_different_days_separate(tmp_path):
    a = _mk_scoreboard(tmp_path)
    b = _mk_scoreboard(tmp_path)
    b["generated_at"] = "2026-11-17T09:00:00"
    sb.write_artifacts(a, tmp_path)
    sb.write_artifacts(b, tmp_path)
    lines = [l for l in (tmp_path / "agi_judgment_scoreboard_history.jsonl")
             .read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 2


def test_render_states_the_metric_is_not_evidence():
    txt = sb.render(_mk_scoreboard(Path(".")))
    assert "不可作为判断质量证据" in txt
    assert "zero_variance" in txt


def test_no_write_creates_no_artifacts(tmp_path, monkeypatch):
    """`--no-write` 必须零副作用：不落 json/md/jsonl（#110 同一口径）。"""
    lineage = tmp_path / "lineage.json"
    lineage.write_text(json.dumps([
        {"decision_id": f"d{i}", "timestamp": _recent(1, 0, i).isoformat(),
         "inputs": {"regime": "trend_bearish"}, "summary": {}} for i in range(25)]), encoding="utf-8")
    start = int(_recent(1, 0, 0).timestamp() * 1000)
    rows = [[str(start + k * H), "0", "0", "0", str(65000 - k * 60), "0", "0", "0", "1"]
            for k in range(60)]

    class FakeOkx:
        def get(self, path, auth=True, timeout=20.0):
            return {"code": "0", "data": rows}

    class FakeEdc:
        Okx = staticmethod(lambda *a, **k: FakeOkx())
        _load_settings = staticmethod(lambda: {})

    monkeypatch.setattr(sb, "_load_edc", lambda: FakeEdc)
    rc = sb.main(["--lineage", str(lineage), "--no-write", "--out-dir", str(tmp_path / "reports")])
    assert rc == 1                                              # 常数判断＝该报您
    assert not (tmp_path / "reports").exists()


# ── 8. 契约：真实 lineage 的结构必须还能解析（引擎改字段就先在这里红） ──────
def test_real_lineage_contract():
    path = ROOT / "data" / "agi_decision_lineage.json"
    if not path.exists():
        pytest.skip("本机无实盘 lineage 文件")
    js = sb.load_lineage(path)
    assert len(js) >= 10
    assert all(j["ts_ms"] and j["regime"] for j in js)
    assert all(j["regime"] == j["regime"].strip().lower() for j in js)
    assert all(isinstance(j["equity"], (float, type(None))) for j in js)
    unknown = {j["regime"] for j in js} - set(sb.DIRECTION_BUCKETS)
    if unknown:                       # 新枚举值允许出现，但必须被 unknown_labels 显式看见
        start = js[0]["ts_ms"]
        out = sb.score(js, {"BTC-USDT-SWAP": [(start, 65000.0), (start + H, 65000.0)]},
                       horizons=(1,), theta_1h=0.008)
        assert unknown <= set(out["unknown_labels"])
    snapshot = sb.latest_snapshot(ROOT / "data" / "agi_orchestrator_state.json")
    if snapshot:
        assert snapshot["regime"] in sb.DIRECTION_BUCKETS
        assert isinstance(snapshot["confidence"], (float, type(None)))
        assert snapshot["confidence_persisted_in_lineage"] is False   # 历史帧没存置信度
