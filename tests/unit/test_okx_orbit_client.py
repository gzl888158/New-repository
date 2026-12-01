"""OKX 星球只读客户端单测（解析 / 归一化 / 缓存 / fail-safe）。"""

import json

from core.okx_orbit_client import OkxOrbitClient, _extract_init_state

_ORBIT = {
    "authorDetail": {"nickName": "YANGMING.C", "bio": "不带单", "followerCount": 13206},
    "profileUserInfo": {
        "authorId": "872859615007289344",
        "followerCount": 13206,
        "likeCount": 1458,
        "certification": {
            "topTrader": {"rank": 1, "subtitle": "No. 1 Top Trader by 365D PnL", "sortBy": "pnl"}
        },
    },
    "profileTimeline": {
        "contentDataList": [
            {
                "contentId": "93890972427040",
                "content": "吃个午饭",
                "publishTime": 1795757602793,
                "viewCount": 108355,
                "likeCount": 73,
                "commentNum": 75,
                "tokens": [],
                "tagList": ["纳指"],
                "shareUrl": "https://www.okx.com/orbit/post/93890972427040",
            }
        ]
    },
}


def _build_html(orbit):
    payload = {"appContext": {"initialProps": {"orbit": orbit}}}
    literal = json.dumps(json.dumps(payload, ensure_ascii=False), ensure_ascii=False)
    return (
        "<html><script>window.__INIT_STATE__.appContext = parseData("
        + literal
        + ', "appContext");</script></html>'
    )


def _client(tmp_path, **over):
    cfg = {
        "okx_orbit": {"enabled": True, "cache_ttl_sec": 300, "cache_dir": str(tmp_path), **over},
        "okx": {"proxy": None},
    }
    return OkxOrbitClient(cfg)


def test_extract_init_state_parses_embedded_json():
    state = _extract_init_state(_build_html(_ORBIT))
    assert state["appContext"]["initialProps"]["orbit"]["authorDetail"]["nickName"] == "YANGMING.C"


def test_normalize_profile_and_feed(tmp_path):
    client = _client(tmp_path)
    client._fetch_orbit = lambda uid: _ORBIT  # type: ignore[assignment]
    result = client.get_profile("872859615007289344", refresh=True)

    assert result["ok"] is True
    assert result["nickname"] == "YANGMING.C"
    assert result["follower_count"] == 13206
    assert result["top_trader"]["rank"] == 1
    post = result["feed"][0]
    assert post["content_id"] == "93890972427040"
    assert post["like_count"] == 73
    assert post["comment_count"] == 75
    assert post["view_count"] == 108355


def test_disabled_and_invalid_uid(tmp_path):
    disabled = OkxOrbitClient({"okx_orbit": {"enabled": False}})
    assert disabled.get_profile("872859615007289344") == {"ok": False, "error": "disabled"}
    assert _client(tmp_path).get_profile("abc")["error"] == "invalid_uid"


def test_cache_hit_and_stale_fallback(tmp_path):
    client = _client(tmp_path)
    calls = {"n": 0}

    def fake_fetch(uid):
        calls["n"] += 1
        return _ORBIT

    client._fetch_orbit = fake_fetch  # type: ignore[assignment]
    first = client.get_profile("872859615007289344")
    second = client.get_profile("872859615007289344")
    assert first["source"] == "live"
    assert second["source"] == "cache"
    assert calls["n"] == 1

    def boom(uid):
        raise RuntimeError("network down")

    client._fetch_orbit = boom  # type: ignore[assignment]
    stale = client.get_profile("872859615007289344", refresh=True)
    assert stale["ok"] is True
    assert stale["source"] == "stale_cache"
    assert stale["nickname"] == "YANGMING.C"

    fresh_miss = _client(tmp_path)
    fresh_miss._fetch_orbit = boom  # type: ignore[assignment]
    miss = fresh_miss.get_profile("123456789")
    assert miss["ok"] is False and "network down" in miss["error"]
