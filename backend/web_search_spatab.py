"""backend/web_search_spatab.py — zero-device user search via a healthy
douyin.com SPA tab in the shared CDP chrome.

The web search chain needs a runtime SPA session (real msToken + SDK state),
which only exists in a tab where douyin.com actually loaded (the captcha
recovery flow produces one). This module:
  1. finds (or opens) a douyin.com SPA tab in the shared chrome
  2. runs the user search from INSIDE that tab (cookies + SDK sign included)
  3. extracts user cards (unique_id / nickname / sec_uid / numeric uid)
  4. returns SearchCandidate-shaped dicts for the panel

If the tab shows the captcha page, raises RuntimeError telling the caller to
run the captcha recovery flow first (panel one-click button exists).
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
from typing import Any

CDP_TIMEOUT_MS = 20000
_NAV_TIMEOUT_MS = 30000


def _bridge(coro, timeout: float = 120.0):
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(lambda: asyncio.run(coro)).result(timeout=timeout)


def _is_captcha(title: str) -> bool:
    return title == "验证码中间页"


async def _run_search(keyword: str, count: int) -> list[dict[str, Any]]:
    from playwright.async_api import async_playwright

    from .cdp_guard import guarded_connect_async

    results: list[dict[str, Any]] = []
    async with async_playwright() as pw:
        browser = await guarded_connect_async(pw.chromium,
                                              timeout_ms=CDP_TIMEOUT_MS)
        ctx = browser.contexts[0]
        # prefer an existing douyin.com SPA tab; else open a new one
        page = None
        for p in ctx.pages:
            u = p.url or ""
            if u.startswith("https://www.douyin.com/") and "live." not in u:
                page = p
                break
        own = False
        if page is None:
            page = await ctx.new_page()
            own = True
        try:
            t = await page.title()
            if _is_captcha(t):
                raise RuntimeError(
                    "当前 douyin.com 页签被验证码拦截 — 先点面板的「一键弹窗过验证码」")
            url = (f"https://www.douyin.com/search/{keyword}?type=user")
            if not page.url.startswith("https://www.douyin.com"):
                await page.goto(url, wait_until="domcontentloaded",
                                timeout=_NAV_TIMEOUT_MS)
                await page.wait_for_timeout(4000)
                t = await page.title()
                if _is_captcha(t):
                    raise RuntimeError(
                        "搜索页被验证码拦截 — 先点面板的「一键弹窗过验证码」")
            # in-page XHR to the search API (same-origin, session included)
            js = """async (args) => {
                const [kw, count] = args;
                const q = 'keyword=' + encodeURIComponent(kw) +
                    '&search_channel=aweme_user_web&sort_type=0' +
                    '&publish_time=0&offset=0&count=' + count +
                    '&search_source=normal_search&query_correct_type=1' +
                    '&is_filter_search=0&from_group_id=&pc_client_type=1' +
                    '&version_code=170400&version_prefix=1704' +
                    '&cookie_enabled=true&screen_width=800&screen_height=900' +
                    '&browser_language=zh-CN&browser_platform=Win32' +
                    '&browser_name=Chrome&browser_version=120.0.0.0';
                // let the page's own SDK sign the request if present
                let extra = '';
                try {
                    if (window.byted_acrawler &&
                        typeof window.byted_acrawler.frontierSign === 'function') {
                        const full = 'https://www.douyin.com/aweme/v1/web/discover/search/?' + q;
                        const s = window.byted_acrawler.frontierSign(full);
                        const ab = s['X-Bogus'] || Object.values(s)[0] || '';
                        extra = '&X-Bogus=' + ab;
                    }
                } catch (e) {}
                const r = await fetch('/aweme/v1/web/discover/search/?' + q + extra,
                                      {credentials: 'include'});
                const t = await r.text();
                if (!t) return {blocked: true};
                try { return JSON.parse(t); } catch (e) { return {raw: t.slice(0, 100)}; }
            }"""
            res = await page.evaluate(js, [keyword, count])
            if res.get("blocked"):
                raise RuntimeError(
                    "页内请求被拒 (无 SPA 签名上下文) — 请通过验证码后整页导航一次搜索页")
            flat = []
            for block in (res.get("data") or []):
                flat.extend(block.get("user_list") or [])
            for u in flat:
                ui = u.get("user_info") or u
                sec = ui.get("sec_uid") or ""
                if not str(sec).startswith("MS4w"):
                    continue
                av = ui.get("avatar_thumb") or {}
                av_urls = av.get("url_list") or []
                results.append({
                    "sec_uid": sec,
                    "nickname": ui.get("nickname") or "",
                    "douyin_id": ui.get("unique_id") or ui.get("short_id") or "",
                    "uid": str(ui.get("uid") or ui.get("user_id") or ""),
                    "follower_count": ui.get("follower_count"),
                    "avatar": av_urls[0].replace(".heic", ".jpeg") if av_urls else "",
                })
            return results
        finally:
            if own:
                try:
                    await page.close()
                except Exception:
                    pass


def spa_search(keyword: str, count: int = 12) -> list[dict[str, Any]]:
    """Blocking entry: search users via the healthy SPA tab. Raises
    RuntimeError with actionable text when the captcha flow is required."""
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    return _bridge(_run_search(keyword, count))
