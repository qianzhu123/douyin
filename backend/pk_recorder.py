"""backend/pk_recorder.py — 任意主播 PK 战况记录 (e155 JSONL → 场次落库).

2026-12-12: 用户要任意主播的 PK 数据记录 (ok1103.com 只是陈泽专属站, 不通用)。
数据链: LiveMonitor 开播即挂 e155 ws (redpacket_monitor.mount, 红包开关只控
通知不控挂载) → 捕获器解码 WebcastLinkMicArmies (实时分值) /
WebcastLinkMicBattleMethod (开战) / WebcastLinkMicBattleFinishMethod (结算)
写 lab 仓 pk_events.jsonl → 本模块 tail 聚合成"场次记录"落 data/pk_records.json。

场次生命周期: BattleMethod(开战) → Armies*N(实时分, 存 live 快照) →
Finish(结算, 指纹去重重推) → 记录闭合。房间无 battle_id (实测=0), 以
(room_id, 双方 anchor:score 指纹) 去重。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from typing import Any

from .pk_battle import EVENTS_JSONL

RECORDS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            "data", "pk_records.json")
# room_id -> anchor 持久映射 (2026-12-12): ws 挂载时写入, 停机不丢;
# 没有它, 旧记录重启后查不到主播名 (手机端确认不了房间号, 记录必须带名)
ROOM_MAP_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                             "data", "pk_room_map.json")

_room_map_lock = threading.Lock()


def _load_room_map() -> dict:
    try:
        with open(ROOM_MAP_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_room_map(m: dict) -> None:
    try:
        os.makedirs(os.path.dirname(ROOM_MAP_FILE), exist_ok=True)
        with open(ROOM_MAP_FILE, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass


def remember_room(room_id: str, anchor: str) -> None:
    """LiveMonitor/redpacket_monitor 挂 ws 时调用: room_id → 主播名 落盘。"""
    rid = str(room_id or "").strip()
    name = str(anchor or "").strip()
    if not rid or not name:
        return
    with _room_map_lock:
        m = _load_room_map()
        if m.get(rid) != name:
            m[rid] = name
            _save_room_map(m)


def _room_label(room_id: str) -> str:
    """room_id -> 主播名。三级兜底: 持久映射 → ws 挂载表 → profile_cache。"""
    rid = str(room_id or "").strip()
    if not rid:
        return ""
    with _room_map_lock:
        name = _load_room_map().get(rid, "")
    if name:
        return name
    try:
        from .redpacket_monitor import get_monitor
        st = get_monitor()._mounted.get(rid)
        name = (st or {}).get("label") or ""
    except Exception:
        name = ""
    if name:
        return name
    # 兜底三: profile_cache 的 live_room.room_id_str 反查 (历史监控回写过的房)
    try:
        from .config import PROFILE_CACHE_FILE
        from .services import read_profile_cache
        cache = read_profile_cache(PROFILE_CACHE_FILE)
        for entry in cache.values():
            profile = (entry or {}).get("profile") or {}
            if (profile.get("live_room") or {}).get("room_id_str") == rid:
                return profile.get("nickname") or ""
    except Exception:
        pass
    return ""

RECORDS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            "data", "pk_records.json")
RECORDS_MAX = 500
FINISH_DEDUP_MAX = 200

PK_START_METHOD = "WebcastLinkMicBattleMethod"
PK_FINISH_METHOD = "WebcastLinkMicBattleFinishMethod"
# 实测 JSONL method 带 Method 后缀 (e155_pk_proto decode 输出); 别名一并收
PK_ARMIES_METHODS = ("WebcastLinkMicArmiesMethod", "WebcastLinkMicArmies")


class PKRecorder:
    """tail e155 JSONL, 聚合 PK 场次。单例 (app.py 启动即转, 便宜: 3s/轮)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tail_pos = 0
        self._records: list[dict[str, Any]] = []
        self._live: dict[str, dict] = {}     # room_id -> 最新 Armies 快照
        self._open: dict[str, dict] = {}     # room_id -> 进行中场次 (start_ts)
        self._finish_seen: deque = deque(maxlen=FINISH_DEDUP_MAX)  # 指纹
        self._finish_ts: dict[str, list] = {}  # room_id -> 最近 Finish ts (5s 窗去重)
        self._finish_ts_cross: deque = deque(maxlen=50)  # (ts, scores_fp) 跨房间同场去重
        self._load_records()  # 启动即读历史落盘 (重启不丢已记录场次)
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="pk-recorder")
        self._thread.start()

    # ---- 对外 ----
    def status(self) -> dict:
        with self._lock:
            return {"ok": True, "records": self._records[-100:],
                    "live": {rid: snap for rid, snap in self._live.items()
                             if time.time() - snap.get("ts", 0) < 1800},
                    "total": len(self._records)}

    def delete_records(self, room_id: str = "", all: bool = False) -> dict:
        """删除记录 (2026-12-12): all=True 清空; room_id=只删该主播房间的。"""
        with self._lock:
            if all:
                removed = len(self._records)
                self._records = []
            else:
                rid = str(room_id or "").strip()
                before = len(self._records)
                self._records = [r for r in self._records
                                 if r.get("room_id") != rid]
                removed = before - len(self._records)
            self._save_records()
            return {"ok": True, "removed": removed, "total": len(self._records)}

    # ---- 内部 ----
    def _load_records(self) -> None:
        try:
            with open(RECORDS_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                self._records = [r for r in data if isinstance(r, dict)][-RECORDS_MAX:]
                for rec in self._records:
                    if not rec.get("anchor"):
                        rec["anchor"] = _room_label(rec.get("room_id") or "")
        except (OSError, json.JSONDecodeError):
            self._records = []

    def _save_records(self) -> None:
        try:
            os.makedirs(os.path.dirname(RECORDS_FILE), exist_ok=True)
            with open(RECORDS_FILE, "w", encoding="utf-8") as fh:
                json.dump(self._records[-RECORDS_MAX:], fh,
                          ensure_ascii=False, indent=1)
        except OSError:
            pass

    def _loop(self) -> None:
        # 启动从文件尾开始: 历史 JSONL 不回放 (与 redpacket_monitor 一致)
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
            self._tail_pos = 0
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
            if method in PK_ARMIES_METHODS:
                self._on_armies(row)
            elif method == PK_START_METHOD:
                self._on_start(row)
            elif method == PK_FINISH_METHOD:
                self._on_finish(row)

    def _on_armies(self, row: dict) -> None:
        rid = str(row.get("room_id") or "")
        if not rid:
            return
        with self._lock:
            self._live[rid] = {"ts": row.get("ts") or int(time.time()),
                               "anchor": _room_label(rid),
                               "armies": row.get("armies") or [],
                               "top_show_text": row.get("top_show_text") or ""}
            # 场次开始前的 armies 也算该场数据 (开战消息常晚于首条 armies)
            op = self._open.get(rid)
            if op is not None:
                op["last_armies"] = row.get("armies") or []

    def _on_start(self, row: dict) -> None:
        rid = str(row.get("room_id") or "")
        if not rid:
            return
        with self._lock:
            if rid in self._open:
                return  # 已有进行中场次
            self._open[rid] = {"room_id": rid, "start_ts": row.get("ts") or int(time.time()),
                               "duration_s": row.get("duration") or 0,
                               "battle_type": row.get("battle_type") or 0,
                               "last_armies": []}

    def _on_finish(self, row: dict) -> None:
        rid = str(row.get("room_id") or "")
        if not rid:
            return
        scores = row.get("scores") or []
        armies = row.get("armies") or []
        # 指纹去重: 同一结算重推 (JSONL 实测同一 Finish 2-3 条)
        fp = f"{rid}|" + "|".join(
            f"{s.get('user_id')}:{s.get('score')}" for s in scores)
        # 同房间 5s 内只收一条 Finish (2026-12-12 实测: 同一结算 4 连推,
        # 推送间分差不为 0 时指纹去重失效 → 追加时间窗去重)
        # 跨房间同场去重 (2026-12-12): 互 PK 双方两个房间的 ws 各收到同一场
        # 结算, score 指纹 (去掉房间前缀) 相同 → 5s 内全局只记一条
        ts = row.get("ts") or int(time.time())
        scores_fp = "|" + "|".join(
            f"{s.get('user_id')}:{s.get('score')}" for s in scores)
        with self._lock:
            recent = [t for t in self._finish_ts.get(rid, []) if ts - t < 5]
            cross_recent = [t for t in self._finish_ts_cross
                            if ts - t < 5 and t[1] == scores_fp]
            if fp in self._finish_seen or recent or cross_recent:
                self._finish_ts.setdefault(rid, []).append(ts)
                return
            self._finish_seen.append(fp)
            self._finish_ts.setdefault(rid, []).append(ts)
            self._finish_ts_cross.append((ts, scores_fp))
            op = self._open.pop(rid, None)
            rec = {
                "room_id": rid,
                # 主播名 (2026-12-12): 记录"是谁的 PK", 从监控挂载表借 label
                "anchor": _room_label(rid),
                "start_ts": (op or {}).get("start_ts") or (row.get("ts") or int(time.time())),
                "end_ts": row.get("ts") or int(time.time()),
                "battle_id": row.get("battle_id") or (op or {}).get("battle_id") or 0,
                # 双方总分 (Finish.scores, 含 battle_rank 1=胜)
                "scores": scores,
                # 双方贡献榜 top10 (anchor_id + rank_list)
                "armies": armies,
                # 结算前最后一条实时分 (含昵称, Armies 里才有 nickname)
                "last_armies": (op or {}).get("last_armies") or self._live.get(rid, {}).get("armies") or [],
            }
            self._records.append(rec)
            self._records = self._records[-RECORDS_MAX:]
            self._live.pop(rid, None)
            self._save_records()


# 模块级单例
_recorder: PKRecorder | None = None
_recorder_lock = threading.Lock()


def get_recorder() -> PKRecorder:
    global _recorder
    with _recorder_lock:
        if _recorder is None:
            _recorder = PKRecorder()
        return _recorder
