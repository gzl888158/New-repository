# -*- coding: utf-8 -*-
"""r90 签字件（#403-①：时钟刷新失败时**有界沿用**上次好 skew，而不是把它冲掉）。

实盘事实（11-26 13:19–13:28，运行码 `7d07e3e`）：本机比 OKX 快 ~12.3 s，`refresh_measured_skew`
的周期探测经代理连续失败，`record_exchange_skew(None, error=...)` 把盘上那份**好读数整体覆盖**
（`skew_ms=None`），于是 `_offset_decision` 只能给 `basis=measurement_failed`⇒不补偿⇒新鲜度尺退回
裸本机钟，把真实年龄 0.5 s 的 ticker 一律量成 12 s ⇒ **9 分钟内 34 条行情被丢弃＝实盘失明**。
同一天 13:56:07 那条 `basis=applied age=18.5s` 证明尺子本身工作正常，坏的只是「失败即失忆」。

运营者签字口径（逐条钉住）：
1. 失败时**保留**上次好 skew，`basis=stale_offset_applied` 且 `applied=True`；
2. 沿用**有界**：连续失败 ≤ `FAILURE_REUSE_CYCLES`（签字为 3 个刷新周期），超界即回到不补偿；
3. 沿用不得绕过既有护栏：上次好读数超龄（`TRADING_MAX_AGE_S`）或量级离谱（`COMPENSATION_CAP_S`）⇒ 一律不沿用；
4. **绝不无中生有**：从来没有过好读数 ⇒ 与今天逐字节一致（fail-closed，挡住而不是放过）；
5. 失败事实必须仍然可见（`state=STATE_FAILED` ＋ `error` 原样），沿用不得把失败洗成成功；
6. 每一次沿用都要留一条可 grep 的告警（限流，别在热路径上刷日志）。

**本文件不含任何阈值放宽**：`price_freshness_max_age_sec`／`ticker_max_server_age_seconds`／
`TRADING_MAX_AGE_S`／`COMPENSATION_CAP_S` 一个字节都不动——补的是「量错的尺子」，不是门槛。
"""
import os
import time

from utils import clock_skew
from utils.clock_skew import (COMPENSATION_CAP_S, TRADING_MAX_AGE_S,
                              exchange_aligned_now, exchange_aligned_status,
                              read_status, record_exchange_skew,
                              refresh_measured_skew, reset_offset_memo,
                              ticker_freshness)


def _good(path, skew_ms, *, ago_s=0.0, source="test_r90"):
    """写一份「测量成功」的读数，并把 `recorded_at_epoch` 往前挪 ago_s（模拟超龄）。"""
    ok = record_exchange_skew(skew_ms, rtt_ms=900, source=source, path=path)
    assert ok is True
    if ago_s > 0:
        import json

        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["recorded_at_epoch"] = time.time() - ago_s
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    return path


def _fail(path, err="ConnectTimeout: proxy down"):
    return record_exchange_skew(None, source="test_r90", path=path, error=err)


class TestVocabulary:
    def test_new_basis_is_in_closed_vocabulary(self):
        """词表封闭是 #362 立的纪律：新结论必须先进 `COMPENSATION_BASES`，否则消费点无从分桶。"""
        assert "stale_offset_applied" in clock_skew.COMPENSATION_BASES

    def test_reuse_bound_constant_is_public(self):
        """N 必须是模块级具名常量（可审计、可门禁），不得埋在 if 里。"""
        assert clock_skew.FAILURE_REUSE_CYCLES == 3

    def test_source_gate_no_silence_path(self):
        """告警必须真的挂在沿用那一支上（grep 级门禁，防「加了 basis 忘了出声」）。"""
        src = open(clock_skew.__file__, encoding="utf-8").read()
        assert "[CLOCK_SKEW_STALE_REUSE]" in src


