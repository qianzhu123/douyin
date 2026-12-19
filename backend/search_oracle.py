"""backend/search_oracle.py — PC-direct douyin search via device oracle.

Chain (device-verified 2026-12-16, sc=0 1.32MB/10 cards):
  1. Harvest fresh bd-ticket-guard client-data for path
     /aweme/v2/search/general/single/ from the live app (e161i probe) —
     it binds (ticket,path,timestamp) ONLY, NOT the query; ~seconds lifespan.
  2. Oracle-sign the full request url via metasec 0x2e01c0 (sign_client.py).
  3. Send GET v2/search/general/single/ with: captured header family +
     oracle seven heads + query params. hit_shark bypassed.

Prereqs: device awake, douyin in feed/search foreground, frida-server up,
  adb forward tcp:9421 tcp:27042, probe e161i_fullhdr.js attached and a
  search performed in-app (harvest step), sign_client oracle attachable.

Discipline: read-only endpoint.
"""
from __future__ import annotations

import base64
import json
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

LAB = Path(r"D:\code\android\androidre\douyin")
CAPTURE = Path(r"D:\code\myweb\douyin\tmp\e161i_capture.json")
sys.path.insert(0, str(LAB / "tools"))

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = ("com.ss.android.ugc.aweme/400701 (Linux; U; Android 11; zh_CN; "
      "Pixel 2 XL; Build/RP1A.201005.004.A1)")
SID = ("576d9aec4fe18aa0b54de7c3568440100463a0cf5eedd34dd30e7391f3f0e9e8be9dcb8ea036"
       "1018e7e24282bd5d72586658dee105aa58d051f15ee5ac34ac32217ea344b2b01428e1c13bc"
       "0696f81e8c20d1f623597ef0a5951ba85c34a43f72cde79e0c2703caa60feddf6006b3c707a"
       "feb2d6bf281e34ff57339fbdea19b9bd0")
IID = "7716414468342744633"


def _oracle_heads(url: str) -> dict:
    from sign_client import SignOracle
    orc = SignOracle()
    try:
        r = orc.sign(url, f"install_id={IID}\r\nsessionid={SID}")
        if "heads" not in r:
            raise ValueError(f"oracle sign failed: {r}")
        return r["heads"]
    finally:
        orc.detach()


def search(keyword: str, count: int = 10) -> dict:
    """Search via oracle chain. Returns parsed response dict.

    Raises ValueError when the harvest capture is missing/stale — re-run the
    e161i probe + one in-app search to refresh, then retry within seconds.
    """
    if not CAPTURE.exists():
        raise ValueError(f"no harvest capture at {CAPTURE} — run e161i probe "
                         "and do one in-app search first")
    cap = json.loads(CAPTURE.read_text(encoding="utf-8"))
    # freshness: client-data timestamp must be recent
    cd = cap["headers"].get("bd-ticket-guard-client-data", "")
    pad = cd + "=" * (-len(cd) % 4)
    meta = json.loads(base64.b64decode(pad).decode("utf-8", "replace"))
    age = time.time() - meta["timestamp"]
    if age > 1800:
        # 2026-12-19: 闸门改为警告不阻断 — 实测 695s/2121s 龄仍有效, 是否
        # 过期只有服务器知道 (hit_shark/2483 才是真信号), 让请求自己试。
        print(f"[search_oracle] harvest client-data is {age:.0f}s old "
              f"(>1800s) — trying anyway, refresh if hit_shark",
              file=sys.stderr)

    q = urllib.parse.parse_qs(urllib.parse.urlparse(cap["url"]).query)
    params = {k: v[0] for k, v in q.items()}
    params.update({
        "query": keyword, "count": str(count), "offset": "0",
        "search_channel": "aweme_general", "search_source": "normal_search",
        "sort_type": "0", "publish_time": "0", "is_filter_search": "0",
        "query_correct_type": "0", "from_group_id": "",
        "search_id": f"{int(time.time() * 1000)}7000000000000000000",
        "enter_from": "search_page", "list_type": "multi",
        "need_filter_warning": "0", "ts": str(int(time.time())),
        "_rticket": str(int(time.time() * 1000)),
    })
    url = ("https://aweme.snssdk.com/aweme/v2/search/general/single/?"
           + urllib.parse.urlencode(params))
    headers = dict(cap["headers"])
    headers["User-Agent"] = UA
    headers.update(_oracle_heads(url))
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=25, context=CTX) as r:
        d = json.loads(r.read())
    if d.get("status_code") not in (0, None):
        raise ValueError(f"search sc={d.get('status_code')} "
                         f"{(d.get('status_msg') or '')[:60]}")
    # nil check: hit_shark means trust gate refused
    cfg = d.get("business_config") or {}
    nil = cfg.get("search_nil_info") or d.get("search_nil_info") or {}
    if "hit_shark" in str(nil):
        raise ValueError("hit_shark — trust gate refused (capture too stale?)")
    return d


def extract_videos(d: dict) -> list[dict]:
    """Response → [{aweme_id, desc, digg_count, author_nickname}]."""
    out, seen = [], set()

    def walk(o):
        if isinstance(o, dict):
            aid = o.get("aweme_id")
            if aid and aid not in seen:
                seen.add(aid)
                st = o.get("statistics") or {}
                au = o.get("author") or {}
                out.append({
                    "aweme_id": str(aid),
                    "desc": (o.get("desc") or "").strip(),
                    "digg_count": st.get("digg_count") or 0,
                    "author_nickname": au.get("nickname") or "",
                })
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(d.get("business_data") or d.get("data") or [])
    return out


if __name__ == "__main__":
    kw = sys.argv[1] if len(sys.argv) > 1 else "美食"
    d = search(kw)
    vids = extract_videos(d)
    print(f"[search_oracle] '{kw}' → {len(vids)} videos")
    for v in vids[:10]:
        print(f"  {v['aweme_id']} | digg {v['digg_count']:>9} | {v['desc'][:40]}")
