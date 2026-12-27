"""backend/actions.py — write operations via device header family (path B direct).

Session head family source: real-device frida capture (e156 probe), stored as
JSON snapshots in data/actions_tokens/ ({label, headers} one file per account).
Lifespan follows the fansclub token precedent (~12 days); all calls fail-closed
with a clear error when the snapshot is missing or expired.

Endpoints (jadx-verified, device-capture-verified):
  digg    GET  /aweme/v1/commit/item/digg/      aweme_id, type=1 like / 0 unlike
  follow  GET  /aweme/v1/commit/follow/user/    user_id,  type=1 follow / 0 unfollow
  collect POST /aweme/v1/aweme/collect/        aweme_id, action=1 collect / 0 remove (form body)

Captured digg URL carries NO device base params (no aid/version_code/ts) —
the endpoint runs on plain session headers only. Replay mirrors that exactly.

Discipline:
  - No high frequency: module-level rate limit (>=5s between any two writes
    to the same endpoint), caller-facing refuse codes surfaced verbatim.
  - Every response checked for status_code in (0, 8?) before reporting ok;
    anything else surfaces the raw code+msg to the caller.

2026-12-27 refresh (unlike two videos, user-requested):
  - sc=8 root cause confirmed live: data/actions_tokens/ had NO __digg path
    override; base snapshot headers fail path binding. Re-harvested via e156b
    probe (tap like once on the home feed) -> device_main__digg.json, 24
    headers; digg replays (like AND unlike) verified sc=0 afterwards.
  - Header snapshots are CREDENTIALS: data/actions_tokens/ is gitignored
    (never commit). Lifespan ~14d -> re-harvest the same way when stale.
  - snssdk1128://aweme/detail/ deep link can wedge the app into a
    "network error" detail page (server data never loads, cold restart
    does not fix it); the home feed stays healthy. For any in-app harvest,
    drive from the home feed, not the deep link.
"""
from __future__ import annotations

import json
import ssl
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .config import DATA_DIR

TOKENS_DIR = DATA_DIR / "actions_tokens"
# Token freshness: fansclub precedent ~12 days; warn after 10.
TOKEN_AGE_WARN_DAYS = 10
# Hard staleness: refuse to replay after 14 days (fail closed).
TOKEN_MAX_AGE_DAYS = 14

# Politeness gate: minimum seconds between two write calls (any endpoint).
_MIN_WRITE_INTERVAL_S = 5.0
_last_write_lock = threading.Lock()
_last_write_ts = 0.0

BASE = "https://aweme.snssdk.com"
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


# ---------------- session head family ----------------

def list_accounts() -> list[dict]:
    """[{label, age_days, stale}] from data/actions_tokens/*.json."""
    out = []
    if not TOKENS_DIR.exists():
        return out
    for f in sorted(TOKENS_DIR.glob("*.json")):
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        saved_at = float(meta.get("saved_at") or 0)
        age_days = (time.time() - saved_at) / 86400 if saved_at else -1
        out.append({
            "label": f.stem,
            "age_days": round(age_days, 1),
            "stale": age_days < 0 or age_days > TOKEN_MAX_AGE_DAYS,
        })
    return out


def _load_headers(label: str, path_key: str = "") -> dict:
    """Load + validate one account's session header family. Fails closed.

    Path binding (device-verified 2026-12-14): bd-ticket-guard-client-data's
    req_sign binds to the captured request PATH. digg replays only work with
    digg-captured headers; follow/collect need their own captures (sc=8
    'user not logged in' otherwise). Snapshot layout: {label}.json is shared
    base (reads + any path without a dedicated file); {label}__digg.json /
    {label}__follow.json / {label}__collect.json override per write path.
    """
    for cand in (f"{label}__{path_key}.json" if path_key else "", f"{label}.json"):
        if not cand:
            continue
        f = TOKENS_DIR / cand
        if f.exists():
            break
    else:
        raise ValueError(
            f"no session snapshot for '{label}' — capture one on the device "
            f"first (scripts/e156b probe), save as {TOKENS_DIR / (label + '.json')}")
    meta = json.loads(f.read_text(encoding="utf-8"))
    headers = meta.get("headers") or {}
    if not headers.get("X-Tt-Token"):
        raise ValueError(f"snapshot '{label}' has no X-Tt-Token — not a login session")
    saved_at = float(meta.get("saved_at") or 0)
    if not saved_at:
        raise ValueError(f"snapshot '{label}' missing saved_at — refuse to use")
    age_days = (time.time() - saved_at) / 86400
    if age_days > TOKEN_MAX_AGE_DAYS:
        raise ValueError(
            f"snapshot '{label}' is {age_days:.0f}d old (>{TOKEN_MAX_AGE_DAYS}d) — "
            f"refresh on device before use")
    return headers


def save_headers(label: str, headers: dict) -> dict:
    """Persist a captured header family (called from capture tooling)."""
    TOKENS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"saved_at": time.time(), "headers": headers}
    f = TOKENS_DIR / f"{label}.json"
    f.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"saved": str(f), "header_count": len(headers)}


# ---------------- transport ----------------

def _base_qs(**extra) -> str:
    """Device base query params — REQUIRED for write endpoints to land.

    Device-verified 2026-12-14: replaying the captured digg URL WITHOUT these
    returns HTTP 200 with an empty body (silent refuse); with them, the write
    lands. Read endpoint following/list likewise requires them.
    2026-12-15: identity values MUST match the session capture (follow sc=5
    with stale iid/version). Values below = e157 device capture (40.7.0).
    """
    q = dict(publish_video_strategy_type=2, version_code=400700, app_name="aweme",
             aid=1128, device_platform="android", channel="huawei_1128_64",
             device_type="Pixel 2 XL", device_brand="google", os_version=11,
             os_api=30, device_brand2="google", ts=int(time.time()),
             device_id="5967213509056", iid="7716414468342744633",
             cdid="61eafaf6-6a6b-4423-bf00-bfa1b53b1fb5",
             ac="wifi", language="zh", ssmix="a", os="android",
             resolution="1440*2712", dpi=560, package="com.ss.android.ugc.aweme",
             app_type="normal", appTheme="light", is_guest_mode=0,
             host_abi="arm64-v8a", cpu_support64="true")
    q.update(extra)
    return urllib.parse.urlencode(q)


