"""backend/oracle_reads.py — oracle read endpoints (sec_uid resolve, pay grade).

2026-12-18/19 device-verified. Fail-closed when device chain unavailable.
"""
from __future__ import annotations

import json
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BS = chr(92)
LAB = Path("D:" + BS + "code" + BS + "android" + BS + "androidre" + BS + "douyin")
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
JAR = f"install_id={IID}" + chr(13) + chr(10) + f"sessionid={SID}"
FRESH_HEADERS = LAB / "logs" / "e125_parsed_headers.json"

_BASE = dict(publish_video_strategy_type=2, version_code=400700, app_name="aweme",
             aid=1128, device_platform="android", channel="huawei_1128_64",
             device_type="Pixel 2 XL", device_brand="google", os_version=11,
             os_api=30, ts=0, device_id="5967213509056", iid=IID,
             cdid="61eafaf6-6a6b-4423-bf00-bfa1b53b1fb5")


_ORC = None      # module-level SignOracle singleton (attach is ~7s, reuse it)
_ORC_LOCK = None


def _oracle_lock():
    global _ORC_LOCK
    if _ORC_LOCK is None:
        import threading as _th
        _ORC_LOCK = _th.Lock()
    return _ORC_LOCK


def _get_oracle():
    """Shared oracle instance; re-attaches only when dead. (2026-12-20:
    per-call attach+detach cost 7-9s on every oracle request.)"""
    global _ORC
    with _oracle_lock():
        if _ORC is None:
            from sign_client import SignOracle
            try:
                _ORC = SignOracle()
            except Exception:
                # device attach can time out on first attempt - retry once
                time.sleep(2)
                _ORC = SignOracle()
        return _ORC


def _oracle_heads(url):
    orc = _get_oracle()
    r = orc.sign(url, JAR, timeout=20)  # first sign after attach can be slow
    if "heads" not in r:
        # stale attach - reset and retry once
        global _ORC
        with _oracle_lock():
            try:
                orc.detach()
            except Exception:
                pass
            from sign_client import SignOracle
            _ORC = SignOracle()
            orc = _ORC
        r = orc.sign(url, JAR, timeout=20)
    if "heads" not in r:
        raise ValueError(f"oracle sign failed: {r}")
    return r["heads"]


def _send(url):
    fresh = json.loads(FRESH_HEADERS.read_text(encoding="utf-8"))
    headers = dict(fresh)
    headers["User-Agent"] = UA
    headers.update(_oracle_heads(url))
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
        return json.loads(r.read())


def resolve_uid_oracle(sec_uid):
    """sec_uid -> uid via profile/other. None on failure."""
    q = dict(_BASE)
    q["ts"] = int(time.time())
    q["sec_user_id"] = sec_uid
    q["source_type"] = 4
    url = ("https://aweme.snssdk.com/aweme/v1/user/profile/other/?"
           + urllib.parse.urlencode(q))
    d = _send(url)
    u = (d.get("user") or {}) if isinstance(d, dict) else {}
    uid = u.get("uid") or u.get("id_str") or u.get("id")
    return str(uid) if uid else None


def profile_oracle(sec_uid):
    """Full profile via oracle. None on fail."""
    q = dict(_BASE)
    q["ts"] = int(time.time())
    q["sec_user_id"] = sec_uid
    q["source_type"] = 4
    url = ("https://aweme.snssdk.com/aweme/v1/user/profile/other/?"
           + urllib.parse.urlencode(q))
    d = _send(url)
    u = (d.get("user") or {}) if isinstance(d, dict) else {}
    return u or None


def pay_grade_oracle(uid):
    """Pay grade via oracle (webcast/user/). Returns dict or None."""
    q = dict(_BASE)
    q["ts"] = int(time.time())
    q["target_uid"] = str(uid)
    q["user_open_id"] = str(uid)
    q["packed_level"] = 2
    q["with_host_info"] = 0
    url = "https://webcast.amemv.com/webcast/user/?" + urllib.parse.urlencode(q)
    d = _send(url)
    if not isinstance(d, dict) or d.get("status_code") not in (0, None):
        return None
    data = d.get("data") if isinstance(d.get("data"), dict) else d
    u = data.get("user") or data
    if not u:
        return None
    pg = u.get("pay_grade") or {}
    av = (u.get("avatar_medium") or u.get("avatar_thumb") or {})
    av_urls = av.get("url_list") or []
    # 与 pay_grade_of (unidbg 版) 同形状: 前端读 pay_level/grade_min/avatar
    return {"uid": str(u.get("id_str") or u.get("id") or uid),
            "sec_uid": u.get("sec_uid") or "",
            "nickname": u.get("nickname"),
            "avatar": av_urls[0] if av_urls else (av.get("uri") or ""),
            "pay_level": pg.get("level"),
            "total_diamond": pg.get("total_diamond_count"),
            "grade_min": pg.get("this_grade_min_diamond"),
            "grade_max": pg.get("this_grade_max_diamond")}
