"""backend/harvest_auto.py — search harvest 自动保活 (后台线程).

根因 (2026-12-19 实测定论): harvest 龄与搜索召回质量强相关 —
  16s 龄 → 命中; 2041s 龄 → "未命中" (信任分衰减, hit_shark 边缘)。
用户点查询时 harvest 常已过期 → 体验为"仍然失败"。

方案: 后台守护线程周期检查 harvest 龄, >KEEPALIVE_S (300s) 时自动:
  adb 唤醒+解锁 → 确保抖音前台 → UI 驱动搜索 (tap search + tap history)
  → probe 抓 single/ → 落盘 tmp/e161i_capture.json。
全程 10-15s, 完成后继续息屏 (KEYCODE_POWER)。

Prereq: device reachable via adb + frida-server + authorization flag
(device_debug.flag); without the flag the module idles silently.

2026-12-21 user mandate (privilege-escalation postmortem): this module is
DISABLED BY DEFAULT. The device-debug flag is a global device gate; another
session's authorization for TikTok work has no functional relation to this
module, yet this module used to treat that flag as a green light to
auto-drive douyin UI searches - semantic misuse, now removed. The ONLY way
to enable it: set env DOUYIN_HARVEST_AUTO=1 before starting the backend,
and even then the flag's triple validation must pass.
"""
from __future__ import annotations

import os as _os

def enabled_by_env() -> bool:
    return _os.environ.get("DOUYIN_HARVEST_AUTO", "").strip() == "1"

import ctypes
import json
import os
import subprocess
import threading
import time
from pathlib import Path

