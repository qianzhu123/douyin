"""backend/sec2uid_spa.py — zero-device sec_uid -> numeric uid via the
shared headless chrome SPA (2026-12-24).

The legacy iesdouyin card has no numeric uid, and aweme profile/other needs
a signature. But the douyin.com profile SPA's XHR payload pairs sec_uid
with uid for ANY user. We drive the already-running shared chrome (9222)
over raw CDP websocket (no playwright driver, no device, no signature),
capture the profile XHR, and return the paired uid.

Costs one page load (~5-8s). Results must be persisted by the caller into
the alias cache so each user is resolved at most once.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request

import websocket

CDP = "http://127.0.0.1:9222"
_UID_RE = re.compile(r'"uid":"(\d{8,})"')


def sec_to_uid_spa(sec_uid: str, timeout_s: float = 30.0) -> str | None:
    """Numeric uid for sec_uid, or None when chrome/page/XHR all fail."""
    if not sec_uid or not sec_uid.startswith("MS4w"):
        return None
    tab_id = None
    ws = None
    try:
        req = urllib.request.Request(
            CDP + "/json/new?" + urllib.parse.quote(
                f"https://www.douyin.com/user/{sec_uid}", safe=""),
            method="PUT")
        tab = json.loads(urllib.request.urlopen(req, timeout=15).read())
        tab_id = tab["id"]
        ws = websocket.create_connection(tab["webSocketDebuggerUrl"],
                                         timeout=timeout_s)
        ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
        ws.send(json.dumps({"id": 2, "method": "Page.reload",
                            "params": {"ignoreCache": True}}))
        pending: list[int] = []
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                m = json.loads(ws.recv())
            except Exception:
                break
            meth = m.get("method")
            if meth == "Network.loadingFinished":
                pending.append(m["params"]["requestId"])
            elif meth == "Network.loadingFailed":
                if m["params"].get("requestId") in pending:
                    pending.remove(m["params"]["requestId"])
            # drain finished bodies before waiting for more events
            while pending:
                rid = pending.pop(0)
                ws.send(json.dumps({"id": 100,
                                    "method": "Network.getResponseBody",
                                    "params": {"requestId": rid}}))
                # the reply for id 100 comes on a later recv; handle inline
                while True:
                    r = json.loads(ws.recv())
                    if r.get("id") == 100:
                        break
                    if r.get("method") == "Network.loadingFinished":
                        pending.append(r["params"]["requestId"])
                body = ((r.get("result") or {}).get("body") or "")
                if sec_uid[:32] in body:
                    um = _UID_RE.search(body)
                    if um:
                        return um.group(1)
        return None
    except Exception:
        return None
    finally:
        try:
            if ws:
                ws.close()
        except Exception:
            pass
        if tab_id:
            try:
                urllib.request.urlopen(f"{CDP}/json/close/{tab_id}",
                                       timeout=8)
            except Exception:
                pass
