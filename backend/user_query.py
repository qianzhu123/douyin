"""任意用户查询 — 消费等级 + 粉丝团等级 (对应第三方 App "查询用户粉丝团" 的只读复刻).

端点链 (见 douyin-re-lab e122/e122b/e122c, 2026-11-23 全链验证):
1. 解析输入: 支持 数字uid / sec_uid / 抖音主页链接(短链或 /user/<sec_uid>/)
2. 消费等级  GET webcast.amemv.com/webcast/user/?target_uid=&user_open_id=
   &packed_level=2&with_host_info=0   → pay_grade{level,total_diamond_count,...}
   (需要签名头: unidbg 离线签名, 无真机依赖; e122 实测 target_uid 是唯一生效参数名)
3. 粉丝团列表 GET fandom.starplaylet.com/ent/fandom/user/fandoms/?uid=&offset=&count=
   &is_login=1   → 该用户加过的全部团 (top-level "fandoms", X-Tt-Token 即可, 无需签名;
   sc=8 表示 token 失效/游客态)
4. 每团个人数据 GET fandom.starplaylet.com/ent/fandom/personal/meta/?fandom_id=
   &target_user_id=   → joined_days/continues_sign_days/light_medal_cnt
   (等级/亲密度在 fandoms 列表项不含 — 灯牌等级只对登录者本人经
   webcast/fansclub/me/ 可查; 他人团等级服务端不下发, 显示"未公开")

凭证: 复用 data/fansclub_tokens/ 的 X-Tt-Token (fansclub.py load_tokens);
webcast 域签名走 douyin-re-lab 的 unidbg_runner (e121_unidbg_client 同款, ~12s/签)。

只读: 全链仅 GET, 不触碰 participate/gift/send 等任何写端点。
"""
from __future__ import annotations

import json
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from .config import DATA_DIR

LAB_ROOT = Path(r"D:\code\android\androidre\douyin")

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

BASE_WEBCAST = "https://webcast.amemv.com"
BASE_FANDOM = "https://fandom.starplaylet.com"

UA = ("com.ss.android.ugc.aweme/400601 (Linux; U; Android 11; zh_CN; Pixel 2 XL; "
      "Build/RP1A.201005.004.A1)")

# 固定设备参数 (与 fansclub.py DEV 同源: 抓 token 的真机身份)
DEV = {
    "aid": 1128,
    "app_name": "aweme",
    "version_code": 400600,
    "device_platform": "android",
    "device_type": "Pixel 2 XL",
    "device_brand": "google",
    "os_version": 11,
    "os_api": 30,
    "channel": "huawei_1128_64",
    "device_id": "5967213509056",
    "iid": "1765185923070852",
    "cdid": "61eafaf6-6a6b-4423-bf00-bfa1b53b1fb5",
}

# webcast 域 Cookie (unidbg 签名 jar 与请求头同一身份; 与真机抓包一致)
_LAB_COOKIE_FILE = LAB_ROOT / "tools" / "real_cookie.txt"


def _cookie() -> str:
    return _LAB_COOKIE_FILE.read_text(encoding="utf-8").strip().replace("\r\n", "; ")


def _common_q(**extra) -> dict:
    q = {**DEV, "ac": "wifi", "os": "android", "ssmix": "a", "language": "zh",
         "manifest_version_code": 400601, "resolution": "1440*2712", "dpi": 560,
         "update_version_code": 40609900, "_rticket": int(time.time() * 1000),
         "package": "com.ss.android.ugc.aweme", "first_launch_timestamp": 0,
         "cpu_support64": "true", "host_abi": "arm64-v8a", "is_guest_mode": 0,
         "app_type": "normal", "minor_status": 0, "appTheme": "light",
         "is_android_pad": 0, "is_android_fold": 0, "ts": int(time.time())}
    q.update(extra)
    return q


# ---- unidbg 离线签名 (lab e121 同款; 懒加载 + 全局串行由 lab 侧锁保证) ----

_signer = None


def _signer_mod():
    global _signer
    if _signer is None:
        sys.path.insert(0, str(LAB_ROOT / "tools"))
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "e121_unidbg_client", LAB_ROOT / "tools" / "e121_unidbg_client.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _signer = mod
    return _signer


