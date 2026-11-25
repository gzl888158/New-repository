# -*- coding: utf-8 -*-
"""r83 取证 7：看板只读面**正确凭证**（Authorization: Bearer）下的现状原件。

作废说明：`_r83_dashboard_reads_2002.txt` 用的是 `X-Dashboard-Token` 头与 `?token=` 查询参数，
两者都不是 `dashboard_api.py:222 require_auth` 认可的凭证形式 ⇒ 那份读数的 401/404 混合是
**测量误差**，不是系统状态。本文件用 `Authorization: Bearer <DASHBOARD_TOKEN>` 复测，
并保留 405/404 的区分（405＝路由存在但方法不符；404＝路由不存在）。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime

REPO = sys.argv[1]
OUT = sys.argv[2]
L = []
def w(s): L.append(str(s))

tok = ""
for line in open(os.path.join(REPO, ".env"), encoding="utf-8", errors="replace"):
    k, _, v = line.strip().partition("=")
    if k == "DASHBOARD_TOKEN":
        tok = v.strip().strip('"').strip("'")
w("probe_at=%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
w("credential_form=Authorization: Bearer  token_len=%d  (值永不打印)" % len(tok))
w("auth_source_of_truth=dashboard_api.py:204-234 require_auth")

PATHS = ["/api/system_status", "/api/config", "/api/config/file_status",
         "/api/system/restart", "/api/system/boot_fingerprint", "/api/system/clock_skew",
         "/api/system/account_alignment", "/api/kill_switch/status", "/api/positions",
         "/api/risk/status", "/api/account", "/api/nope_does_not_exist"]
for p in PATHS:
    req = urllib.request.Request("http://127.0.0.1:8080" + p,
                                 headers={"Authorization": "Bearer " + tok})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
            w("=== %s -> HTTP %s bytes=%d" % (p, r.status, len(body)))
            try:
                w(json.dumps(json.loads(body), ensure_ascii=False)[:2600])
            except Exception:
                w("  raw=%s" % body[:300])
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        kind = {405: "路由存在/方法不符", 404: "路由不存在", 401: "凭证不足"}.get(e.code, "")
        w("=== %s -> HTTP %s %s" % (p, e.code, kind))
        w("  body=%s" % re.sub(r"\s+", " ", body)[:200])
    except Exception as e:
        w("=== %s -> ERR %s: %s" % (p, type(e).__name__, e))

w("probe_end=%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("written rows=%d" % len(L))
