"""backend/small_streamer_scan.py — 小主播宠粉红包直播间扫描器.

需求 (2026-12-19 用户定论): 大主播发红包概率小且秒被抢完, 目标 = 观众少的
直播间发的宠粉红包。

链路 (全部无真机依赖):
  1. 发现: CDP Chrome (9222) 开 live.douyin.com 首页/分区, 采直播间卡片
     (room_id + 标题 + 观众数)。live.douyin.com 实测无验证码墙 (12-19)。
  2. 筛选: 观众数 <= max_viewers (默认 500) 的小主播房。
  3. 监听: 每房挂 e155 观众级 ws (webcast/im/push/v2, lab 配方, 不进房) —
     WebcastCreateRedPacketMessage (宠粉红包) / WebcastLuckyBoxMessage (福袋)
     实时推送, bonus_type 区分宠粉/普通。
  4. 通知: 复用 redpacket_monitor 的 toast + 事件流。

用法 (独立扫描会话):
    from backend.small_streamer_scan import scan_once
    rooms = scan_once(max_viewers=500, listen_seconds=120)

纪律: ws 是观众级推送通道与手动开网页一致; 房间采集只读 DOM; 挂载失败
指数退避; 拒绝码即停。
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

LAB = Path(r"D:\code\android\androidre\douyin")
PY_TOOLS = r"D:\tools\Dev\Runtime\uvenvs\tools\Scripts\python.exe"
WS_CATCHER = LAB / "tools" / "e155_pk_ws.py"
LAB_ROOT = str(LAB)


def _cdp_alive() -> bool:
    try:
        import httpx
        return httpx.get("http://127.0.0.1:9222/json/version", timeout=2).status_code == 200
    except Exception:
        return False


def _parse_viewers(text: str) -> int:
    """卡片文本尾部观众数 ('...@主播 5075' → 5075; '1.2万' → 12000)."""
    m = re.search(r'(\d+(?:\.\d+)?)\s*(万)?\s*$', text)
    if not m:
        return -1
    v = float(m.group(1))
    if m.group(2):
        v *= 10000
    return int(v)


def fetch_rooms(max_viewers: int = 500, browse_tabs: int = 3) -> list[dict]:
    """CDP 开 live.douyin.com 采直播间卡片, 过滤小主播房.

    browse_tabs: 滚动/切换分类次数 (每次约多 15-20 房)。
    返回 [{rid, title, anchor, viewers}] 按观众数升序 (最小的在前)。
    """
    from backend.cdp_guard import guarded_connect_async
    from playwright.async_api import async_playwright

    async def _run() -> list[dict]:
        pw = await async_playwright().start()
        rooms: dict[str, dict] = {}
        try:
            browser = await guarded_connect_async(pw.chromium)
            ctx = browser.contexts[0]
            page = await ctx.new_page()
            try:
                await page.goto("https://live.douyin.com/",
                                wait_until="domcontentloaded", timeout=20000)
                time.sleep(4)
                for tab in range(browse_tabs):
                    batch = await page.evaluate(
                        """() => {
                            const out = [];
                            document.querySelectorAll('a[href*="live.douyin.com/"]')
                                .forEach(a => {
                                    const m = (a.href || '')
                                        .match(/live\\.douyin\\.com\\/(\\d+)/);
                                    if (!m) return;
                                    const t = (a.innerText || '')
                                        .replace(/\\s+/g, ' ').trim();
                                    if (t.length > 3) out.push({rid: m[1], text: t});
                                });
                            return out;
                        }""")
                    for r in batch:
                        if r["rid"] not in rooms:
                            rooms[r["rid"]] = r
                    if tab < browse_tabs - 1:
                        # 滚动加载更多分类卡
                        await page.evaluate(
                            "window.scrollBy(0, document.body.scrollHeight * 0.6)")
                        time.sleep(2)
            finally:
                await page.close()  # 铁律: 自己开的页签用完关
        finally:
            await pw.stop()

        out = []
        for rid, r in rooms.items():
            # 文本形如 "标题 正在直播 @主播名 观众数"
            m_anchor = re.search(r'@([^\s@]+)', r["text"])
            viewers = _parse_viewers(r["text"])
            title = re.sub(r'@?[^\s@]+$', '', r["text"]).strip()
            out.append({"rid": rid, "title": title[:60],
                        "anchor": (m_anchor.group(1) if m_anchor else ""),
                        "viewers": viewers})
        small = [r for r in out if 0 <= r["viewers"] <= max_viewers]
        small.sort(key=lambda r: r["viewers"])
        return small

    return asyncio.run(_run())


def listen_rooms(rooms: list[dict], seconds: int = 120) -> list[dict]:
    """对小主播房批量 im/fetch 轮询 (HTTP, 无 ws), 返回红包/福袋事件.

    2026-12-19: e155 web ws 已被风控 (零推送), 改用 App 同族 HTTP 通道
    (live_im_fetch, history+fetch cursor 链, 实测 51 轮 0 错误)。
    头族来自 e165b probe harvest (client-data 时效分钟级, 过期重抓)。
    """
    from backend import live_im_fetch
    events: list[dict] = []
    target_methods = ("WebcastCreateRedPacketMessage", "WebcastLuckyBoxMessage",
                      "WebcastLotteryEventNewMessage")

    def scan_one(room: dict, seconds: int) -> None:
        rid = room["rid"]
        cursor = live_im_fetch.fetch_history(rid)
        if not cursor:
            return
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                r = live_im_fetch.fetch_incremental(rid, cursor)
                if "error" in r:
                    return
                cursor = r["cursor"]
                for item in r["raw"]:
                    method = ((item.get("common") or {}).get("method")) or ""
                    if method in target_methods:
                        ev = {"room_id": rid, "anchor": room.get("anchor"),
                              "viewers": room.get("viewers"),
                              "method": method, "item": item}
                        events.append(ev)
                        print(f"[PACKET] {room.get('anchor')} "
                              f"({room.get('viewers')}人): {method}", flush=True)
                time.sleep(r.get("interval_ms", 1000) / 1000)
            except Exception:
                return

    threads = []
    import threading
    for room in rooms:
        t = threading.Thread(target=scan_one, args=(room, seconds), daemon=True)
        t.start()
        threads.append(t)
        time.sleep(0.5)  # 挂载间隔
    for t in threads:
        t.join(timeout=seconds + 10)
    return events


def scan_once(max_viewers: int = 500, listen_seconds: int = 120,
              browse_tabs: int = 3) -> dict:
    """一次完整扫描: 发现 → 筛选 → 监听 → 事件."""
    rooms = fetch_rooms(max_viewers=max_viewers, browse_tabs=browse_tabs)
    events = listen_rooms(rooms, seconds=listen_seconds) if rooms else []
    return {"scanned": len(rooms), "rooms": rooms,
            "packet_events": events,
            "ts": time.time()}


if __name__ == "__main__":
    mv = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    secs = int(sys.argv[2]) if len(sys.argv) > 2 else 120
    out = scan_once(max_viewers=mv, listen_seconds=secs)
    print(json.dumps({"scanned": out["scanned"],
                      "events": len(out["packet_events"]),
                      "rooms": out["rooms"][:20]},
                     ensure_ascii=False, indent=1))