def _signed_get(url: str) -> dict:
    """unidbg 签名 + Cookie GET (webcast 域; 每签 ~12s, JVM 进程一次一签)."""
    mod = _signer_mod()
    ck = _cookie()
    iid = re.search(r"install_id=([^;]+)", ck).group(1)
    sid = re.search(r"sessionid=([^;]+)", ck).group(1)
    minjar = f"install_id={iid}\r\nsessionid={sid}"
    heads = mod.unidbg_sign(url, minjar)
    headers = {**mod.HDRS, "Cookie": ck, "User-Agent": mod.UA, **heads}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20, context=CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _token_get(url: str, token: str) -> dict:
    """X-Tt-Token bare GET (fandom 域配方; fansclub._req 同形)."""
    headers = {"User-Agent": UA, "X-Tt-Token": token, "sdk-version": "2",
               "x-tt-ttnet-origin-host": "fandom.starplaylet.com",
               "Accept": "application/json"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20, context=CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


# ---- 输入解析 ----

_SEC_RE = re.compile(r"MS4wLjABAAAA[0-9A-Za-z_-]{38,}")
_SHORT_LINK_RE = re.compile(r"https?://v\.douyin\.com/[A-Za-z0-9_.\-]+/?", re.I)


def resolve_short_link(url: str) -> str | None:
    """v.douyin.com 短链 → 302 Location 提取 sec_uid (app.py resolve-link 同配方).

    分享口令里的完整文本可直接传入 — 先正则抠出短链再解。
    """
    m = _SHORT_LINK_RE.search(url or "")
    if not m:
        return None
    import httpx
    try:
        r = httpx.get(m.group(0), follow_redirects=False, timeout=8)
        loc = r.headers.get("location", "") or ""
    except Exception:
        return None
    m2 = _SEC_RE.search(loc)
    return m2.group(0) if m2 else None


# 抖音号 (unique_id): 字母数字 1-30 位, 可含 . _ (纯数字除外 — 纯数字优先按 uid)
_DOUYIN_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{4,30}$")


def resolve_douyin_id(douyin_id: str) -> str | None:
    """抖音号 → sec_uid (aweme/v1/search/sug/ 联想卡; unidbg 签名).

    2026-11-24 实测结论 (dbg_sug 三路验证):
    - 数字 short_id (如 97111957202): rich_sug_sec_uid 账号卡稳定下发 ✅
    - 字母抖音号 (如 bkdsj): sug 只回联想词、无账号卡; web /user/<字母id>
      SSR 也不含目标 sec_uid (客户端 hydrate 后才解析) → 协议侧暂无解析通路
      (general/search/single 被 2483 登录墙拦)。此类输入建议改用分享链接。
    """
    q = _common_q(keyword=douyin_id, source="search_sug_app")
    url = "https://aweme.snssdk.com/aweme/v1/search/sug/?" + urlencode(q)
    try:
        d = _signed_get(url)
    except Exception:
        return None
    s = json.dumps(d, ensure_ascii=False) if isinstance(d, dict) else ""
    m = _SEC_RE.search(s)
    return m.group(0) if m else None


def _resolve_via_name_search(text: str) -> str | None:
    """抖音号/名称 → sec_uid (v2 general/single 搜索通道, 2026-11-26 打通).

    配方: lab t10 (e125 新鲜 bd-ticket-guard 头组 + unidbg 七头). 头组失效
    (2483 回归) 时静默返 None, 调用方回落 sug 联想。

    2026-11-26 二修: 只认**精确匹配** (unique_id / nickname 全等, 忽略大小写),
    不再盲取首卡 — v2 用户卡语义下首卡未命中即说明搜索没认出目标 (a307 事故:
    首卡是无关者, 盲取把陌生人当成了查询对象)。
    """
    users: list[dict] = []
    try:
        from . import name_search_v2
        users = name_search_v2.search_user(text, count=10) or []
    except Exception:
        users = []
    if not users:
        # 2026-12-21: SPA-tab channel FIRST (zero device, healthy douyin.com
        # tab in the shared chrome signs and sends the search itself).
        try:
            from .web_search_spatab import spa_search
            cands = spa_search(text, count=10) or []
            users = [{"sec_uid": c["sec_uid"],
                      "unique_id": c.get("douyin_id"),
                      "nickname": c.get("nickname"),
                      "uid": c.get("uid")} for c in cands]
            # persist every candidate so later douyin_id/short_id inputs hit
            # the alias cache with the numeric uid (zero device forever)
            for c in cands:
                try:
                    _alias_store(c.get("douyin_id") or c.get("nickname") or "",
                                 c.get("sec_uid") or "",
                                 c.get("uid") or "",
                                 c.get("nickname") or "")
                except Exception:
                    pass
        except Exception:
            users = []
    if not users:
        # 2026-12-18: name_search_v2 通道已死 (e125 头组 18.6 天) — 回落
        # search_oracle (设备 oracle 链, 设备在场时可用)。
        try:
            # 2026-12-30: DISABLED without device authorization - SignOracle
            # cold-starts frida+aweme on the device PER CALL; with the device
            # absent each attempt spawns a dying aweme process = 0xc0000142
            # popup loop on the user's desktop. This fallback needs an
            # explicit DOUYIN_DEVICE_ORACLE=1 env to run.
            import os as _os
            if not _os.environ.get("DOUYIN_DEVICE_ORACLE"):
                raise RuntimeError("device oracle disabled (no DOUYIN_DEVICE_ORACLE=1)")
            from . import search_oracle
            d = search_oracle.search(text, count=20)
            # 深扫全部 user 卡 (unique_id/nickname 精确匹配在下方统一做)
            found: dict[str, dict] = {}

            def _walk(o):
                if isinstance(o, dict):
                    s = o.get("sec_uid")
                    if s and str(s).startswith("MS4w") and s not in found:
                        found[s] = {"unique_id": o.get("unique_id") or o.get("short_id"),
                                    "nickname": o.get("nickname") or o.get("name"),
                                    "sec_uid": s}
                    for v in o.values():
                        _walk(v)
                elif isinstance(o, list):
                    for v in o:
                        _walk(v)

            _walk(d.get("business_data") or d.get("data") or [])
            users = list(found.values())
            # 2026-12-18: 用户卡排序洗牌 — 目标可能不以首卡出现, 甚至不以
            # user_card 形态出现 (藏在 related/author 深处)。精确匹配扩展:
            # unique_id/nickname 之外, 也认 uid 精确值 (纯数字输入场景)。
            want_uid = text.strip() if text.strip().isdigit() else None
            extra = []
            for s, u in found.items():
                uid_v = str(u.get("uid") or "")
                if want_uid and uid_v == want_uid and s not in {x.get("sec_uid") for x in users}:
                    extra.append({"sec_uid": s, "uid": uid_v,
                                  "unique_id": u.get("unique_id"),
                                  "nickname": u.get("nickname")})
            users.extend(extra)
        except Exception:
            users = []
    if not users:
        return None
    want = text.strip().lower()
    if not want:
        return None
    for u in users:
        for k in ("unique_id", "nickname"):
            v = (u.get(k) or "").strip().lower()
            if v and v == want:
                return u.get("sec_uid") or None
    # 2026-12-18 终手: 搜索响应里的 unique_id 可能是 short_id (非抖音号),
    # 精确匹配会漏。取候选 sec_uid 逐个 profile 验证 unique_id (≤3 个,
    # oracle 链)。确定性收口。
    try:
        from .oracle_reads import profile_oracle
        cands = [u.get("sec_uid") for u in users
                 if u.get("sec_uid") and (u.get("nickname") or "").strip()][:3]
        for sec in cands:
            prof = profile_oracle(sec) or {}
            for k in ("unique_id", "short_id"):
                if str(prof.get(k) or "").strip().lower() == want:
                    return sec
    except Exception:
        pass
    return None


def parse_query(text: str) -> dict:
    """识别输入形态: {'kind': 'uid'|'sec_uid'|'douyin_id', 'value': str}.

    支持: 纯数字 uid / sec_uid 原文 / 含 sec_uid 的主页链接 / v.douyin.com 短链
    (含整段分享口令文本 — 302 Location 解析) / 抖音号 (字母数字, sug 联想解析)。
    """
    text = (text or "").strip()
    if not text:
        return {"kind": "invalid", "value": "", "reason": "输入为空"}
    if text.isdigit() and 6 <= len(text) <= 20:
        return {"kind": "uid", "value": text}
    m = _SEC_RE.search(text)
    if m:
        return {"kind": "sec_uid", "value": m.group(0)}
    if _SHORT_LINK_RE.search(text):
        sec = resolve_short_link(text)
        if sec:
            return {"kind": "sec_uid", "value": sec}
        return {"kind": "invalid", "value": text,
                "reason": "短链解析失败 (网络/链接失效), 请改粘主页长链或 sec_uid"}
    # 名称 (含中文/emoji 等非 ID 字符) — 2026-11-26 v2 搜索通道打通后可直查:
    # 精确匹配昵称的账号卡 → sec_uid (不含链接/sec_uid 特征才走此路)。
    return {"kind": "douyin_id", "value": text}


# ---- sec_uid → uid ----

def resolve_uid(sec_uid: str, token: str) -> str | None:
    """解析 sec_uid → uid (aweme/v1/user/profile/other/, 需签名).

    webcast/user/ 只收数字 uid, 所以 sec_uid 输入必须先走这一步。
    配方同 lab e113_t6_poller (source_type=4; aweme-eagle user/n 已测 502 弃用)。
    """
    q = _common_q(sec_user_id=sec_uid, source_type=4)
    url = "https://aweme.snssdk.com/aweme/v1/user/profile/other/?" + urlencode(q)
    d = None
    try:
        d = _signed_get(url)
    except Exception:
        d = None
    u = (d.get("user") or {}) if isinstance(d, dict) else {}
    uid = u.get("uid") or u.get("id_str") or u.get("id")
    if uid:
        return str(uid)
    # 2026-12-18: unidbg 签名器 NEPTUNE 漂移已死 + profile/other 软壳 user:{} —
    # 回落设备 oracle 链 (oracle 七头 + e125 头族, 实测 sc=0 真档案)。
    try:
        from . import _oracle_profile  # noqa: F401  (lazy module below)
    except ImportError:
        pass
    try:
        from .oracle_reads import resolve_uid_oracle
        return resolve_uid_oracle(sec_uid)
    except Exception:
        return None


_LEGACY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "Chrome/120 Safari/537.36")


