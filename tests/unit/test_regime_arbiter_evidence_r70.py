"""
第 70 轮 RegimeArbiter 冲突证据面卫生（#269 / #270 / #271）反证测试
================================================================================
探针证据：docs/ops/_r70_probe_preboot.txt（A/B/E 组）

  #269  conflicts.jsonl 实测 334MB / 1,292,396 行 / 65,526 行·日⁻¹ / 同一秒最多 17 行，
        且默认路径是 cwd 相对的 `data/regime_arbiter/conflicts.jsonl`（#242/#264 同族）。
  #270  磁盘上只有分子（B1：conflict=False 行数 = 0），仲裁总次数只存在于进程内
        deque(maxlen=200)，重启即清零 ⇒「冲突率」在权威证据面上不可计算。
  #271  每次冲突一条裸 stdlib WARNING，无 handler ⇒ 只能落 stderr，占该文件 34% 行；
        且实测窗内 11,151 行冲突里只有 23 行（0.2%）真正改写了 resolved ⇒ 绝大多数
        是同状态的重复落盘与重复告警。

修复取向：只动证据面与写放大，不动仲裁语义（最后一组用例即该不变量的守卫）。
所有用例在修复前必须为红。
"""
import json
import os

import pytest

import services.regime_arbiter as arb_mod
from tests.unit.test_regime_arbiter import _arbiter, _det_out, _main_out

SYMBOLS = ["ETH-USDT-SWAP", "BTC-USDT-SWAP", "SUI-USDT-SWAP"]


def _conflict_arbiter(log_path, **cfg):
    """构造必然产生 weighted 冲突的仲裁器（同 TestConflictLog 的输入）。"""
    base = {
        "conflict_log": log_path,
        "main_out": _main_out("trend_bullish", confidence=0.3),
        "det_out": _det_out("ranging", confidence=0.9),
    }
    main_out = base.pop("main_out")
    det_out = base.pop("det_out")
    base.update(cfg)
    return _arbiter(main_out=main_out, det_out=det_out, **base)


def _consensus_arbiter(log_path, **cfg):
    """主/检测器一致 ⇒ 仲裁发生但不算冲突（用于分母）。"""
    return _arbiter(
        main_out=_main_out("trend_bullish", confidence=0.9),
        det_out=_det_out("trending_up", confidence=0.9),
        conflict_log=log_path,
        **cfg,
    )


