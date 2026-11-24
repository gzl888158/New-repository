"""Shared deployment utilities — process discovery, PowerShell helpers, port checks.

Consolidates duplicated logic from start.py, stop.py, health_check.py.
"""

import os
import socket
import subprocess
from typing import List, Dict, Optional


def run_ps(cmd: str, timeout: int = 15) -> str:
    """Run a PowerShell command and return stdout."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return result.stdout.strip()
    except Exception:
        return ""


def get_project_processes() -> List[Dict]:
    """Find all running processes belonging to this project via WMI.

    Returns list of dicts with keys: pid, name, cmdline, role.
    role is one of: watchdog, main, dashboard, unknown.
    """
    project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    project_dir.replace("\\", "\\\\")

    ps_cmd = (
        f"Get-WmiObject Win32_Process "
        f"-Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
        f"| Select-Object ProcessId, Name, CommandLine "
        f"| Format-List"
    )
    output = run_ps(ps_cmd)
    if not output:
        return []

    processes = []
    current = {}
    for line in output.split("\n"):
        line = line.strip()
        if line.startswith("ProcessId"):
            if current.get("ProcessId"):
                _classify_and_add(current, project_dir, processes)
            current = {}
            parts = line.split(":", 1)
            if len(parts) == 2:
                current["ProcessId"] = parts[1].strip()
        elif line.startswith("Name"):
            parts = line.split(":", 1)
            if len(parts) == 2:
                current["Name"] = parts[1].strip()
        elif line.startswith("CommandLine"):
            parts = line.split(":", 1)
            if len(parts) == 2:
                current["CommandLine"] = parts[1].strip()

    if current.get("ProcessId"):
        _classify_and_add(current, project_dir, processes)

    return processes


def _classify_and_add(raw: dict, project_dir: str, out: list):
    cmdline = raw.get("CommandLine", "")
    if project_dir.replace("\\", "/") not in cmdline.replace("\\", "/"):
        return
    pid = int(raw["ProcessId"])
    name = raw.get("Name", "python.exe")

    if "watchdog" in cmdline:
        role = "watchdog"
    elif "dashboard_api" in cmdline:
        role = "dashboard"
    elif "main.py" in cmdline:
        role = "main"
    else:
        role = "unknown"

    out.append({"pid": pid, "name": name, "cmdline": cmdline, "role": role})


def get_project_pids() -> List[int]:
    """Return just the PIDs of project processes."""
    return [p["pid"] for p in get_project_processes()]


def check_port(port: int = 8080) -> bool:
    """Return True if the port is in use."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def clean_lock_files():
    """Remove stale lock/state files from data/."""
    data_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    for fname in ("app.lock", "heartbeat.json", "startup_status.json"):
        fpath = os.path.join(data_dir, fname)
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
            except OSError:
                pass


def get_git_commit() -> Optional[str]:
    """Return the current git short commit hash, or None if not in a git repo."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None
