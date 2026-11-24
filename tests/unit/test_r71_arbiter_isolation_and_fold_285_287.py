"""
第 71 轮 RegimeArbiter 证据面隔离（#285）与按键折叠（#287）反证测试
================================================================================
取证：`docs/ops/_r71_conflicts_writer_attribution.txt`

  #285  实盘 `data/regime_arbiter/conflicts.jsonl` 的 335 MB 历史在 11-24 **01:03:07**
        被改名成 `.1`——该时刻落在 r70 全量回归窗（00:56:12→01:04:20）之内，且首行
        `arbitrations_total=1`（刚构造的实例）。即**测试会话**有权写实盘证据面：默认路径
        直接落在仓库 `data/`，首行即触发 r70 新加的有界轮转，把真实历史搬走。测试行与
        引擎行 schema 完全相同 ⇒ 事后无法归因（#210）。
  #287  #271 承诺「同键每窗一条」，但折叠状态只有**一个槽**（`_last_conflict_key`）。
        11-24 重启实测一个仲裁轮（~10.5 s）同时有 ~4 个键在冲突 ⇒ 槽位互相顶掉，
        每个键每轮都重发：08:11→09:45 仍写出 1,974 行＝0.350 行/秒＝33,937 行/日。

修复取向：只动「写到哪里」与「折叠按什么键」，不动仲裁分支与仲裁结果（最后两组用例
即该不变量的守卫）。所有 #285/#287 用例在改前必须为红；改前的红跑**只跑纯路径断言与
内存态断言**（见 `docs/ops/_r71_285_287_pre_fix.txt` 的 `-k` 选择），因为 HEAD 的失败
形态本身就是往实盘账本追加字节——用红证复现缺陷不等于再次制造缺陷。
"""
import json
import os

import pytest

import services.regime_arbiter as arb_mod
from services.regime_arbiter import RegimeArbiter
from tests.unit.test_regime_arbiter import _arbiter, _det_out, _main_out
from tests.unit.test_regime_arbiter_evidence_r70 import SYMBOLS, _conflict_arbiter, _rows

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIVE_DATA_DIR = os.path.normpath(os.path.join(REPO_ROOT, "data"))

# 改前的红必须是「行为不对」，不是「属性不存在」——名字与上限都取模块值，取不到用契约常量兜。
_TEST_SESSION_ENV = getattr(arb_mod, "_TEST_SESSION_ENV", "OKQUANT_TEST_SESSION")
_CONFLICT_DIR_ENV = getattr(arb_mod, "_CONFLICT_DIR_ENV", "OKQUANT_REGIME_CONFLICT_DIR")
_FOLD_KEYS_MAX = getattr(arb_mod, "_FOLD_KEYS_MAX", 256)


class _FakeClock:
    """替掉 `time.monotonic`（本模块唯一时间源，line 447）——折叠窗必须可确定性推进。"""

    def __init__(self, start: float = 1000.0):
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


def _frozen_clock(monkeypatch, start: float = 1000.0) -> _FakeClock:
    clock = _FakeClock(start)
    monkeypatch.setattr(arb_mod, "time", clock)
    return clock


def _inside_live_ledger(path) -> bool:
    """本文件自带判据，不调 `arb_mod._resolves_into`——否则改前的红会变成 AttributeError，
    读起来像「测试写错了」而不是「机制不存在」。"""
    norm = os.path.normpath(os.path.abspath(str(path))).lower()
    parent = os.path.normpath(os.path.abspath(LIVE_DATA_DIR)).lower()
    return norm == parent or norm.startswith(parent + os.sep)