def _rows(log_path):
    if not os.path.exists(log_path):
        return []
    with open(log_path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class TestConflictLogPathIsAuthoritative:
    """#269：路径必须绝对、由注入的 data_dir 决定，不再依赖 CWD"""

    def test_default_path_is_absolute(self):
        """不注入任何配置时也必须落在仓库绝对路径下（不是 cwd 相对量）"""
        arb = _arbiter(
            main_out=_main_out("trend_bullish", confidence=0.3),
            det_out=_det_out("ranging", confidence=0.9),
        )
        assert os.path.isabs(arb._conflict_log)
        assert arb._conflict_log.endswith(os.path.join("regime_arbiter", "conflicts.jsonl"))

    def test_relative_conflict_log_is_resolved_under_data_dir(self, tmp_path, monkeypatch):
        """相对 conflict_log 相对量 data_dir ⇒ 解析到权威绝对路径"""
        data_dir = tmp_path / "data"
        cwd = tmp_path / "elsewhere"
        data_dir.mkdir()
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        arb = _conflict_arbiter(
            os.path.join("regime_arbiter", "conflicts.jsonl"), data_dir=str(data_dir)
        )
        expected = data_dir / "regime_arbiter" / "conflicts.jsonl"
        assert arb._conflict_log == str(expected)

        arb.arbitrate(SYMBOLS[0])

        assert expected.exists()
        # 关键反证：绝不允许在 CWD 下长出第二份证据文件
        assert not (cwd / "regime_arbiter" / "conflicts.jsonl").exists()
        assert list(cwd.rglob("conflicts.jsonl")) == []

    def test_absolute_conflict_log_is_honored_verbatim(self, tmp_path, monkeypatch):
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        target = tmp_path / "evidence" / "conflicts.jsonl"
        arb = _conflict_arbiter(str(target), data_dir=str(tmp_path / "unused"))
        assert arb._conflict_log == str(target)
        arb.arbitrate(SYMBOLS[0])
        assert target.exists()

    def test_stats_expose_the_authoritative_path(self, tmp_path):
        """路径本身要能被审计出口读出来，而不是靠人猜（#264 同族）"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path), repeat_suppress_seconds=0)
        arb.arbitrate(SYMBOLS[0])
        assert arb.get_conflict_stats()["conflict_log"] == str(log_path)


class TestConflictLogRotationIsBounded:
    """#269：有界轮转——证据面不能无限增长到 334MB"""

    def test_rotation_keeps_history_bounded(self, tmp_path):
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(
            str(log_path),
            conflict_log_max_bytes=1,
            conflict_log_keep=2,
            repeat_suppress_seconds=0,
        )
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        assert os.path.exists(f"{log_path}.1")
        assert os.path.exists(f"{log_path}.2")
        # 当前文件只剩最近一次写入 ⇒ 不再无限追加
        assert len(_rows(log_path)) == 1
        # keep 之外的更老分片不得存在
        assert not os.path.exists(f"{log_path}.3")

    def test_no_rotation_below_threshold(self, tmp_path):
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(
            str(log_path),
            conflict_log_max_bytes=10 * 1024 * 1024,
            conflict_log_keep=3,
            repeat_suppress_seconds=0,
        )
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        assert len(_rows(log_path)) == 3
        assert not os.path.exists(f"{log_path}.1")

    def test_rotation_disabled_is_the_default_and_still_writes(self, tmp_path):
        """轮转上限设 0 ⇒ 关闭轮转但落盘照常（不能因为卫生改动丢证据）"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(
            str(log_path), conflict_log_max_bytes=0, repeat_suppress_seconds=0
        )
        arb.arbitrate(SYMBOLS[0])
        assert len(_rows(log_path)) == 1


class TestDenominatorLandsOnDisk:
    """#270：分母（仲裁总次数）必须与分子一起落盘，重启后可继续计算冲突率"""

    def test_non_conflict_arbitrations_are_counted(self, tmp_path):
        arb = _consensus_arbiter(tmp_path / "conflicts.jsonl")
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        stats = arb.get_conflict_stats()
        assert stats["arbitrations_total"] == 3
        assert stats["conflicts_total"] == 0
        assert stats["conflict_rate_since_boot"] == 0.0

    def test_conflict_row_carries_its_own_denominator(self, tmp_path):
        """先 3 次无冲突仲裁，再 1 次冲突 ⇒ 落盘行必须自证「此刻已仲裁 4 次」"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _consensus_arbiter(str(log_path))
        for sym in SYMBOLS[:3]:
            arb.arbitrate(sym)
        # 翻到冲突口径（同一实例，模拟线上状态跃迁）
        arb._main.get_symbol_regime.return_value = {
            **_main_out("trend_bullish", confidence=0.3), "symbol_specific": True
        }
        arb._detector.get_regime.return_value = _det_out("ranging", confidence=0.9)
        arb.arbitrate(SYMBOLS[0])

        rows = _rows(log_path)
        assert len(rows) == 1
        assert rows[0]["arbitrations_total"] == 4
        assert rows[0]["conflicts_total"] == 1

    def test_counters_survive_history_window_overflow(self, tmp_path):
        """deque 溢出后进程内窗口不可信，累计口径必须继续增长（#270 的动机）"""
        arb = _consensus_arbiter(tmp_path / "conflicts.jsonl", history_len=2)
        for _ in range(5):
            arb.arbitrate(SYMBOLS[0])
        assert len(arb.get_arbiter_history()) == 2
        assert arb.get_conflict_stats()["arbitrations_total"] == 5


class TestRepeatCollapseAndEdgeLogging:
    """#271：同状态重复折叠——只累计，不重复落盘、不重复告警"""

    def test_repeated_identical_conflict_writes_one_row(self, tmp_path):
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        for _ in range(4):
            arb.arbitrate(SYMBOLS[0])
        assert len(_rows(log_path)) == 1
        stats = arb.get_conflict_stats()
        assert stats["conflicts_total"] == 4      # 分子一个不少
        assert stats["suppressed_repeats"] == 3   # 折叠量显式上报，不静默丢弃
        assert stats["conflicts_logged"] == 1

    def test_repeated_conflict_logs_once(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(arb_mod, "_log_safe", lambda msg: calls.append(msg))
        arb = _conflict_arbiter(str(tmp_path / "conflicts.jsonl"))
        for _ in range(5):
            arb.arbitrate(SYMBOLS[0])
        conflict_logs = [c for c in calls if "conflict symbol=" in c]
        assert len(conflict_logs) == 1

    def test_state_change_is_never_suppressed(self, tmp_path):
        """不同 symbol / 不同状态组合 ⇒ 必须各落一行（折叠只吃同状态重复）"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        assert len(_rows(log_path)) == 3

    def test_suppressed_count_is_carried_forward_to_the_next_row(self, tmp_path):
        """折叠掉的重复必须出现在下一条跃迁行里——否则「0.2% 实质改写」无从核对"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        for _ in range(3):
            arb.arbitrate(SYMBOLS[0])
        arb.arbitrate(SYMBOLS[1])
        rows = _rows(log_path)
        assert [r["symbol"] for r in rows] == SYMBOLS[:2]
        assert rows[0]["suppressed_repeats"] == 0
        assert rows[1]["suppressed_repeats"] == 2
        assert rows[1]["conflicts_total"] == 4

    def test_suppression_window_can_be_disabled(self, tmp_path):
        """repeat_suppress_seconds=0 ⇒ 回到逐条落盘（卫生改动必须可关）"""
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path), repeat_suppress_seconds=0)
        for _ in range(3):
            arb.arbitrate(SYMBOLS[0])
        assert len(_rows(log_path)) == 3
        assert arb.get_conflict_stats()["suppressed_repeats"] == 0


