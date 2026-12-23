"""backend/web_follow_lists.py — logged-in account's follow lists via SPA tab.

The app-domain following/follower list endpoints now require device signing
(2026-11 tightening). Zero-device path: the shared chrome's douyin.com SPA
renders /user/self with follow counters; clicking a counter opens the full
list page; scrolling collects user cards (sec_uid + nickname).

Also provides one-way unfollow detection: following entries whose sec_uid
is absent from the follower list.

Raises RuntimeError with actionable text when the captcha wall is up.
"""
from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from typing import Any

# page-text for the counter prefixes (user-facing DOM strings, allowed)
_PFX = {"following": "\u5173\u6ce8", "follower": "\u7c89\u4e1d"}

_SCROLL_JS = """() => {
    // scroll every scrollable container (the list page nests several;
    // scrolling only the biggest misses the virtualized list body)
    const scs = [...document.querySelectorAll('div')]
        .filter(d => d.scrollHeight > d.clientHeight + 100)
        .sort((a, b) => (b.scrollHeight - b.clientHeight) -
                        (a.scrollHeight - a.clientHeight));
    scs.forEach(d => d.scrollTop = d.scrollHeight);
    window.scrollTo(0, document.body.scrollHeight);
}"""

_CARDS_JS = """() => {
    const out = [];
    document.querySelectorAll('a[href*="/user/MS4w"]').forEach(a => {
        const m = (a.getAttribute('href')||'').match(/user\\/(MS4w[0-9A-Za-z_-]+)/);
        if (m) out.push({sec: m[1],
            nick: (a.closest('li,div[class]')||a).textContent.trim().split('\\n')[0].slice(0,30)});
    });
    return out;
}"""


def _bridge(coro, timeout: float = 1800.0):
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(lambda: asyncio.run(coro)).result(timeout=timeout)


