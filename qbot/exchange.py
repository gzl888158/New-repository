"""OKX v5 私有 REST 客户端（qbot 专用，不 import core/ 任何模块）。

口径与主系统 core/okx_client.py 对齐（但独立实现，保持 qbot 包隔离）：
- 签名 = base64(HMAC-SHA256(secret, ts + METHOD + requestPath(含 query) + body))；
- OK-ACCESS-* 三件套 + PASSPHRASE；demo 盘才发 x-simulated-trading；
- 下单/撤单校验 data[0].sCode；错误统一 OkxApiError；
- 密钥只存在实例字段，repr/日志绝不含密钥内容。

注意：qbot 只允许通过 LiveExecutor 使用本客户端（签字门 + 硬上限在那一层）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from urllib.parse import urlencode

import requests


class OkxApiError(RuntimeError):
    """OKX 返回非零 code / sCode / HTTP 异常。"""


def _ts_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class OkxPrivateClient:
    def __init__(self, api_key: str, secret_key: str, passphrase: str,
                 base_url: str = "https://www.okx.com", proxy: Optional[str] = None,
                 timeout_s: float = 10.0, simulated: bool = False,
                 session: Optional[requests.Session] = None) -> None:
        if not (api_key and secret_key and passphrase):
            raise ValueError("okx_credentials_missing")
        self._key = api_key
        self._secret = secret_key
        self._pass = passphrase
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self.simulated = bool(simulated)
        self._session = session or requests.Session()
        self._proxies = {"http": proxy, "https": proxy} if proxy else None

    def __repr__(self) -> str:  # 永不含密钥
        return f"OkxPrivateClient(base_url={self.base_url!r}, simulated={self.simulated})"

    # ---- 底层 ------------------------------------------------------
    def _sign(self, ts: str, method: str, request_path: str, body: str) -> str:
        prehash = f"{ts}{method}{request_path}{body}"
        digest = hmac.new(self._secret.encode("utf-8"), prehash.encode("utf-8"),
                          hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _request(self, method: str, path: str, body: Optional[dict] = None,
                 params: Optional[Dict[str, str]] = None,
                 retries: int = 1) -> dict:
        query = ("?" + urlencode(params)) if params else ""
        request_path = path + query
        body_text = json.dumps(body, separators=(",", ":")) if body is not None else ""
        last_exc: Optional[Exception] = None
        for attempt in range(retries + 1):
            ts = _ts_iso()
            headers = {
                "OK-ACCESS-KEY": self._key,
                "OK-ACCESS-SIGN": self._sign(ts, method, request_path, body_text),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self._pass,
                "Content-Type": "application/json",
            }
            if self.simulated:
                headers["x-simulated-trading"] = "1"
            try:
                resp = self._session.request(
                    method, self.base_url + request_path,
                    data=body_text if body is not None else None,
                    headers=headers, timeout=self.timeout_s, proxies=self._proxies)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.2)
                    continue
                raise OkxApiError(f"request_failed:{path}:{exc}") from exc
            if resp.status_code >= 500 and attempt < retries:
                time.sleep(0.2)
                continue
            if resp.status_code != 200:
                raise OkxApiError(f"http_{resp.status_code}:{path}")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise OkxApiError(f"bad_json:{path}") from exc
            if str(payload.get("code")) != "0":
                raise OkxApiError(
                    f"okx_code_{payload.get('code')}:{path}:{payload.get('msg')}")
            return payload
        raise OkxApiError(f"request_failed:{path}:{last_exc}")

    # ---- 账户 ------------------------------------------------------
    def account_config(self) -> dict:
        data = self._request("GET", "/api/v5/account/config").get("data") or []
        if not data:
            raise OkxApiError("account_config_empty")
        return data[0]

    def positions(self, inst_type: str = "SWAP") -> List[dict]:
        params = {"instType": inst_type}
        return list(self._request("GET", "/api/v5/account/positions",
                                  params=params).get("data") or [])

    def pending_orders(self, inst_type: str = "SWAP") -> List[dict]:
        params = {"instType": inst_type}
        return list(self._request("GET", "/api/v5/trade/orders-pending",
                                  params=params).get("data") or [])

    def algo_pending_orders(self, ord_type: str = "conditional") -> List[dict]:
        params = {"instType": "SWAP", "ordType": ord_type}
        return list(self._request("GET", "/api/v5/trade/orders-algo-pending",
                                  params=params).get("data") or [])

    def usdt_balance(self) -> dict:
        data = self._request("GET", "/api/v5/account/balance",
                             params={"ccy": "USDT"}).get("data") or []
        if not data:
            raise OkxApiError("balance_empty")
        for row in data[0].get("details") or []:
            if str(row.get("ccy")) == "USDT":
                def _f(v, default=0.0):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return default
                return {"eq": _f(row.get("eq")),
                        "avail": _f(row.get("availBal") if row.get("availBal") is not None
                                    else row.get("availEq"))}
        raise OkxApiError("balance_usdt_missing")

    # ---- 交易 ------------------------------------------------------
    def _check_action(self, payload: dict, path: str) -> dict:
        data = payload.get("data") or []
        if not data:
            raise OkxApiError(f"empty_action_response:{path}")
        row = data[0]
        if str(row.get("sCode", "0")) != "0":
            raise OkxApiError(f"sCode_{row.get('sCode')}:{path}:{row.get('sMsg')}")
        return row

    def place_order(self, body: dict) -> dict:
        # 不重试：避免重复下单（clOrdId 幂等只是兜底，不是许可）
        return self._check_action(
            self._request("POST", "/api/v5/trade/order", body=body), "place")

    def cancel_order(self, inst_id: str, cl_ord_id: Optional[str] = None,
                     ord_id: Optional[str] = None) -> dict:
        body: Dict[str, str] = {"instId": inst_id}
        if cl_ord_id:
            body["clOrdId"] = cl_ord_id
        elif ord_id:
            body["ordId"] = ord_id
        else:
            raise OkxApiError("cancel_requires_id")
        return self._check_action(
            self._request("POST", "/api/v5/trade/cancel-order", body=body), "cancel")

    def get_order(self, inst_id: str, cl_ord_id: Optional[str] = None,
                  ord_id: Optional[str] = None) -> dict:
        params: Dict[str, str] = {"instId": inst_id}
        if cl_ord_id:
            params["clOrdId"] = cl_ord_id
        elif ord_id:
            params["ordId"] = ord_id
        else:
            raise OkxApiError("get_requires_id")
        data = self._request("GET", "/api/v5/trade/order", params=params,
                             retries=1).get("data") or []
        return data[0] if data else {}