class TestTestSessionCannotTouchLiveEvidence:
    """#285：测试会话一律不得把冲突证据写进仓库 `data/`——默认逃逸、显式则 fail-loud"""

    def test_conftest_attestation_is_actually_in_force(self):
        """本文件的隔离判据建立在两个环境变量成对出现之上；缺一个则整批用例失去意义。

        不自证这一条，后面所有「绿」都可能只是 conftest 没生效时的空转。
        """
        assert os.environ.get(_TEST_SESSION_ENV) == "1", (
            "conftest 未声明测试会话 ⇒ #285 门禁不会触发，本文件判据无效"
        )
        assert str(os.environ.get(_CONFLICT_DIR_ENV) or "").strip(), (
            "conftest 未注入隔离冲突目录 ⇒ #285 默认路径无处可去"
        )

    def test_default_path_does_not_resolve_into_repo_data(self):
        """零配置时默认路径必须落在测试隔离目录，而不是实盘账本"""
        path = RegimeArbiter._resolve_conflict_log({})
        assert os.path.isabs(path)
        assert not _inside_live_ledger(path), f"#285 默认路径仍指向实盘账本: {path}"

    def test_data_dir_pointing_at_repo_data_fails_loud(self):
        """显式把 data_dir 指回仓库 data/ ⇒ 抛错而不是静默改道（#209 同一课）"""
        with pytest.raises(RuntimeError, match="#285"):
            RegimeArbiter._resolve_conflict_log({"data_dir": LIVE_DATA_DIR})

    def test_absolute_conflict_log_pointing_at_repo_data_fails_loud(self):
        """绝对量 conflict_log 指到实盘账本同样拦——运营者口径下绝对路径优先，测试会话例外"""
        with pytest.raises(RuntimeError, match="#285"):
            RegimeArbiter._resolve_conflict_log({
                "conflict_log": os.path.join(LIVE_DATA_DIR, "regime_arbiter", "conflicts.jsonl")
            })

    def test_tmp_data_dir_is_still_honored(self):
        """正例对照：指到 tmp 的注入不得被门禁误伤"""
        path = RegimeArbiter._resolve_conflict_log({"data_dir": os.path.join(
            os.environ[_CONFLICT_DIR_ENV], "case")})
        assert os.path.isabs(path) and not _inside_live_ledger(path)

    def test_gate_is_inert_without_the_test_session_attestation(self, monkeypatch):
        """实盘形态必须原样保留：没有 `OKQUANT_TEST_SESSION=1` 时照旧落仓库 data/、不抛错"""
        monkeypatch.delenv(_TEST_SESSION_ENV, raising=False)
        path = RegimeArbiter._resolve_conflict_log({})
        assert _inside_live_ledger(path), (
            "引擎进程读不到实盘账本路径＝#269 的权威路径承诺被测试门禁改坏"
        )

    def test_stray_dir_env_alone_cannot_relocate_live_evidence(self, monkeypatch, tmp_path):
        """#208 的教训：运营者 shell 里只残留一个目录变量，不得把实盘证据面搬出仓库"""
        monkeypatch.delenv(_TEST_SESSION_ENV, raising=False)
        monkeypatch.setenv(_CONFLICT_DIR_ENV, str(tmp_path))
        assert _inside_live_ledger(RegimeArbiter._resolve_conflict_log({}))

    def test_arbitration_writes_never_target_repo_data(self, monkeypatch):
        """整条写链（含轮转入口）只能指向隔离目录——逐次落盘目标全量核对，不看抽样。

        不真开文件：把 `_write_conflict_log` 换成记录器，HEAD 会把实盘路径记进来（红），
        而红跑本身绝不向实盘账本追加一个字节。
        """
        _frozen_clock(monkeypatch)
        seen = []

        def _record(self, entry):
            seen.append(self._conflict_log)

        monkeypatch.setattr(RegimeArbiter, "_write_conflict_log", _record)
        arb = _arbiter(
            main_out=_main_out("trend_bullish", confidence=0.3),
            det_out=_det_out("ranging", confidence=0.9),
        )
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        assert seen, "一次冲突都没产生 ⇒ 本用例判据空洞"
        assert all(not _inside_live_ledger(p) for p in seen), f"#285 写目标命中实盘账本: {seen}"