def _legacy_resolve(sec_uid: str) -> dict | None:
    """Zero-device identity resolution via iesdouyin legacy web API
    (2026-12-20 verified: no signature, no cookie, no numeric uid).
    Returns {sec_uid, unique_id, nickname, avatar} or None."""
    if not sec_uid:
        return None
    try:
        import httpx
        r = httpx.get(
            f"https://www.iesdouyin.com/web/api/v2/user/info/?sec_uid={sec_uid}",
            headers={"User-Agent": _LEGACY_UA}, timeout=10,
            follow_redirects=True, verify=False)
        if r.status_code != 200:
            return None
        body = r.text.lstrip()
        if not body.startswith("{"):
            return None
        d = json.loads(body)
        if d.get("status_code") != 0:
            return None
        u = d.get("user_info") or {}
        if not u.get("sec_uid") and not u.get("nickname"):
            return None
        av = (u.get("avatar_medium") or u.get("avatar_thumb") or {})
        av_urls = av.get("url_list") or []
        return {"sec_uid": u.get("sec_uid") or sec_uid,
                "unique_id": u.get("unique_id") or "",
                "nickname": u.get("nickname") or "",
                "avatar": av_urls[0] if av_urls else ""}
    except Exception:
        return None


def _legacy_resolve_by_id(douyin_id: str) -> dict | None:
    """Reverse direction zero-device resolve: douyin_id -> sec_uid.
    2026-12-23 verified: the same legacy /user/info/ endpoint accepts
    unique_id= and returns the full card (no signature, no device).
    This is the stable fallback that makes douyin_id queries work even
    when v2 search / SPA tab / oracle are all unavailable."""
    if not douyin_id:
        return None
    try:
        import httpx
        r = httpx.get(
            "https://www.iesdouyin.com/web/api/v2/user/info/",
            params={"unique_id": douyin_id},
            headers={"User-Agent": _LEGACY_UA}, timeout=10,
            follow_redirects=True, verify=False)
        if r.status_code != 200:
            return None
        body = r.text.lstrip()
        if not body.startswith("{"):
            return None
        d = json.loads(body)
        if d.get("status_code") != 0:
            return None
        u = d.get("user_info") or {}
        if not u.get("sec_uid"):
            return None
        av = (u.get("avatar_medium") or u.get("avatar_thumb") or {})
        av_urls = av.get("url_list") or []
        return {"sec_uid": u.get("sec_uid"),
                "unique_id": u.get("unique_id") or douyin_id,
                "nickname": u.get("nickname") or "",
                "avatar": av_urls[0] if av_urls else ""}
    except Exception:
        return None


# ---- 三段查询 ----

def pay_grade_token_only(uid: str) -> dict | None:
    """Pay grade via webcast/user with X-Tt-Token headers ONLY (2026-12-20:
    verified - no signature, no device needed; e122's signature requirement
    was for the old unidbg chain). Full flat shape for the frontend."""
    q = urlencode({**DEV, "target_uid": str(uid), "user_open_id": str(uid),
                   "packed_level": 2, "with_host_info": 0})
    d = _token_get(f"{BASE_WEBCAST}/webcast/user/?{q}",
                   _pick_live_token())
    if d.get("status_code") != 0:
        return None
    data = d.get("data") or {}
    # shape: user fields directly under data (no nested .user in this variant)
    u = data.get("user") or (data if data.get("id") or data.get("id_str") else {})
    if not u:
        return None
    pg = u.get("pay_grade") or {}
    av = (u.get("avatar_medium") or u.get("avatar_thumb") or {})
    av_urls = av.get("url_list") or []
    return {"uid": str(u.get("id_str") or u.get("id") or uid),
            "sec_uid": u.get("sec_uid") or "",
            "nickname": u.get("nickname"),
            "avatar": av_urls[0] if av_urls else (av.get("uri") or ""),
            "pay_level": pg.get("level"),
            "total_diamond": pg.get("total_diamond_count"),
            "grade_min": pg.get("this_grade_min_diamond"),
            "grade_max": pg.get("this_grade_max_diamond"),
            "in_rebirth": pg.get("in_rebirth"),
            "top_vip_no": str(u.get("top_vip_no") or "")}


def pay_grade_of(uid: str) -> dict | None:
    """消费等级 (webcast/user/?target_uid=; 任意用户; 需签名).

    20001 为偶发限频/瞬时错误 (2026-11-23 用户实测): 失败重试 1 次, 间隔 1.5s。
    """
    from urllib.parse import urlencode
    d = None
    for attempt in range(2):
        q = _common_q(target_uid=uid, user_open_id=uid, packed_level=2, with_host_info=0)
        url = BASE_WEBCAST + "/webcast/user/?" + urlencode(q)
        d = _signed_get(url)
        if isinstance(d, dict) and d.get("status_code") in (0, None):
            break
        if attempt == 0:
            time.sleep(1.5)
    if not isinstance(d, dict) or d.get("status_code") not in (0, None):
        raise RuntimeError(f"webcast/user status={d.get('status_code') if isinstance(d, dict) else '?'}")
    data = d.get("data") if isinstance(d.get("data"), dict) else d
    u = data.get("user") or data
    pg = u.get("pay_grade") or {}
    av = (u.get("avatar_medium") or u.get("avatar_thumb") or {})
    av_urls = av.get("url_list") or []
    return {
        "uid": str(u.get("id_str") or u.get("id") or uid),
        "sec_uid": u.get("sec_uid") or (data.get("sec_uid") if isinstance(data, dict) else "") or "",
        "nickname": u.get("nickname"),
        "avatar": av_urls[0] if av_urls else (av.get("uri") or ""),
        "pay_level": pg.get("level"),
        "total_diamond": pg.get("total_diamond_count"),
        "grade_min": pg.get("this_grade_min_diamond"),
        "grade_max": pg.get("this_grade_max_diamond"),
        "next_diamond": pg.get("next_diamond"),
        # 2026-12-24: level-rebirth support. douyin resets the level via
        # '重生' (in_rebirth=True); the ORIGINAL level is not in the API
        # response (server-side only), so we can only flag it happened.
        "in_rebirth": pg.get("in_rebirth"),
    }


_TOKEN_OK: dict[str, bool] = {}  # token -> alive (liveness probe cache)


