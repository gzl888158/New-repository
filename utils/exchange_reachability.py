"""台账#341：交易所可达性的唯一出口——把「管道断了」和「钥匙不认这台 IP」分开说。

为什么必须有这个模块（第 79 轮实盘）：11-25 04:33 起引擎整日在报 egress 失败，而真实
形态有两层，靠翻日志分不出来：

1. 04:33–约 11:17 确实是传输层死亡（引擎自己的日志里 ≈6,500 proxy_timeout/h ＋ ≈6,600 reset/h）；
2. 管道恢复之后仍拿不到账户数据，原因换成 OKX `code 50110`
   ——「Your IP … is not included in your API key's ***okx_api_key*** IP whitelist」，
   即 API key 的 IP 白名单拒绝所有代理出口 IP。

而 `scripts/ops/exchange_drift_check.py` 在 PROXY_DOWN 时**提前 return**（退出码 2），
于是 50110 这类「通了但被拒」的形状在既有出口里根本不可测——操作者只能看到「不可达」，
看不到该去改白名单还是该去修代理。本模块就是那个缺失的出口。

三条设计约束：

1. **判据自己证明自己的分母**（承 #245/#327/#337）：读数带 `paths_attempted` /
   `paths_skipped`，一条都没试时印 `no_path_tried` 而不是 `transport_failed`——
   「没测」和「测到坏结果」必须是两个值。第 79 轮我自己就中过一次：URL 双重编码
   导致 106 个节点全 404，被读成「0/106 可达」。
2. **读侧不碰网络**（承 #326）：dashboard 出口只读状态文件；发起探测的是运维工具，
   引擎热循环不被塞进一次外部请求。
3. **测试会话不写实盘**（承 #338）：默认路径走 `status_file.default_data_path()`，
   pytest 里返回 None，调用方必须不写、出声、退 False。

凭证只在签名时使用；落盘的 `msg` 先经 `redact()` 抹掉 key/secret/passphrase 子串
（OKX 的 50110 文案本身已把 key 名打码成 `***okx_api_key***`，这里不依赖对方的礼貌）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from utils.status_file import STATE_OK, default_data_path, read_json_status, stamp

STATUS_NAME = "exchange_reachability_status.json"

PUBLIC_TIME_PATH = "/api/v5/public/time"
AUTH_BALANCE_PATH = "/api/v5/account/balance"

#: OKX：IP 不在 API key 白名单里。管道是通的，问题在控制台。
CODE_IP_NOT_WHITELISTED = "50110"

VERDICT_REACHABLE = "reachable"
VERDICT_IP_NOT_WHITELISTED = "ip_not_whitelisted"
VERDICT_TRANSPORT_FAILED = "transport_failed"
VERDICT_HTTP_ERROR = "http_error"
VERDICT_NO_PATH_TRIED = "no_path_tried"
VERDICT_PROBE_ERROR = "probe_error"

__all__ = ["STATUS_NAME", "PUBLIC_TIME_PATH", "CODE_IP_NOT_WHITELISTED",
           "VERDICT_REACHABLE", "VERDICT_IP_NOT_WHITELISTED", "VERDICT_TRANSPORT_FAILED",
           "VERDICT_HTTP_ERROR", "VERDICT_NO_PATH_TRIED", "VERDICT_PROBE_ERROR",
           "candidate_paths", "redact", "probe_reachability", "status_path",
           "record_reachability", "read_reachability_status"]


def redact(text: Any, secrets: Tuple[str, ...] = ()) -> str:
    """把任意凭证子串换成 ***，落盘/打印前的唯一一道闸（不指望上游已经打码）。"""
    out = "" if text is None else str(text)
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "***")
    return out


def candidate_paths(configured_proxy: str = "") -> List[Dict[str, Any]]:
    """列出本次可用的出口路径，以及每条为什么没被试（分母必须自证）。

    `configured_proxy` 来自 config.yaml 的 `okx.proxy`——第 79 轮实测：引擎的代理配置
    **不来自 .env 的 HTTPS_PROXY**（那里是空串），所以两条路径要分开声明，不能混为
    「有代理」。
    """
    env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    paths: List[Dict[str, Any]] = [
        {"label": "config_okx_proxy", "proxies": _as_proxies(configured_proxy),
         "skipped": "" if configured_proxy else "config_okx_proxy_unset"},
        {"label": "env_https_proxy", "proxies": _as_proxies(env_proxy),
         "skipped": "" if env_proxy else "env_https_proxy_unset"},
        {"label": "direct", "proxies": {"http": None, "https": None}, "skipped": ""},
    ]
    return paths


def _as_proxies(proxy: str) -> Optional[Dict[str, Optional[str]]]:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _sign_headers(path: str, creds: Dict[str, str], is_testnet: bool) -> Dict[str, str]:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    msg = f"{ts}GET{path}"
    sign = base64.b64encode(
        hmac.new(creds.get("secret", "").encode(), msg.encode(), hashlib.sha256).digest()
    ).decode()
    headers = {"OK-ACCESS-KEY": creds.get("api_key", ""), "OK-ACCESS-SIGN": sign,
               "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": creds.get("passphrase", ""),
               "Content-Type": "application/json"}
    if is_testnet:
        headers["x-simulated-trading"] = "1"
    return headers


def _public_time_ok(url: str, proxies: Optional[Dict[str, Any]], timeout: float
                   ) -> Tuple[bool, Dict[str, Any]]:
    """传输层探针：公共接口，无需签名，因此不存在「被拒」与「不通」的混淆。"""
    import requests

    detail: Dict[str, Any] = {}
    try:
        t0 = datetime.now().timestamp()
        resp = requests.get(url, proxies=proxies, timeout=timeout)
        detail["latency_ms"] = round((datetime.now().timestamp() - t0) * 1000, 1)
        detail["http_status"] = resp.status_code
        body = resp.json()
        detail["okx_code"] = str(body.get("code"))
        detail["server_ts_ms"] = (body.get("data") or [{}])[0].get("ts")
        return resp.status_code == 200 and detail["okx_code"] == "0", detail
    except requests.exceptions.RequestException as e:
        detail["error_class"] = type(e).__name__
        detail["error"] = redact(str(e)[:200])
        return False, detail
    except Exception as e:  # 解析层异常也不能伪装成「不可达」——它是一次坏读数
        detail["error_class"] = type(e).__name__
        detail["error"] = redact(str(e)[:200])
        detail["probe_unreliable"] = True
        return False, detail


def _auth_read(url: str, proxies: Optional[Dict[str, Any]], headers: Dict[str, str],
               timeout: float, secrets: Tuple[str, ...]) -> Dict[str, Any]:
    import requests

    out: Dict[str, Any] = {}
    try:
        resp = requests.get(url, headers=headers, proxies=proxies, timeout=timeout)
        out["http_status"] = resp.status_code
        try:
            body = resp.json()
        except ValueError:
            body = {}
        out["okx_code"] = str(body.get("code"))
        out["okx_msg"] = redact(body.get("msg") or resp.text[:200], secrets)
    except requests.exceptions.RequestException as e:
        out["error_class"] = type(e).__name__
        out["error"] = redact(str(e)[:200], secrets)
    except Exception as e:
        out["error_class"] = type(e).__name__
        out["error"] = redact(str(e)[:200], secrets)
        out["probe_unreliable"] = True
    return out


def probe_reachability(base_url: str, configured_proxy: str = "",
                       creds: Optional[Dict[str, str]] = None,
                       is_testnet: bool = False, timeout: float = 8.0,
                       check_auth: bool = True) -> Dict[str, Any]:
    """探测一次，返回结构化读数（不落盘、不判断该谁修）。

    `check_auth=True` 时才做签名账户读——这是唯一能区分「管道通」与「白名单拒」的一步；
    只做公共探测会得出 `reachable`，而实盘要的恰恰是 50110。
    """
    creds = creds or {}
    secrets = (creds.get("api_key", ""), creds.get("secret", ""),
               creds.get("passphrase", ""))
    paths = candidate_paths(configured_proxy)
    attempted: List[str] = []
    skipped = [{"path": p["label"], "reason": p["skipped"]}
               for p in paths if p["skipped"]]
    transport: List[Dict[str, Any]] = []
    egress_ok = False
    egress_path = ""

    for path in paths:
        if path["skipped"]:
            continue
        attempted.append(path["label"])
        ok, detail = _public_time_ok(base_url + PUBLIC_TIME_PATH,
                                     path["proxies"], timeout)
        transport.append({"path": path["label"], "ok": ok, **detail})
        if ok and not egress_ok:
            egress_ok, egress_path = True, path["label"]

    result: Dict[str, Any] = {
        "base_url": base_url,
        "egress_reachable": egress_ok,
        "egress_path": egress_path,
        "transport_checks": transport,
        # 分母自证（#245/#327）：读者能算出这次到底试了几条路
        "paths_attempted": attempted,
        "paths_skipped": skipped,
        "denominator": len(attempted),
    }

    if not attempted:
        result["verdict"] = VERDICT_NO_PATH_TRIED
        result["gaps"] = ["no_path_tried: 没有任何出口被试到，本读数不构成「不可达」的证明"]
        return result

    auth: Optional[Dict[str, Any]] = None
    # 只有管道确认通了才值得再签一次名：传输死亡时签名读只会多一条同因失败，
    # 而那正是把「不通」与「被拒」重新搅成一团的做法。
    if check_auth and egress_ok and creds.get("api_key"):
        auth = _auth_read(base_url + AUTH_BALANCE_PATH,
                          _proxies_for(egress_path, configured_proxy),
                          _sign_headers(AUTH_BALANCE_PATH, creds, is_testnet),
                          timeout, secrets)
        result["auth_check"] = auth
        if auth.get("okx_code") == "0":
            result["verdict"] = VERDICT_REACHABLE
        elif auth.get("okx_code") == CODE_IP_NOT_WHITELISTED:
            result["verdict"] = VERDICT_IP_NOT_WHITELISTED
            result["gaps"] = [
                f"api_key_ip_whitelist_rejected:50110 on {egress_path or 'direct'}"]
        else:
            result["verdict"] = VERDICT_HTTP_ERROR
            result["gaps"] = [f"auth_check_failed:code={auth.get('okx_code')}"]
        return result

    if check_auth:
        result["gaps"] = ["auth_check_skipped:no_api_key —— 无法区分可达与白名单拒绝"]
    result["verdict"] = (VERDICT_REACHABLE if egress_ok else VERDICT_TRANSPORT_FAILED)
    if not egress_ok:
        result["gaps"] = [f"transport_failed on {attempted}"]
    return result


def _proxies_for(label: str, configured_proxy: str) -> Optional[Dict[str, Optional[str]]]:
    if label == "config_okx_proxy":
        return _as_proxies(configured_proxy)
    if label == "env_https_proxy":
        return _as_proxies(os.environ.get("HTTPS_PROXY")
                           or os.environ.get("https_proxy") or "")
    return {"http": None, "https": None}


def status_path(path: Optional[str] = None) -> Optional[str]:
    """状态文件绝对路径；pytest 会话里默认值是 None（台账#338，与 #326 同一把尺）。"""
    if path:
        return os.path.abspath(path)
    return default_data_path(STATUS_NAME)


