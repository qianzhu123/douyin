"""backend/redpacket_monitor.py — 直播间红包/福袋 实时监听 (e155 ws 链 + 双通道推送).

两级方案的第二级 (2026-11-29 用户定论, 见会话分析):
- LiveMonitor (live_monitor.py) 负责"谁开播了" (60s 轮询);
- 本模块负责"开播的房间发了红包/福袋": 开播即挂 e155 裸 ws (tools/e155_pk_ws.py
  配方, tools venv 已有 websocket/py_mini_racer/douyin protobuf), 秒级收到
  WebcastCreateRedPacketMessage / WebcastLuckyBoxMessage 推送;
- 事件 → ① Windows toast (winotify, 面板没开也能收到) ② LiveMonitor 事件流
  (面板 5s 轮询已展示) 双通道, 按 packet group_id 去重防 ws 重推刷屏;
- 下播/监控停止即摘 ws。挂载失败指数退避, 拒绝码即停 (禁高频铁律)。

不进房: ws 是观众级推送通道, 与手动开网页一致, 无 enter/leave 痕迹。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import sys

# e155 事件 JSONL (lab 仓, pk_battle.py 同源) — 监听器把红包/福袋写这里,
# 本模块 tail 它做通知; 与 lab 手动巡场共用一个落盘通道
LAB_E155_DIR = r"D:\code\android\androidre\douyin\logs\e155"
EVENTS_JSONL = os.path.join(LAB_E155_DIR, "pk_events.jsonl")
# 监听器脚本 (lab 仓; 由本模块以子进程方式拉起, cwd=lab 根因它用相对路径)
WS_CATCHER = r"D:\code\android\androidre\douyin\tools\e155_pk_ws.py"
LAB_ROOT = r"D:\code\android\androidre\douyin"
PY_TOOLS = r"D:\tools\Dev\Runtime\uvenvs\tools\Scripts\python.exe"

# JSONL method 精确命中即报 (2026-12-11 修复: 旧版子串匹配 "LuckyBox" 把
# WebcastLuckyBoxTempStatusMessage (box_id=0 纯状态推送, 无 id 无法去重)
# 也当新福袋, 每条 ts 不同 → 去重键退化为 ts → 每 30s 重报刷屏)
BOX_METHODS = ("WebcastCreateRedPacketMessage", "WebcastLuckyBoxMessage")
# 同一 (room, group/box) 只报一次; ws 重连重推不再弹
_SEEN_MAX = 500

# toast 限频: 同房 30s 内合并 (开播瞬间可能同时有福袋+红包两条, 合一弹)
_TOAST_GAP_S = 30.0


def _toast(title: str, msg: str) -> None:
    """Windows toast (winotify); 失败静默 — 通知通道绝不能拖垮监听线程。"""
    try:
        from winotify import Notification, audio
        n = Notification(app_id="Douyin Monitor", title=title, msg=msg,
                         duration="short")
        n.set_audio(audio.Default, loop=False)
        n.show()
    except Exception:
        pass


class RedPacketMonitor:
    """管理若干房间的 e155 ws 子进程 + JSONL tail 通知线程。

    生命周期: LiveMonitor 某目标开播 → mount(room_id, label);
              下播/移除 → unmount(room_id)。全部摘完 tail 线程自转空转 (便宜)。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # room_id -> {"label", "proc", "mounted_at", "fail_count", "next_retry"}
        self._mounted: dict[str, dict] = {}
        self._seen: dict[str, float] = {}       # "room:group" -> ts (去重环)
        self._last_toast: dict[str, float] = {}  # room -> ts (toast 合并)
        self._tail_pos: int = 0
        self._tail_thread = threading.Thread(target=self._tail_loop, daemon=True,
                                             name="rp-tail")
        self._tail_thread.start()

    # ---- 对外 API (LiveMonitor 调) ----
    def mount(self, room_id: str, label: str = "",
              notify_redpacket: bool = True) -> None:
        rid = str(room_id or "").strip()
        if not rid:
            return
        with self._lock:
            st = self._mounted.get(rid)
            if st and st["proc"] and st["proc"].poll() is None:
                # 已挂: 只更新通知开关 (2026-12-12 toggle 不重启 ws)
                st["notify_redpacket"] = bool(notify_redpacket)
                return
        threading.Thread(target=self._mount_async,
                         args=(rid, label or rid, bool(notify_redpacket)),
                         daemon=True, name=f"rp-mount-{rid}").start()

    def set_notify(self, room_id: str, notify_redpacket: bool) -> None:
        """运行中翻通知开关 (ws 保留: PK 记录不中断)。"""
        rid = str(room_id or "").strip()
        with self._lock:
            st = self._mounted.get(rid)
            if st:
                st["notify_redpacket"] = bool(notify_redpacket)

    def unmount(self, room_id: str) -> None:
        rid = str(room_id or "").strip()
        with self._lock:
            st = self._mounted.pop(rid, None)
        if st and st.get("proc") and st["proc"].poll() is None:
            try:
                st["proc"].terminate()
            except Exception:
                pass

    def stop_all(self) -> None:
        with self._lock:
            rooms = list(self._mounted.keys())
        for rid in rooms:
            self.unmount(rid)

    def status(self) -> dict:
        with self._lock:
            rooms = []
            for rid, st in self._mounted.items():
                proc = st.get("proc")
                alive = bool(proc and proc.poll() is None)
                rooms.append({"room_id": rid, "label": st["label"],
                              "listening": alive,
                              "mounted_at": st["mounted_at"],
                              "notify_redpacket": st.get("notify_redpacket", True),
                              "fail_count": st["fail_count"]})
            return {"listening_rooms": rooms, "count": len(rooms)}

    # ---- 内部 ----
    def _mount_async(self, rid: str, label: str,
                     notify_redpacket: bool = True) -> None:
        """拉起 e155 ws 子进程 (失败指数退避, 最多 5 连败放弃等下一轮开播)。"""
        # room→anchor 持久映射 (2026-12-12): PK 记录要显示主播名, 落盘防重启丢
        try:
            from .pk_recorder import remember_room
            remember_room(rid, label)
        except Exception:
            pass
        with self._lock:
            st = self._mounted.setdefault(rid, {
                "label": label, "proc": None, "mounted_at": 0.0,
                "fail_count": 0, "next_retry": 0.0,
                "notify_redpacket": bool(notify_redpacket)})
            if st["proc"] and st["proc"].poll() is None:
                return
            if time.time() < st["next_retry"]:
                return
        # DUR 给 4h: 开播一场 generally < 4h; LiveMonitor 每 60s 会确认仍直播,
        # 进程死了/下播了由 mount/unmount 生命周期兜底, 子进程自身到点自退
        try:
            proc = subprocess.Popen(
                [PY_TOOLS, "-X", "utf8", WS_CATCHER, rid, "14400"],
                cwd=LAB_ROOT,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=(subprocess.CREATE_NO_WINDOW
                               if sys.platform == "win32" else 0))
        except Exception:
            proc = None
        with self._lock:
            st = self._mounted.get(rid)
            if not st:
                return  # 期间被 unmount
            if proc:
                st["proc"] = proc
                st["mounted_at"] = time.time()
                st["fail_count"] = 0
            else:
                st["fail_count"] += 1
                # 指数退避 30s→…→16min; 5 连败不再自动重试 (拒绝码精神)
                if st["fail_count"] >= 5:
                    return
                st["next_retry"] = time.time() + min(30 * 2 ** st["fail_count"], 960)

    def _seen_add(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            if key in self._seen:
                return False
            self._seen[key] = now
            if len(self._seen) > _SEEN_MAX:
                for k in sorted(self._seen, key=self._seen.get)[:-_SEEN_MAX // 2]:
                    self._seen.pop(k, None)
            return True

    def _tail_loop(self) -> None:
        """tail e155 JSONL, 新增的红包/福袋行 → toast + 事件回调。"""
        # 启动从当前文件尾开始: 历史事件不回放, 只报监听期间新发的
        if os.path.exists(EVENTS_JSONL):
            try:
                self._tail_pos = os.path.getsize(EVENTS_JSONL)
            except OSError:
                self._tail_pos = 0
        while True:
            try:
                self._tail_once()
            except Exception:
                pass
            time.sleep(3)

    def _tail_once(self) -> None:
        if not os.path.exists(EVENTS_JSONL):
            return
        size = os.path.getsize(EVENTS_JSONL)
        if size < self._tail_pos:
            self._tail_pos = 0          # 文件被轮转/重建
        elif size == self._tail_pos:
            return
        with open(EVENTS_JSONL, encoding="utf-8") as fh:
            fh.seek(self._tail_pos)
            lines = fh.read().splitlines()
            self._tail_pos = fh.tell()
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            method = str(row.get("method") or "")
            if method not in BOX_METHODS:
                continue
            rid = str(row.get("room_id") or "")
            with self._lock:
                st = self._mounted.get(rid)
            if not st:
                continue  # 只报本监控器挂了的房间 (lab 手动巡场的不弹)
            # 红包通知关 (2026-12-12): 不 toast 不进事件流; PK 记录由
            # pk_recorder 独立 tail JSONL, 不受此开关影响
            if not st.get("notify_redpacket", True):
                continue
            self._notify(rid, st["label"], method, row)

    def _notify(self, rid: str, label: str, method: str, row: dict) -> None:
        # 去重键: 红包 group_id / 福袋 box_id, 缺失则 (method, ts) 兜底
        packets = row.get("packets") or []
        if packets:
            keys = [f"{rid}:{p.get('group_id') or p.get('bonus_type') or row.get('ts')}"
                    for p in packets]
            desc_bits = []
            for p in packets[:3]:
                bits = []
                if p.get("count"):
                    bits.append(f"限量{p['count']}")
                if p.get("bonus_type") is not None:
                    bits.append(f"type{p['bonus_type']}")
                desc_bits.append(" ".join(bits))
            desc = " · ".join(desc_bits)
        else:
            keys = [f"{rid}:{row.get('box_id_str') or row.get('box_id') or row.get('ts')}"]
            desc = row.get("content_amount_desc") or row.get("title") or ""
        if not all(self._seen_add(k) for k in keys):
            return
        kind = "宠粉红包" if method == "WebcastCreateRedPacketMessage" else "福袋"
        msg = f"{label} 直播间发了{kind}{(' · ' + desc) if desc else ''}"
        now = time.time()
        with self._lock:
            last = self._last_toast.get(rid, 0.0)
            self._last_toast[rid] = now
        if now - last < _TOAST_GAP_S:
            toast = False  # 同房 30s 内合并: 面板事件仍发, 只是少弹一个系统窗
        else:
            toast = True
        if toast:
            threading.Thread(target=_toast,
                             args=("抖音红包提醒", msg + "\n(点击面板可直达直播间)"),
                             daemon=True).start()
        # ① 面板事件流: 走 LiveMonitor 的事件 deque (start 时注入的回调)
        try:
            from . import live_monitor as _lm
            _lm.push_shared_event("redpacket", msg, rid)
        except Exception:
            pass


# 模块级单例 (LiveMonitor 多处 mount/unmount 调用共享同一监听器状态)
_rp_singleton: RedPacketMonitor | None = None
_rp_singleton_lock = threading.Lock()


def get_monitor() -> RedPacketMonitor:
    global _rp_singleton
    with _rp_singleton_lock:
        if _rp_singleton is None:
            _rp_singleton = RedPacketMonitor()
        return _rp_singleton
