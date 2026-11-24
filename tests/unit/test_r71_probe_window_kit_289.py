# -*- coding: utf-8 -*-
"""#289（第 71 轮）：取证工具箱自检——把「我自己的探针曾经怎么读错」写成可执行的判据。

红证口径：本模块是**新增能力**，HEAD 不存在 ⇒ 在 HEAD 上跑本套测试全部以
`ModuleNotFoundError: scripts.ops.probe_window_kit` 失败（能力缺失即红），
而不是靠断言写反来伪造红。取证见 `docs/ops/_r71_289_pre_fix.txt`。

这套测试同时是 #289 六项登记的收口证据：
B2 分母误读 / 按日期而非 boot 分组 / sink 搬家读成消失 / create_time 单位 /
采样窗短于写周期 / 锚点打文本。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from scripts.ops.probe_window_kit import (  # noqa: E402
    age_seconds,
    bucket_by,
    count_where,
    file_evidence,
    group_by_boot,
    parse_ts,
    sample_window_is_adequate,
    sink_attribution,
    window_lines,
)


class TestTimestampParsing:
    """#289-1 前因：探针只认一种时间格式，剩下全被判成「窗外」。"""

    def test_iso_with_t_and_millis(self):
        assert parse_ts("2026-11-24T08:10:55.123456") == datetime(2026, 11, 24, 8, 10, 55, 123456)

    def test_space_separated_is_not_off_window(self):
        assert parse_ts("2026-11-24 08:10:55.123") == datetime(2026, 11, 24, 8, 10, 55, 123000)

    def test_seconds_precision(self):
        assert parse_ts("2026-11-24 08:10:55") == datetime(2026, 11, 24, 8, 10, 55)

    def test_epoch_seconds(self):
        stamp = datetime(2026, 11, 24, 8, 10, 55)
        assert parse_ts(stamp.timestamp()) == stamp

    def test_epoch_milliseconds_normalized(self):
        stamp = datetime(2026, 11, 24, 8, 10, 55)
        assert parse_ts(stamp.timestamp() * 1000) == stamp

    def test_epoch_written_as_string(self):
        stamp = datetime(2026, 11, 24, 8, 10, 55)
        assert parse_ts(str(stamp.timestamp())) == stamp

    def test_tzaware_normalized_to_local_naive(self):
        parsed = parse_ts("2026-11-24T00:10:55+00:00")
        assert parsed is not None and parsed.tzinfo is None
        utc_moment = datetime(2026, 11, 24, 0, 10, 55, tzinfo=timezone.utc)
        assert parsed == utc_moment.astimezone().replace(tzinfo=None)

    @pytest.mark.parametrize("junk", [None, "", "   ", "no-time-here", "08:10:55", "2026-13-45T99:99:99"])
    def test_unparseable_is_none_never_guessed(self, junk):
        assert parse_ts(junk) is None


class TestProcessAgeUnits:
    """#289-5：psutil `create_time` 是秒；当毫秒除 1000 ⇒ 全体「自 1970 年存活」。"""

    def test_seconds_unit_gives_real_age_not_1970(self):
        created = datetime.now() - timedelta(seconds=1962)
        age = age_seconds(created=created)
        assert 1900 < age < 2100

    def test_millisecond_unit_gives_same_age(self):
        created = datetime.now() - timedelta(seconds=300)
        assert abs(age_seconds(created=created.timestamp() * 1000) - 300) < 2

    def test_unreadable_creation_returns_none(self):
        assert age_seconds(created="not-a-time") is None


