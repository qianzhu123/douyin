"""backend/search_users_protocol.py — 主播候选搜索 (协议链优先).

2026-12-19: 面板"搜索主播"原走浏览器通道 (douyin.com 全域验证码墙后不可用)。
接 search_oracle 协议链: 真机 harvest (e161i probe) + oracle 七头, 无浏览器。
搜索深度扫 sec_uid/unique_id/uid, 返回与 SearchCandidate 兼容的 dict 列表。

harvest 失效时抛 RuntimeError (调用方回落浏览器)。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def search_candidates(keyword: str, count: int = 20) -> list[dict]:
    """协议链搜索用户 → [{sec_uid, nickname, douyin_id, uid, follower_count}]."""
    # 2026-12-30: gated like user_query's fallback - the oracle cold-starts
    # frida+aweme per call and popup-loops when the device is absent.
    import os as _os
    if not _os.environ.get("DOUYIN_DEVICE_ORACLE"):
        raise RuntimeError("device oracle disabled (no DOUYIN_DEVICE_ORACLE=1)")
    from backend import search_oracle
    d = search_oracle.search(keyword, count=count)
    found: dict[str, dict] = {}

    def walk(o):
        if isinstance(o, dict):
            s = o.get("sec_uid")
            if s and str(s).startswith("MS4w") and s not in found:
                # avatar: 取 url_list 第一项 (300x300 优先, 回落 168/medium)
                def _avatar(u):
                    # 2026-12-19: CDN 默认给 .heic (Chrome <img> 不支持) —
                    # 换 .jpeg 后缀, CDN 动态转码 (实测 200 image/jpeg)。
                    for k in ("avatar_300x300", "avatar_168x168", "avatar_medium",
                              "avatar_larger", "avatar_thumb"):
                        lst = ((u.get(k) or {}).get("url_list")) or []
                        if lst:
                            return lst[0].replace(".heic", ".jpeg")
                    return ""
                room = o.get("room_id") or o.get("room_id_str") or ""
                found[s] = {
                    "sec_uid": s,
                    "nickname": (o.get("nickname") or o.get("name") or "").strip(),
                    "douyin_id": o.get("unique_id") or o.get("short_id") or "",
                    "unique_id": o.get("unique_id") or o.get("short_id") or "",
                    "uid": str(o.get("uid") or ""),
                    "follower_count": o.get("follower_count") or 0,
                    "avatar_url": _avatar(o),
                    "signature": (o.get("signature") or "")[:120],
                    "following_count": o.get("following_count") or 0,
                    "total_favorited": o.get("total_favorited") or 0,
                    "ip_location": o.get("region") or "",
                    "homepage_url": f"https://www.douyin.com/user/{s}",
                    "live_status": o.get("live_status") or 0,
                    "room_id": str(room) if room else None,
                }
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(d.get("business_data") or d.get("data") or [])
    # 去重 (同 sec_uid 的嵌套出现) + 排除空名
    out = []
    seen_nick = set()
    for u in found.values():
        if not u["nickname"]:
            continue
        key = (u["nickname"], u["douyin_id"])
        if key in seen_nick:
            continue
        seen_nick.add(key)
        out.append(u)
    return out
