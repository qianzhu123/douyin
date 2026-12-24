# tmp tool: zero-driver sec_uid -> numeric uid via the shared headless
# chrome SPA. Opens douyin.com/user/<sec>, reads the embedded user store
# (RENDER_DATA / router data), extracts uid, closes page. Uses raw CDP
# websocket (websocket-client), NO playwright driver, NO device.
import json
import sys
import time
import urllib.parse
import urllib.request

import websocket

CDP = "http://127.0.0.1:9222"


def _cdp_js(ws, expr, timeout_s=20):
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                        "params": {"expression": expr, "returnByValue": True,
                                   "awaitPromise": True}}))
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        m = json.loads(ws.recv())
        if m.get("id") == 1:
            return (m.get("result", {}).get("result", {}) or {}).get("value")
    return None


def sec_to_uid_via_spa(sec_uid: str) -> str | None:
    """Open the profile page in the shared chrome, scrape the numeric uid."""
    # open a fresh tab
    req = urllib.request.Request(
        CDP + "/json/new?" + urllib.parse.quote(
            f"https://www.douyin.com/user/{sec_uid}", safe=""),
        method="PUT")
    tab = json.loads(urllib.request.urlopen(req, timeout=15).read())
    tab_id = tab.get("id")
    ws = None
    try:
        time.sleep(6)  # SPA render
        ws = websocket.create_connection(tab["webSocketDebuggerUrl"],
                                         timeout=20)
        val = _cdp_js(ws, """
(() => {
  const t = document.documentElement.innerHTML;
  let m = t.match(/"uid":"(\\d{6,})"/) || t.match(/"idStr":"(\\d{6,})"/)
        || t.match(/"user_id":"(\\d{6,})"/);
  if (m) return m[1];
  // React store fallback
  try {
    const r = window.__ROUTER_DATA__ || window.__INIT_PROPS__;
    const s = JSON.stringify(r || {});
    m = s.match(/"uid":"(\\d{6,})"/);
    if (m) return m[1];
  } catch (e) {}
  return null;
})()""")
        return val
    except Exception:
        return None
    finally:
        try:
            if ws:
                ws.close()
        except Exception:
            pass
        try:
            urllib.request.urlopen(f"{CDP}/json/close/{tab_id}", timeout=8)
        except Exception:
            pass


if __name__ == "__main__":
    sec = sys.argv[1]
    print(sec_to_uid_via_spa(sec))
