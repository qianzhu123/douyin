"""backend/cdp_captcha.py — CDP Chrome 验证码检测与有头恢复助手.

死结 (2026-12-19 实测): 9222 常驻 Chrome 是 headless 启动的, douyin.com
风控弹"验证码中间页"时用户根本看不到窗口, 人工点不了 → 搜索/登录链路
死锁。本模块:
  1. detect(): 探测当前页签是否有验证码中间页 (title 精确匹配)。
  2. restart_headed(): 杀 9222 Chrome → 以**有头**方式重启 (同 profile,
     同调试端口) → 用户人工点验证码 → cookie 落回 profile。
  3. reheadless(): 验证过后再切回 headless (可选, 面板日常跑 headless)。

纪律: 只动 9222 占用的 Chrome 进程 (按 user-data-dir 判别), 不碰用户自己
的 Chrome; 窗口位置固定在屏幕左上而非 -32000, 用户可见。
"""
from __future__ import annotations

import httpx
import json
import subprocess
import time
from pathlib import Path

CDP = "http://127.0.0.1:9222"
CHROME = (Path("C:/Program Files/Google/Chrome/Application/chrome.exe"))
PROFILE = Path(r"D:\code\myweb\douyin\external\douyin-user-search\douyin_profile")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0")


def cdp_alive(timeout: float = 2.0) -> bool:
    try:
        return httpx.get(f"{CDP}/json/version", timeout=timeout).status_code == 200
    except Exception:
        return False


def detect_captcha() -> dict:
    """扫描全部页签, 返回 {captcha: bool, pages: [{title, url}]}."""
    try:
        tabs = httpx.get(f"{CDP}/json/list", timeout=3).json()
    except Exception:
        return {"captcha": False, "pages": [], "cdp": False}
    pages = [{"title": t.get("title") or "", "url": t.get("url") or ""}
             for t in tabs if t.get("type") == "page"]
    captcha = any(p["title"] == "验证码中间页" for p in pages)
    return {"captcha": captcha, "pages": pages, "cdp": True}


def _kill_cdp_chrome() -> int:
    """只杀 user-data-dir 指向项目 profile 的 chrome 进程, 返回杀掉数."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          f"Where-Object {{$_.CommandLine -like '*{PROFILE.as_posix()}*'}} | "
          "Select-Object -ExpandProperty ProcessId")
    r = subprocess.run(["powershell", "-Command", ps], capture_output=True, text=True)
    pids = [l.strip() for l in r.stdout.splitlines() if l.strip().isdigit()]
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
    time.sleep(2)
    return len(pids)


def _launch(headed: bool) -> None:
    cmd = [str(CHROME),
           f"--remote-debugging-port=9222",
           f"--user-data-dir={PROFILE}",
           "--no-first-run", "--no-default-browser-check",
           "--disable-features=AutomationControlled"]
    if not headed:
        cmd += ["--headless=new", "--disable-gpu", "--window-position=-32000"]
    else:
        cmd += ["--window-position=40,40", "--window-size=1280,900"]
    subprocess.Popen(cmd, creationflags=subprocess.CREATE_NO_WINDOW if not headed else 0)
    # wait for CDP
    for _ in range(20):
        if cdp_alive():
            return
        time.sleep(0.5)


def restart_headed() -> dict:
    """杀 headless → 有头重启 (用户可见), 打开验证码页面."""
    killed = _kill_cdp_chrome()
    _launch(headed=True)
    return {"killed": killed, "headed": True, "cdp_alive": cdp_alive()}


def reheadless() -> dict:
    """人工验证完毕后切回 headless 日常形态."""
    killed = _kill_cdp_chrome()
    _launch(headed=False)
    return {"killed": killed, "headed": False, "cdp_alive": cdp_alive()}


if __name__ == "__main__":
    st = detect_captcha()
    print(json.dumps(st, ensure_ascii=False, indent=1)[:600])