def _pick_live_token() -> str:
    """First token that actually answers a fandom call (2026-12-19: dead dy1
    with sc=8 broke every query because _pick_token blindly took the first
    file). Liveness = calendar sc==0 (cheap, one request). Result cached for
    the process lifetime; dead entries are retried only when no cached-alive
    token exists."""
    tokens_dir = DATA_DIR / "fansclub_tokens"
    cands: list[str] = []
    for p in sorted(tokens_dir.glob("*.json")):
        try:
            t = json.loads(p.read_text(encoding="utf-8")).get("x_tt_token")
            if t:
                cands.append(str(t))
        except Exception:
            continue
    alive = [t for t in cands if _TOKEN_OK.get(t)]
    rest = [t for t in cands if not _TOKEN_OK.get(t)]
    for t in alive + rest:
        try:
            q = urlencode({**DEV, "business_id": "63871524957",
                           "business_type": 4})
            d = _token_get(f"{BASE_FANDOM}/ent/fandom/user/calendar/?{q}", t)
            if d.get("status_code") == 0:
                _TOKEN_OK[t] = True
                return t
            _TOKEN_OK[t] = False
        except Exception:
            _TOKEN_OK[t] = False
    raise RuntimeError("all fansclub tokens dead, recapture required")


_ID_ALIAS_PATH = None


def _id_alias_cache_path():
    global _ID_ALIAS_PATH
    if _ID_ALIAS_PATH is None:
        _ID_ALIAS_PATH = (Path(__file__).resolve().parent.parent
                          / "data" / "id_alias_cache.json")
    return _ID_ALIAS_PATH


def _alias_lookup(douyin_id: str) -> dict | None:
    """douyin_id/nickname -> {sec_uid, uid, nickname} from past successes."""
    cache = _load_json_file(_id_alias_cache_path(), {})
    hit = cache.get(douyin_id.strip().lower())
    if hit and hit.get("sec_uid"):
        return hit
    return None


def _alias_store(douyin_id: str, sec_uid: str, uid: str, nickname: str) -> None:
    """Store douyin_id/uid -> identity ONLY (2026-12-20 user verdict:
    nicknames are not unique on douyin, so they must never be lookup keys)."""
    if not douyin_id or not sec_uid:
        return
    try:
        p = _id_alias_cache_path()
        cache = _load_json_file(p, {})
        # purge nickname-keyed entries written by earlier versions
        for k in [k for k in cache if cache[k].get("nickname") == k]:
            cache.pop(k, None)
        cache[str(douyin_id).strip().lower()] = {
            "sec_uid": sec_uid, "uid": str(uid or ""),
            "nickname": nickname or "", "ts": int(time.time())}
        p.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    except Exception:
        pass


def fandoms_of(uid: str, token: str) -> list[dict]:
    """任意用户的全部粉丝团 (fandom 域; X-Tt-Token 即可)."""
    out, offset = [], 0
    while True:
        q = urlencode({**DEV, "uid": uid, "offset": offset, "count": 20,
                       "is_login": 1})
        d = _token_get(f"{BASE_FANDOM}/ent/fandom/user/fandoms/?{q}", token)
        if d.get("status_code") != 0:
            sc = d.get("status_code")
            if sc == 8:
                raise RuntimeError("token 失效 (sc=8 游客态), 请重抓凭证")
            raise RuntimeError(f"fandoms status={sc}")
        page = d.get("fandoms") or []
        out.extend(page)
        if not d.get("has_more") or not page or len(out) >= 200:
            break
        offset += len(page)
        time.sleep(0.3)
    return out


def _pick_token() -> str:
    """从 fansclub_tokens 取第一个可用 token (查询身份影响 personal/meta 的
    is_login 视角, 但目标用户数据由 target_user_id 决定)."""
    tokens_dir = DATA_DIR / "fansclub_tokens"
    for p in sorted(tokens_dir.glob("*.json")):
        try:
            t = json.loads(p.read_text(encoding="utf-8")).get("x_tt_token")
            if t:
                return str(t)
        except Exception:
            continue
    raise RuntimeError("data/fansclub_tokens/ 无可用 token")


TOKEN_UID: str | None = None  # token 本人 uid (lazy; 见 _token_uid)
_PG_FAILED: set[str] = set()  # uids already failed via unidbg pay_grade_of


def _all_tokens() -> list[tuple[str, str]]:
    """全部可用 token [(label, token)] — 逐团探测用全账户并集扩大覆盖面
    (2026-11-26: 单 dy1 只有 18 团, 四账户并集 25 团; dy2=alloy 小号等)。"""
    out: list[tuple[str, str]] = []
    tokens_dir = DATA_DIR / "fansclub_tokens"
    for p in sorted(tokens_dir.glob("*.json")):
        try:
            t = json.loads(p.read_text(encoding="utf-8")).get("x_tt_token")
            if t:
                out.append((p.stem, str(t)))
        except Exception:
            continue
    return out


def _token_uid(token: str) -> str | None:
    """token 本人 uid: personal/meta 不带 target_user_id 默认查本人, 用
    self 列表团逐个与候选 uid 的 nick 对拍得出 (一次性, 模块级缓存)。

    已知本人 uid 的场景 (e122 lab 实测记录 3079066458797438=千逐/dy1) 直接走缓存。
    """
    global TOKEN_UID
    if TOKEN_UID:
        return TOKEN_UID
    try:
        my_entries = fandoms_of("3079066458797438", token)  # uid 被端点忽略, 返回本人团
        if not my_entries:
            return None
        fid = my_entries[0]["fandom_id"]
        q0 = urlencode({**DEV, "fandom_id": fid})
        m0 = _token_get(f"{BASE_FANDOM}/ent/fandom/personal/meta/?{q0}", token)
        self_nick = ((m0.get("personal_fandom_meta") or {}).get("nick_name") or "")
        # 本人 uid 已知 (lab e122 实测 dy1=3079066458797438); 其余 token 走 nick 对拍
        q1 = urlencode({**DEV, "fandom_id": fid, "target_user_id": "3079066458797438"})
        m1 = _token_get(f"{BASE_FANDOM}/ent/fandom/personal/meta/?{q1}", token)
        cand_nick = ((m1.get("personal_fandom_meta") or {}).get("nick_name") or "")
        if self_nick and self_nick == cand_nick:
            TOKEN_UID = "3079066458797438"
            return TOKEN_UID
    except Exception:
        return None
    return None


