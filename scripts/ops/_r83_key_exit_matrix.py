# -*- coding: utf-8 -*-
"""#361/#357 取证：逐把密钥 × 当前代理出口的签名可达性矩阵。

只用**生产签名路径**（`core.okx_client.OKXClient._make_request`）——自己实现签名/TLS 测的就不是
引擎要走的那条路。端点 `/api/v5/account/config` 只读、不动资金、不下单。

用法：./.venv/Scripts/python.exe -X utf8 scripts/ops/_r83_key_exit_matrix.py [轮数]
输出：docs/ops/_r83_key_exit_matrix.txt
"""
import hashlib
import os
import re
import sys
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.chdir(REPO)
sys.path.insert(0, REPO)

ROUNDS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
PATH = "/api/v5/account/config"

from configs.settings import load_config           # noqa: E402
from core.okx_client import OKXClient              # noqa: E402

cfg = load_config()
okx = cfg["okx"]
pool = okx.get("api_keys") or []
if not pool:
    pool = [{"api_key": okx["api_key"], "secret_key": okx["secret_key"],
             "passphrase": okx["passphrase"]}]

import copy                                              # noqa: E402


def client_for(key_set):
    """每把密钥一个**单密钥池**客户端：`_get_current_keys()` 在有池时总会从池里取，
    直接改 client.api_key 会被池覆盖，所以这里复制整份配置只留这把密钥。"""
    c = copy.deepcopy(cfg)
    c["okx"]["api_keys"] = [key_set]
    return OKXClient(c)


lines = [f"# 密钥×出口签名可达性矩阵  取样 {time.strftime('%Y-%m-%d %H:%M:%S')}  端点 {PATH}"
         f"（只读签名 GET）  生产签名路径 OKXClient._make_request  "
         f"代理 {okx.get('proxy_list') or okx.get('proxy')}  密钥数 {len(pool)}  轮数 {ROUNDS}",
         "# 密钥指纹（绝不打印明文）: " +
         ", ".join(f"{i}:{hashlib.sha256(k['api_key'].encode()).hexdigest()[:8]}"
                   for i, k in enumerate(pool)),
         "",
         "idx  fp8       每轮 code/耗时ms（50110 时附当次被拒出口 IP）"]

ctrl = client_for(pool[0])
try:
    c0 = ctrl._make_request("GET", "/api/v5/public/time") or {}
    ctrl_code = str(c0.get("code", "?"))
except Exception as e:
    ctrl_code = f"raised:{type(e).__name__}"
lines += [f"# 对照（同一代理、不签名端点 /api/v5/public/time）= code {ctrl_code}"
          f" —— 用来把「代理/TLS 挂了」与「签名被白名单拒」分开", ""]

for i, k in enumerate(pool):
    client = client_for(k)
    fp = hashlib.sha256(k["api_key"].encode()).hexdigest()[:8]
    rows = []
    for r in range(ROUNDS):
        t0 = time.time()
        try:
            res = client._make_request("GET", PATH) or {}
        except Exception as e:
            res = {"code": "raised", "msg": f"{type(e).__name__}: {e}"}
        ms = int((time.time() - t0) * 1000)
        code = str(res.get("code", "?"))
        msg = str(res.get("msg", "") or "")[:220]
        ipm = re.search(r"Your IP ([0-9a-fA-F:.]+)", msg)
        rows.append(f"{code}/{ms}" + (f"@{ipm.group(1)}" if ipm else ""))
        time.sleep(0.5)
    consistent = len({x.split('/')[0] for x in rows}) == 1
    lines.append(f"{i:<4d} {fp}  " + "  ".join(rows) +
                 ("" if consistent else "     <- 轮间结论不一致（出口或密钥态在漂）"))

lines += [
    "",
    "# 判读：code=0 => 该密钥当时命中的出口在其白名单内；50110 => 该 IP 不在白名单，@后的 IP 就是当次出口；",
    "#       code=401/403 => 签名或权限被拒（不是白名单文案）；raised/transport => 连接层失败。",
    "# 出口非唯一：同一代理监听每次连接可能落到不同出口，所以「成功」只证明当次那个出口，不证明恒可用",
    "#       ——这正是 #357 白名单不收敛的形状。#361 的缺陷是引擎在 4xx 正常返回分支不切密钥",
    "#       （`_rotate_key` 只在 except 分支 :1157/:1309 调用，:1249 的 4xx 直接返回），",
    "#       于是一把被拒的密钥可以长期锁死整条签名通道。",
]
txt = "\n".join(lines)
dst = os.path.join(REPO, "docs", "ops", "_r83_key_exit_matrix.txt")
os.makedirs(os.path.dirname(dst), exist_ok=True)
with open(dst, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(txt + "\n")
print(txt)
print("\nsaved ->", dst)