class TestWindowCensus:
    def test_in_out_untimestamped_buckets_partition_total(self):
        start = datetime(2026, 11, 24, 8, 0, 0)
        end = datetime(2026, 11, 24, 9, 0, 0)
        rows = [
            "2026-11-24 07:59:59",   # 前 boot
            "2026-11-24 08:10:55",   # 窗内
            "2026-11-24 08:59:59.5",  # 窗内
            "2026-11-24 09:00:00",   # 边界右开 ⇒ 窗外
            "[RegimeArbiter] conflict x=1",  # 裸 print，无时间戳
        ]
        census = window_lines(rows, start=start, end=end)
        assert census["total"] == 5
        assert [census["in_count"], census["out_count"], census["untimestamped_count"]] == [2, 2, 1]
        assert census["in_count"] + census["out_count"] + census["untimestamped_count"] == census["total"]

    def test_untimestamped_rows_make_a_zero_hit_conclusion_invalid(self):
        """#289-4 / #245：不能因为「窗内 0 条」宣布问题消失。"""
        census = window_lines(
            ["no ts line a", "no ts line b"],
            start=datetime(2026, 11, 24, 8, 0),
            end=datetime(2026, 11, 24, 9, 0),
        )
        assert census["in_count"] == 0
        assert census["conclusion_valid"] is False
        assert "解不出时间戳" in census["invalid_reason"]

    def test_empty_scan_is_reported_as_candidate_miss_not_clean(self):
        census = window_lines([], start=datetime(2026, 11, 24, 8, 0), end=datetime(2026, 11, 24, 9, 0))
        assert census["total"] == 0 and census["conclusion_valid"] is False
        assert "候选文件为空" in census["invalid_reason"]

    def test_unwindowable_sink_declares_counts_useless(self):
        census = window_lines(["a", "b"], windowable=False)
        assert census["windowable"] is False
        assert census["conclusion_valid"] is False
        assert "不可按窗判读" in census["invalid_reason"]

    def test_clean_window_is_the_only_valid_zero(self):
        census = window_lines(
            ["2026-11-24 08:10:55", "2026-11-24 08:11:55"],
            start=datetime(2026, 11, 24, 8, 0),
            end=datetime(2026, 11, 24, 9, 0),
        )
        assert census["conclusion_valid"] is True
        assert census["invalid_reason"] is None

    def test_dict_rows_with_ts_of(self):
        rows = [{"ts": "2026-11-24T08:11:09"}, {"ts": "2026-11-23T20:50:26"}]
        census = window_lines(
            rows,
            start=datetime(2026, 11, 24, 8, 10),
            end=datetime(2026, 11, 24, 9, 0),
            ts_of=lambda r: r.get("ts"),
        )
        assert census["in_count"] == 1 and census["out_count"] == 1


class TestPredicatesNotText:
    """#289 原始坑（#279/#266）：grep 任务编号数到 13 ⇒ 报成「13 次错误」。"""

    def test_text_anchor_is_rejected(self):
        with pytest.raises(TypeError) as exc:
            count_where([{"error": "boom"}], "第70轮")
        assert "谓词" in str(exc.value)

    def test_predicate_counts_the_real_error(self):
        rows = [{"msg": "RiskBudget refresh loop error"}, {"msg": "第70轮 已激活"}, {"msg": "RiskBudget refresh loop error"}]
        assert count_where(rows, lambda r: "refresh loop error" in r["msg"]) == 2


class TestAbsentKeyIsNotZero:
    """#289-B2：把「读不到」折叠成 0 ⇒ 得出「分母没落盘」的反向结论。"""

    def test_missing_everywhere_reports_unreadable_not_zero(self):
        out = bucket_by([{"a": 1}, {"a": 2}], "arbitrations_total")
        assert out["present"] is False
        assert out["count"] is None
        assert out["values"] == {}

    def test_present_with_zero_is_a_real_value(self):
        out = bucket_by([{"arbitrations_total": 0}, {"arbitrations_total": 1}], "arbitrations_total")
        assert out["present"] is True and out["count"] == 2
        assert out["values"] == {"0": 1, "1": 1}

    def test_partial_schema_reports_missing_rows_separately(self):
        # 本轮 conflicts.jsonl 实测：5 套 schema 混写，缺键行必须单列而不是补 0
        out = bucket_by([{"arbitrations_total": 7}, {"symbol": "ETH"}], "arbitrations_total")
        assert out["present"] is True and out["count"] == 1
        assert out["missing_key_rows"] == 1