def query_user(raw_text: str) -> dict:
    """总入口: 解析 → (sec_uid 解析 uid) → pay_grade + fandoms + per-fandom meta.

    返回 {ok, input, user{...}, clubs[{...}], errors[...]} — 单段失败不整体失败.
    """
    parsed = parse_query(raw_text)
    if parsed["kind"] == "invalid":
        return {"ok": False, "input": raw_text, "reason": parsed["reason"],
                "user": None, "clubs": [], "errors": []}

    token = _pick_live_token()
    errors: list[str] = []
    token_uid = _token_uid(token) or ""

    # 1. uid (sec_uid 需解析; 抖音号需先 sug 联想出 sec_uid)
    sec_seen: str | None = None  # 途中拿到的 sec_uid (库对照用)
    spa_ident = None  # 2026-12-26: identity card fetched during SPA uid resolve
    if parsed["kind"] == "sec_uid":
        sec_seen = parsed["value"]
        uid = resolve_uid(parsed["value"], token)
        if not uid:
            # zero-device identity fallback: legacy API shows who this is,
            # but numeric-uid data (pay_grade/fandoms) stays unavailable.
            # 2026-12-24: use sec_seen (the resolved sec), NOT parsed.value -
            # for a douyin_id input parsed.value is the ID itself, and
            # _legacy_resolve expects a sec_uid (YUCY0723 case: correct
            # sec was already found, calling with the id returned None and
            # produced the stale dead-end error).
            ident = _legacy_resolve(sec_seen or parsed["value"])
            if ident:
                try:
                    _alias_store(parsed["value"], ident["sec_uid"], "",
                                 ident.get("nickname") or "")
                except Exception:
                    pass
                return {"ok": True, "input": raw_text,
                        "user": {"sec_uid": ident["sec_uid"],
                                 "nickname": ident["nickname"],
                                 "avatar": ident["avatar"],
                                 "unique_id": ident["unique_id"],
                                 "limited": "数字 uid 未解析 — 消费等级与粉丝团需数字 uid 或已缓存身份"},
                        "clubs": [], "query_lib_membership": [],
                        "errors": [], "queried_at": int(time.time())}
            return {"ok": False, "input": raw_text,
                    "reason": "解析 uid 失败 — 签名设备离线且身份解析不可用。"
                            "可改用纯数字 uid 直查", "user": None,
                    "clubs": [], "errors": []}
    elif parsed["kind"] == "douyin_id":
        # 2026-12-20: alias cache first - past successful resolutions of the
        # same douyin_id/nickname resolve instantly, immune to search recall
        # drift (the recurring "same person queried before now fails" case).
        alias = _alias_lookup(parsed["value"])
        sec = alias["sec_uid"] if alias else None
        if not sec:
            # 2026-11-26: v2 搜索通道打通 (t10, e125 新鲜 ticket 头组) — 名称/字母号首选,
            # sug 联想降级为第二路 (sug 对字母号不下发账号卡的老结论仍对 sug 本身成立)
            sec = _resolve_via_name_search(parsed["value"])
            if not sec:
                sec = resolve_douyin_id(parsed["value"])
            if not sec:
                # 2026-12-26: web template replay search (zero-device,
                # captcha-trust based) - exact match on nickname/unique_id
                try:
                    from .web_search_replay import search_candidates as _wsr
                    for c in (_wsr(parsed["value"], count=8) or []):
                        if ((c.get("nickname") or "").strip() == parsed["value"].strip()
                                or (c.get("unique_id") or "").strip().lower() == parsed["value"].strip().lower()):
                            sec = c["sec_uid"]
                            try:
                                _alias_store(parsed["value"], sec,
                                             c.get("uid") or "",
                                             c.get("nickname") or "")
                            except Exception:
                                pass
                            break
                except Exception:
                    pass
            if not sec:
                # 2026-12-23: zero-device legacy reverse resolve (unique_id=
                # param, no signature) - stable when v2/SPA/oracle all dead
                ident = _legacy_resolve_by_id(parsed["value"])
                if ident:
                    sec = ident["sec_uid"]
                    try:
                        _alias_store(parsed["value"], ident["sec_uid"], "",
                                     ident.get("nickname") or "")
                    except Exception:
                        pass
        if not sec:
            if parsed["value"].isdigit():
                reason = ("抖音号未匹配到用户 — 确认号码无误 (数字抖音号偶发限频, 可重试), "
                          "或改用「分享链接」粘贴")
            else:
                reason = ("该抖音号未成功查询过 (无本地解析记录), 且搜索通道当前未召回 "
                          "— 可改用「数字 uid」或「分享链接/主页链接」粘贴 (确定性解析); "
                          "首次成功后此抖音号即永久缓存, 之后稳定直查")
            return {"ok": False, "input": raw_text, "reason": reason,
                    "user": None, "clubs": [], "errors": []}
        sec_seen = sec
        # alias hit carries the uid from the past success - zero resolution
        uid = (alias or {}).get("uid") or ""
        if not uid:
            # 2026-12-24: the parse-time alias lookup may have missed (this
            # run stored a new entry); re-scan the cache by sec_uid - a past
            # full resolve of ANY input form may carry the numeric uid.
            _ac = _load_json_file(_id_alias_cache_path(), {})
            for _v in _ac.values():
                if _v.get("sec_uid") == sec and _v.get("uid"):
                    uid = str(_v["uid"])
                    break
        if not uid:
            uid = resolve_uid(sec, token)
        if not uid:
            # 2026-12-24: zero-device SPA fallback - the shared chrome opens
            # the profile page and pairs sec_uid/uid from the XHR payload.
            # ~6s; result is cached by the caller below so once per user.
            try:
                from .sec2uid_spa import sec_to_uid_spa
                spa_uid = sec_to_uid_spa(sec)
                if spa_uid:
                    uid = spa_uid
                    # 2026-12-26: fetch the identity card too (nickname/
                    # avatar/unique_id) - SPA only pairs sec/uid; merged
                    # into the user card after it is initialized below.
                    spa_ident = _legacy_resolve(sec)
                    try:
                        _alias_store(parsed["value"], sec, uid,
                                     (spa_ident or {}).get("nickname")
                                     if spa_ident else (alias or {}).get("nickname") or "")
                    except Exception:
                        pass
            except Exception:
                pass
        if not uid:
            # 2026-12-24: identity is already resolved (sec_seen); return the
            # limited-success card instead of the stale signer-offline
            # dead-end. Numeric-uid data (pay_grade/fandoms) stays
            # unavailable until an alias/signed path yields the uid.
            ident = _legacy_resolve(sec_seen)
            if ident:
                return {"ok": True, "input": raw_text,
                        "user": {"sec_uid": ident["sec_uid"],
                                 "nickname": ident["nickname"],
                                 "avatar": ident["avatar"],
                                 "unique_id": ident["unique_id"],
                                 "limited": "数字 uid 未解析 — 消费等级与粉丝团需数字 uid；可改用「分享链接」或稍后重试 (SPA 搜索可用时自动补全)"},
                        "clubs": [], "query_lib_membership": [],
                        "errors": [], "queried_at": int(time.time())}
            return {"ok": False, "input": raw_text,
                    "reason": "解析 uid 失败 — 签名设备离线且身份解析不可用。"
                            "可改用「分享链接」或纯数字 uid 直查", "user": None,
                    "clubs": [], "errors": []}
    else:
        uid = parsed["value"]
        # 纯数字输入可能是 short_id (抖音号) 而非 uid — 2026-11-24 实测:
        # 97111957202 是 short_id, 真实 uid=2643657555192125; webcast/user 对
        # short_id 返回 20001。先按 uid 查消费等级, 20001 时用 sug 卡兜底换真 uid。
        try:
            pg0 = pay_grade_of(uid)
            if pg0 and pg0.get("sec_uid"):
                sec_seen = pg0["sec_uid"]
            if not sec_seen:
                # 2026-12-23: digit input may still be a douyin_id; try the
                # zero-device legacy reverse resolve BEFORE any error path
                ident0 = _legacy_resolve_by_id(uid)
                if ident0:
                    sec_seen = ident0["sec_uid"]
                    _alias_store(uid, sec_seen, "",
                                 ident0.get("nickname") or "")
        except Exception as exc:
            # 2026-12-23: signer down (device frida gone) also lands here -
            # that must NOT block identity resolution. Try zero-device too.
            ident0 = _legacy_resolve_by_id(uid)
            if ident0:
                sec_seen = ident0["sec_uid"]
                try:
                    _alias_store(uid, sec_seen, "",
                                 ident0.get("nickname") or "")
                except Exception:
                    pass
            if not sec_seen:
                # 2026-12-25: signer-down on a plain uid input must not kill
                # the whole query - section 2's token-only pay grade still
                # works (verified: own uid returns Lv via webcast token).
                pass
            _PG_FAILED.add(uid)  # unidbg dead for this uid - don't retry below
            if "20001" in str(exc):
                # 20001 = 按 uid 查无此人 → 输入多半是抖音号/short_id 而非 uid,
                # 用 v2 搜索精确匹配换真 uid (2026-11-26: 98422505740 实证 =
                # 纯数字抖音号「🌈随便」), v2 未命中再回落 sug 联想卡。
                sec_fb = _resolve_via_name_search(uid)
                if not sec_fb:
                    sec_fb = resolve_douyin_id(uid)
                if not sec_fb:
                    # 2026-12-23: zero-device legacy reverse resolve
                    ident_fb = _legacy_resolve_by_id(uid)
                    if ident_fb:
                        sec_fb = ident_fb["sec_uid"]
                        try:
                            _alias_store(uid, sec_fb, "",
                                         ident_fb.get("nickname") or "")
                        except Exception:
                            pass
                if sec_fb:
                    sec_seen = sec_fb
                    # alias cache may already carry the numeric uid (SPA
                    # search candidates are stored at resolution time)
                    _alias = _load_json_file(_id_alias_cache_path(), {})
                    alias_uid = ""
                    for _k, _v in _alias.items():
                        if _v.get("sec_uid") == sec_fb and _v.get("uid"):
                            alias_uid = str(_v["uid"])
                            break
                    real_uid = alias_uid or resolve_uid(sec_fb, token)
                    if real_uid:
                        uid = real_uid
                    else:
                        # zero-device: identity via legacy API + alias store,
                        # limited result instead of a dead-end error
                        ident = _legacy_resolve(sec_fb)
                        if ident:
                            _alias_store(ident.get("unique_id") or uid,
                                         ident["sec_uid"], "",
                                         ident.get("nickname") or "")
                            return {"ok": True, "input": raw_text,
                                    "user": {"sec_uid": ident["sec_uid"],
                                             "nickname": ident["nickname"],
                                             "avatar": ident["avatar"],
                                             "unique_id": ident["unique_id"],
                                             "limited": "数字 uid 未解析 — 消费等级与粉丝团需数字 uid；可改用「分享链接」或稍后重试 (SPA 搜索可用时自动补全)"},
                                    "clubs": [], "query_lib_membership": [],
                                    "errors": [], "queried_at": int(time.time())}
                        errors.append("消费等级: 数字号兜底解析 uid 失败")
                else:
                    errors.append(f"消费等级: {str(exc)[:120]} (按 uid/抖音号均未命中)")
            # non-20001: section 2 below handles oracle fallback + reporting

    # 2. 消费等级 (无论上面哪条路径, 此处按最终 uid 统一查一次)
    user: dict = {"uid": uid}
    if sec_seen:
        user["sec_uid"] = sec_seen
    if spa_ident:
        user.update({"nickname": spa_ident.get("nickname") or "",
                     "avatar": spa_ident.get("avatar") or "",
                     "unique_id": spa_ident.get("unique_id") or ""})
    elif sec_seen and not user.get("nickname"):
        # 2026-12-26: uid came from cache re-scan (SPA block skipped) but
        # the identity card was never fetched - fetch it now. Prefer the
        # id-direction card (it carries unique_id) for digit/letter inputs.
        ident2 = None
        if parsed["kind"] == "uid" and parsed["value"].isdigit():
            ident2 = _legacy_resolve_by_id(parsed["value"])
            if ident2 and ident2.get("sec_uid") != sec_seen:
                ident2 = None  # different account - ignore
        if not ident2:
            ident2 = _legacy_resolve(sec_seen)
        if ident2:
            user.update({"nickname": ident2.get("nickname") or "",
                         "avatar": ident2.get("avatar") or "",
                         "unique_id": ident2.get("unique_id") or ""})
            try:
                _alias_store(raw_text, sec_seen, uid,
                             ident2.get("nickname") or "")
            except Exception:
                pass
    pg_err = ""
    # 2026-12-20: token-only webcast/user works with X-Tt-Token headers (no
    # signature, no device) - use it FIRST, before unidbg/oracle.
    short_id_signal = False
    try:
        pg_t = pay_grade_token_only(uid)
        if pg_t:
            user.update(pg_t)
            pg = pg_t
        else:
            pg = None
            # 'no record' = numeric input is a douyin_id/short_id, not a uid
            short_id_signal = True
    except Exception as exc:
        pg = None
        pg_err = str(exc)[:120]
    if pg is None and short_id_signal:
        # 2026-12-21: numeric input is a douyin_id, not a uid - run the same
        # resolution fallback as the 20001 path (SPA/oracle search + legacy
        # identity), zero-device first.
        sec_fb = _resolve_via_name_search(uid)
        if not sec_fb:
            sec_fb = resolve_douyin_id(uid)
        if sec_fb:
            sec_seen = sec_fb
            _alias = _load_json_file(_id_alias_cache_path(), {})
            alias_uid = ""
            for _k, _v in _alias.items():
                if _v.get("sec_uid") == sec_fb and _v.get("uid"):
                    alias_uid = str(_v["uid"])
                    break
            real_uid = alias_uid or resolve_uid(sec_fb, token)
            if real_uid:
                uid = real_uid
                try:
                    pg_t = pay_grade_token_only(uid)
                    if pg_t:
                        user.update(pg_t)
                        pg = pg_t
                except Exception:
                    pg = None
            else:
                ident = _legacy_resolve(sec_fb)
                if ident:
                    _alias_store(ident.get("unique_id") or uid,
                                 ident["sec_uid"], "",
                                 ident.get("nickname") or "")
                    return {"ok": True, "input": raw_text,
                            "user": {"sec_uid": ident["sec_uid"],
                                     "nickname": ident["nickname"],
                                     "avatar": ident["avatar"],
                                     "unique_id": ident["unique_id"],
                                     "limited": "数字 uid 未解析 — 消费等级与粉丝团需数字 uid；可改用「分享链接」或稍后重试 (SPA 搜索可用时自动补全)"},
                            "clubs": [], "query_lib_membership": [],
                            "errors": [], "queried_at": int(time.time())}
    if pg is None and uid not in _PG_FAILED:
        try:
            pg = pay_grade_of(uid)
        except Exception as exc:
            pg = None
            _PG_FAILED.add(uid)
            pg_err = str(exc)[:120]
        if pg:
            user.update(pg)
    if pg is None:
        # device oracle as last resort
        try:
            from .oracle_reads import pay_grade_oracle
            pg2 = pay_grade_oracle(uid)
            if pg2:
                user.update(pg2)
            else:
                errors.append("消费等级: oracle 链也失败 (设备未运行/头族过期)")
        except Exception as exc2:
            errors.append(f"消费等级: {pg_err or str(exc2)[:60]}")

    # 3. 粉丝团 — 2026-11-24 重构 (实测纠正 e122 错误结论):