def record_reachability(probe: Dict[str, Any], path: Optional[str] = None) -> bool:
    """把一次探测写进状态文件；测试会话（path=None）必须**不写、出声、退 False**。"""
    from utils.atomic_writer import atomic_write_json

    target = status_path(path)
    if target is None:
        logger.warning("交易所可达性状态未落盘：默认路径在测试会话中被禁用（台账#338），"
                       f"测试请显式传 path=；本次 verdict={probe.get('verdict')}")
        return False
    payload = dict(probe)
    # `stamp()` 返回 (epoch, ISO 文本)——顺序写反了就是「recorded_at 是个浮点数」，
    # 与 #326/#330 的状态文件不同形，读侧的龄计算会当场失真。
    payload["recorded_at_epoch"], payload["recorded_at"] = stamp()
    payload["writer_pid"] = os.getpid()
    if not atomic_write_json(target, payload):
        logger.warning(f"可达性状态落盘失败: {target}")
        return False
    return True


def read_reachability_status(path: Optional[str] = None,
                             now: Optional[float] = None) -> Dict[str, Any]:
    """只读出口：读状态文件，绝不在这里发网络请求（#326 常驻规则）。"""
    target = status_path(path)
    if target is None:
        # 不退回 CWD 相对 data/（#264 同族病）：测试会话就是没有实盘状态可读。
        return {"state": "test_session", "path": None, "verdict": None,
                "gaps": ["default_path_disabled_in_test_session:显式传 path= 才构成读数"]}
    state, data, gap = read_json_status(target, now=now)
    out = {
        "state": state,
        "path": target,
        "verdict": data.get("verdict") if state == STATE_OK else None,
        "egress_reachable": data.get("egress_reachable") if state == STATE_OK else None,
        "egress_path": data.get("egress_path") if state == STATE_OK else None,
        "recorded_at": data.get("recorded_at"),
        "age_s": data.get("_age_s"),
        "writer_pid": data.get("writer_pid"),
        "denominator": data.get("denominator"),
        "paths_attempted": data.get("paths_attempted"),
        "paths_skipped": data.get("paths_skipped"),
        "auth_check": data.get("auth_check"),
        "gaps": (data.get("gaps") or ([gap] if gap else [])),
    }
    if state != STATE_OK:
        out["verdict"] = None
        out["gaps"] = [gap]
    return out
