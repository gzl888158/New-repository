"""config.yaml 与版本目录的**只读**状态出口（第 75 轮 B1 第三条款，#308）。

为什么需要它：r73 的普查结论是「今天没有 W1–W5 写过 config」，那是一次**带日期的读数**，
过期之后无人能复查。`config.yaml` 的 mtime 与 `config_versions/` 的最新备份时间就是
「这套写主今天到底动过没有」的磁盘证据，之前只能靠人手 `ls`。

契约（与 #272 同形）：读不到也照样返回结构化结论，把「读不到」放进 `gaps` 而不是
折叠成「没写过」——`state` 有四态 `ok` / `missing` / `empty_versions` / `stat_error`，
把「读不到」塌成一个判定是 #263/#265 那类病。

本模块**只读**：不调用任何写函数，不创建目录，不改变任何 mtime（由常驻门禁实测证明）。
"""

import os
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

__all__ = ["config_file_status"]

_VERSION_SUFFIX = ".yaml"
_VERSION_PREFIX = "config_"


def _age_s(mtime: float, now: float) -> float:
    """陈旧度按挂钟差算，不得写死日历时间（#311）。"""
    return max(0.0, now - mtime)


def config_file_status(config_path: Optional[str] = None,
                       versions_dir: Optional[str] = None) -> Dict[str, Any]:
    """返回 config.yaml 与其版本目录的磁盘状态；两个参数都可注入（测试/运维用）。

    默认走权威定位（`configs.settings.config_yaml_path()`），所以这里读的就是
    写主写的那一把尺，而不是第三个猜测出来的路径。
    """
    from configs import settings as _settings

    now = datetime.now().timestamp()
    cfg = os.path.abspath(config_path or _settings.config_yaml_path())
    vdir = os.path.abspath(versions_dir or _settings.config_versions_dir(cfg))
    out: Dict[str, Any] = {
        "state": "ok",
        "config_yaml": {"path": cfg, "exists": False, "size_bytes": None,
                        "mtime_ns": None, "mtime": None, "age_s": None},
        "versions": {"path": vdir, "exists": False, "count": None, "newest": None,
                     "newest_mtime_ns": None, "age_s": None},
        "gaps": [],
        "checked_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "writable_evidence": "read-only: no open(w)/makedirs/unlink in this module",
    }

    try:
        st = os.stat(cfg)
        out["config_yaml"].update(
            exists=True, size_bytes=st.st_size, mtime_ns=st.st_mtime_ns,
            mtime=datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            age_s=_age_s(st.st_mtime, now))
        if st.st_size == 0:
            # 0 字节正是非原子写留下的形状（B1 的反证），必须单独报出来而不是算「存在」
            out["state"] = "stat_error"
            out["gaps"].append("config_yaml_is_zero_bytes")
    except FileNotFoundError:
        out["state"] = "missing"
        out["gaps"].append("config_yaml_absent")
    except OSError as exc:
        out["state"] = "stat_error"
        out["gaps"].append(f"config_yaml_stat_error:{type(exc).__name__}")

    try:
        names = [n for n in os.listdir(vdir)
                 if n.startswith(_VERSION_PREFIX) and n.endswith(_VERSION_SUFFIX)]
        out["versions"]["exists"] = True
        out["versions"]["count"] = len(names)
        if not names:
            if out["state"] == "ok":
                out["state"] = "empty_versions"
            out["gaps"].append("no_config_versions")
        else:
            newest = max(names, key=lambda n: os.path.getmtime(os.path.join(vdir, n)))
            vst = os.stat(os.path.join(vdir, newest))
            out["versions"].update(newest=newest, newest_mtime_ns=vst.st_mtime_ns,
                                   age_s=_age_s(vst.st_mtime, now))
    except FileNotFoundError:
        out["versions"]["exists"] = False
        out["gaps"].append("versions_dir_absent")
        if out["state"] == "ok":
            out["state"] = "empty_versions"
    except OSError as exc:
        out["gaps"].append(f"versions_unreadable:{type(exc).__name__}")
        if out["state"] == "ok":
            out["state"] = "stat_error"

    if out["gaps"]:
        logger.debug(f"config_file_status gaps: {out['gaps']}")
    return out
