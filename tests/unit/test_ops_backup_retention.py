"""存储治理：自动备份保留只删明确识别且校验通过的副本，默认 dry-run。"""
import importlib.util
import json
import os
import sqlite3
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


br = _load("backup_retention", "backup_retention.py")
bs = _load("backup_state_retention_test", "backup_state.py")


def _snap(root, name, when, size=20, *, problems=None, manifest=True, integrity="ok"):
    d = root / name
    d.mkdir(parents=True)
    (d / "trading.db").write_bytes(b"x" * size)
    if manifest:
        (d / "manifest.json").write_text(json.dumps({
            "problems": problems or [],
            "db": {"trading.db": {"integrity": integrity, "dst_bytes": size}},
        }), encoding="utf-8")
    os.utime(d, ns=(int(when * 1e9), int(when * 1e9)))
    return d


def _dir_bytes(d):
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def test_snapshot_count_dry_run_then_apply(tmp_path):
    root = tmp_path / "backup"
    root.mkdir()
    now = 2_000_000_000.0
    for i in range(1, 6):
        _snap(root, f"s{i}", now - 100 * i)
    kw = dict(keep_count=2, max_bytes=10**9, max_age_days=100, now=now)
    r = br.prune_snapshot_dirs(root, **kw)
    assert r["applied"] is False and r["pruned"] == [] and r["pruned_bytes"] == 0
    assert [e["name"] for e in r["kept"]] == ["s1", "s2"]
    assert [e["name"] for e in r["would_prune"]] == ["s3", "s4", "s5"]
    assert all((root / f"s{i}").exists() for i in range(1, 6))

    r = br.prune_snapshot_dirs(root, apply=True, **kw)
    assert [e["name"] for e in r["pruned"]] == ["s3", "s4", "s5"]
    assert r["pruned_bytes"] == sum(e["bytes"] for e in r["would_prune"])
    assert sorted(p.name for p in root.iterdir()) == ["s1", "s2"]


def test_snapshot_bytes_cap_keeps_newest_prefix_only(tmp_path):
    root = tmp_path / "backup"
    root.mkdir()
    now = 2_000_000_000.0
    dirs = [ _snap(root, f"s{i}", now - 100 * i, 100) for i in range(1, 4) ]
    sizes = [_dir_bytes(d) for d in dirs]
    # s1 + s2 超一字节：只保留最新一份，不跳过 s2 去保留更旧的 s3。
    budget = sizes[0] + sizes[1] - 1
    r = br.prune_snapshot_dirs(root, keep_count=10, max_bytes=budget,
                               max_age_days=100, apply=False, now=now)
    assert [e["name"] for e in r["kept"]] == ["s1"]
    assert [e["name"] for e in r["would_prune"]] == ["s2", "s3"]
    assert all(e["reason"] == "max_bytes" for e in r["would_prune"])


def test_snapshot_age_min_keep_and_invalid_evidence_untouched(tmp_path):
    root = tmp_path / "backup"
    root.mkdir()
    now = 2_000_000_000.0
    _snap(root, "old1", now - 100 * 86400)
    _snap(root, "old2", now - 90 * 86400)
    _snap(root, "bad_integrity", now - 500 * 86400, integrity="corrupt")
    _snap(root, "bad_manifest", now - 600 * 86400, problems=["counts differ"])
    _snap(root, "missing_manifest", now - 700 * 86400, manifest=False)
    (root / "notes").mkdir()  # 用户目录不属于快照，绝不能碰
    r = br.prune_snapshot_dirs(root, keep_count=1, max_bytes=10**9,
                               max_age_days=30, min_keep=1, now=now, apply=True)
    assert [e["name"] for e in r["kept"]] == ["old2"]  # min_keep 胜过年龄线
    assert [e["name"] for e in r["pruned"]] == ["old1"]
    assert set(r["skipped"]) == {"bad_integrity", "bad_manifest", "missing_manifest", "notes"}
    assert not (root / "old1").exists()
    for name in ("old2", "bad_integrity", "bad_manifest", "missing_manifest", "notes"):
        assert (root / name).exists()


