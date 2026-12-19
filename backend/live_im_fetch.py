"""backend/live_im_fetch.py — 直播间消息 HTTP 轮询通道 (无真机依赖).

2026-12-19 打通 (e165 轮): web 观众级 ws (e155) 已被风控静默零推送,
但 App 同族 HTTP 通道 PC 直发有效:
  1. history: GET /webcast/im/fetch/v2/history/ (进房, 头族路径绑定)
  2. fetch:   GET /webcast/im/fetch/ (增量, internal_ext=cursor 链)
实测: 200 真响应, cursor 链滚动, fetch_interval=1000ms。

头族来源: 真机 probe (e165b) 抓 App 进直播间的 history 请求 — 每房间
只需 harvest 一次 (client-data 绑 path+timestamp, 时效分钟级)。
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = ("com.ss.android.ugc.aweme/400701 (Linux; U; Android 11; zh_CN; "
      "Pixel 2 XL; Build/RP1A.201005.004.A1)")
HARVEST = Path(r"D:\code\myweb\douyin\tmp\e165_im_captures.json")


def _headers() -> dict:
    caps = json.loads(HARVEST.read_text(encoding="utf-8"))
    h = dict(caps[0]["headers"])
    h["User-Agent"] = UA
    return h


def _refresh_ts(params: dict) -> dict:
    params["_rticket"] = str(int(time.time() * 1000))
    params["ts"] = str(int(time.time()))
    return params


def fetch_history(room_id: str) -> str | None:
    """进房历史 → 返回初始 cursor. None = 头族过期/失败."""
    caps = json.loads(HARVEST.read_text(encoding="utf-8"))
    q = urllib.parse.parse_qs(urllib.parse.urlparse(caps[0]["url"]).query)
    params = {k: v[0] for k, v in q.items()}
    params["room_id"] = str(room_id)
    _refresh_ts(params)
    url = "https://webcast.amemv.com/webcast/im/fetch/v2/history/?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
            body = r.read()
    except Exception:
        return None
    if len(body) < 10 or body[0] != 0x12:
        return None  # protobuf:  = field 2 (cursor string)
    # parse protobuf cursor: field2 = "t-<ms>_h-1"
    try:
        # protobuf: body[0]=tag(0x12), body[1]=len, cursor=body[2:2+len]
        ln = body[1]
        cursor = body[2:2 + ln].decode("utf-8", "replace")
        return cursor if cursor else None
    except Exception:
        return None


def fetch_incremental(room_id: str, cursor: str) -> dict:
    """增量拉取: internal_ext=cursor → {cursor, messages[raw protobuf strings]}."""
    caps = json.loads(HARVEST.read_text(encoding="utf-8"))
    q = urllib.parse.parse_qs(urllib.parse.urlparse(caps[0]["url"]).query)
    params = {k: v[0] for k, v in q.items()}
    params["room_id"] = str(room_id)
    params["internal_ext"] = cursor
    params["cursor"] = cursor
    _refresh_ts(params)
    url = "https://webcast.amemv.com/webcast/im/fetch/?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
            d = json.loads(r.read())
    except Exception as e:
        return {"error": str(e)[:100]}
    return {"cursor": (d.get("extra") or {}).get("cursor") or cursor,
            "interval_ms": (d.get("extra") or {}).get("fetch_interval", 1000),
            "raw": d.get("data") or []}


def poll_room(room_id: str, seconds: int = 60, on_message=None) -> dict:
    """轮询一个直播间 seconds 秒. on_message(method, raw) 回调."""
    cursor = fetch_history(room_id)
    if not cursor:
        return {"ok": False, "reason": "history fetch failed (harvest stale?)"}
    deadline = time.time() + seconds
    stats = {"polls": 0, "errors": 0}
    while time.time() < deadline:
        try:
            r = fetch_incremental(room_id, cursor)
            if "error" in r:
                stats["errors"] += 1
                if stats["errors"] > 3:
                    return {"ok": False, "stats": stats}
                time.sleep(2)
                continue
            cursor = r["cursor"]
            stats["polls"] += 1
            for item in r["raw"]:
                # item 结构: protobuf json 或 base64 payload — 需要解码层
                if on_message:
                    on_message(item)
            time.sleep(r["interval_ms"] / 1000)
        except Exception:
            stats["errors"] += 1
            time.sleep(2)
    return {"ok": True, "stats": stats}


if __name__ == "__main__":
    import sys
    rid = sys.argv[1] if len(sys.argv) > 1 else "7720820070985386761"
    cursor = fetch_history(rid)
    print("history cursor:", cursor)
    if cursor:
        r = fetch_incremental(rid, cursor)
        print("incremental:", json.dumps({k: v for k, v in r.items() if k != "raw"},
                                         ensure_ascii=False)[:300])
