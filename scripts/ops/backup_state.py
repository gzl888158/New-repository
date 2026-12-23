"""一致性状态快照：重启/停栈/P0-P1 处置前的可回滚留痕，并自校验备份是否真能恢复。

不用 shutil.copy 复制 .db：SQLite 为 WAL 模式时，未 checkpoint 的帧只存在于 -wal 里，
整份复制主库文件会静默丢掉最近若干小时的写入（2026-11-15 的 backup/pre_stop_20261115/orders.db
就是这样少了 76 行）。这里走 sqlite3 的在线备份接口，并在落盘后逐表比对行数 + integrity_check，
校验不过直接非零退出，绝不留下一个"看起来备份好了"的目录。

用法：
    python scripts/ops/backup_state.py --label pre_stop
    python scripts/ops/backup_state.py --label pre_restart --only-db
    python scripts/ops/backup_state.py --dest backup/check_tmp --dry-run
退出码：0 备份且校验通过 / 1 校验失败 / 2 源不可用。
"""
import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
DEFAULT_DBS = ("trading.db", "orders.db")
MAX_JSON_BYTES = 8 * 1024 * 1024   # 超过此大小的 append 型文件不进快照（轮转代/大流式日志）


def _table_counts(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
    finally:
        con.close()


def _integrity(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()


def _backup_db(src, dst):
    """在线备份：读侧穿透 WAL，写侧产出自洽的单文件库。"""
    src_con = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    dst_con = sqlite3.connect(dst)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def _verify_json(path):
    """整份解析失败时退回逐行（#65 起 .history.json 是 JSONL）；返回 (形态, 坏行数)。"""
    text = path.read_text(encoding="utf-8")
    try:
        json.loads(text)
        return ("json", 0)
    except ValueError:
        pass
    bad = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            json.loads(line)
        except ValueError:
            bad += 1
    return ("jsonl", bad)


def run(label, dest=None, only_db=False, dry_run=False):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = Path(dest) if dest else ROOT / "backup" / f"{label}_{stamp}"
    problems, manifest = [], {"label": label, "created": stamp, "db": {}, "json": {}}
    if dry_run:
        print(json.dumps({"dry_run": True, "dest": str(out),
                          "db": [str(DATA / n) for n in DEFAULT_DBS if (DATA / n).exists()]},
                         ensure_ascii=False, indent=1))
        return 0
    out.mkdir(parents=True, exist_ok=True)

    for name in DEFAULT_DBS:
        src = DATA / name
        if not src.exists():
            problems.append(f"missing source {name}")
            continue
        dst = out / name
        before = _table_counts(src)
        _backup_db(src, dst)
        after = _table_counts(dst)
        integ = _integrity(dst)
        entry = {"src_bytes": src.stat().st_size, "dst_bytes": dst.stat().st_size,
                 "tables_src": before, "tables_dst": after, "integrity": integ}
        manifest["db"][name] = entry
        if integ != "ok":
            problems.append(f"{name} integrity_check={integ}")
        if before != after:
            problems.append(f"{name} row counts differ src={before} dst={after}")

    if not only_db:
        for src in sorted(DATA.glob("*.json")):
            if src.stat().st_size > MAX_JSON_BYTES:
                manifest["json"][src.name] = {"skipped_large": src.stat().st_size}
                continue
            dst = out / src.name
            shutil.copy2(src, dst)
            kind, bad = _verify_json(dst)
            manifest["json"][src.name] = {"bytes": dst.stat().st_size, "form": kind}
            if bad:
                problems.append(f"{src.name} unparseable({kind}): {bad}")

    manifest["problems"] = problems
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    for name, e in manifest["db"].items():
        print(f"{name}: src={e['src_bytes']}B dst={e['dst_bytes']}B integrity={e['integrity']} "
              f"tables={e['tables_dst']}")
    print(f"json files={len(manifest['json'])} -> {out}")
    if problems:
        print("VERIFY FAILED: " + " | ".join(problems))
        return 1
    # 只有刚生成并校验通过的默认位置快照才触发保留策略；显式 --dest 的
    # 临时/测试备份不触碰其兄弟目录。清理异常只告警，不改写已校验备份的结果。
    if dest is None:
        try:
            try:
                from scripts.ops.backup_retention import maintain_rolling_backup_stores, prune_snapshot_dirs
            except ModuleNotFoundError:
                from backup_retention import maintain_rolling_backup_stores, prune_snapshot_dirs
            retention = prune_snapshot_dirs(out.parent, apply=True)
            if retention["pruned"]:
                print(f"RETENTION kept={len(retention['kept'])} pruned={len(retention['pruned'])} "
                      f"reclaimed={retention['pruned_bytes']}B")
            if retention["errors"]:
                print("RETENTION WARNING: " + " | ".join(retention["errors"]))
            for report in maintain_rolling_backup_stores(ROOT, apply=True):
                if report.get("pruned") and report["kind"] == "rolling_db_backups":
                    print(f"RETENTION {report['directory']}: pruned={len(report['pruned'])} "
                          f"reclaimed={report['pruned_bytes']}B kept={len(report['kept'])}")
                if report.get("errors"):
                    print(f"RETENTION WARNING {report['directory']}: {report['errors']}")
        except Exception as exc:  # noqa: BLE001 - 保留策略不能使已成功的备份变成失败
            print(f"RETENTION WARNING: {type(exc).__name__}: {exc}")
    print("VERIFY OK")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="manual")
    ap.add_argument("--dest")
    ap.add_argument("--only-db", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    return run(a.label, a.dest, a.only_db, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