async def _collect_one(kind_prefix: str, max_count: int, max_stalls: int = 10):
    from playwright.async_api import async_playwright

    from .cdp_guard import guarded_connect_async

    users: dict[str, dict] = {}
    async with async_playwright() as pw:
        browser = await guarded_connect_async(pw.chromium, timeout_ms=20000)
        ctx = browser.contexts[0]
        page = await ctx.new_page()
        try:
            await page.goto("https://www.douyin.com/user/self",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(6000)
            title = await page.title()
            if title == "验证码中间页":
                raise RuntimeError("self 页被验证码拦截 — 请先在面板执行一键过验证码")
            clicked = await page.evaluate(
                """(pfx) => {
                    const el = [...document.querySelectorAll('div.A_gLREDy')].find(
                        e => ((e.textContent||'').trim()||'').startsWith(pfx));
                    if (!el) return false;
                    el.click();
                    return true;
                }""", kind_prefix)
            if not clicked:
                raise RuntimeError(f"未找到 {kind_prefix} 计数入口")
            await page.wait_for_timeout(4000)
            stalls = 0
            for _ in range(1500):
                cards = await page.evaluate(_CARDS_JS)
                new = 0
                for c in cards:
                    if c["sec"] not in users:
                        users[c["sec"]] = c
                        new += 1
                if len(users) >= max_count:
                    break
                if new == 0:
                    stalls += 1
                    if stalls >= max_stalls:
                        break
                else:
                    stalls = 0
                await page.evaluate(_SCROLL_JS)
                await page.wait_for_timeout(900)
            return list(users.values())
        finally:
            try:
                await page.close()
            except Exception:
                pass


def follow_lists(max_count: int = 8000) -> dict[str, Any]:
    """Blocking entry: collect following + follower lists and compute
    one-way unfollows (in following, absent from follower).
    Returns {following, follower, one_way, counts}."""
    t0 = time.time()
    following = _bridge(_collect_one(_PFX["following"], max_count))
    follower = _bridge(_collect_one(_PFX["follower"], max_count))
    sec_f = {c["sec"] for c in follower}
    one_way = [c for c in following if c["sec"] not in sec_f]
    return {
        "following": following,
        "follower": follower,
        "one_way": one_way,
        "counts": {"following": len(following), "follower": len(follower),
                   "one_way": len(one_way)},
        "elapsed_s": round(time.time() - t0),
    }


# badge-based one-way scan (2026-12-21): following-list cards carry the
# '已关注' button for one-way and '互相关注' for mutual - precise without
# needing the (web-incomplete) follower list.
_BADGE_COLLECT_JS = """() => {
    const out = [];
    const seen = new Set();
    document.querySelectorAll('a[href*="/user/MS4w"]').forEach(a => {
        const m = (a.getAttribute('href')||'').match(/user\\/(MS4w[0-9A-Za-z_-]+)/);
        if (!m || seen.has(m[1])) return;
        seen.add(m[1]);
        let card = a.parentElement;
        for (let i = 0; i < 4 && card; i++) {
            const t = card.textContent || '';
            if (t.includes('已关注') || t.includes('相互关注')) break;
            card = card.parentElement;
        }
        const t = card ? (card.textContent||'') : '';
        // nickname = text before the follow-state button words
        let nick = (card ? (card.textContent||'') : '');
        nick = nick.split('已关注')[0].split('相互关注')[0]
                   .replace('直播中', '').trim().slice(0, 30);
        out.push({sec: m[1], nick,
                  badge: t.includes('相互关注') ? 'mutual'
                       : t.includes('已关注') ? 'oneway' : 'unknown'});
    });
    return out;
}"""


async def _collect_oneway_badges(max_count: int, on_progress=None):
    from playwright.async_api import async_playwright

    from .cdp_guard import guarded_connect_async

    users: dict[str, dict] = {}
    async with async_playwright() as pw:
        browser = await guarded_connect_async(pw.chromium, timeout_ms=20000)
        ctx = browser.contexts[0]
        page = await ctx.new_page()
        try:
            await page.goto("https://www.douyin.com/user/self",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(6000)
            title = await page.title()
            if title == "验证码中间页":
                raise RuntimeError("self 页被验证码拦截 — 请先在面板执行一键过验证码")
            clicked = await page.evaluate(
                """(pfx) => {
                    const el = [...document.querySelectorAll('div.A_gLREDy')].find(
                        e => ((e.textContent||'').trim()||'').startsWith(pfx));
                    if (!el) return false;
                    el.click();
                    return true;
                }""", _PFX["following"])
            if not clicked:
                raise RuntimeError("未找到关注计数入口")
            await page.wait_for_timeout(4000)
            stalls = 0
            for _ in range(1500):
                cards = await page.evaluate(_BADGE_COLLECT_JS)
                new = 0
                for c in cards:
                    if c["sec"] not in users:
                        users[c["sec"]] = c
                        new += 1
                if on_progress:
                    try:
                        on_progress(len(users))
                    except Exception:
                        pass
                if len(users) >= max_count:
                    break
                if new == 0:
                    stalls += 1
                    if stalls >= 10:
                        break
                else:
                    stalls = 0
                await page.evaluate(_SCROLL_JS)
                await page.wait_for_timeout(900)
            all_users = list(users.values())
            oneway = [c for c in all_users if c["badge"] == "oneway"]
            mutual = [c for c in all_users if c["badge"] == "mutual"]
            unknown = [c for c in all_users if c["badge"] == "unknown"]
            return {"all": all_users, "oneway": oneway,
                    "mutual": mutual, "unknown": unknown}
        finally:
            try:
                await page.close()
            except Exception:
                pass


_LEGACY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "Chrome/120 Safari/537.36")


def _legacy_enrich(sec_uid: str) -> dict:
    """sec_uid -> {unique_id} via iesdouyin legacy API (no device).
    2026-12-21: avatar enrichment dropped (only douyin_id needed).
    Bursts trigger 444 blocks - throttle per call and retry once."""
    try:
        import httpx
        time.sleep(0.4)
        for _attempt in range(2):
            r = httpx.get(
                f"https://www.iesdouyin.com/web/api/v2/user/info/?sec_uid={sec_uid}",
                headers={"User-Agent": _LEGACY_UA}, timeout=10,
                follow_redirects=True, verify=False)
            if r.status_code == 444:
                time.sleep(3)
                continue
            break
        if r.status_code != 200:
            return {}
        body = r.text.lstrip()
        if not body.startswith("{"):
            return {}
        d = json.loads(body)
        if d.get("status_code") != 0:
            return {}
        u = d.get("user_info") or {}
        return {"unique_id": u.get("unique_id") or ""}
    except Exception:
        return {}


_IGNORE_PATH = None


def _ignore_path():
    global _IGNORE_PATH
    if _IGNORE_PATH is None:
        from .config import DATA_DIR
        _IGNORE_PATH = DATA_DIR / "oneway_ignore.json"
    return _IGNORE_PATH


def _load_ignore() -> dict:
    try:
        return json.loads(_ignore_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def ignore_toggle(sec_uid: str, nick: str = "", douyin_id: str = "") -> dict:
    """Add/remove a user from the one-way ignore list (2026-12-21): users
    with long-term one-way follows that should not be re-reported."""
    ig = _load_ignore()
    if sec_uid in ig:
        del ig[sec_uid]
        action = "removed"
    else:
        ig[sec_uid] = {"nick": nick or "", "ts": int(time.time())}
        if douyin_id:
            ig[sec_uid]["douyin_id"] = douyin_id
        action = "added"
    _ignore_path().write_text(json.dumps(ig, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    return {"action": action, "ignore": ig}


# ---- live protocol replay (2026-12-22) ----
# The captured signed headers stay valid for hours; while valid, the panel
# can query the server-side filtered one-way list LIVE (zero device). When
# they expire (sc=10000 repeatedly), the UI asks the user to re-sign on
# device (scroll the list once).

_TEMPLATE_PATH = None


def _template_path():
    global _TEMPLATE_PATH
    if _TEMPLATE_PATH is None:
        from .config import DATA_DIR
        _TEMPLATE_PATH = DATA_DIR / "follow_lists_template.json"
    return _TEMPLATE_PATH


def oneway_live(max_count: int = 8000, on_progress=None) -> dict:
    """LIVE zero-device one-way query via captured signed headers.
    Raises RuntimeError with actionable text when the signature expired."""
    from .config import DATA_DIR
    tpl = json.loads(_template_path().read_text(encoding="utf-8"))
    HDRS = {k: v for k, v in tpl["headers"].items() if v}
    import httpx
    CTX = ssl.create_default_context()
    CTX.check_hostname = False
    CTX.verify_mode = ssl.CERT_NONE
    ignore = _load_ignore()

    url_following = tpl["url_following"]
    out = {}
    mt, off = 0, 0
    t0 = time.time()
    for page in range(300):
        u = re.sub(r"relation_filter_type=\d+", "relation_filter_type=2",
                   url_following)
        u = re.sub(r"max_time=\d+", f"max_time={mt}", u)
        u = re.sub(r"offset=\d+", f"offset={off}", u)
        try:
            rr = httpx.get(u, headers=HDRS, timeout=15, verify=False)
            d = rr.json()
        except Exception as e:
            raise RuntimeError(f"协议请求失败: {str(e)[:80]}")
        sc = d.get("status_code")
        if sc == 10000:
            raise RuntimeError(
                "签名头已过期 — 请真机授权后滚一遍关注列表刷新 (一键流程)")
        if sc != 0:
            raise RuntimeError(f"协议查询失败 sc={sc}")
        items = d.get("followings") or []
        for uu in items:
            sec = uu.get("sec_uid") or ""
            if not sec or sec in out:
                continue
            out[sec] = {"sec": sec, "nick": uu.get("nickname") or "",
                        "douyin_id": uu.get("unique_id") or ""}
        if on_progress:
            try:
                on_progress(len(out))
            except Exception:
                pass
        if not items or not d.get("has_more"):
            break
        if d.get("min_time"):
            mt = d.get("min_time")
        off += len(items)
        time.sleep(0.6)
    one_way = [u for u in out.values() if u["sec"] not in ignore]
    ignored = len(out) - len(one_way)
    # Real total following count (693 from the last full protocol harvest,
    # 2026-12-22): the live query only returns the one-way subset, so len(out)
    # is NOT the total. Read the persisted full list as ground truth.
    try:
        total_following = len(json.loads(
            (DATA_DIR / "following_full.json").read_text(encoding="utf-8")))
    except Exception:
        total_following = len(out)
    return {"one_way": one_way, "ignored_count": ignored,
            "total_following": total_following,
            "oneway_raw": len(out),
            "elapsed_s": round(time.time() - t0)}


def oneway_check(max_count: int = 8000, on_progress=None) -> dict:
    """Entry: live protocol replay if headers valid, else raise with the
    re-sign guidance."""
    return oneway_live(max_count, on_progress)
    """Blocking entry: badge-based one-way unfollow scan (precise). Entries
    carry douyin_id via legacy enrichment. Users on the ignore list
    (long-term one-way follows) are excluded from the one-way results."""
    t0 = time.time()
    r = _bridge(_collect_oneway_badges(max_count, on_progress=on_progress))
    ignore = _load_ignore()

    def _clean(entries, base=0):
        out = []
        for i, c in enumerate(entries):
            if c["sec"] in ignore:
                if on_progress:
                    try:
                        on_progress(base + i + 1)
                    except Exception:
                        pass
                continue
            enriched = _legacy_enrich(c["sec"])
            if on_progress:
                try:
                    on_progress(base + i + 1)
                except Exception:
                    pass
            out.append({"sec": c["sec"],
                        "nick": c.get("nick") or "",
                        "douyin_id": enriched.get("unique_id") or ""})
        return out

    one_way = _clean(r["oneway"], base=len(r["all"]))
    mutual = _clean(r["mutual"], base=len(r["all"]) + len(r["oneway"]))
    unknown = _clean(r["unknown"],
                     base=len(r["all"]) + len(r["oneway"]) + len(r["mutual"]))
    ignored_hits = sum(1 for c in r["oneway"] if c["sec"] in ignore)
    return {"one_way": one_way, "mutual": mutual, "unknown": unknown,
            "ignored_count": ignored_hits,
            "total_following": len(r["all"]),
            "elapsed_s": round(time.time() - t0)}