ADB = "192.168.43.35:5555"
LAB = Path(r"D:\code\android\androidre\douyin")
FRIDA = r"D:\tools\Dev\Runtime\uvenvs\androidre\Scripts\frida.exe"
PROBE = LAB / "scripts" / "e170d_single_hdr.js"
CAPTURE = Path(r"D:\code\myweb\douyin\tmp\e161i_capture.json")
FLAG = Path("C:" + '\\' + "Users" + '\\' + "Light" + '\\' + ".agent-env" + '\\' + "flags" + '\\' + "device_debug.flag")
KEEPALIVE_S = 300
CHECK_INTERVAL_S = 60
SESSIONS_DIR = Path(r"C:\Users\Light\.claude\sessions")

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _pid_alive(pid: int) -> bool:
    """Non-invasive Windows liveness check: OpenProcess with query-only
    access. NEVER use os.kill(pid, 0) here - on Windows CPython sig=0 maps
    to CTRL_C_EVENT (GenerateConsoleCtrlEvent), which would actually send
    Ctrl+C to the target process (it killed the running claude session,
    incident 2026-12-21 00:13)."""
    if pid <= 0:
        return False
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False  # process does not exist / no access
        try:
            code = ctypes.c_ulong()
            # ExitCode STILL_ACTIVE == 259; a zombie handle means dead
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259
            return True
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _session_alive(sid: str) -> bool:
    """True if a live claude.exe process is registered for this session id.

    A device-debug authorization dies with the session that requested it, so
    the harvest daemon must not keep running on a leftover flag after the
    authorizing session has exited.
    """
    if not sid:
        return False
    try:
        for f in SESSIONS_DIR.glob("*.json"):
            try:
                info = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(info.get("sessionId") or "") != sid:
                continue
            try:
                pid = int(info.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if _pid_alive(pid):
                return True
    except Exception:
        return False
    return False


def _flag_active() -> bool:
    """Honor the same rules as pretooluse_device_debug_guard.flag_valid():
    expires_at must be in the future, the flag must be user_prompt-granted
    and session-bound, and that session must still be alive. Legacy flags
    (no expires_at / no session_id) are rejected - a stale test flag left
    on disk previously kept this daemon driving the real device with no
    session open (incident 2026-12-20 23:37)."""
    try:
        if not FLAG.exists():
            return False
        vals = {}
        for line in FLAG.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
        if vals.get("authorized_by") != "user_prompt":
            return False
        expires = float(vals.get("expires_at") or 0)
        if time.time() >= expires:
            return False
        return _session_alive(vals.get("session_id", ""))
    except Exception:
        return False


def _adb(cmd: str, timeout: int = 15) -> str:
    r = subprocess.run(["adb", "-s", ADB, "shell", cmd],
                       capture_output=True, text=True, timeout=timeout)
    return (r.stdout or "").strip()


def refresh_harvest_once() -> bool:
    """一次完整刷新 (唤醒→抖音→搜索→probe 收割→回 feed). 返回是否成功."""
    try:
        _adb("input keyevent KEYCODE_WAKEUP; input keyevent 82")
        time.sleep(1.5)
        pid = _adb("pidof com.ss.android.ugc.aweme")
        if not pid:
            subprocess.run(["adb", "-s", ADB, "shell",
                            "monkey -p com.ss.android.ugc.aweme "
                            "-c android.intent.category.LAUNCHER 1"],
                           capture_output=True, timeout=15)
            time.sleep(10)
            pid = _adb("pidof com.ss.android.ugc.aweme")
        if not pid:
            return False
        _adb("am start -n com.ss.android.ugc.aweme/"
             "com.ss.android.ugc.aweme.main.MainActivity")
        time.sleep(5)
        # frida probe (前台独立进程, 用完即杀)
        log = LAB / "logs" / "harvest_auto.log"
        proc = subprocess.Popen(
            [FRIDA, "-D", ADB, "-p", pid.strip(), "--runtime=qjs",
             "-l", str(PROBE)], cwd=str(LAB),
            stdout=open(log, "w"), stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(10)
        # App 可能因 attach crash 重启 — 重新 pidof 并重挂一次
        pid2 = _adb("pidof com.ss.android.ugc.aweme")
        if pid2 and pid2 != pid.strip():
            try:
                proc.kill()
            except Exception:
                pass
            proc = subprocess.Popen(
                [FRIDA, "-D", ADB, "-p", pid2.strip(), "--runtime=qjs",
                 "-l", str(PROBE)], cwd=str(LAB),
                stdout=open(log, "a"), stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW)
            time.sleep(10)
        # UI 驱动: 搜索框 → 历史词条
        _adb("input tap 1349 175")
        time.sleep(3)
        _adb("input tap 374 350")
        time.sleep(3)
        try:
            proc.kill()
        except Exception:
            pass
        # 收割
        cap = None
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if "'type': 'full'" in line:
                import re
                url = re.search(r"'url': '([^']+)'", line).group(1)
                h = re.search(r"'headers': \{(.+)\}\}", line)
                headers = dict(re.findall(r"'([^']+)': '([^']*)'", h.group(1))) if h else {}
                cap = {"url": url, "headers": headers}
        if cap:
            CAPTURE.write_text(json.dumps(cap, ensure_ascii=False, indent=1),
                               encoding="utf-8")
        # 回桌面 + 息屏 (铁律)
        _adb("input keyevent KEYCODE_HOME")
        time.sleep(0.5)
        _adb("input keyevent KEYCODE_POWER")
        return cap is not None
    except Exception:
        return False


def start_daemon() -> None:
    # Default OFF: a global device-debug flag must never auto-trigger douyin
    # UI automation (incident 2026-12-21: another session's TikTok debugging
    # authorization was treated as permission to drive douyin searches).
    if not enabled_by_env():
        return

    def loop():
        while True:
            if _flag_active():
                try:
                    if CAPTURE.exists():
                        import base64
                        cap = json.loads(CAPTURE.read_text(encoding="utf-8"))
                        cd = cap["headers"].get("bd-ticket-guard-client-data", "")
                        pad = cd + "=" * (-len(cd) % 4)
                        meta = json.loads(base64.b64decode(pad).decode("utf-8", "replace"))
                        age = time.time() - meta["timestamp"]
                        if age > KEEPALIVE_S:
                            refresh_harvest_once()
                except Exception:
                    pass
            time.sleep(CHECK_INTERVAL_S)
    threading.Thread(target=loop, daemon=True).start()
