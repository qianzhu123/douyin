"""backend/cdp_guard.py — 共享 CDP Chrome (9222) 僵死页签守卫.

根因 (2026-12-06 "我的喜欢"刷新 connect Timeout 180000ms 实测定案):
  playwright connect_over_cdp 在 <ws connected> 之后会对**所有** page target
  逐个 auto-attach + Runtime.enable; 只要有一个 renderer 僵死 (如外部脚本
  遗留的 music.163.com 页签: attach 能通但 Runtime.enable 永不回), 整个
  connect 挂死超时 — 而 HTTP /json/version 依然秒回, cdp_alive 探不出。
  同类事故 2026-11-18: 遗留 live.douyin.com 页签拖死全部 CDP 解析
  (当时在 live_monitor.py 写了第一版清扫, 本模块是它的收编+推广)。

守卫 = 对每个 page target 用裸 WebSocket 发 Runtime.evaluate("1+1"),
max_probe_s 内答不上/答非 '2' 判僵死 (复探一次确认, 防误杀偶发繁忙页),
经 /json/close/{tid} 关闭。健康页签单次探针几十 ms, 预扫对正常路径近零开销。

用法 (替代裸 connect_over_cdp):
  async:  browser = await guarded_connect_async(pw.chromium, timeout_ms=30000)
  sync:   browser = guarded_connect_sync(pw.chromium, timeout_ms=30000)
两者均为 [预扫 → connect → Timeout 则清扫后重试一次]。
非 Timeout 的异常 (如 CDP 进程死亡) 原样抛出, 由调用方既有回退逻辑处理。

注意: trust_env=False — 环境代理 (Clash 7897) 会劫持 127.0.0.1 请求致超时。
"""
from __future__ import annotations

import json
import time

CDP_BASE = "http://127.0.0.1:9222"


# ---- persistent driver runtime (2026-12-21) ----
# Root cause of the recurring "Connection closed while reading from the
# driver": every call spawned a fresh node driver subprocess (start/stop),
# and after enough cycles the backend's spawn broke permanently until
# restart. A module-level runtime keeps ONE driver subprocess alive for the
# backend's lifetime; the per-call connect_over_cdp reuses it.
_PW_RUNTIME: dict = {"pw": None, "lock": None}


def _pw_lock():
    import asyncio as _aio
    if _PW_RUNTIME["lock"] is None:
        _PW_RUNTIME["lock"] = _aio.Lock()
    return _PW_RUNTIME["lock"]


async def get_persistent_pw():
    """Lazily start the shared async_playwright runtime (driver subprocess
    stays up). Returns the running Playwright instance."""
    async with _pw_lock():
        if _PW_RUNTIME["pw"] is None:
            from playwright.async_api import async_playwright
            _PW_RUNTIME["pw"] = await async_playwright().start()
        return _PW_RUNTIME["pw"]


async def reset_persistent_pw():
    """Tear down the shared runtime (driver died) so the next call spawns
    a fresh one."""
    async with _pw_lock():
        pw = _PW_RUNTIME["pw"]
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass
        _PW_RUNTIME["pw"] = None



def _probe_page(ws_url: str, max_probe_s: float) -> bool:
    """单页探针: Runtime.evaluate('1+1') 在限时内答 '2' 即健康。"""
    from websocket import create_connection  # websocket-client

    try:
        ws = create_connection(ws_url, timeout=max_probe_s)
    except Exception:
        return False
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": "1+1",
                                       "returnByValue": True}}))
        deadline = time.time() + max_probe_s
        while time.time() < deadline:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                val = (msg.get("result", {}).get("result", {}) or {}).get("value")
                return val == 2
        return False
    except Exception:
        return False
    finally:
        try:
            ws.close()
        except Exception:
            pass


