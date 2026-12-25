"""backend/web_search_replay.py — zero-device web search via template replay.

2026-12-25 breakthrough: after passing the captcha ONCE in the shared
chrome, the real search XHR's URL template (captured via CDP Network
domain) replays with ANY keyword - the a_bogus is NOT keyword-bound and
the session trust persists in cookies (headless replay verified).

Template: data/search_xhr_template.json {url, headers} - captured by
scripts/capture_search_xhr.py (or CDP) while a search page is open.

Keyword/offset/count are swapped into the template per query; everything
else (fp/verifyFp/uifid/webid/msToken/a_bogus) is replayed verbatim.
Result: {sec_uid, nickname, unique_id, uid, follower_count, avatar_url}[].

Refresh: when the trust expires (status_code=0 but empty data with
"blocked"-style qc), re-run the capture with one captcha pass.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

import httpx

DATA = Path(__file__).resolve().parent.parent / "data"
TEMPLATE = DATA / "search_xhr_template.json"

_UA_FALLBACK = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36")


def _cookie_jar() -> str:
    """Browser-level cookies of the shared chrome (9222)."""
    import websocket  # websocket-client

    ver = json.loads(_http_json("http://127.0.0.1:9222/json/version"))
    bws = (ver or {}).get("webSocketDebuggerUrl")
    if not bws:
        return ""
    ws = websocket.create_connection(bws, timeout=10)
    try:
        ws.send(json.dumps({"id": 1, "method": "Storage.getCookies",
                            "params": {}}))
        import time
        deadline = time.time() + 10
        while time.time() < deadline:
            m = json.loads(ws.recv())
            if m.get("id") == 1:
                cks = ((m.get("result") or {}).get("cookies")) or []
                return "; ".join(f"{c['name']}={c['value']}" for c in cks
                                 if "douyin.com" in (c.get("domain") or ""))
        return ""
    except Exception:
        return ""
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _http_json(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=8) as r:
        return r.read()


def search_candidates(keyword: str, count: int = 10) -> list[dict]:
    """Web user search via template replay. Raises RuntimeError with
    actionable text when the template is missing or the trust expired."""
    if not TEMPLATE.exists():
        raise RuntimeError(
            "搜索模板缺失 — 在共享 Chrome 里过一次验证码并抓取搜索 XHR (capture_search_xhr)")
    tpl = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    url = tpl["url"]
    # 2026-12-25: byte-level keyword swap. Rebuilding the query via
    # urlencode changes param order and returns only the top user card;
    # keeping the captured bytes and swapping ONLY the keyword substring
    # preserves the full multi-user stream. Keyword is urlencoded in the
    # template; find and replace that exact segment.
    import re as _re
    m = _re.search(r"keyword=([^&]+)", url)
    if not m:
        raise RuntimeError("模板缺少 keyword 参数")
    full = url[:m.start()] + "keyword=" + urllib.parse.quote(keyword) + url[m.end():]

    jar = _cookie_jar()
    headers = {"User-Agent": (tpl.get("headers") or {}).get("User-Agent")
               or _UA_FALLBACK,
               "Referer": f"https://www.douyin.com/search/{urllib.parse.quote(keyword)}"}
    if jar:
        headers["Cookie"] = jar
    r = httpx.get(full, headers=headers, timeout=25, verify=False,
                  follow_redirects=True)
    t = r.text
    # /general/search/stream/ returns chunked JSON: hex length prefix lines
    # then JSON payloads (possibly multiple chunks). Parse the FIRST object
    # with raw_decode (stream may carry trailing chunks).
    # stream may carry multiple chunked JSON objects; parse them ALL
    dec = json.JSONDecoder()
    idx = 0
    blocks_all = []
    while True:
        mm = re.search(r"\{", t[idx:])
        if not mm:
            break
        try:
            d, consumed = dec.raw_decode(t[idx + mm.start():])
        except json.JSONDecodeError:
            break
        blocks_all.extend(d.get("data") or [])
        idx += mm.start() + consumed
    if not blocks_all:
        raise RuntimeError("搜索响应解析失败（会话信任可能已过期）")
    out: dict[str, dict] = {}
    for block in blocks_all:
        # shape: data[i].user_list[].user_info (stream endpoint); also walk
        # data[i].data[] for robustness across variants
        for holder in (block.get("user_list"), block.get("data")):
            items = holder if isinstance(holder, list) else (
                [holder] if isinstance(holder, dict) else [])
            for it in items:
                if not isinstance(it, dict):
                    continue
                ui = it.get("user_info") or it
            sec = ui.get("sec_uid") or ""
            if not sec.startswith("MS4w") or sec in out:
                continue
            av = ((ui.get("avatar_thumb") or {}).get("url_list")) or []
            out[sec] = {
                "sec_uid": sec,
                "nickname": ui.get("nickname") or "",
                "unique_id": ui.get("unique_id") or "",
                "uid": str(ui.get("uid") or ""),
                "follower_count": ui.get("follower_count") or 0,
                "avatar_url": av[0].replace(".heic", ".jpeg") if av else "",
                "signature": (ui.get("signature") or "")[:120],
            }
            if len(out) >= count:
                break
        if len(out) >= count:
            break
    if not out:
        # trust expired (soft refusal) - tell the user how to refresh
        raise RuntimeError(
            "搜索会话信任已过期 — 在面板重过一次验证码并重新抓取搜索 XHR 后即恢复")
    return list(out.values())[:count]
