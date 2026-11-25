"""只读：列出 start.py 眼里的「本项目进程」到底是什么（ cmdline 摘要 + 存活时间）。"""
import importlib.util
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)

spec = importlib.util.spec_from_file_location("startmod", ROOT / "start.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

script = (
    "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
    "ForEach-Object { '{0}|{1}|{2}|{3}' -f $_.ProcessId, $_.ParentProcessId, "
    "$_.CreationDate.ToLocalTime().ToString('HH:mm:ss'), $_.CommandLine }"
)
rc, out, err = m.run_powershell(script, timeout=40)
print("rc=", rc, "err=", err[:200])
now = time.time()
for line in (out or "").splitlines():
    parts = line.split("|", 3)
    if len(parts) < 4:
        continue
    pid, ppid, born, cmd = parts
    age = ""
    try:
        h, mi, s = born.split(":")
        age = f"~{int(h) * 3600 + int(mi) * 60 + int(s)}s-since-midnight"
    except Exception:
        pass
    hit = "PROJECT-MATCH" if "okx_quant_trading" in cmd and not any(
        k in cmd for k in ("Get-WmiObject", "start.py", "stop.py", "health_check")) else "-"
    print(f"pid={pid} ppid={ppid} born={born} {hit}\n    cmd={cmd[:220]}")