class TestBootGrouping:
    """#289-C：11-24 一天跨 01:03 与 08:10 两次装载，按日期分组会混桶。"""

    def test_same_day_two_boots_split(self):
        rows = [
            {"ts": "2026-11-24 00:52:11"},
            {"ts": "2026-11-24 01:03:07"},
            {"ts": "2026-11-24 08:10:55"},
            {"ts": "2026-11-24 08:55:02"},
        ]
        groups = group_by_boot(rows, boot_times=["2026-11-23 20:00:00", "2026-11-24 08:10:55"])
        assert len([k for k in groups if not k.startswith("boot")]) == 0
        sizes = sorted(len(v) for v in groups.values())
        assert sizes == [2, 2]

    def test_pre_first_boot_rows_are_not_dropped(self):
        groups = group_by_boot([{"ts": "2026-11-22 01:00:00"}], boot_times=["2026-11-24 08:10:55"])
        assert sum(len(v) for v in groups.values()) == 1
        assert "boot0@2026-11-24T08:10:55" in groups

    def test_untimestamped_stays_its_own_group(self):
        groups = group_by_boot([{"ts": None}], boot_times=["2026-11-24 08:10:55"])
        assert groups["untimestamped"] == [{"ts": None}]

    def test_no_boot_marks_is_a_hard_error(self):
        with pytest.raises(ValueError):
            group_by_boot([{"ts": "2026-11-24 08:00:00"}], boot_times=[])


class TestSampleWindowAdequacy:
    """#289-6：60 s 采样遇上引擎 300 s 全量覆写 ⇒ #282 第一次读成假干净。"""

    def test_window_shorter_than_write_period_is_inadequate(self):
        out = sample_window_is_adequate(60, 300)
        assert out["adequate"] is False
        assert "不得据此下结论" in out["verdict"]

    def test_window_covering_the_period_is_adequate(self):
        assert sample_window_is_adequate(336, 300)["adequate"] is True

    def test_cycles_multiplier_is_honored(self):
        assert sample_window_is_adequate(500, 300, cycles=2)["adequate"] is False
        assert sample_window_is_adequate(700, 300, cycles=2)["adequate"] is True

    def test_unknown_period_cannot_prove_absence(self):
        out = sample_window_is_adequate(600, None)
        assert out["adequate"] is None
        assert "写周期未知" in out["verdict"]


class TestSinkAttributionAndPaths:
    def test_unknown_identity_is_reported_as_unattributable(self):
        out = sink_attribution("engine", 0, identity=None)
        assert out["attributable"] is False and out["role"] == "unknown"
        assert "#288" in out["note"]

    def test_claimed_identity_is_attributable(self):
        out = sink_attribution("engine", 65972, identity="engine")
        assert out["attributable"] is True and out["pid"] == 65972 and out["note"] is None

    def test_evidence_path_is_absolute_even_for_relative_input(self):
        """#264：证据路径必须绝对——相对路径在跨目录复跑时指向另一个文件。"""
        out = file_evidence(os.path.join(".", "setup.py"))
        assert os.path.isabs(out["path"])

    def test_absent_file_is_not_counted_as_zero_content(self):
        out = file_evidence(os.path.join(".", "definitely-not-here-289.log"))
        assert out["exists"] is False
        assert out["size_bytes"] is None and out["mtime"] is None and out["age_seconds"] is None
        assert out["error"] and "FileNotFoundError" in out["error"]

    def test_existing_file_reports_size_and_age(self, tmp_path):
        target = tmp_path / "evidence.txt"
        target.write_text("x" * 1234, encoding="utf-8")
        out = file_evidence(str(target))
        assert out["exists"] is True
        assert out["size_bytes"] == 1234
        assert out["age_seconds"] is not None and out["age_seconds"] < 60
        assert parse_ts(out["mtime"]) is not None


class TestNothingEscIntoRepoData:
    """测试期间不得把证据写进仓库 data/（#285 同口径）——工具箱只读，本用例自证。"""

    def test_module_performs_no_writes(self, tmp_path):
        data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
        )
        before = sorted(os.listdir(data_dir))
        window_lines(["2026-11-24 08:10:55"], start=datetime(2026, 11, 24, 8, 0), end=datetime(2026, 11, 24, 9, 0))
        file_evidence(str(tmp_path))
        sink_attribution("engine", 1, identity="engine")
        assert sorted(os.listdir(data_dir)) == before