def _gate() -> None:
    """Module-level politeness gate between write calls."""
    global _last_write_ts
    with _last_write_lock:
        now = time.time()
        wait = _MIN_WRITE_INTERVAL_S - (now - _last_write_ts)
        if wait > 0:
            time.sleep(wait)
        _last_write_ts = time.time()


def _send(method: str, url: str, headers: dict, form: dict | None = None,
          timeout: float = 12.0) -> dict:
    data = urllib.parse.urlencode(form).encode() if form else None
    if form:
        headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        raw = r.read()
    # Response must be non-empty JSON object; anything else fails closed.
    if not raw:
        raise ValueError("empty response body")
    out = json.loads(raw)
    if not isinstance(out, dict):
        raise ValueError(f"unexpected response type {type(out).__name__}")
    return out


def _check(resp: dict, action: str) -> dict:
    sc = resp.get("status_code")
    ok = sc in (0, None)
    return {"ok": ok, "status_code": sc, "status_msg": resp.get("status_msg") or "",
            "action": action, "raw": resp}


def digg_state(label: str, aweme_id: str) -> int:
    """True like state via aweme/detail user_digged (0/1).

    NOTE: commit/item/digg response field is_digg is a LAGGED ECHO of the
    pre-action state, not the action result — never trust it. Always verify
    through this read (device-verified 2026-12-14).
    """
    headers = _load_headers(label)
    q = _base_qs(aweme_id=str(aweme_id))
    resp = _send("GET", f"{BASE}/aweme/v1/aweme/detail/?{q}", headers)
    if resp.get("status_code") not in (0, None):
        raise ValueError(f"detail failed: sc={resp.get('status_code')}")
    detail = resp.get("aweme_detail") or {}
    if not detail:
        raise ValueError("detail returned no aweme_detail (session or endpoint issue)")
    return int(detail.get("user_digged") or 0)


# ---------------- operations ----------------

def digg(label: str, aweme_id: str, like: bool) -> dict:
    """Like (like=True, type=1) or unlike (type=0) one video.

    Verifies via detail read after the write; the response is_digg field is
    a lagged echo and is NOT used as success evidence.
    """
    headers = _load_headers(label, "digg")
    _gate()
    q = _base_qs(
        aweme_id=str(aweme_id), type="1" if like else "0", channel_id=0,
        city=410100, activity=0, item_type=0, is_commerce=0, channel_obj_id="",
        friend_recommend=0, recommend_uids="", super_like_action_type=0,
        highlight_type=0, enter_from="homepage_hot", previous_page="",
        nearby_life_video_lik="")
    resp = _send("GET", f"{BASE}/aweme/v1/commit/item/digg/?{q}", headers)
    out = _check(resp, "digg_like" if like else "digg_unlike")
    time.sleep(1.5)
    out["verified_state"] = digg_state(label, aweme_id)
    out["verified"] = out["verified_state"] == (1 if like else 0)
    return out


def follow(label: str, user_id: str, follow: bool = True, *,
           sec_user_id: str = "", item_id: str = "") -> dict:
    """Follow (type=1) or unfollow (type=0) one author.

    DEVICE-VERIFIED 2026-12-15: server rejects minimal param sets with sc=5
    'invalid params'. The real request needs the full device family —
    sec_user_id + item_id (video context) + from/from_pre/from_action. Pass
    `sec_user_id` (MS4w…) and the `item_id` of a video from that author.
    Response `follow_status` is the verified post-action state (1=followed).
    """
    headers = _load_headers(label, "follow")
    _gate()
    if not sec_user_id:
        raise ValueError("follow() requires sec_user_id (MS4w…) — numeric uid "
                         "alone is rejected sc=5")
    q = _base_qs(sec_user_id=str(sec_user_id), type="1" if follow else "0",
                 item_id=str(item_id or ""), detail_type=0,
                 **{"from": 13, "from_pre": -1, "from_action": 1301,
                 "channel_id": 0, "need_mark_friend": 0,
                 "address_book_access": 2, "city": 410100})
    resp = _send("GET", f"{BASE}/aweme/v1/commit/follow/user/?{q}", headers)
    out = _check(resp, "follow" if follow else "unfollow")
    out["follow_status"] = resp.get("follow_status")
    return out


def collect(label: str, aweme_id: str, on: bool = True) -> dict:
    """Collect (action=1) or remove (action=0) one video.

    DEVICE-VERIFIED 2026-12-15: collect is GET with full base_qs in the query
    (NOT the retrofit POST form — the app actually sends GET). Needs the
    {label}__collect.json path snapshot.
    """
    headers = _load_headers(label, "collect")
    _gate()
    q = _base_qs(aweme_id=str(aweme_id), action="1" if on else "0",
                 channel_id=0, source=0, enter_from="homepage_hot",
                 check_collects=0, need_collects_info=0, need_advice_tag=0,
                 highlight_type=0, author_id="", aweme_type=0,
                 item_digg_count=0, item_collect_count=0, item_share_count=0,
                 item_duration=0)
    resp = _send("GET", f"{BASE}/aweme/v1/aweme/collect/?{q}", headers)
    return _check(resp, "collect_on" if on else "collect_off")
