"""台账#341 改后红证：可达性出口必须把「管道通」与「白名单拒」分开说，且自带分母。

实盘形状（11-25 11:53，docs/ops/_r79_account_align_probe.txt）：
/api/v5/public/time 走 config 代理 200 code=0（管道活着），而签名的
/api/v5/account/balance 返回 HTTP 401 code=50110
「Your IP 2a13:a5c6:… is not included in your API key's ***okx_api_key*** IP whitelist」。
`scripts/ops/exchange_drift_check.py` 原先在 PROXY_DOWN 时提前 return，仓里没有任何出口
能说出 50110 这一层——操作者只看到「不可达」，不知道该修代理还是该改白名单。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from utils import exchange_reachability as er  # noqa: E402
from utils.status_file import default_data_path  # noqa: E402

CREDS = {"api_key": "SECRETKEYabcdef123456", "secret": "SECRETvalue789",
         "passphrase": "PASSphrase000"}


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload if payload is not None else {"code": "0", "data": [{"ts": "1"}]}
        self.text = text

    def json(self):
        return self._payload


def _install(monkeypatch, public_ok=True, auth_status=401, auth_code="50110"):
    """伪造三类响应：公共时间（管道）、签名账户（白名单）、以及「网络被调了就该炸」的反证。"""
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if er.PUBLIC_TIME_PATH in url:
            if not public_ok:
                import requests
                raise requests.exceptions.ProxyError("proxy timeout")
            return _Resp(200, {"code": "0", "data": [{"ts": "1795578770230"}]})
        msg = (f"Your IP 2a13:a5c6:1ff1 is not included in your API key's "
               f"***okx_api_key*** IP whitelist. {CREDS['api_key']}")
        return _Resp(auth_status, {"code": auth_code, "msg": msg})

    monkeypatch.setattr("requests.get", fake_get)
    return calls


def test_verdict_separates_whitelist_rejection_from_transport_failure(monkeypatch):
    calls = _install(monkeypatch, public_ok=True, auth_code="50110")
    out = er.probe_reachability("https://www.okx.com",
                                configured_proxy="http://127.0.0.1:7897",
                                creds=CREDS)
    assert out["verdict"] == er.VERDICT_IP_NOT_WHITELISTED, f"50110 被折叠成 {out['verdict']}"
    assert out["egress_reachable"] is True, "管道明明通了却被判不可达"

    _install(monkeypatch, public_ok=False)
    calls_down = []

    def fake_down(url, **kw):
        calls_down.append(url)
        import requests
        raise requests.exceptions.ProxyError("proxy timeout")

    monkeypatch.setattr("requests.get", fake_down)
    down = er.probe_reachability("https://www.okx.com",
                                 configured_proxy="http://127.0.0.1:7897", creds=CREDS)
    assert down["verdict"] == er.VERDICT_TRANSPORT_FAILED
    assert not any(er.AUTH_BALANCE_PATH in u for u in calls_down), \
        "管道已判死还去签名读账户——两条失败会把「不通」与「被拒」重新搅在一起"


def test_denominator_is_self_proving(monkeypatch):
    """没试到任何一条路时必须说 no_path_tried，不能冒充「测到不可达」（#245/#327）。"""
    _install(monkeypatch, public_ok=True)
    out = er.probe_reachability("https://www.okx.com", configured_proxy="")
    attempted = out["paths_attempted"]
    skipped = [s["path"] for s in out["paths_skipped"]]
    assert "config_okx_proxy" in skipped, "代理未配置应当显式记为跳过，而不是静默少一条"
    assert out["denominator"] == len(attempted), f"分母 {out['denominator']} 与试过的 {attempted} 不同尺"
    assert out["denominator"] >= 1


def test_no_path_tried_is_not_reported_as_transport_failed(monkeypatch):
    def never(url, **kw):
        raise AssertionError("read side / 无路径时不应发请求")

    monkeypatch.setenv("HTTPS_PROXY", "")
    monkeypatch.setenv("https_proxy", "")
    monkeypatch.setattr("requests.get", never)
    paths = [p for p in er.candidate_paths("") if not p["skipped"]]
    assert paths, "判据不可用：直连路径本该总是可试"
    # 只留下被跳过的路径来复现「分母为 0」的形状
    monkeypatch.setattr(er, "candidate_paths",
                        lambda configured_proxy="": [
                            {"label": "config_okx_proxy", "proxies": None,
                             "skipped": "config_okx_proxy_unset"},
                            {"label": "env_https_proxy", "proxies": None,
                             "skipped": "env_https_proxy_unset"}])
    out = er.probe_reachability("https://www.okx.com", configured_proxy="")
    assert out["verdict"] == er.VERDICT_NO_PATH_TRIED
    assert out["denominator"] == 0
    assert out["gaps"], "分母为 0 却没有任何 gap 说明，读者会把它当成一次有效读数"


def test_secrets_are_redacted_before_landing(monkeypatch):
    _install(monkeypatch, public_ok=True, auth_code="50110")
    out = er.probe_reachability("https://www.okx.com",
                                configured_proxy="http://127.0.0.1:7897", creds=CREDS)
    blob = json.dumps(out, ensure_ascii=False)
    for value in CREDS.values():
        assert value not in blob, f"落盘读数里带着凭证 {value[:6]}…（#341 未修）"


def test_record_and_read_roundtrip_with_explicit_path(tmp_path, monkeypatch):
    _install(monkeypatch, public_ok=True, auth_code="50110")
    probe = er.probe_reachability("https://www.okx.com",
                                  configured_proxy="http://127.0.0.1:7897", creds=CREDS)
    target = tmp_path / "reach.json"
    assert er.record_reachability(probe, path=str(target)) is True, "显式路径必须落盘"
    assert json.loads(target.read_text(encoding="utf-8"))["verdict"] == \
        er.VERDICT_IP_NOT_WHITELISTED
    read = er.read_reachability_status(path=str(target))
    assert read["state"] == "ok" and read["verdict"] == er.VERDICT_IP_NOT_WHITELISTED
    assert isinstance(read["recorded_at"], str) and read["recorded_at"].startswith("20"), \
        f"recorded_at 不是 ISO 文本而是 {read['recorded_at']!r}——与 #326/#330 不同形"
    assert read["age_s"] is not None


def test_missing_file_is_a_state_not_a_zero(tmp_path):
    read = er.read_reachability_status(path=str(tmp_path / "nope.json"))
    assert read["state"] == "missing" and read["verdict"] is None
    assert read["gaps"], "文件缺失必须点名，不能被读成「判定＝无问题」"


def test_test_session_default_path_writes_nothing():
    """#338 的两半都要测：谓词本身（default_data_path→None）＋ 磁盘结果（实盘文件没被动过）。"""
    assert default_data_path(er.STATUS_NAME) is None, "pytest 会话里默认路径必须为 None"
    live = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", er.STATUS_NAME)
    before = os.stat(live).st_mtime_ns if os.path.exists(live) else None
    assert er.record_reachability({"verdict": er.VERDICT_REACHABLE}) is False, \
        "测试会话里落盘返回 True——只读探针又在写实盘目录了"
    after = os.stat(live).st_mtime_ns if os.path.exists(live) else None
    assert before == after, "record_reachability 在测试会话中改动了实盘 data/ 文件"