# ent/fandom/user/fandoms/?uid= 对 uid 参数免疫, 恒返回 token 本人团列表
# (e122 当时只用自己的 uid 验证过, "任意用户✅" 结论错误)。
# 任意用户×任意团的唯一可用通路 = personal/meta?target_user_id= 逐团探测:
#   - 目标是 token 本人 → 仍走本人团列表 (信息最全: has_signed 等)
#   - 目标是他人 → 用本人团列表里的 anchor→fandom_id 映射逐团探 target,
#     joined_days>0 / light_medal_cnt>0 即为已入团; 未探测到 = 未加这些团。
#     (2026-11-25: 主播本人是例外 — 对自家团 joined_days=0, 按 anchor_uid==uid
#     判定"主播本人"命中; fandom_type_name 是团类型不可用作判定。逐团探测分支
#     补读顶层 live_fans_club_badge — 灯牌等级对他人也下发, 之前漏读致"未公开"。)
#     覆盖面 = token 所在的团 (查询库大主播基本都在内), 无法枚举他人全部团。
    clubs: list[dict] = []
    try:
        # 2026-11-26: 全 token 并集 (dy1 18 团 + dy2/3/4 各自的团, 按 fandom_id 去重
        # ≈25 团)。单 token 覆盖面太小 (alloy 小号的团只在其本人 token 列表里)。
        if uid == token_uid:
            # 本人查询: 仍用首选 token 本人团 (信息最全: has_signed 等)
            my_entries = fandoms_of(TOKEN_UID or uid, token)
            clubs = [{
                "fandom_id": str(e.get("fandom_id") or ""),
                "title": e.get("title") or ((e.get("live_fans_club_info") or {}).get("anchor_uid") or ""),
                "anchor_uid": str((e.get("live_fans_club_info") or {}).get("anchor_uid") or ""),
                "fans_count": (e.get("live_fans_club_info") or {}).get("fans_count"),
                "join_user_cnt": e.get("join_user_cnt"),
                "hot_value": e.get("hot_value"),
                "user_join_status": e.get("user_join_status"),
                "level": None,
                "joined_days": None,
                "continues_sign_days": None,
                "light_medal_cnt": None,
                "is_member": False,
                "_meta_done": False,
            } for e in my_entries]
            for c in clubs[:30]:
                q = urlencode({**DEV, "fandom_id": c["fandom_id"],
                               "target_user_id": uid})
                try:
                    m = _token_get(f"{BASE_FANDOM}/ent/fandom/personal/meta/?{q}", token)
                    if m.get("status_code") == 0:
                        meta = m.get("personal_fandom_meta") or {}
                        badge = m.get("live_fans_club_badge")
                        c.update({
                            "joined_days": meta.get("joined_days"),
                            "continues_sign_days": meta.get("continues_sign_days"),
                            "light_medal_cnt": meta.get("light_medal_cnt"),
                            "level": (badge or {}).get("level"),
                            "club_name": (badge or {}).get("club_name") or "",
                            "fans_badge_status": (badge or {}).get("fans_badge_status"),
                            "badge_absent": badge is None,
                            "is_member": (meta.get("joined_days") or 0) > 0,
                            "_meta_done": True,
                        })
                except Exception as exc:
                    errors.append(f"meta[{c['title'][:12]}]: {str(exc)[:80]}")
                time.sleep(0.3)
        else:
            # 他人查询: 全 token 团列表并集后逐团探 target (去重, 上限 40 团防刷)
            seen_fids: set[str] = set()
            probe_clubs: list[dict] = []
            for label, tk in _all_tokens():
                try:
                    my_entries = fandoms_of(TOKEN_UID or uid, tk)
                except Exception as exc:
                    errors.append(f"{label} 团列表: {str(exc)[:60]}")
                    continue
                for e in my_entries:
                    fid = str(e.get("fandom_id") or "")
                    if not fid or fid in seen_fids:
                        continue
                    seen_fids.add(fid)
                    probe_clubs.append({
                        "fandom_id": fid,
                        "title": e.get("title") or ((e.get("live_fans_club_info") or {}).get("anchor_uid") or ""),
                        "anchor_uid": str((e.get("live_fans_club_info") or {}).get("anchor_uid") or ""),
                        "fans_count": (e.get("live_fans_club_info") or {}).get("fans_count"),
                        "join_user_cnt": e.get("join_user_cnt"),
                        "hot_value": e.get("hot_value"),
                        "user_join_status": e.get("user_join_status"),
                        "level": None,
                        "joined_days": None,
                        "continues_sign_days": None,
                        "light_medal_cnt": None,
                        "is_member": False,
                        "_meta_done": False,
                    })
                time.sleep(0.5)
            # 2026-11-25: 主播本人对自家团 joined_days=0 (陈泽实测), is_member 需并上
            # anchor_uid==uid; 灯牌等级读顶层 live_fans_club_badge (对他人也下发)。
            # 2026-11-26: light_medal_cnt>0 但 joined_days=0 = "有灯牌记录未入圈"
            # (alloy 小号在 安若/瑞安 两团实测) — 也保留展示, 不再静默过滤。
            def _probe_club(c):
                q = urlencode({**DEV, "fandom_id": c["fandom_id"],
                               "target_user_id": uid})
                try:
                    m = _token_get(f"{BASE_FANDOM}/ent/fandom/personal/meta/?{q}", token)
                    if m.get("status_code") == 0:
                        meta = m.get("personal_fandom_meta") or {}
                        jd = meta.get("joined_days") or 0
                        lm = meta.get("light_medal_cnt") or 0
                        # 注意: fandom_type_name="主播" 是"主播的团"这一团类型,
                        # 所有团都有, 不能作为判定条件 (首版误判, 2026-11-25)。
                        is_anchor = (c.get("anchor_uid") or "") == str(uid)
                        badge = m.get("live_fans_club_badge")
                        c.update({
                            "joined_days": jd if jd > 0 else None,
                            "continues_sign_days": meta.get("continues_sign_days"),
                            "light_medal_cnt": lm if lm > 0 else None,
                            "level": (badge or {}).get("level"),
                            "club_name": (badge or {}).get("club_name") or "",
                            "fans_badge_status": (badge or {}).get("fans_badge_status"),
                            "badge_absent": badge is None,
                            "is_member": jd > 0 or is_anchor,
                            "badge_only": (jd == 0 and lm > 0 and not is_anchor),
                            "is_anchor": is_anchor,
                            "_meta_done": True,
                        })
                except Exception as exc:
                    errors.append(f"probe[{c['title'][:12]}]: {str(exc)[:80]}")
                return c
            # 2026-12-20: parallelized (6 workers) - serial 40 probes with
            # 0.3s sleeps were ~21s of the 58s total query time.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_probe_club, probe_clubs[:40]))
            # 已入团在前; 仅灯牌记录 (未入圈) 的随后; 都没有的丢弃
            clubs = ([c for c in probe_clubs[:40] if c.get("is_member")]
                     + [c for c in probe_clubs[:40] if c.get("badge_only")])
    except Exception as exc:
        errors.append(f"粉丝团: {str(exc)[:120]}")

    # 2.5 查询库粉丝团覆盖 (2026-12-19 用户定论): 检测目标是否加入查询库
    # 各主播的粉丝团 — joined=true/false 完整打勾列表
    qlm = []
    try:
        qlm = query_lib_membership(uid, token)
    except Exception as exc:
        errors.append(f"查询库粉丝团探测: {str(exc)[:80]}")

    # remember this input -> identity mapping so repeat queries never depend
    # on search recall again
    try:
        _alias_store(raw_text, user.get("sec_uid") or sec_seen or "",
                     uid, user.get("nickname") or "")
    except Exception:
        pass

    return {"ok": True, "input": raw_text, "user": user, "clubs": clubs,
            "query_lib_membership": qlm,
            "errors": errors, "queried_at": int(time.time())}