class TestPerKeyFoldWindow:
    """#287：折叠必须按 key 各记各的窗口，而不是全实例共用一个槽"""

    def test_round_robin_multi_key_writes_one_row_per_key(self, tmp_path, monkeypatch):
        """4 个键轮询 3 轮 ⇒ 每键每窗一条＝4 行。单槽时代轮询互相顶掉＝12 行。"""
        clock = _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        keys = SYMBOLS + ["ADA-USDT-SWAP"]
        for _ in range(3):
            for sym in keys:
                arb.arbitrate(sym)
                clock.advance(1.0)
        rows = _rows(log_path)
        assert len(rows) == len(keys), (
            f"#287 轮询下每键每窗应 {len(keys)} 行，实得 {len(rows)} 行"
            f"（单槽折叠被互相顶掉＝承诺未兑现）"
        )
        assert arb.get_conflict_stats()["conflicts_total"] == 12  # 分子一个不少

    def test_interleaved_pair_folds_each_key_independently(self, tmp_path, monkeypatch):
        """A B A ⇒ 2 行：第二次 A 落在 A 自己的窗里，不因中间插入 B 而重发"""
        _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        for sym in (SYMBOLS[0], SYMBOLS[1], SYMBOLS[0]):
            arb.arbitrate(sym)
        assert [r["symbol"] for r in _rows(log_path)] == SYMBOLS[:2]
        assert arb.get_conflict_stats()["suppressed_repeats"] == 1

    def test_same_key_repeat_still_folds_to_one_row(self, tmp_path, monkeypatch):
        """正例对照：同键折叠本来就是对的，改按键不得把它放宽成逐条落盘"""
        _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        for _ in range(5):
            arb.arbitrate(SYMBOLS[0])
        assert len(_rows(log_path)) == 1
        assert arb.get_conflict_stats()["suppressed_repeats"] == 4

    def test_each_key_gets_its_own_expiry(self, tmp_path, monkeypatch):
        """窗口到期必须**每键**都能重发（防止按键折叠退化成永久静音）"""
        clock = _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path), repeat_suppress_seconds=60.0)
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        clock.advance(61.0)
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        assert len(_rows(log_path)) == 2 * len(SYMBOLS)

    def test_partial_expiry_only_mutes_the_still_fresh_key(self, tmp_path, monkeypatch):
        """A 满窗必重发、B 未满窗必不重发——按键窗口的两条边界"""
        clock = _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path), repeat_suppress_seconds=60.0)
        arb.arbitrate(SYMBOLS[0])
        clock.advance(30.0)
        arb.arbitrate(SYMBOLS[1])
        clock.advance(31.0)          # A 满 61 s，B 只有 31 s
        arb.arbitrate(SYMBOLS[0])
        arb.arbitrate(SYMBOLS[1])
        rows = _rows(log_path)
        assert [r["symbol"] for r in rows] == [SYMBOLS[0], SYMBOLS[1], SYMBOLS[0]]

    def test_fold_table_size_is_visible_in_row_and_stats(self, tmp_path, monkeypatch):
        """折叠表规模必须能从磁盘读出——否则「每键每窗一条」只能靠行数反推"""
        _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        assert isinstance(getattr(arb, "_fold_window", None), dict), (
            "#287 缺按键折叠表 ⇒ 单槽 _last_conflict_key 下并发键互相顶掉"
        )
        for sym in SYMBOLS:
            arb.arbitrate(sym)
        rows = _rows(log_path)
        assert [r["fold_keys"] for r in rows] == [1, 2, 3]
        assert arb.get_conflict_stats()["fold_keys"] == 3

    def test_fold_table_is_bounded(self, tmp_path, monkeypatch):
        """键空间无界 ⇒ 折叠表自己变成第二个无界账本（#269 同一课）"""
        _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _conflict_arbiter(str(log_path))
        assert isinstance(getattr(arb, "_fold_window", None), dict), "#287 缺按键折叠表"
        total = _FOLD_KEYS_MAX + 40
        for idx in range(total):
            arb.arbitrate(f"FAKE-{idx}-USDT-SWAP")
        assert len(arb._fold_window) <= _FOLD_KEYS_MAX
        assert arb.get_conflict_stats()["conflicts_total"] == total


class TestArbitrationSemanticsUnchanged:
    """不变量守卫：隔离与折叠只改证据面，不得动仲裁结果"""

    @pytest.mark.parametrize("sym", SYMBOLS)
    def test_result_identical_with_and_without_fold(self, tmp_path, monkeypatch, sym):
        _frozen_clock(monkeypatch)
        folded = _conflict_arbiter(str(tmp_path / "a.jsonl"), repeat_suppress_seconds=60.0)
        open_ = _conflict_arbiter(str(tmp_path / "b.jsonl"), repeat_suppress_seconds=0)
        assert folded.arbitrate(sym) == open_.arbitrate(sym)

    def test_non_conflict_path_writes_no_row_but_counts_the_denominator(self, tmp_path, monkeypatch):
        """#270 的分母语义不得被 #287 改动影响"""
        _frozen_clock(monkeypatch)
        log_path = tmp_path / "conflicts.jsonl"
        arb = _arbiter(
            main_out=_main_out("trend_bullish", confidence=0.9),
            det_out=_det_out("trending_up", confidence=0.9),
            conflict_log=str(log_path),
        )
        for _ in range(3):
            arb.arbitrate(SYMBOLS[0])
        assert _rows(log_path) == []
        assert arb.get_conflict_stats()["arbitrations_total"] == 3
