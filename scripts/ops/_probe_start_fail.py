"""只读诊断：复现 start.py [3/5] 配置预检与进程探测，判断自动拉起为何失败。不启动任何子进程。"""
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("startmod", ROOT / "start.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

PRECHECK = (
    "from configs.settings import load_config; cfg=load_config(); "
    "print(f'{len(cfg.get(\"strategies\",{}))}|"
    "{cfg.get(\"system\",{}).get(\"version\",\"?\")}')"
)

print("project_processes:", m.get_project_processes())
print("main_py_alive:", m.is_main_py_alive())
print("port_8080:", m.check_port(8080))
for marker in ("data/app.lock", "data/heartbeat.json", "data/startup_status.json",
               "data/ops/watchdog_state.json"):
    p = ROOT / marker
    print(f"  {marker:34s} exists={p.exists()}",
          f"mtime={time.strftime('%H:%M:%S', time.localtime(p.stat().st_mtime))}" if p.exists() else "")

for i in range(3):
    t0 = time.time()
    try:
        r = subprocess.run([sys.executable, "-c", PRECHECK], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=15, cwd=str(ROOT))
        print(f"precheck[{i}] rc={r.returncode} {time.time() - t0:.2f}s "
              f"out={r.stdout.strip()[-40:]} err_tail={r.stderr.strip()[-160:]}")
    except Exception as exc:
        print(f"precheck[{i}] RAISED {type(exc).__name__}: {exc} after {time.time() - t0:.2f}s")