def sweep_wedged_pages(cdp_base: str = CDP_BASE, max_probe_s: float = 3.0,
                       confirm: bool = True) -> int:
    """探测并关闭共享 CDP Chrome 里僵死的 page target, 返回关闭数。

    confirm=True 时对首轮无应答的页签复探一次再关 (双确认, 防误杀
    偶发繁忙页; 真僵死页两次都无应答, 只多花一轮 max_probe_s)。
    只处理 type=="page"; browser_ui 等 chrome 内部目标 Playwright 会跳过,
    实测无害, 不碰。
    """
    import httpx

    try:
        targets = httpx.get(f"{cdp_base}/json/list", timeout=3,
                            trust_env=False).json()
    except Exception:
        return 0
    suspects: list[tuple[str, str]] = []   # (tid, ws_url)
    for t in targets:
        if t.get("type") != "page":
            continue
        ws_url = t.get("webSocketDebuggerUrl") or ""
        tid = t.get("id") or ""
        if ws_url and tid:
            suspects.append((tid, ws_url))

    failed = [(tid, ws_url) for tid, ws_url in suspects
              if not _probe_page(ws_url, max_probe_s)]
    if confirm:
        failed = [(tid, ws_url) for tid, ws_url in failed
                  if not _probe_page(ws_url, max_probe_s)]

    closed = 0
    for tid, _ws in failed:
        try:
            httpx.get(f"{cdp_base}/json/close/{tid}", timeout=3,
                      trust_env=False)
            closed += 1
        except Exception:
            pass
    return closed


async def guarded_connect_async(chromium=None, cdp_base: str = CDP_BASE,
                                timeout_ms: int = 30000):
    """connect_over_cdp 守卫版 (async_playwright)。

    预扫僵死页签 → connect; Timeout 则清扫 (关僵死页) 后重试一次;
    驱动死亡则重置共享 runtime 再试; 清扫一无所获则原样抛。
    chromium=None 时使用模块级持久 runtime (驱动子进程常驻, 避免
    反复 spawn 导致的 "Connection closed" 死亡螺旋)。
    """
    if chromium is None:
        chromium = (await get_persistent_pw()).chromium
    try:
        sweep_wedged_pages(cdp_base)
    except Exception:
        pass
    try:
        return await chromium.connect_over_cdp(cdp_base, timeout=timeout_ms)
    except Exception as exc:
        msg = str(exc)
        if "Timeout" in msg:
            if sweep_wedged_pages(cdp_base) <= 0:
                raise
            return await chromium.connect_over_cdp(cdp_base, timeout=timeout_ms)
        if "Connection closed while reading from the driver" in msg:
            # dead node driver - reset shared runtime (spawns fresh on next
            # get) and retry with backoff
            import asyncio as _aio
            await reset_persistent_pw()
            chromium = (await get_persistent_pw()).chromium
            for _delay in (0.5, 2.0):
                await _aio.sleep(_delay)
                try:
                    return await chromium.connect_over_cdp(cdp_base,
                                                           timeout=timeout_ms)
                except Exception as _e2:
                    if "Connection closed while reading from the driver" not in str(_e2):
                        raise
            raise


def guarded_connect_sync(chromium, cdp_base: str = CDP_BASE,
                         timeout_ms: int = 30000):
    """connect_over_cdp 守卫版 (sync_playwright), 语义同 guarded_connect_async。"""
    try:
        sweep_wedged_pages(cdp_base)
    except Exception:
        pass
    try:
        return chromium.connect_over_cdp(cdp_base, timeout=timeout_ms)
    except Exception as exc:
        msg = str(exc)
        if "Timeout" in msg:
            if sweep_wedged_pages(cdp_base) <= 0:
                raise
            return chromium.connect_over_cdp(cdp_base, timeout=timeout_ms)
        if "Connection closed while reading from the driver" in msg:
            import time as _t
            for _delay in (0.5, 2.0):
                _t.sleep(_delay)
                try:
                    return chromium.connect_over_cdp(cdp_base, timeout=timeout_ms)
                except Exception as _e2:
                    if "Connection closed while reading from the driver" not in str(_e2):
                        raise
            raise
