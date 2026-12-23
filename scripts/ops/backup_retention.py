"""有界的备份保留策略。

只处理本文件明确识别的两类**副本**，绝不触碰 ``data/trading.db`` /
``data/orders.db`` 等活动数据库：

* ``backup/<label>_<stamp>/``：``backup_state.py`` 写的完整状态快照。
  只淘汰 manifest 明确标记为校验通过的历史快照；失败/不完整的快照留给人工处置。
* ``backups/trading_<stamp>.db`` / ``order_store_<stamp>.db``：滚动自动备份。
  不匹配此命名格式的 pre-apply / candidate / orders 等人工留痕不在这里删。

三条上界同时生效：份数、总字节数、文件年龄；但永远至少保留最新
``min_keep`` 份，避免磁盘紧张或时钟异常时把最后的回滚点也删光。
函数默认 dry-run，只有显式 ``apply=True`` 才删除。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import time
from pathlib import Path

MIB = 1024 * 1024

# 单数 backup/：完整状态快照。现在一份约 140 MiB；保留最近 3 份、上限 512 MiB。
SNAPSHOT_KEEP_COUNT = 3
SNAPSHOT_MAX_BYTES = 512 * MIB
SNAPSHOT_MAX_AGE_DAYS = 30.0
SNAPSHOT_MIN_KEEP = 1

# 复数 backups/ 与 data/backups/：只匹配自动生成的带秒时间戳的滚动库。
# 命名快照（pre_apply / candidate / orders_*）由原来的年龄清理或人工归档处理。
ROLLING_NAME_RE = re.compile(r"^(?:trading|order_store)_\d{8}_\d{6}\.db$")
ROLLING_KEEP_COUNT = 8
ROLLING_MAX_BYTES = 512 * MIB
ROLLING_MAX_AGE_DAYS = 7.0
ROLLING_MIN_KEEP = 2


def _entry(path: Path, mtime_ns: int, size: int) -> dict:
    return {"name": path.name, "path": path, "mtime_ns": mtime_ns, "bytes": size}


def _plan(entries: list[dict], *, keep_count: int, max_bytes: int,
          max_age_days: float, min_keep: int, now_ns: int) -> dict:
    """entries 按新到旧排序；返回连续保留的最新前缀及淘汰原因。"""
    if not entries:
        return {"kept": [], "prune": [], "kept_bytes": 0, "prune_bytes": 0}
    min_keep = max(1, min(min_keep, len(entries)))
    keep_count = max(min_keep, keep_count)
    kept, prune = [], []
    used = 0
    stop_reason = "keep_count"
    for idx, e in enumerate(entries):
        if idx < min_keep:
            kept.append(e)
            used += e["bytes"]
            continue
        age_days = max(0, now_ns - e["mtime_ns"]) / 1_000_000_000 / 86400
        if idx >= keep_count:
            stop_reason = "keep_count"
        elif age_days > max_age_days:
            stop_reason = "max_age_days"
        elif used + e["bytes"] > max_bytes:
            stop_reason = "max_bytes"
        else:
            kept.append(e)
            used += e["bytes"]
            continue
        prune.extend(entries[idx:])
        break
    for e in prune:
        e["reason"] = stop_reason
    return {
        "kept": kept,
        "prune": prune,
        "kept_bytes": sum(e["bytes"] for e in kept),
        "prune_bytes": sum(e["bytes"] for e in prune),
    }


def _public(e: dict) -> dict:
    out = {k: v for k, v in e.items() if k != "path"}
    return out


def _report(kind: str, root: Path, planned: dict, apply: bool,
            skipped: list[str] | None = None, errors: list[str] | None = None) -> dict:
    return {
        "kind": kind,
        "directory": str(root),
        "applied": bool(apply),
        "kept": [_public(e) for e in planned["kept"]],
        "would_prune": [_public(e) for e in planned["prune"]],
        "pruned": [],
        "kept_bytes": planned["kept_bytes"],
        "pruned_bytes": planned["prune_bytes"] if apply else 0,
        "reclaimable_bytes": planned["prune_bytes"],
        "skipped": skipped or [],
        "errors": errors or [],
    }


def _snapshot_is_verified(d: Path) -> bool:
    """只认可 manifest 通过完整性/行数校验、且副本非空的完整快照。"""
    if d.is_symlink() or not d.is_dir():
        return False
    try:
        manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(manifest, dict) or manifest.get("problems") != []:
        return False
    dbs = manifest.get("db")
    if not isinstance(dbs, dict) or not dbs:
        return False
    for name, info in dbs.items():
        if not isinstance(info, dict) or info.get("integrity") != "ok":
            return False
        try:
            if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
                return False
            file = d / name
            if file.is_symlink() or not file.is_file() or file.stat().st_size <= 0:
                return False
            if info.get("dst_bytes") not in (None, file.stat().st_size):
                return False
        except OSError:
            return False
    return True


def prune_snapshot_dirs(backup_dir: str | os.PathLike, *, keep_count: int = SNAPSHOT_KEEP_COUNT,
                        max_bytes: int = SNAPSHOT_MAX_BYTES,
                        max_age_days: float = SNAPSHOT_MAX_AGE_DAYS,
                        min_keep: int = SNAPSHOT_MIN_KEEP, apply: bool = False,
                        now: float | None = None) -> dict:
    """按份数/总字节/年龄清理 ``backup/<label>_<stamp>/``；默认只报告。"""
    root = Path(backup_dir)
    if not root.is_dir():
        return _report("snapshot_dirs", root, _plan([], keep_count=1, max_bytes=0,
                                                     max_age_days=0, min_keep=1, now_ns=0))
    root_resolved = root.resolve()
    valid, skipped = [], []
    for d in sorted(root.iterdir(), key=lambda p: p.name):
        if d.is_symlink() or not d.is_dir():
            continue
        if _snapshot_is_verified(d):
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file() and not f.is_symlink())
            valid.append(_entry(d, d.stat().st_mtime_ns, size))
        else:
            # 不完整、校验失败、历史格式或用户自建目录一律不自动删除。
            skipped.append(d.name)
    valid.sort(key=lambda e: (e["mtime_ns"], e["name"]), reverse=True)
    planned = _plan(valid, keep_count=keep_count, max_bytes=max_bytes,
                    max_age_days=max_age_days, min_keep=min_keep,
                    now_ns=int((time.time() if now is None else now) * 1_000_000_000))
    errors = []
    removed = []
    if apply:
        for e in planned["prune"]:
            d = e["path"]
            try:
                # 删除前再次核对父目录，绝不向 backup 目录之外递归。
                if d.is_symlink() or d.resolve().parent != root_resolved:
                    raise RuntimeError("refusing path outside backup root")
                shutil.rmtree(d)
                removed.append(e)
            except Exception as exc:  # noqa: BLE001 - 单个失败不掩盖其余报告
                errors.append(f"{d.name}: {exc}")
    report = _report("snapshot_dirs", root, planned, apply, skipped, errors)
    if apply:
        report["pruned"] = [_public(e) for e in removed]
        report["pruned_bytes"] = sum(e["bytes"] for e in removed)
    return report


def prune_rolling_backups(backup_dir: str | os.PathLike, *, keep_count: int = ROLLING_KEEP_COUNT,
                          max_bytes: int = ROLLING_MAX_BYTES,
                          max_age_days: float = ROLLING_MAX_AGE_DAYS,
                          min_keep: int = ROLLING_MIN_KEEP, apply: bool = False,
                          now: float | None = None) -> dict:
    """只清理命名严格的自动滚动库；pre-apply/candidate/orders 等命名快照不在范围内。"""
    root = Path(backup_dir)
    if not root.is_dir():
        return _report("rolling_db_backups", root, _plan([], keep_count=1, max_bytes=0,
                                                          max_age_days=0, min_keep=1, now_ns=0))
    root_resolved = root.resolve()
    entries = []
    for f in root.iterdir():
        if f.is_symlink() or not f.is_file() or not ROLLING_NAME_RE.fullmatch(f.name):
            continue
        st = f.stat()
        entries.append(_entry(f, st.st_mtime_ns, st.st_size))
    entries.sort(key=lambda e: (e["mtime_ns"], e["name"]), reverse=True)
    planned = _plan(entries, keep_count=keep_count, max_bytes=max_bytes,
                    max_age_days=max_age_days, min_keep=min_keep,
                    now_ns=int((time.time() if now is None else now) * 1_000_000_000))
    errors = []
    removed = []
    if apply:
        removed_bytes = 0
        for e in planned["prune"]:
            f = e["path"]
            try:
                if f.is_symlink() or f.resolve().parent != root_resolved:
                    raise RuntimeError("refusing path outside backup root")
                f.unlink()
                removed.append(e)
                removed_bytes += e["bytes"]
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{f.name}: {exc}")
        report = _report("rolling_db_backups", root, planned, apply, errors=errors)
        report["pruned"] = [_public(e) for e in removed]
        report["pruned_bytes"] = removed_bytes
    else:
        report = _report("rolling_db_backups", root, planned, apply)
    return report


def prune_expired_named_backups(backup_dir: str | os.PathLike, *, retain_days: float = 7.0,
                                apply: bool = False, now: float | None = None) -> dict:
    """兼容原主程序的 7 天年龄线：仅直接子文件、仅 trading_/order_store_ 前缀的 .db。"""
    root = Path(backup_dir)
    report = {"kind": "expired_named_backups", "directory": str(root), "applied": bool(apply),
              "would_prune": [], "pruned": [], "pruned_bytes": 0, "errors": []}
    if not root.is_dir():
        return report
    root_resolved = root.resolve()
    now_ts = time.time() if now is None else now
    candidates = []
    for f in root.iterdir():
        if f.is_symlink() or not f.is_file() or not f.name.endswith(".db"):
            continue
        if not f.name.startswith(("trading_", "order_store_")):
            continue
        st = f.stat()
        if (now_ts - st.st_mtime) > retain_days * 86400:
            candidates.append((f, st.st_size))
    report["would_prune"] = [{"name": f.name, "bytes": size} for f, size in sorted(candidates)]
    if apply:
        for f, size in candidates:
            try:
                if f.is_symlink() or f.resolve().parent != root_resolved:
                    raise RuntimeError("refusing path outside backup root")
                f.unlink()
                report["pruned"].append({"name": f.name, "bytes": size})
                report["pruned_bytes"] += size
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(f"{f.name}: {exc}")
    return report


def _maintain_backup_directory(backup_dir: str | os.PathLike, *, logger_obj=None,
                               apply: bool = True, now: float | None = None) -> list[dict]:
    d = Path(backup_dir)
    if not d.is_dir():
        return []
    old = prune_expired_named_backups(d, apply=apply, now=now)
    if logger_obj is not None:
        if apply:
            for e in old["pruned"]:
                logger_obj.debug(f"Removed old backup: {e['name']}")
        if old["errors"]:
            logger_obj.warning(f"Backup age retention {d}: {old['errors']}")
    rolling = prune_rolling_backups(d, apply=apply, now=now)
    if logger_obj is not None:
        if rolling["pruned"]:
            logger_obj.info(
                f"Backup retention {d}: pruned={len(rolling['pruned'])} "
                f"reclaimed={rolling['pruned_bytes']}B kept={len(rolling['kept'])}")
        if rolling["errors"]:
            logger_obj.warning(f"Backup retention {d}: {rolling['errors']}")
    return [old, rolling]


def maintain_backup_directory(backup_dir: str | os.PathLike, *, logger_obj=None,
                              apply: bool = True, now: float | None = None) -> list[dict]:
    """保留策略的 fail-safe 入口：任何异常只报告，不使已经落盘成功的业务备份判失败。"""
    try:
        return _maintain_backup_directory(backup_dir, logger_obj=logger_obj, apply=apply, now=now)
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        if logger_obj is not None:
            logger_obj.warning(f"Backup retention failed in {backup_dir}: {msg}")
        return [{"kind": "maintenance_error", "directory": str(backup_dir), "errors": [msg]}]


def maintain_rolling_backup_stores(base_dir: str | os.PathLike = ".", *, logger_obj=None,
                                   apply: bool = True, now: float | None = None) -> list[dict]:
    """主程序/运维入口：对 backups/ 与 data/backups/ 执行有界保留；异常由调用方兜底。"""
    reports = []
    for parts in (("backups",), ("data", "backups")):
        reports.extend(maintain_backup_directory(
            Path(base_dir).joinpath(*parts), logger_obj=logger_obj, apply=apply, now=now))
    return reports


def _main() -> int:
    ap = argparse.ArgumentParser(description="Dry-run by default; bounded cleanup for quant DB backups only.")
    root = Path(__file__).resolve().parents[2]
    ap.add_argument("--repo", default=str(root))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--kind", choices=["snapshots", "rolling", "all"], default="all")
    a = ap.parse_args()
    repo = Path(a.repo)
    reports = []
    if a.kind in ("snapshots", "all"):
        reports.append(prune_snapshot_dirs(repo / "backup", apply=a.apply))
    if a.kind in ("rolling", "all"):
        reports.extend(maintain_rolling_backup_stores(repo, apply=a.apply))
    print(json.dumps(reports, ensure_ascii=False, indent=1))
    return 1 if any(r.get("errors") for r in reports) else 0


if __name__ == "__main__":
    raise SystemExit(_main())
