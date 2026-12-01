"""OKX 星球（Orbit）只读采集客户端。

数据来源：`https://www.okx.com/orbit/user/<uid>` 的 SSR 页面，页面内嵌
`window.__INIT_STATE__.appContext = parseData("<json>", "appContext")`，
其中 `initialProps.orbit` 含作者资料（粉丝/点赞/Top Trader 认证）与动态列表
（`contentDataList`）。

设计约束：
- 只读：不登录、不下单、不写交易状态，失败一律返回 `{"ok": False}`，不抛异常给调用方；
- 默认带磁盘缓存（TTL 可配），网络异常时回退 stale cache；
- 代理复用 `config["okx"]["proxy_list"/"proxy"]`，与主交易链路同源。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

_MARKER = 'appContext = parseData("'
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def _extract_init_state(html: str) -> Dict[str, Any]:
    """从 SSR HTML 中提取 __INIT_STATE__.appContext 的 JSON 对象。"""
    idx = html.find(_MARKER)
    if idx < 0:
        raise ValueError("orbit_init_state_not_found")
    cursor = idx + len(_MARKER)
    buf: List[str] = []
    while cursor < len(html):
        ch = html[cursor]
        if ch == "\\":
            buf.append(html[cursor:cursor + 2])
            cursor += 2
            continue
        if ch == '"':
            return json.loads(json.loads('"' + "".join(buf) + '"'))
        buf.append(ch)
        cursor += 1
    raise ValueError("orbit_init_state_unterminated")


def _normalize_post(item: Dict[str, Any]) -> Dict[str, Any]:
    tokens = []
    for token in item.get("tokens") or []:
        if isinstance(token, dict):
            tokens.append(
                {
                    "symbol": token.get("symbol") or token.get("tokenSymbol") or "",
                    "change_rate": token.get("changeRate") or token.get("priceChangeRate"),
                }
            )
    return {
        "content_id": str(item.get("contentId") or ""),
        "title": item.get("title") or "",
        "content": item.get("content") or item.get("translatedContent") or "",
        "publish_time": item.get("publishTime"),
        "view_count": item.get("viewCount"),
        "like_count": item.get("likeCount") or item.get("twitterLikeCount"),
        "comment_count": item.get("commentNum"),
        "tokens": tokens,
        "tags": [t for t in (item.get("tagList") or []) if isinstance(t, str)],
        "share_url": item.get("shareUrl") or "",
    }


class OkxOrbitClient:
    """OKX 星球只读客户端（用户主页 + 动态）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = (config or {}).get("okx_orbit") or {}
        okx_cfg = (config or {}).get("okx") or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.base_url = str(cfg.get("base_url") or "https://www.okx.com").rstrip("/")
        self.timeout = float(cfg.get("timeout_sec", 15))
        self.cache_ttl = float(cfg.get("cache_ttl_sec", 300))
        self.cache_dir = cfg.get("cache_dir") or os.path.join("data", "orbit_cache")
        proxy_list = okx_cfg.get("proxy_list") or (
            [okx_cfg.get("proxy")] if okx_cfg.get("proxy") else []
        )
        self.proxy = proxy_list[0] if proxy_list else None

    # ---------- public ----------
    def get_profile(self, uid: str, refresh: bool = False) -> Dict[str, Any]:
        """获取星球用户资料与最近动态；失败返回 {"ok": False, "error": ...}。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        uid = str(uid or "").strip()
        if not uid.isdigit():
            return {"ok": False, "error": "invalid_uid"}

        cached = self._load_cache(uid)
        if cached and not refresh and time.time() - float(cached.get("_ts", 0)) < self.cache_ttl:
            return {"ok": True, "source": "cache", **cached["data"]}

        try:
            orbit = self._fetch_orbit(uid)
            data = self._normalize_orbit(uid, orbit)
            self._save_cache(uid, data)
            return {"ok": True, "source": "live", **data}
        except Exception as exc:  # noqa: BLE001 - 只读采集需 fail-safe
            if cached:
                return {"ok": True, "source": "stale_cache", "warning": str(exc), **cached["data"]}
            logger.warning(f"okx_orbit fetch failed uid={uid}: {exc}")
            return {"ok": False, "error": str(exc)}

    def get_feed(self, uid: str, limit: int = 20, refresh: bool = False) -> Dict[str, Any]:
        result = self.get_profile(uid, refresh=refresh)
        if not result.get("ok"):
            return result
        feed = result.get("feed") or []
        return {**result, "feed": feed[: max(1, int(limit))]}

    # ---------- internals ----------
    def _fetch_orbit(self, uid: str) -> Dict[str, Any]:
        url = f"{self.base_url}/orbit/user/{uid}"
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = requests.get(url, headers={"User-Agent": _UA}, proxies=proxies, timeout=self.timeout)
        resp.raise_for_status()
        state = _extract_init_state(resp.text)
        orbit = ((state.get("appContext") or {}).get("initialProps") or {}).get("orbit") or {}
        if not (orbit.get("profileUserInfo") or orbit.get("authorDetail")):
            # 偶发返回空壳 SSR：视为失败，避免把空结果写入缓存
            raise ValueError("orbit_payload_empty")
        return orbit

    @staticmethod
    def _normalize_orbit(uid: str, orbit: Dict[str, Any]) -> Dict[str, Any]:
        prof = orbit.get("profileUserInfo") or {}
        detail = orbit.get("authorDetail") or {}
        cert = (prof.get("certification") or {}).get("topTrader") or {}
        # 动态列表挂在 profileTimeline.contentDataList（顶层 contentDataList 为空）
        posts = orbit.get("contentDataList") or (orbit.get("profileTimeline") or {}).get("contentDataList") or []
        return {
            "uid": prof.get("authorId") or detail.get("authorId") or uid,
            "nickname": detail.get("nickName") or prof.get("uniqueName") or "",
            "bio": detail.get("bio") or prof.get("bio") or "",
            "follower_count": prof.get("followerCount") or detail.get("followerCount"),
            "like_count": prof.get("likeCount"),
            "top_trader": {
                "rank": cert.get("rank"),
                "subtitle": cert.get("subtitle"),
                "sort_by": cert.get("sortBy"),
                "time_span": cert.get("timeSpan"),
                "snapshot_ts": cert.get("snapshotTs"),
            }
            if cert
            else None,
            "feed": [_normalize_post(p) for p in posts[:50]],
        }

    def _cache_path(self, uid: str) -> str:
        return os.path.join(self.cache_dir, f"{uid}.json")

    def _load_cache(self, uid: str) -> Optional[Dict[str, Any]]:
        path = self._cache_path(uid)
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
            return payload if isinstance(payload.get("data"), dict) else None
        except Exception:  # noqa: BLE001 - 缓存损坏按无缓存处理
            return None

    def _save_cache(self, uid: str, data: Dict[str, Any]) -> None:
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(self._cache_path(uid), "w", encoding="utf-8") as fh:
                json.dump({"_ts": time.time(), "data": data}, fh, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - 缓存写入失败不影响返回
            logger.debug(f"okx_orbit cache save failed: {exc}")