def test_rolling_only_matches_strict_auto_names(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    now = 2_000_000_000.0
    auto = []
    for i in range(1, 5):
        f = root / f"trading_2026122{i}_010101.db"
        f.write_bytes(b"x" * (100 + i))
        os.utime(f, ns=(int((now - 100 * i) * 1e9),) * 2)
        auto.append(f)
    named = [
        "trading_pre_r230_apply_20261223_175912.db",
        "orders_pre_r230_apply_20261223_175912.db",
        "trading_r226_more_candidate_20261223.db",
        "order_store_20261223_180006.db.bak",
        "unrelated.db",
    ]
    for name in named:
        (root / name).write_bytes(b"keep")
    kw = dict(keep_count=2, max_bytes=10**9, max_age_days=30, now=now)
    dry = br.prune_rolling_backups(root, **kw)
    assert [e["name"] for e in dry["kept"]] == [auto[0].name, auto[1].name]
    assert dry["pruned"] == [] and len(dry["would_prune"]) == 2
    assert all(auto[i].exists() for i in range(4))

    r = br.prune_rolling_backups(root, apply=True, **kw)
    assert sorted(e["name"] for e in r["pruned"]) == sorted([auto[2].name, auto[3].name])
    assert auto[0].exists() and auto[1].exists() and not auto[2].exists() and not auto[3].exists()
    assert all((root / n).exists() for n in named)


def test_age_rule_keeps_original_scope_and_nested_snapshots(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    now = 2_000_000_000.0
    old_auto = root / "trading_20261201_010101.db"
    old_named = root / "trading_pre_r230_apply_20261201_010101.db"
    recent = root / "trading_20261222_010101.db"
    nested = root / "snapshot" / "old.db"
    nested.parent.mkdir()
    for f in (old_auto, old_named, recent, nested):
        f.write_bytes(b"x")
    for f in (old_auto, old_named, nested):
        os.utime(f, ns=(int((now - 10 * 86400) * 1e9),) * 2)
    os.utime(recent, ns=(int((now - 86400) * 1e9),) * 2)
    dry = br.prune_expired_named_backups(root, retain_days=7, now=now)
    assert [e["name"] for e in dry["would_prune"]] == [old_auto.name, old_named.name]
    assert dry["pruned"] == [] and old_auto.exists()
    r = br.prune_expired_named_backups(root, retain_days=7, now=now, apply=True)
    assert sorted(e["name"] for e in r["pruned"]) == sorted([old_auto.name, old_named.name])
    assert recent.exists() and nested.exists()


def test_backup_state_auto_prunes_only_after_new_verified_default_snapshot(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    con = sqlite3.connect(str(data / "trading.db"))
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    backup = tmp_path / "backup"
    backup.mkdir()
    now = time.time()
    for i in range(1, 5):
        _snap(backup, f"old{i}", now - 1000 * i)
    monkeypatch.setattr(bs, "ROOT", tmp_path)
    monkeypatch.setattr(bs, "DATA", data)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ("trading.db",))
    assert bs.run("unit_retention", only_db=True) == 0
    remain = sorted(p.name for p in backup.iterdir())
    assert len(remain) == 3
    assert "old3" not in remain and "old4" not in remain
    assert "old1" in remain and "old2" in remain
    assert any(n.startswith("unit_retention_") for n in remain)


def test_order_store_backup_enforces_rolling_cap_and_spares_named_copies(tmp_path):
    from execution.order_persistence import OrderStore

    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        now = time.time()
        for i in range(12):
            f = backup_dir / f"order_store_20261201_0000{i:02d}.db"
            f.write_bytes(b"x" * (100 + i))
            os.utime(f, ns=(int((now - 1000 * i) * 1e9),) * 2)
        manual = backup_dir / "orders_pre_r230_apply_20261223_175912.db"
        manual.write_bytes(b"manual rollback evidence")
        made = store.backup(str(backup_dir))
        assert made and (backup_dir / Path(made).name).is_file()
        remaining = sorted(f.name for f in backup_dir.glob("order_store_*.db"))
        assert len(remaining) == br.ROLLING_KEEP_COUNT
        assert Path(made).name in remaining
        assert manual.exists()
    finally:
        store.close()