class TestBoundedReuse:
    def test_failed_refresh_reuses_last_good_offset(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        _fail(p)
        reset_offset_memo()
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is True
        assert out["basis"] == "stale_offset_applied"
        assert out["offset_s"] == 12.340
        assert out["skew_ms"] == 12340

    def test_reuse_survives_up_to_three_failures(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        for i in range(clock_skew.FAILURE_REUSE_CYCLES):
            _fail(p)
            out = exchange_aligned_status(path=p, now=time.time())
            assert out["applied"] is True, f"第 {i + 1} 次失败就不沿用了：{out}"

    def test_fourth_consecutive_failure_stops_reuse(self, tmp_path):
        """有界＝第 N+1 次必须重新变成「不补偿」：签字要的是「短期扛一下」，不是永久失忆替代。"""
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        for _ in range(clock_skew.FAILURE_REUSE_CYCLES + 1):
            _fail(p)
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is False
        assert out["basis"] == "measurement_failed"

    def test_success_clears_the_failure_streak(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        _fail(p)
        _good(os.path.join(str(tmp_path), "s.json"), 12340)
        for _ in range(clock_skew.FAILURE_REUSE_CYCLES):
            _fail(p)
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is True, f"成功之后计数没归零：{out}"

    def test_alternating_success_failure_never_exceeds_one(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        for _ in range(6):
            _fail(p)
            assert exchange_aligned_status(path=p, now=time.time())["applied"] is True
            _good(os.path.join(str(tmp_path), "s.json"), 12340)


class TestReuseDoesNotBypassExistingGates:
    def test_stale_last_good_is_not_reused(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340,
                  ago_s=TRADING_MAX_AGE_S + 120)
        _fail(p)
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is False
        assert out["basis"] in ("stale_reading", "measurement_failed")

    def test_absurd_last_good_is_not_reused(self, tmp_path):
        """量级护栏（#362）在沿用路径上同样成立：可疑数字宁可挡住。"""
        p = _good(os.path.join(str(tmp_path), "s.json"), int((COMPENSATION_CAP_S + 5) * 1000))
        _fail(p)
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is False
        assert out["basis"] == "cap_exceeded"

    def test_no_prior_good_reading_stays_fail_closed(self, tmp_path):
        """从没测成功过＝与改动前逐字节一致，绝不拿 0 或猜值去补偿。"""
        p = os.path.join(str(tmp_path), "s.json")
        _fail(p)
        out = exchange_aligned_status(path=p, now=time.time())
        assert out["applied"] is False
        assert out["basis"] == "measurement_failed"
        assert out["skew_ms"] is None
        assert out["offset_s"] == 0.0

    def test_path_unavailable_is_untouched(self):
        """测试会话里没有默认 data 路径（#338）⇒ 这条 basis 优先级高于沿用。"""
        aligned, basis = exchange_aligned_now(path=os.path.join(os.sep, "nonexistent-dir-403", "x.json"))
        assert basis != "stale_offset_applied"
        assert aligned > 1_700_000_000          # 不补偿＝原样返回本机 now，不塌成 0


class TestFailureStaysVisible:
    def test_read_status_still_reports_the_failure(self, tmp_path):
        """沿用只发生在「结论」层；`read_status` 必须继续如实报失败，否则运维看不出探测坏了。"""
        from utils import status_file as sf

        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        _fail(p)
        st = read_status(path=p, now=time.time())
        assert st["state"] == sf.STATE_FAILED
        assert st["skew_ms"] is None
        assert "ConnectTimeout" in str(st.get("error") or "")
        assert st.get("last_good_skew_ms") == 12340

    def test_success_record_keeps_last_good_in_sync(self, tmp_path):
        p = _good(os.path.join(str(tmp_path), "s.json"), 9000)
        st = read_status(path=p, now=time.time())
        assert st.get("last_good_skew_ms") == 9000


class TestLiveSymptom:
    def test_real_fresh_ticker_survives_a_failed_refresh(self, tmp_path):
        """13:19–13:28 的那 34 条丢弃，改后必须一条都不发生：真实年龄 0.8 s 的行情仍然新鲜。"""
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        _fail(p)
        ts_ms = int((time.time() - 12.340 - 0.8) * 1000)
        out = ticker_freshness(ts_ms, max_age_s=10.0, path=p, now=time.time())
        assert out["basis"] == "stale_offset_applied"
        assert out["applied"] is True
        assert out["fresh"] is True
        assert out["age_s"] < 1.5

    def test_real_stale_ticker_is_still_rejected_during_reuse(self, tmp_path):
        """沿用不是放行键：真过期 25 s 的行情照旧挡住。"""
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        _fail(p)
        ts_ms = int((time.time() - 12.340 - 25.0) * 1000)
        out = ticker_freshness(ts_ms, max_age_s=10.0, path=p, now=time.time())
        assert out["fresh"] is False
        assert out["age_s"] > 24.0

    def test_refresh_result_reports_the_reuse_basis(self, tmp_path):
        """周期刷新自己的返回值也要带上新 basis（引擎日志/指纹里看得见「在沿用」）。"""
        p = _good(os.path.join(str(tmp_path), "s.json"), 12340)
        out = refresh_measured_skew(proxy="http://127.0.0.1:1", source="test_r90",
                                    path=p, timeout=0.2)
        assert out["ok"] is False
        assert out["basis"] == "stale_offset_applied"
        assert out["offset_s"] == 12.340