def _lib_uid_cache_path():
    return Path(__file__).resolve().parent.parent / "data" / "lib_anchor_uids.json"


def _load_json_file(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


_UID_CACHE_LOCK = None  # lazy: threading.Lock (created on first import use)


def _uid_cache_lock():
    global _UID_CACHE_LOCK
    if _UID_CACHE_LOCK is None:
        import threading as _th
        _UID_CACHE_LOCK = _th.Lock()
    return _UID_CACHE_LOCK


def _resolve_anchor_uid(label: str, sec_uid: str, cache: dict) -> str | None:
    """Query-lib anchor label -> numeric uid. Persisted cache in
    data/lib_anchor_uids.json; on miss, resolve once via oracle
    (sec_uid -> uid, signed webcast call) and persist.
    2026-12-24: added a zero-device fallback chain before the signed
    oracle: alias cache by sec -> shared-chrome SPA pair (sec2uid_spa).
    The oracle path stays last (needs device frida)."""
    key = sec_uid or label
    hit = cache.get(key)
    if hit:
        return hit
    uid = None
    # 1) alias cache: any past query may carry sec->uid
    if sec_uid and not uid:
        try:
            _ac = _load_json_file(_id_alias_cache_path(), {})
            for _v in _ac.values():
                if _v.get("sec_uid") == sec_uid and _v.get("uid"):
                    uid = str(_v["uid"])
                    break
        except Exception:
            pass
    # 2) shared-chrome SPA (zero driver/device/signature, ~6s)
    if sec_uid and not uid:
        try:
            from .sec2uid_spa import sec_to_uid_spa
            uid = sec_to_uid_spa(sec_uid)
        except Exception:
            uid = None
    # 3) signed oracle (device-dependent, last resort)
    if sec_uid and not uid:
        try:
            from .oracle_reads import resolve_uid_oracle
            uid = resolve_uid_oracle(sec_uid)
        except Exception:
            uid = None
    if uid:
        with _uid_cache_lock():
            cache[key] = uid
            try:
                _lib_uid_cache_path().write_text(
                    json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
    return uid


def _fandom_id_of_anchor(anchor_uid: str, token: str) -> str | None:
    """2026-12-19 breakthrough: ent/fandom/user/calendar/?business_id=<anchor_uid>
    returns the anchor's fandom_id at top level for ANY anchor, regardless of
    whether the token account joined that club (has_join_circle=false still
    returns it). This closes the long-standing "get club id by anchor" gap
    (fandoms/?uid= is uid-blind, homepage has no id, room/enter needs signing)."""
    try:
        q = urlencode({**DEV, "business_id": anchor_uid, "business_type": 4})
        d = _token_get(f"{BASE_FANDOM}/ent/fandom/user/calendar/?{q}", token)
        if d.get("status_code") == 0:
            fid = d.get("fandom_id")
            return str(fid) if fid else None
    except Exception:
        pass
    return None


def query_lib_membership(uid: str, token: str) -> list[dict]:
    """Membership checklist against the user query library (2026-12-19 spec).

    Club-id acquisition = calendar oracle (verified 2026-12-19: business_id=
    anchor_uid returns fandom_id for any anchor; no longer depends on the
    token's own club list). anchor_uid comes from the persisted cache
    data/lib_anchor_uids.json; on miss, resolved once via oracle
    sec_uid->uid. Each club is then probed via personal/meta:
    joined = joined_days>0 or light_medal_cnt>0 or badge present.
    Returns [{label, anchor_uid, fandom_id, joined, level, joined_days}].
    """
    lib_p = Path(__file__).resolve().parent.parent / "data" / "user_query_lib.json"
    lib = _load_json_file(lib_p, [])
    uid_cache = _load_json_file(_lib_uid_cache_path(), {})

    def _probe_entry(e):
        """calendar oracle + personal/meta for one library anchor. Thread-safe:
        uid_cache writes go through _resolve_anchor_uid which rewrites the
        whole file (rare: only on cache miss); reads are GIL-atomic."""
        label = e.get("label") or e.get("nickname") or ""
        sec = e.get("sec_uid") or ""
        entry = {"label": label, "sec_uid": sec, "anchor_uid": None,
                 "fandom_id": None, "joined": None, "level": None,
                 "joined_days": None}
        auid = _resolve_anchor_uid(label, sec, uid_cache)
        if auid:
            entry["anchor_uid"] = auid
            fid = _fandom_id_of_anchor(auid, token)
            if fid:
                entry["fandom_id"] = fid
                try:
                    q = urlencode({**DEV, "fandom_id": fid,
                                   "target_user_id": uid})
                    m = _token_get(f"{BASE_FANDOM}/ent/fandom/personal/meta/?{q}",
                                   token)
                    if m.get("status_code") == 0:
                        meta = m.get("personal_fandom_meta") or {}
                        badge = m.get("live_fans_club_badge")
                        jd = meta.get("joined_days")
                        lm = meta.get("light_medal_cnt")
                        entry["level"] = (badge or {}).get("level")
                        entry["joined_days"] = jd
                        entry["fans_badge_status"] = (badge or {}).get("fans_badge_status")
                        entry["joined"] = bool((jd or 0) > 0 or (lm or 0) > 0
                                               or (badge or {}).get("fans_badge_status"))
                except Exception:
                    pass
        return entry

    # 2026-12-20: parallelized (8 workers) — serial loop was 46s for 26
    # anchors (1.7s each), now bounded by the slowest probe (~5-8s).
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(_probe_entry, lib[:40]))
    return out