class TestLogSinkIsAttributable:
    """#271：告警必须走项目 logger（loguru），而不是无 handler 的 stdlib → 裸 stderr"""

    def test_prefers_loguru(self, monkeypatch):
        import loguru

        seen = []
        monkeypatch.setattr(loguru.logger, "warning", lambda msg, *a, **k: seen.append(msg))
        arb_mod._log_safe("hello-loguru")
        assert seen == ["hello-loguru"]

    def test_falls_back_to_stdlib_when_loguru_fails(self, monkeypatch, caplog):
        import logging

        import loguru

        def boom(*a, **k):
            raise RuntimeError("no loguru sink")

        monkeypatch.setattr(loguru.logger, "warning", boom)
        with caplog.at_level(logging.WARNING, logger="regime_arbiter"):
            arb_mod._log_safe("hello-fallback")
        assert any("hello-fallback" in r.getMessage() for r in caplog.records)


class TestArbitrationSemanticsUnchanged:
    """守卫（非反证）：卫生改动只碰证据面，resolved 判定必须逐字段不变"""

    @pytest.mark.parametrize("sym", SYMBOLS)
    def test_result_identical_with_and_without_suppression(self, tmp_path, sym):
        kw = dict(main_out=_main_out("trend_bullish", confidence=0.3),
                  det_out=_det_out("ranging", confidence=0.9))
        a = _arbiter(conflict_log=str(tmp_path / "on.jsonl"), **kw)
        b = _arbiter(conflict_log=str(tmp_path / "off.jsonl"),
                     repeat_suppress_seconds=0, **kw)
        ra, rb = a.arbitrate(sym), b.arbitrate(sym)
        for key in ("regime", "arbiter_conflict", "arbiter_strategy", "confidence"):
            assert ra[key] == rb[key], key
        # 第二次调用同样不得因为折叠而改变判定
        assert a.arbitrate(sym)["regime"] == ra["regime"]
        assert b.arbitrate(sym)["regime"] == rb["regime"]
