from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from .schemas import AddUserRequest, AppSettingsRequest, DownloadPreviewRequest, DownloadRequest, LikedDownloadRequest, LiveRoomRequest, LiveViewersRequest, MonitorToggleRequest, PaygradeRequest, ProgressLog, ProgressStep, QueryRequest, ReorderUsersRequest, SearchUsersRequest
from .services import DownloadService, MonitorService, load_app_settings, save_app_settings


app = FastAPI(title="Douyin Monitor Dashboard")
monitor_service = MonitorService()
download_service = DownloadService()

# PK 场次记录器 (2026-12-12): tail e155 JSONL 聚合任意主播 PK 战况, 启动即转
from .pk_recorder import get_recorder as _pk_recorder  # noqa: E402
_pk_recorder()

# 监控目标开机恢复: 见文件后文 _restore_monitor_targets (在 _live_monitor 实例化后调用)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:5175",
        "http://127.0.0.1:5175",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await monitor_service.shutdown()


@app.on_event("startup")
def _start_harvest_keepalive():
    """search harvest 自动保活 (2026-12-19): harvest 龄 >300s 时后台线程
    自动真机刷新 (授权旗标 device_debug.flag 存在时才动作)。"""
    try:
        from .harvest_auto import start_daemon
        start_daemon()
    except Exception:
        pass


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/settings")
def settings() -> dict:
    return {"settings": load_app_settings()}


@app.post("/api/settings")
def update_settings(payload: AppSettingsRequest) -> dict:
    try:
        settings = save_app_settings(payload.download_output_dir, payload.wrap_download_folder, payload.image_format, payload.video_format)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"settings": settings}


@app.get("/api/users")
def users() -> dict:
    return {"users": monitor_service.list_users()}


@app.post("/api/users/search")
async def search_users(payload: SearchUsersRequest) -> dict:
    progress = ProgressLog()
    progress.steps.append(ProgressStep(step="validate", status="running", message=f"校验关键词 '{payload.keyword}'"))
    if not payload.keyword or not payload.keyword.strip():
        progress.steps.append(ProgressStep(step="validate", status="error", message="关键词为空", level="error"))
        raise HTTPException(status_code=400, detail={"error": "Search keyword is required.", "progress": progress.model_dump()})
    progress.steps.append(ProgressStep(step="validate", status="done", message="关键词合法"))
    # 2026-12-19: 协议链优先 (search_oracle, 真机 harvest) — 浏览器通道被
    # douyin.com 全域验证码墙挡死, 协议链无浏览器依赖。失败回落浏览器。
    progress.steps.append(ProgressStep(step="protocol", status="running", message="协议链搜索中"))
    candidates = []
    protocol_error = None
    # 2026-12-25: web template replay FIRST (zero-device, captcha-trust
    # based; a_bogus not keyword-bound - verified). Oracle protocol chain
    # falls back behind it.
    try:
        from .web_search_replay import search_candidates as _replay_search
        import asyncio as _aio
        candidates = await _aio.to_thread(_replay_search, payload.keyword, 20)
        progress.steps.append(ProgressStep(step="protocol", status="done",
                                           message=f"web重放返回 {len(candidates)} 条候选"))
    except Exception as exc:
        protocol_error = str(exc)[:100]
        progress.steps.append(ProgressStep(step="protocol", status="error",
                                           message=f"web重放失败: {protocol_error}", level="info"))
    if not candidates:
        try:
            from .search_users_protocol import search_candidates
            import asyncio as _aio
            candidates = await _aio.to_thread(search_candidates, payload.keyword)
            progress.steps.append(ProgressStep(step="oracle_chain", status="done",
                                               message=f"oracle链返回 {len(candidates)} 条候选"))
        except Exception as exc:
            protocol_error = str(exc)[:100]
            progress.steps.append(ProgressStep(step="oracle_chain", status="error",
                                               message=f"oracle链失败: {protocol_error}", level="info"))
    if not candidates:
        progress.steps.append(ProgressStep(step="playwright", status="running", message="准备启动浏览器 (回落)"))
    try:
        if not candidates:
            candidates = await monitor_service.search_users(payload.keyword)
    except ValueError as exc:
        progress.steps.append(ProgressStep(step="playwright", status="error", message=str(exc), level="error"))
        raise HTTPException(status_code=400, detail={"error": str(exc), "progress": progress.model_dump()}) from exc
    except RuntimeError as exc:
        progress.steps.append(ProgressStep(step="search_response", status="error", message=str(exc), level="error"))
        raise HTTPException(status_code=502, detail={"error": str(exc), "progress": progress.model_dump()}) from exc
    progress.steps.append(ProgressStep(step="search_response", status="done", message=f"返回 {len(candidates)} 条候选用户"))
    return {"candidates": candidates, "progress": progress.model_dump()}


@app.post("/api/users/resolve-link")
async def resolve_share_link(payload: SearchUsersRequest) -> dict:
    """粘贴输入解析 (2026-11-05, 用户定论: 监控目标不再走候选 chip 选主播):
    ① douyin.com/user/MS4w... 主页链接 → 正则直提取 sec_uid;
    ② v.douyin.com/xxx 短链 → NoRedirect 302 取 Location (lab §73.5 配方);
    ③ 其它 → 交给现有搜索链路 (名称/抖音号)。
    返回 {kind: "sec_uid"|"candidate"|"none", sec_uid?/candidate?}。
    """
    import re as _re

    import httpx

    from .schemas import SearchCandidate

    text = (payload.keyword or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="输入为空")

    # ① 主页链接 / 直接粘贴 sec_uid
    m = _re.search(r"(?:/user/)?(MS4w[A-Za-z0-9_-]{20,})", text)
    if m:
        return {"kind": "sec_uid", "sec_uid": m.group(1)}

    # ② 短链 302 解析 (带重试; 失败降级搜索)
    if _re.search(r"v\.douyin\.com|[a-z0-9-]+\.(douyin|iesdouyin)\.com/", text):
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.get(text, follow_redirects=False)
                loc = resp.headers.get("location", "")
            m2 = _re.search(r"(MS4w[A-Za-z0-9_-]{20,})", loc)
            if m2:
                return {"kind": "sec_uid", "sec_uid": m2.group(1)}
            if loc:
                # 短链可能跳到中间页, 对 Location 再走一遍 ①
                m3 = _re.search(r"(MS4w[A-Za-z0-9_-]{20,})", loc)
                if m3:
                    return {"kind": "sec_uid", "sec_uid": m3.group(1)}
        except Exception:
            pass  # 短链解析失败 → 落搜索

    # ③ 名称/抖音号 → 搜索 (取首条)。搜索链路被登录墙/验证码拦截时降级报错, 不 500
    # (2026-11-05 实测: douyin.com 搜索页已强制登录, profile 会话被风控时全链路空转;
    #  三级模块各烧 20-50s 后超时 → 总卡 2 分钟, 故这里加 60s 总闸快速失败)
    async def _search_with_budget() -> dict:
        # 2026-12-19: 协议链优先 (与 /api/users/search 同链)
        try:
            from .search_users_protocol import search_candidates
            import asyncio as _aio2
            cands = await _aio2.to_thread(search_candidates, text)
            if cands:
                from .schemas import SearchCandidate
                c0 = dict(cands[0])
                c0["unique_id"] = c0.get("douyin_id") or c0.get("unique_id") or ""
                return {"kind": "candidate",
                        "candidate": SearchCandidate(**c0).model_dump()}
        except Exception:
            pass  # 协议链失败 → 回落浏览器
        candidates = await monitor_service.search_users(text)
        if candidates:
            return {"kind": "candidate", "candidate": candidates[0].model_dump()}
        return {"kind": "none"}

    import asyncio as _asyncio

    try:
        return await _asyncio.wait_for(_search_with_budget(), timeout=60)
    except _asyncio.TimeoutError:
        raise HTTPException(
            status_code=503,
            detail="搜索链路超时 (60s) — 多半被登录墙/验证码拦截。请改粘主页链接/短链/sec_uid, 或先运行 backend/cdp_captcha.py restart_headed() 弹出可见窗口人工过验证码 (headless Chrome 里验证码看不到, 这是死锁根源)",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"搜索链路不可用 (登录墙/验证码拦截): {str(exc)[:120]} — 请改粘主页链接/短链/sec_uid, 或重登 external/douyin-user-search/douyin_profile",
        )


@app.post("/api/users")
def add_user(payload: AddUserRequest) -> dict:
    progress = ProgressLog()
    progress.steps.append(ProgressStep(step="validate", status="running", message="校验账户字段"))
    try:
        result = monitor_service.add_user_payload(payload.model_dump())
    except ValueError as exc:
        progress.steps.append(ProgressStep(step="validate", status="error", message=str(exc), level="error"))
        raise HTTPException(status_code=400, detail={"error": str(exc), "progress": progress.model_dump()}) from exc
    progress.steps.append(ProgressStep(step="validate", status="done", message="字段合法"))
    progress.steps.append(ProgressStep(step="persist", status="done", message="已写入 data/users.json"))
    return {"result": result, "users": monitor_service.list_users(), "progress": progress.model_dump()}


@app.post("/api/users/reorder")
def reorder_users(payload: ReorderUsersRequest) -> dict:
    return {"users": monitor_service.reorder_users(payload.sec_uids)}


@app.post("/api/users/monitor-toggle")
def user_monitor_toggle(payload: MonitorToggleRequest) -> dict:
    """主播库监控开关 (只翻 users.json 的 monitor 位; 监控轮询由
    /api/live-monitor/add|remove 动态挂/摘)。"""
    try:
        return {"users": monitor_service.set_monitor(payload.sec_uid, payload.monitor)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/live-monitor/add")
def live_monitor_add(payload: dict) -> dict:
    """主播库「加入监控」: 动态挂目标, 监控没跑就自动启动 (用户语义: 加入即监控)。"""
    sec_uid = str((payload or {}).get("sec_uid") or "").strip()
    label = str((payload or {}).get("label") or "").strip()
    # redpacket 开关 (2026-12-11): 目标级红包/福袋监听, 默认开
    redpacket = bool((payload or {}).get("redpacket", True))
    if not sec_uid:
        raise HTTPException(status_code=400, detail="sec_uid required")
    return _live_monitor.add_target(sec_uid, label, redpacket=redpacket)


@app.post("/api/live-monitor/toggle-redpacket")
def live_monitor_toggle_redpacket(payload: dict) -> dict:
    """运行中切换某目标的红包/福袋通知 (2026-12-12): 只控通知不摘 ws —
    e155 ws 保留 (PK 场次记录依赖), 关=静默, 开=恢复 toast+事件流。"""
    sec_uid = str((payload or {}).get("sec_uid") or "").strip()
    want = bool((payload or {}).get("redpacket", True))
    if not sec_uid:
        raise HTTPException(status_code=400, detail="sec_uid required")
    mon = _live_monitor
    with mon._lock:
        st = mon._rooms.get(sec_uid)
        if not st:
            raise HTTPException(status_code=404, detail="not monitored")
        st["redpacket"] = want
        rid = st.get("resolved_rid") or st.get("room_id") or ""
    if rid:
        try:
            from .redpacket_monitor import get_monitor
            get_monitor().set_notify(rid, want)
        except Exception:
            pass
    return {"ok": True, "sec_uid": sec_uid, "redpacket": want}


@app.post("/api/live-monitor/remove")
def live_monitor_remove(payload: dict) -> dict:
    """主播库「移出监控」: 动态摘目标, 其余目标继续; 摘空自动停。"""
    sec_uid = str((payload or {}).get("sec_uid") or "").strip()
    if not sec_uid:
        raise HTTPException(status_code=400, detail="sec_uid required")
    return _live_monitor.remove_target(sec_uid)


# ---- 扫码登录 (2026-11-08, 界面登录按钮): 二维码展示 + 轮询状态, 替代手动 login.bat ----
from .login_qr import qr_login_session  # noqa: E402


@app.post("/api/login/qr/start")
def login_qr_start() -> dict:
    """发起扫码登录: 起 headless 浏览器开登录页, 旁听 get_qrcode 展示二维码。"""
    return qr_login_session.start()


@app.get("/api/login/qr/status")
def login_qr_status() -> dict:
    return qr_login_session.status()


@app.post("/api/login/qr/cancel")
def login_qr_cancel() -> dict:
    qr_login_session.cancel()
    return {"ok": True}


@app.delete("/api/users/{sec_uid}")
def delete_user(sec_uid: str) -> dict:
    try:
        return {"users": monitor_service.delete_user(sec_uid)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/query")
async def query_profiles(payload: QueryRequest) -> dict:
    progress = ProgressLog()
    progress.steps.append(ProgressStep(step="resolve", status="running", message="解析目标账户"))
    targets = monitor_service.resolve_targets(payload.targets)
    if not targets:
        progress.steps.append(ProgressStep(step="resolve", status="error", message="无可用账户", level="error"))
        raise HTTPException(status_code=400, detail={"error": "No targets resolved.", "progress": progress.model_dump()})
    progress.steps.append(ProgressStep(step="resolve", status="done", message=f"已解析 {len(targets)} 个账户"))
    progress.steps.append(ProgressStep(step="browser", status="running", message="准备/复用浏览器实例"))
    try:
        results = await monitor_service.query_profiles(payload.targets)
    except Exception as exc:
        progress.steps.append(ProgressStep(step="browser", status="error", message=str(exc), level="error"))
        raise HTTPException(status_code=502, detail={"error": str(exc), "progress": progress.model_dump()}) from exc
    progress.steps.append(ProgressStep(step="browser", status="done", message="浏览器实例就绪"))
    progress.steps.append(ProgressStep(step="profile_api", status="done", message=f"profile/other 已并发拉取 {len(results)} 个"))
    failed = sum(1 for r in results if not r.ok)
    progress.steps.append(ProgressStep(
        step="summary", status="error" if failed else "done",
        message=f"成功 {len(results) - failed}/{len(results)}，失败 {failed}",
        level="error" if failed else "info",
    ))
    return {"results": results, "progress": progress.model_dump()}


@app.post("/api/live-room")
async def live_room(payload: LiveRoomRequest) -> dict:
    """手动再探测一次直播间详情（供前端"刷新直播间"按钮）。"""
    progress = ProgressLog()
    progress.steps.append(ProgressStep(step="validate", status="running", message="读取 web_rid/room_id"))
    progress.steps.append(ProgressStep(step="playwright", status="running", message="启动浏览器并 goto 直播间"))
    room = await monitor_service.fetch_live_room(
        sec_uid=payload.sec_uid.strip(),
        web_rid=payload.web_rid.strip(),
        room_id_str=payload.room_id_str.strip(),
    )
    if room is None:
        progress.steps.append(ProgressStep(step="playwright", status="error", message="直播间探测失败（可能无 web_rid 或风控）", level="error"))
    else:
        progress.steps.append(ProgressStep(step="playwright", status="done", message=f"已捕获 enter/ranklist（web_rid={room.get('web_rid') or '-'}）"))
    return {"live_room": room, "progress": progress.model_dump()}


@app.post("/api/live-viewers")
async def live_viewers(payload: LiveViewersRequest) -> dict:
    """仅刷新直播间人数（profile.live_viewers + live_room.viewers），其它字段不动。"""
    progress = ProgressLog()
    progress.steps.append(ProgressStep(step="validate", status="running", message="读取 cache 中 web_rid"))
    data = await monitor_service.fetch_live_viewers(payload.sec_uid.strip())
    if data is None:
        progress.steps.append(ProgressStep(step="validate", status="error", message="缺 web_rid 或探测失败", level="error"))
    else:
        progress.steps.append(ProgressStep(step="enter", status="done", message=f"人数已刷新 ({data.get('viewers') or 0})"))
    return {"live_viewers": data, "progress": progress.model_dump()}


@app.post("/api/anchor-paygrade")
async def anchor_paygrade(payload: PaygradeRequest) -> dict:
    """手动探测 anchor 本人 paygrade（hover popup 解析），需要 cache 里有 web_rid。"""
    level = await monitor_service.fetch_anchor_paygrade(payload.sec_uid.strip())
    return {"paygrade_level": level}


@app.post("/api/downloads")
def create_download(payload: DownloadRequest) -> dict:
    try:
        job = download_service.create_job(
            payload.text,
            payload.mode,
            payload.output_dir,
            payload.comments,
            payload.selected_urls,
            payload.selected_media,
            payload.wrap_folder,
            payload.image_format,
            payload.video_format,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job": job}


@app.post("/api/downloads/{job_id}/cancel")
def cancel_download(job_id: str) -> dict:
    ok = download_service.cancel_job(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Download job not found or already finished.")
    return {"job": download_service.get_job(job_id)}


@app.delete("/api/downloads/{job_id}")
def delete_download(job_id: str) -> dict:
    ok = download_service.delete_job(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Download job not found.")
    return {"deleted": job_id, "jobs": download_service.list_jobs()}


@app.post("/api/downloads/preview")
def preview_download(payload: DownloadPreviewRequest) -> dict:
    try:
        return {"preview": download_service.preview(payload.text, payload.deep)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/downloads")
def downloads() -> dict:
    return {"jobs": download_service.list_jobs()}


@app.get("/api/downloads/{job_id}")
def download(job_id: str) -> dict:
    job = download_service.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found.")
    return {"job": job}


# ── 管理：重启后端服务（前端扩展/控制台按钮调用） ──
# 触发 scripts/start-douyin.ps1 幂等重启：health 通过则复用，未通过则清掉 8000 端口旧进程再起。
# 后端进程会自我退出（PS 脚本不感知到 launch 终止信号，这里通过 Stop-Process 兜底），
# 所以调用方需要在 1.5s 内失联后重试 /api/health。
import os as _os_admin
import subprocess as _sp_admin
import threading as _th_admin
from pathlib import Path as _P_admin

from .config import PROJECT_ROOT as _PROJECT_ROOT

# ---- 粉丝团签到 (PC 直连, 凭证来自 data/fansclub_tokens/, 详见 backend/fansclub.py) ----
from . import fansclub as _fc

_fc.start_auto_check_daemon()  # 每天凌晨 00:05 自动全量检测 (后端内置定时器, 不依赖前端; 后端没开机则当天启动时补跑)


@app.get("/api/fansclub/accounts")
def fansclub_accounts() -> dict:
    """列出本地凭证账户 (不含 token 本体)。"""
    return {"accounts": [{"label": a["label"]} for a in _fc.load_tokens()]}


@app.get("/api/fansclub/overview")
def fansclub_overview(label: str) -> dict:
    """单账户全量粉丝团信息 (等级/连签/今日签/热度/排名)。"""
    tokens = {a["label"]: a["token"] for a in _fc.load_tokens()}
    if label not in tokens:
        raise HTTPException(status_code=404, detail=f"no token for label: {label}")
    try:
        return _fc.account_overview(label, tokens[label])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc


@app.post("/api/fansclub/sign/{label}")
def fansclub_sign(label: str) -> dict:
    """一键签到该账户全部未签团 (免费 join 端点, 幂等)。"""
    tokens = {a["label"]: a["token"] for a in _fc.load_tokens()}
    if label not in tokens:
        raise HTTPException(status_code=404, detail=f"no token for label: {label}")
    return _fc.start_sign(label, tokens[label])


@app.post("/api/fansclub/sign-all")
def fansclub_sign_all() -> dict:
    """一键签到全部账户。"""
    results = {}
    for a in _fc.load_tokens():
        results[a["label"]] = _fc.start_sign(a["label"], a["token"])
    return {"results": results}


@app.get("/api/fansclub/sign-status")
def fansclub_sign_status() -> dict:
    return {"jobs": _fc.sign_status()}


@app.post("/api/fansclub/sign-club/{label}")
def fansclub_sign_club(label: str, payload: dict) -> dict:
    """单团签到 (每主播行按钮; body {anchor_id}; bt=4 join, 幂等)。"""
    tokens = {a["label"]: a["token"] for a in _fc.load_tokens()}
    if label not in tokens:
        raise HTTPException(status_code=404, detail=f"no token for label: {label}")
    aid = str((payload or {}).get("anchor_id") or "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail="anchor_id required")
    return _fc.sign_club(label, tokens[label], aid)


@app.get("/api/fansclub/check-club/{label}")
def fansclub_check_club(label: str, anchor_id: str) -> dict:
    """单团检测 (每主播行按钮; 返回该团最新状态行)。"""
    tokens = {a["label"]: a["token"] for a in _fc.load_tokens()}
    if label not in tokens:
        raise HTTPException(status_code=404, detail=f"no token for label: {label}")
    return _fc.check_club(label, tokens[label], anchor_id)


@app.get("/api/fansclub/overview-cache")
def fansclub_overview_cache() -> dict:
    """后端落盘的最新检测结果 (定时检测在页面没开时也有效)。"""
    return {"cache": _fc.load_overview_cache()}


@app.post("/api/fansclub/check-all")
def fansclub_check_all() -> dict:
    """后台串行检查全部账户 (每天0点前端自动触发 + 手动按钮共用)。"""
    return _fc.start_check_all()


@app.get("/api/fansclub/check-status")
def fansclub_check_status() -> dict:
    return _fc.check_all_status()


# ---- 任意用户查询 (消费等级 + 粉丝团, 只读; 见 backend/user_query.py) ----
from .schemas import UserQueryRequest


@app.post("/api/user-query")
def user_query(payload: UserQueryRequest) -> dict:
    """查询任意用户: 消费等级 + 各粉丝团 (uid/sec_uid/主页链接)。

    只读三段链 (webcast/user/ + fandoms + personal/meta); webcast 段走 unidbg
    离线签名 (~12s/签), fandom 段 X-Tt-Token 直连。单段失败不整体失败。
    """
    from . import user_query as _uq
    try:
        result = _uq.query_user(payload.query)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc
    # 查询专属库对照 (2026-11-24, 独立于直播监控 users.json)。
    # 命中时顺带回填本次查询拿到的头像/消费等级 (库内数据保持新鲜)。
    try:
        sec = str((result.get("user") or {}).get("sec_uid") or "")
        lib = load_query_lib()
        hit = next((e for e in lib if e.sec_uid == sec), None)
        result["in_query_lib"] = hit.model_dump() if hit else None
        if hit:
            u = result.get("user") or {}
            fresh = {k: getattr(hit, k) for k in
                     ("avatar_url", "pay_level", "nickname")}
            if u.get("avatar") and u["avatar"] != fresh["avatar_url"]:
                hit.avatar_url = u["avatar"]
            if u.get("pay_level") is not None:
                hit.pay_level = u["pay_level"]
            if u.get("nickname") and not fresh["nickname"]:
                hit.nickname = u["nickname"]
            save_query_lib([e if e.sec_uid != hit.sec_uid else hit for e in lib])
    except Exception:
        result["in_query_lib"] = None
    return result


# ---- 用户查询专属库 (独立 JSON, 与直播监控主播库零关联; 2026-11-24 用户定论) ----
import json as _json_ql
from datetime import datetime as _dt_ql

from .config import QUERY_LIB_FILE
from .schemas import QueryLibEntry, QueryLibToggleRequest, QueryLibReorderRequest


def load_query_lib() -> list[QueryLibEntry]:
    if not QUERY_LIB_FILE.exists():
        return []
    try:
        raw = _json_ql.loads(QUERY_LIB_FILE.read_text(encoding="utf-8"))
        return [QueryLibEntry(**e) for e in raw]
    except Exception:
        return []


def save_query_lib(entries: list[QueryLibEntry]) -> None:
    QUERY_LIB_FILE.write_text(
        _json_ql.dumps([e.model_dump() for e in entries], ensure_ascii=False, indent=1),
        encoding="utf-8")


@app.get("/api/query-lib")
def query_lib_list() -> dict:
    return {"entries": [e.model_dump() for e in load_query_lib()]}


@app.post("/api/query-lib/search-candidates")
def query_lib_search_candidates(payload: dict) -> dict:
    """Name/id search for the query lib (2026-12-25): returns candidates
    with circle status so the modal can show rows with per-row add
    buttons. Circle detection = calendar oracle per candidate."""
    from .user_query import (_legacy_resolve_by_id, _alias_lookup,
                             _resolve_anchor_uid, _fandom_id_of_anchor,
                             _pick_live_token)
    import re as _re

    raw = str((payload or {}).get("input") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="input required")

    cands = []
    m = _re.search(r"(MS4w[A-Za-z0-9_-]{20,})", raw)
    if m:
        cands = [{"sec_uid": m.group(1), "nickname": "", "unique_id": ""}]
    if not cands:
        alias = _alias_lookup(raw)
        if alias and alias.get("sec_uid"):
            cands = [{"sec_uid": alias["sec_uid"],
                      "nickname": alias.get("nickname") or "",
                      "unique_id": raw}]
    if not cands:
        try:
            from .web_search_replay import search_candidates
            cands = search_candidates(raw, count=8) or []
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"搜索失败: {str(exc)[:100]}")
    if not cands:
        return {"candidates": []}

    token = _pick_live_token()
    lib_secs = {e.sec_uid for e in load_query_lib()}
    import json as _json
    from pathlib import Path as _P
    _uc = _P(__file__).resolve().parent.parent / "data" / "lib_anchor_uids.json"
    uid_cache = _json.loads(_uc.read_text(encoding="utf-8")) if _uc.exists() else {}

    out = []
    for c in cands[:8]:
        sec = c.get("sec_uid") or ""
        in_lib = sec in lib_secs
        auid = _resolve_anchor_uid(c.get("nickname") or raw, sec, uid_cache)
        fid = _fandom_id_of_anchor(auid, token) if auid else None
        out.append({**c, "in_lib": in_lib, "has_circle": bool(fid),
                    "fandom_id": fid, "anchor_uid": auid})
    return {"candidates": out}


@app.post("/api/query-lib/check-add")
def query_lib_check_add(payload: dict) -> dict:
    """2026-12-24 (user spec): adding a streamer to the query lib must
    auto-detect whether the anchor has a (new-system) circle at all.
    Flow: resolve input (douyin id / link / sec) -> anchor uid -> calendar
    oracle fandom_id. Only anchors WITH a fandom are added; anchors without
    (old-style fan clubs / none) are reported and NOT added."""
    from .user_query import (_legacy_resolve_by_id, _legacy_resolve,
                             _alias_lookup, _resolve_anchor_uid,
                             _fandom_id_of_anchor, _pick_live_token)
    import httpx as _httpx
    import re as _re

    raw = str((payload or {}).get("input") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="input required")

    # --- resolve to sec_uid (reuse the same chain as user-query) ---
    sec = None
    label = ""
    unique_id = ""
    m = _re.search(r"(MS4w[A-Za-z0-9_-]{20,})", raw)
    if m:
        sec = m.group(1)
    if not sec:
        ident = _legacy_resolve_by_id(raw)
        if ident:
            sec = ident["sec_uid"]
            label = ident.get("nickname") or ""
            unique_id = ident.get("unique_id") or ""
    if not sec:
        alias = _alias_lookup(raw)
        if alias:
            sec = alias.get("sec_uid") or None
            label = alias.get("nickname") or ""
            unique_id = raw if raw == alias.get("uid") else ""
    if not sec:
        # 2026-12-25: name search via the web template replay (same chain
        # as /api/users/search; exact match on nickname/unique_id)
        try:
            from .web_search_replay import search_candidates
            cands = search_candidates(raw, count=10) or []
            for c in cands:
                if (c.get("nickname") or "").strip() == raw.strip() or (
                        c.get("unique_id") or "").strip().lower() == raw.strip().lower():
                    sec = c["sec_uid"]
                    label = c.get("nickname") or ""
                    unique_id = c.get("unique_id") or ""
                    break
        except Exception:
            pass
    if not sec:
        # share-link 302 resolve
        try:
            resp = _httpx.get(raw, follow_redirects=False, timeout=8)
            loc = resp.headers.get("location", "")
            m2 = _re.search(r"(MS4w[A-Za-z0-9_-]{20,})", loc)
            if m2:
                sec = m2.group(1)
        except Exception:
            pass
    if not sec:
        raise HTTPException(status_code=404,
                            detail="无法解析输入为 sec_uid（抖音号不存在或已失效）")

    # --- anchor uid + circle detection ---
    token = _pick_live_token()
    lib = load_query_lib()
    if any(e.sec_uid == sec for e in lib):
        return {"added": False, "reason": "已在查询库",
                "entry": next(e.model_dump() for e in lib if e.sec_uid == sec)}
    import json as _json
    from pathlib import Path as _P
    _uc_path = _P(__file__).resolve().parent.parent / "data" / "lib_anchor_uids.json"
    uid_cache = _json.loads(_uc_path.read_text(encoding="utf-8")) if _uc_path.exists() else {}
    auid = _resolve_anchor_uid(label or unique_id or raw, sec, uid_cache)
    if not auid:
        raise HTTPException(status_code=502,
                            detail="anchor uid 解析失败（零设备通路暂不可用），稍后重试")
    fid = _fandom_id_of_anchor(auid, token)
    if not fid:
        return {"added": False, "reason": "该主播没有开通（新版）圈子 — 不加入",
                "has_circle": False, "anchor_uid": auid}

    # --- add ---
    # enrich card via legacy for display fields
    card = _legacy_resolve(sec) or {}
    entry = QueryLibEntry(
        sec_uid=sec,
        label=label or card.get("nickname") or unique_id or raw,
        nickname=card.get("nickname") or label or "",
        unique_id=unique_id or card.get("unique_id") or "",
        avatar_url=card.get("avatar") or "",
    )
    entries = load_query_lib()
    entries.append(entry)
    save_query_lib(entries)
    return {"added": True, "has_circle": True, "fandom_id": fid,
            "anchor_uid": auid, "entry": entry.model_dump()}


@app.post("/api/query-lib/toggle")
def query_lib_toggle(payload: QueryLibToggleRequest) -> dict:
    """加/移出查询专属库: 在库即移出, 不在即加入 (需带 entry 全量字段)。"""
    entries = load_query_lib()
    kept = [e for e in entries if e.sec_uid != payload.sec_uid]
    if len(kept) != len(entries):  # 命中 → 原本在库 → 移出
        save_query_lib(kept)
        return {"action": "removed", "entries": [e.model_dump() for e in kept]}
    if payload.entry is None:
        raise HTTPException(status_code=400, detail="加入查询库需要 entry 字段")
    if not payload.entry.sec_uid:
        raise HTTPException(status_code=400, detail="entry.sec_uid is required.")
    if not payload.entry.added_at:
        payload.entry.added_at = _dt_ql.now().isoformat(timespec="seconds")
    entries.append(payload.entry)
    save_query_lib(entries)
    return {"action": "added", "entries": [e.model_dump() for e in entries]}


@app.delete("/api/query-lib/{sec_uid}")
def query_lib_delete(sec_uid: str) -> dict:
    entries = load_query_lib()
    kept = [e for e in entries if e.sec_uid != sec_uid]
    save_query_lib(kept)
    return {"entries": [e.model_dump() for e in kept]}


@app.post("/api/query-lib/reorder")
def query_lib_reorder(payload: QueryLibReorderRequest) -> dict:
    by_sec = {e.sec_uid: e for e in load_query_lib()}
    ordered = [by_sec[s] for s in payload.sec_uids if s in by_sec]
    ordered += [e for e in load_query_lib() if e.sec_uid not in set(payload.sec_uids)]
    save_query_lib(ordered)
    return {"entries": [e.model_dump() for e in ordered]}


# ---- 用户作品列表 (两头配方直连, 只读, 见 backend/aweme_read.py) ----
from . import aweme_read as _ar
from .schemas import PostListRequest


@app.post("/api/posts/list")
def posts_list(payload: PostListRequest) -> dict:
    """拉取指定用户作品列表 (cursor 翻页; 只读; 凭证同粉丝团 tokens)."""
    try:
        return _ar.list_posts(payload.sec_uid.strip(), max_count=payload.max_count,
                              label=payload.label.strip() or None,
                              fetch_all=payload.fetch_all)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc


# ---- 作品评论采集 (只读, 见 backend/comments.py) ----
from . import comments as _cm
from .schemas import CommentListRequest


@app.post("/api/comments/list")
def comments_list(payload: CommentListRequest) -> dict:
    """拉取作品评论 (直连→浏览器降级链; 只读)."""
    try:
        return _cm.list_comments(payload.aweme_id.strip(), max_count=payload.max_count)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc


# ---- 喜欢/收藏视频 + 多账户登录态 (CDP Chrome, 见 backend/liked_videos.py)
#      用户 2026-11-14 需求 (二轮):
#        · 数据按槽位落盘 data/liked/<slot>_<kind>.json → 切换账户免重拉
#        · 筛选 (关键词/作者) 走本地缓存即时过滤; 也可"定向拉取" (边滚边匹配)
#        · 拉取进度显示 "已拉 X / 目标 Y"; 完成后 notice 明确消失
import time as _time_lv
import threading as _threading_lv
from . import liked_videos as _lv
from . import liked_profiles as _lp
from . import liked_store as _ls

_liked_lock = _threading_lv.Lock()
# 内存缓存 {kind: {ts, items, error, slot, complete}} — 镜像磁盘 (改写时同步落盘)
_liked_cache: dict = {"like": {"ts": 0.0, "items": [], "error": "", "slot": None, "complete": False},
                      "collect": {"ts": 0.0, "items": [], "error": "", "slot": None, "complete": False}}
_LIKED_BG_TARGET = 40         # 默认后台补到 40
# 一键下载根目录 (2026-11-14 四轮定案: 不分账户/喜欢层级, 直接按标题)
#   D:\code\myweb\douyin\liked_downloads\<视频标题>\{媒体 + json}
from .config import PROJECT_ROOT as _PROJECT_ROOT_L
_LIKED_DL_ROOT = _PROJECT_ROOT_L / "liked_downloads"
_LIKED_PAGE_STEP = 8          # "继续加载"每次 +8
_LIKED_STORE_CAP = 5000       # 落盘上限

_liked_fetch: dict = {"running": False, "kind": "", "count": 0, "target": 0,
                      "matched": 0, "error": "", "ts": 0.0, "slot": None,
                      "mode": "", "query": "", "cancel_requested": False,
                      "generation": 0}
# cancel_requested: 用户点终止 → on_progress 回调里检测到即让采集循环 break
# generation: 每次 start 递增; 终止只对当前代生效 (防误杀下一轮)


def _liked_mem_load(kind: str) -> None:
    """磁盘 → 内存 (进入/切换时调用; 磁盘为准)。"""
    with _liked_lock:
        if _liked_fetch["running"]:
            return          # 拉取中不动
    slot = _lp.active_slot()
    d = _ls.load(slot, kind)
    ent = {"ts": (d or {}).get("ts", 0.0), "items": (d or {}).get("items", []),
           "error": "", "slot": slot, "complete": (d or {}).get("complete", False)}
    with _liked_lock:
        cur = _liked_cache[kind]
        # 内存已是该槽位同批数据则不覆盖 (保留可能的 error 信息)
        if not (cur["slot"] == slot and cur["items"] and cur["ts"] >= ent["ts"]):
            _liked_cache[kind] = ent


def _liked_cached_items(kind: str) -> list:
    _liked_mem_load(kind)
    with _liked_lock:
        return list(_liked_cache[kind]["items"])


def _liked_do_fetch(kind: str, target: int, query: str = "", author: str = "",
                    gen: int = 0, prune: bool = False) -> None:
    """后台拉取到 target; 带 query/author 时为定向模式 (边滚边匹配, 凑够即停)。

    gen: 本次拉取的代数 — 终止请求只对当前代生效。
    prune: 全量校对 — 扫到底后清除缓存中已不在抖音列表的项 (取消点赞检测)。
    """
    slot = _lp.active_slot()
    try:
        with _liked_lock:
            _liked_fetch.update({"running": True, "kind": kind, "count": 0,
                                 "target": target, "matched": 0, "error": "",
                                 "slot": slot,
                                 "mode": "定向" if (query or author) else ("校对" if prune else "全量"),
                                 "query": query or author, "cancel_requested": False,
                                 "generation": gen})
            base = list(_liked_cache[kind]["items"])   # 合并基线

        def prog(n: int, matched: int = -1) -> None:
            with _liked_lock:
                _liked_fetch["count"] = n
                if matched >= 0:
                    _liked_fetch["matched"] = matched

        def should_stop() -> bool:
            """采集循环的终止探针: 当前代被请求终止 → True。"""
            with _liked_lock:
                return bool(_liked_fetch.get("cancel_requested")
                            and _liked_fetch.get("generation") == gen)

        data = _lv.fetch_liked_items(kind=kind, target=target, on_progress=prog,
                                     query=query, author=author,
                                     should_stop=should_stop)
        new_items = data.get("items") or []
        cancelled = bool(data.get("cancelled"))
        merged = _ls.merge(base, new_items, cap=_LIKED_STORE_CAP)
        # 全量校对 (prune): 扫到底且未定向未终止时, 缓存里"本轮没扫到"的项
        # = 已在抖音取消点赞 → 清除。判定依据 = 本轮扫描确实到底 (stall 退出
        # 且 target 足够大), 否则只合并不清 (部分扫描无法判定旧项去留)。
        pruned_n = 0
        if prune and not (query or author) and not cancelled and len(new_items) >= target:
            kept_ids = {it.get("aweme_id") or it.get("url") for it in new_items}
            before = len(merged)
            merged = [it for it in merged if (it.get("aweme_id") or it.get("url")) in kept_ids]
            pruned_n = before - len(merged)
        complete = bool(data.get("ok")) and not (query or author) and not cancelled
        _ls.save(slot, kind, merged, complete=complete)
        with _liked_lock:
            _liked_cache[kind] = {"ts": _time_lv.time(), "items": merged,
                                  "error": "" if (data.get("ok") or cancelled) else (data.get("error") or "拉取失败"),
                                  "slot": slot, "complete": complete}
            _liked_fetch.update({"running": False, "count": len(new_items),
                                 "matched": len(merged) if (query or author) else len(merged),
                                 "pruned": pruned_n,
                                 "error": "已终止 (已扫到的保留)" if cancelled else ("" if data.get("ok") else (data.get("error") or "")),
                                 "ts": _time_lv.time(),
                                 "cancel_requested": False})
    except Exception as exc:
        with _liked_lock:
            _liked_fetch.update({"running": False, "error": str(exc)[:160],
                                 "ts": _time_lv.time()})


def _liked_start(kind: str, target: int, query: str = "", author: str = "",
                 prune: bool = False) -> bool:
    """起一个后台拉取线程 (已在跑则拒绝)。"""
    with _liked_lock:
        if _liked_fetch["running"]:
            return False
        gen = int(_liked_fetch.get("generation", 0)) + 1
        _liked_fetch.update({"running": True, "kind": kind, "count": 0,
                             "target": target, "matched": 0, "error": "",
                             "pruned": 0,
                             "ts": _time_lv.time(), "query": query or author,
                             "cancel_requested": False, "generation": gen})
    t = _threading_lv.Thread(target=_liked_do_fetch,
                             args=(kind, target, query, author, gen, prune),
                             daemon=True)
    t.start()
    return True


_oneway_job: dict = {"running": False, "done": False,
                     "result": None, "error": "", "started_at": 0.0,
                     "progress": 0}
_oneway_lock = _th_admin.Lock()


@app.post("/api/follow/oneway-check")
def follow_oneway_check() -> dict:
    """One-way unfollow check for the logged-in account (SPA tab, async job).
    Poll /api/follow/oneway-status for progress and results."""
    with _oneway_lock:
        if _oneway_job["running"]:
            return {"ok": False, "reason": "检测进行中"}
        _oneway_job.update({"running": True, "done": False, "result": None,
                            "error": "", "started_at": _time_lv.time()})

    def _run():
        try:
            from .web_follow_lists import oneway_check

            def _prog(n):
                with _oneway_lock:
                    _oneway_job["progress"] = n

            r = oneway_check(on_progress=_prog)
            with _oneway_lock:
                _oneway_job.update({"running": False, "done": True,
                                    "result": r, "error": ""})
        except Exception as e:
            with _oneway_lock:
                _oneway_job.update({"running": False, "done": True,
                                    "result": None,
                                    "error": str(e)[:200]})

    _th_admin.Thread(target=_run, daemon=True).start()
    return {"ok": True, "reason": "检测已启动 (SPA 逐页收集, 可能需要几分钟)"}


@app.post("/api/follow/oneway-ignore")
def follow_oneway_ignore(payload: dict) -> dict:
    """Toggle a user on the one-way ignore list (2026-12-21)."""
    from .web_follow_lists import ignore_toggle
    sec = str((payload or {}).get("sec_uid") or "").strip()
    nick = str((payload or {}).get("nick") or "").strip()
    did = str((payload or {}).get("douyin_id") or "").strip()
    if not sec:
        raise HTTPException(status_code=400, detail="sec_uid required")
    return ignore_toggle(sec, nick, douyin_id=did)


@app.get("/api/follow/oneway-ignore")
def follow_oneway_ignore_list() -> dict:
    from .web_follow_lists import _load_ignore
    ig = _load_ignore()
    # enrich legacy entries with douyin_id from the full following snapshot
    try:
        import json as _json
        from pathlib import Path as _P
        p = _P(__file__).resolve().parent.parent / "data" / "following_full.json"
        m = {u["sec_uid"]: u for u in _json.loads(p.read_text(encoding="utf-8"))}
        for k, v in ig.items():
            u = m.get(k)
            if u and not v.get("douyin_id"):
                v["douyin_id"] = u.get("unique_id") or ""
    except Exception:
        pass
    return {"ignore": ig}


@app.get("/api/follow/oneway-status")
def follow_oneway_status() -> dict:
    with _oneway_lock:
        d = dict(_oneway_job)
    d["progress"] = _oneway_job.get("progress", 0)
    r = d.get("result")
    if r:
        d["counts"] = {"following": r.get("total_following", 0),
                       "one_way": len(r.get("one_way") or []),
                       "mutual": len(r.get("mutual") or []),
                       "unknown": len(r.get("unknown") or [])}
        d["one_way"] = r.get("one_way")
        d.pop("result", None)
    return d


@app.post("/api/captcha/recover")
def captcha_recover() -> dict:
    """Restart the headless CDP chrome in headed mode (same profile) so the
    user can pass the captcha manually; cookies fall back into the profile."""
    from .cdp_captcha import restart_headed
    return restart_headed()


@app.get("/api/captcha/status")
def captcha_status() -> dict:
    from .cdp_captcha import detect_captcha
    return detect_captcha()


@app.post("/api/captcha/reheadless")
def captcha_reheadless() -> dict:
    """Switch back to headless after the manual captcha pass."""
    from .cdp_captcha import reheadless
    return reheadless()


@app.post("/api/liked/fetch-cancel")
def liked_fetch_cancel() -> dict:
    """终止当前拉取 (已扫到的保留并落盘; 采集循环在下一轮滚动前退出)。"""
    with _liked_lock:
        if not _liked_fetch["running"]:
            return {"ok": False, "reason": "没有进行中的拉取"}
        _liked_fetch["cancel_requested"] = True
        gen = _liked_fetch.get("generation", 0)
    return {"ok": True, "reason": "正在终止 (最多几秒, 已扫到的保留)"}


@app.get("/api/liked/account")
def liked_account(probe: bool = True) -> dict:
    """当前登录态: CDP 是否在 / 活跃槽位 / 是否已登录 / 昵称头像。只读。"""
    st = _lp.login_state(with_profile=probe)
    existing = set(_lp.discover_slots())
    next_s = _lp.next_slot()
    st["slots"] = [{"slot": s, "name": _lp.slot_name(s),
                    "active": (st.get("slot") == s),
                    "has_local": any(_ls.load(s, k) for k in ("like", "collect"))}
                   for s in sorted(existing)]
    st["next_slot"] = next_s
    st["can_add"] = next_s is not None
    return st


@app.post("/api/liked/account/switch")
def liked_account_switch(slot: int = 1) -> dict:
    """切换账户槽位 (停旧 headless Chrome → 用目标 profile 起新)。

    缓存不清空 — 数据按槽位落盘, 切换后 _liked_mem_load 会把目标槽位的
    本地文件读回内存 (秒开, 免重拉)。
    """
    r = _lp.switch_slot(slot)
    if r.get("ok"):
        for k in ("like", "collect"):
            _liked_mem_load(k)
    return r


@app.post("/api/liked/account/delete")
def liked_account_delete(slot: int = 2) -> dict:
    """删除槽位账户: 清 profile (退出登录态) + 该槽位本地喜欢/收藏数据。

    槽位 1 与搜索链路共用 profile, 拒绝删除。槽位 2/3 的 profile 数据可以删。
    """
    r = _lp.delete_slot(slot)
    if r.get("ok"):
        # 该槽位的落盘数据一并清 (账户没了, 数据没有保留意义; 用户诉求"删除账户")
        from .config import DATA_DIR as _DATA_DIR_L
        store_root = _DATA_DIR_L / "liked"
        for k in ("like", "collect"):
            p = store_root / f"{int(slot)}_{k}.json"
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        # 若删的是当前内存缓存槽位, 回读活跃槽位
        for k in ("like", "collect"):
            with _liked_lock:
                if _liked_cache[k]["slot"] == int(slot):
                    _liked_cache[k] = {"ts": 0.0, "items": [], "error": "",
                                       "slot": None, "complete": False}
        _liked_mem_load("like")
        _liked_mem_load("collect")
    return r


@app.post("/api/liked/login/start")
def liked_login_start(slot: int = 1) -> dict:
    """扫码登录到指定槽位: 起 headless Chrome 开登录页, 旁听二维码。"""
    from .liked_login import liked_qr_session
    return liked_qr_session.start(slot)


@app.get("/api/liked/login/status")
def liked_login_status() -> dict:
    from .liked_login import liked_qr_session
    return liked_qr_session.status()


@app.post("/api/liked/login/cancel")
def liked_login_cancel() -> dict:
    from .liked_login import liked_qr_session
    liked_qr_session.cancel()
    return {"ok": True}


@app.get("/api/liked/authors")
def liked_authors(kind: str = "like") -> dict:
    """本地缓存中的作者去重列表 (筛选下拉用)。"""
    kind = "collect" if kind == "collect" else "like"
    items = _liked_cached_items(kind)
    seen: dict[str, int] = {}
    for it in items:
        a = (it.get("author") or "").strip()
        if a:
            seen[a] = seen.get(a, 0) + 1
    return {"ok": True, "kind": kind,
            "authors": sorted(seen.items(), key=lambda x: (-x[1], x[0]))}


@app.get("/api/liked/videos")
def liked_videos(kind: str = "like", offset: int = 0, limit: int = 16,
                 q: str = "", author: str = "") -> dict:
    """喜欢的/收藏的 分页切片 (只读缓存+本地筛选; 不触发拉取)。

    q/author: 本地缓存即时筛选 (标题/作者)。筛选后的 total 是筛选条数。
    """
    kind = "collect" if kind == "collect" else "like"
    offset = max(0, int(offset))
    limit = max(1, min(200, int(limit)))
    _liked_mem_load(kind)
    with _liked_lock:
        ent = _liked_cache[kind]
        all_items = list(ent["items"])
        err = ent["error"]
        fs = dict(_liked_fetch)
        ts = ent["ts"]
        complete = ent.get("complete", False)
    items = _ls.filter_items(all_items, q=q, author=author)
    fs["grand_total"] = len(all_items)      # 未筛选总数 (前端显示 n/总 用)
    return {
        "ok": bool(items), "kind": kind,
        "items": items[offset:offset + limit],
        "total": len(items), "offset": offset, "limit": limit,
        "has_more": len(items) > offset + limit,
        "cached": bool(items),
        "complete": complete, "ts": ts,
        "running": fs["running"], "fetch_state": fs,
        "error": err,
    }


@app.post("/api/liked/fetch")
def liked_fetch(kind: str = "like", target: int = 0, q: str = "", author: str = "", force: int = 0,
                prune: int = 0) -> dict:
    """全局拉取 / 继续加载 / 定向拉取。

    - q/author 非空 → 定向模式: 边滚边按关键词/作者匹配, 凑够 target 即停
      (未拉取全量时按需取数)。
    - target=0 → 默认补到 max(已缓存, 40)。
    - force=1 → 跳过"已缓存足够"短路 (刷新按钮用: 用户新点了赞, 必须
      重新滚列表补增量, 缓存条数达标不代表没有新内容)。
    - prune=1 → 扫到底后清除缓存中已不在抖音喜欢列表的项 (取消点赞检测)。
      只在全量扫完时生效 (定向/终止不 prune)。target 通常配 5000 (全量)。
    """
    kind = "collect" if kind == "collect" else "like"
    have = len(_liked_cached_items(kind))
    targeted = bool((q or "").strip() or (author or "").strip())
    if target and target > 0:
        want = max(1, min(5000, int(target)))
    else:
        want = max(_LIKED_BG_TARGET, have) if not targeted else 60
    if not targeted and have >= want and not force:
        return {"ok": True, "reason": "已缓存足够, 无需再拉", "total": have, "target": want}
    if not _liked_start(kind, want, query=q.strip(), author=author.strip(),
                        prune=bool(prune)):
        return {"ok": False, "reason": "已有拉取在进行中", "target": want}
    if targeted:
        return {"ok": True, "reason": f"定向拉取中 (目标 {want} 个, 含匹配)", "target": want}
    if prune:
        return {"ok": True, "reason": f"全量校对中 (目标 {want} 个, 扫完清除已取消项)", "target": want}
    return {"ok": True, "reason": f"已开始拉取 (目标 {want} 个)", "target": want}


@app.get("/api/liked/fetch-state")
def liked_fetch_state() -> dict:
    """前端轮询: 拉取进度 (已拉 X / 目标 Y / 模式 / 错误)。"""
    with _liked_lock:
        return dict(_liked_fetch)


def _liked_dl_safe(name: str) -> str:
    """目录名清洗: 去文件系统非法字符 (downloader 内部对标题有同款处理)。"""
    import re as _re_dl
    s = _re_dl.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip())
    s = s.strip(" .")
    return s[:60] or "未知标题"


# ---- 喜欢/收藏 一键下载 (2026-11-14 四轮定案: 扁平结构) ----
#   liked_downloads/<视频标题>/{媒体 + json(数据+评论)} — 不分账户/喜欢层级
#   json (downloader _save_json) 里有作者/互动数据 + 关键评论。
#   实现: 一个下载 job 全量投递 (wrap_folder=True 产出标题目录),
#         复用现有 download_service 线程池/子进程隔离/取消链路。
def _liked_dl_safe(name: str) -> str:
    """目录名清洗: 去文件系统非法字符 (downloader 内部对标题有同款处理)。"""
    import re as _re_dl
    s = _re_dl.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip())
    s = s.strip(" .")
    return s[:60] or "未知标题"


# ---- 喜欢/收藏 一键下载 (2026-11-14 四轮定案: 扁平结构) ----
#   liked_downloads/<视频标题>/{媒体 + json(数据+评论)} — 不分账户/喜欢层级
#   json (downloader _save_json) 里有作者/互动数据 + 关键评论。
#   实现: 一个下载 job 全量投递 (wrap_folder=True 产出标题目录),
#         复用现有 download_service 线程池/子进程隔离/取消链路。
@app.post("/api/liked/download")
def liked_download(payload: LikedDownloadRequest) -> dict:
    kind_label = "收藏" if payload.kind == "collect" else "喜欢"
    items = payload.items or _liked_cached_items(payload.kind)
    if not items:
        raise HTTPException(status_code=400, detail="没有可下载的项 (先拉取)")

    urls = [u.strip() for u in ((it.get("url") or "").strip() for it in items) if u]
    if not urls:
        raise HTTPException(status_code=400, detail="无有效链接")
    try:
        job = download_service.create_job_from_post_list(
            urls, f"[喜欢面板/{kind_label}] {len(urls)} 个",
            payload.mode, str(_LIKED_DL_ROOT), payload.comments,
            wrap_folder=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "kind": payload.kind, "total": len(urls),
            "output_dir": str(_LIKED_DL_ROOT), "job_id": job.id}


@app.post("/api/liked/download/open-folder")
def liked_download_open_folder(path: str = "") -> dict:
    """在资源管理器中打开下载文件夹 (七轮 2026-11-15: 界面直接给路径+打开按钮)。

    仅放行项目内路径 (前缀必须是 _LIKED_DL_ROOT), 防任意目录打开。
    """
    import os
    import subprocess
    from pathlib import Path as _Path
    target = _Path(path or "").resolve()
    root = _Path(str(_LIKED_DL_ROOT)).resolve()
    if not str(target).startswith(str(root)):
        raise HTTPException(status_code=400, detail="仅允许打开下载根目录内的文件夹")
    if not target.exists():
        target = root
        root.mkdir(parents=True, exist_ok=True)
    # 不存在则建根目录并打开根; 存在则直接开
    os.startfile(str(target))  # noqa: S606 (本地桌面意图, 路径已白名单校验)
    return {"ok": True, "opened": str(target)}


# ---- 作品列表一键批量下载 (作品列表 → 下载器直投) ----
from .schemas import PostBatchDownloadRequest


@app.post("/api/posts/batch-download")
def posts_batch_download(payload: PostBatchDownloadRequest) -> dict:
    """把作品列表拿到的 /video/{id} URL 一次性投给下载器."""
    try:
        job = download_service.create_job_from_post_list(
            payload.urls,
            payload.label,
            payload.mode,
            payload.output_dir,
            payload.comments,
            payload.wrap_folder,
            payload.image_format,
            payload.video_format,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job": job}


# ---- 关注/粉丝列表 (只读, 见 backend/user_lists.py; 2026-11 直连被收紧, 端点保留) ----
from . import user_lists as _ul
from .schemas import UserListRequest


@app.post("/api/user-lists")
def user_lists(payload: UserListRequest) -> dict:
    """拉取关注/粉丝列表 (直连; 被收紧时报 error)."""
    try:
        return _ul.list_user_list(payload.sec_uid.strip(), payload.kind.strip(),
                                  max_count=payload.max_count)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc


# ---- 直播间 PC 直连分析 (两头配方 2.0, 只读, 见 backend/live_analysis.py) ----
from . import live_analysis as _la
from .schemas import LiveAnalysisRequest


@app.post("/api/live/analyze")
def live_analyze(payload: LiveAnalysisRequest) -> dict:
    """进房拉房间全量+粉丝团面板+签到榜+福袋 (只读; 同房间 10 分钟节流标注)。"""
    try:
        return _la.analyze_room(payload.room_id.strip(), payload.anchor_id.strip() or None,
                                payload.label.strip() or None)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:160]) from exc


# ---- 直播实时监控 (PC 直连快照轮询, 零浏览器, 见 backend/live_monitor.py) ----
from .live_monitor import LiveMonitor
from .schemas import LiveMonitorStartRequest

_live_monitor = LiveMonitor()


# 监控目标开机恢复 (2026-12-12): users.json monitor 位=True 的账户在启动时
# 自动恢复轮询, 消除"库显示监控中/面板空闲"脱节 (2026-12-12 迪士尼实测踩中)
def _restore_monitor_targets() -> None:
    from .config import USERS_FILE
    from .services import read_project_users
    try:
        targets = [{"sec_uid": u.sec_uid, "label": u.label or u.sec_uid[:12]}
                   for u in read_project_users(USERS_FILE) if u.monitor]
        if not targets:
            return
        r = _live_monitor.start(targets)
        print(f"[restore] monitor targets restored: {r.get('rooms', 0)}",
              flush=True)
    except Exception as exc:
        print(f"[restore] monitor restore failed: {str(exc)[:120]}", flush=True)


_restore_monitor_targets()


@app.post("/api/live-monitor/start")
def live_monitor_start(payload: LiveMonitorStartRequest) -> dict:
    """启动直播监控 (后台线程直连快照; 开播/下播/观众变化事件)。"""
    r = _live_monitor.start(payload.rooms, interval=payload.interval,
                            duration_minutes=payload.duration_minutes,
                            label=payload.label.strip())
    if not r.get("started"):
        raise HTTPException(status_code=400, detail=r.get("reason") or "未能启动")
    return r


@app.post("/api/live-monitor/stop")
def live_monitor_stop() -> dict:
    return _live_monitor.stop()


@app.get("/api/live-monitor/status")
def live_monitor_status() -> dict:
    return _live_monitor.status()


@app.post("/api/live-monitor/clear-events")
def live_monitor_clear_events() -> dict:
    """清空监控事件日志 (2026-11-17: 失败日志刷屏且无法清除, 用户反馈)。"""
    return _live_monitor.clear_events()


@app.get("/api/redpacket/status")
def redpacket_status() -> dict:
    """红包/福袋 ws 监听状态 (哪些开播房间挂着 e155 监听器)。"""
    from .redpacket_monitor import get_monitor
    return get_monitor().status()


# /api/live-monitor/candidates 已删 (2026-11-05): 候选 chip 选主播形态废弃,
# 监控目标 = 账户列表全部 (前端 /api/users 直取) + 粘贴解析 (/api/users/resolve-link)。


@app.post("/api/fansclub/admin/restart-backend")
def admin_restart_backend() -> dict:
    """幂等重启后端（8000）。前端调用后预计 1-3s 内会失联。"""
    project_root = _P_admin(_PROJECT_ROOT).resolve()
    script = project_root / "scripts" / "start-douyin.ps1"
    if not script.exists():
        raise HTTPException(status_code=500, detail=f"missing script: {script}")
    # 异步执行（不等它完成；它会自己 kill 旧后端再起新的），
    # 启它的 PS 进程会立刻把当前 python 进程 stop。
    def _kick():
        try:
            _sp_admin.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                cwd=str(project_root),
                creationflags=getattr(_sp_admin, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    _th_admin.Thread(target=_kick, daemon=True).start()
    return {"queued": True, "script": str(script)}


# ---- T6 主播榜单 (只读 lab 快照库, 2026-11-10) ----
from . import t6_ranks as _t6


@app.get("/api/t6/status")
def t6_status() -> dict:
    """快照库可用性 + 最近采集时间 (前端显示数据新鲜度)."""
    return _t6.status()


@app.get("/api/t6/ranks/live")
def t6_ranks_live() -> dict:
    """当日实时榜: 粉丝/团/灯牌增量 + 团人数/灯牌点亮存量榜."""
    return _t6.live_ranks()


@app.get("/api/t6/ranks/yesterday")
def t6_ranks_yesterday() -> dict:
    """昨日三榜: 相邻两快照日收盘差值 (完整跨天口径)."""
    return _t6.yesterday_ranks()


# ---- T6 手动采集触发 (2026-11-11): web 按钮跨仓调 lab 采集脚本 ----
import subprocess as _sp
import threading as _threading
import os as _os

# ---- token 健康系统 (2026-11-12): 年龄预警 + 掉登录日志 + 一键重抓 ----
# 重抓全链 (切用户空间→拉抖音→hook→抓token→校验) 由 lab 侧 e120_recapture.py 编排,
# 本地真机 (192.168.43.35) + .venv-frida16; web 只负责触发、状态、成功后部署落盘。

_T6_COLLECT_SCRIPT = r"D:\code\android\androidre\douyin\tools\e113_daily_job.py"
_T6_COLLECT_COOLDOWN = 600  # 秒: 10 分钟冷却, 防连点触发风控
_t6_collect_lock = _threading.Lock()
_t6_collect_last: dict = {"ts": 0.0, "running": False}


@app.post("/api/t6/collect")
def t6_collect() -> dict:
    """手动触发一轮采集 (异步跑, 立即返回状态; 10 分钟冷却).

    双通道 (2026-11-13): aweme 存活 → oracle 全采 (含 club); 不存活 →
    unidbg search 离线降级 (仅粉丝数, 无 club)。脚本尾行 RESULT 如实回报,
    后端解析后存 _t6_collect_last 供前端轮询。
    """
    import time as _time
    with _t6_collect_lock:
        now = _time.time()
        if _t6_collect_last["running"]:
            return {"ok": False, "reason": "上一轮采集还在跑, 稍候"}
        if now - _t6_collect_last["ts"] < _T6_COLLECT_COOLDOWN:
            wait = int(_T6_COLLECT_COOLDOWN - (now - _t6_collect_last["ts"]))
            return {"ok": False, "reason": f"冷却中, {wait // 60 + 1} 分钟后可再采"}
        _t6_collect_last["running"] = True
        _t6_collect_last["ts"] = now

    def _run() -> None:
        import re as _re_t6   # 模块级无 re 别名 (_re 只在另一函数作用域内), 原代码
                              # 靠 NameError 落进 except → 结果永远解析不出来 (2026-11-14 修)
        try:
            p = _sp.run(["python", "-X", "utf8", _T6_COLLECT_SCRIPT],
                        capture_output=True, timeout=900)
            out = (p.stdout or b"").decode("utf-8", "replace")
            # 全量搜 RESULT 行, 不能只看最后一行: 脚本尾行是 "=== daily job end ==="
            # (log() 同样写 stdout), 取 [-1] 会导致成功也判为"无 RESULT"(2026-11-14 修)
            m = _re_t6.search(r"RESULT ok=(\d+) fail=(\d+) skipped=(\d+) via=(\w+)"
                           r"(?: truncated=(\d+))?(?: secs=(\d+))?", out)
            if m:
                _t6_collect_last["result"] = {
                    "ok": int(m.group(1)), "fail": int(m.group(2)),
                    "skipped": int(m.group(3)), "via": m.group(4),
                    "truncated": m.group(5) == "1",
                    "secs": int(m.group(6)) if m.group(6) else None,
                }
            else:
                _t6_collect_last["result"] = {"ok": 0, "fail": 0, "skipped": 1,
                                              "via": "?", "error": "无 RESULT 输出 (脚本异常)"}
        except Exception as exc:
            _t6_collect_last["result"] = {"ok": 0, "fail": 0, "skipped": 1,
                                          "via": "?", "error": str(exc)[:120]}
        finally:
            _t6_collect_last["running"] = False

    _threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "reason": "采集已启动 (通道A约2分钟/通道B约8分钟, 完成后刷新看新数据)"}


@app.get("/api/t6/collect-status")
def t6_collect_status() -> dict:
    """前端轮询: 采集是否在跑 + 上一轮真实结果."""
    return {**_t6_collect_last}


# ---- token 健康系统 (2026-11-12): 年龄预警 + 掉登录日志 + 一键重抓 ----
# 重抓全链 (切用户空间→拉抖音→hook→抓token→校验) 由 lab 侧 e120_recapture.py 编排,
# 本地真机 (192.168.43.35) + .venv-frida16; web 只负责触发、状态、成功后部署落盘。
# 用户空间常驻 (dy2=10/dy3=11/dy4=12, 用户 2026-11-12 定论不删) → 重抓无需重新登录。

_FC_RECAPTURE_USER_IDS = {"dy1": None, "dy2": 10, "dy3": 11, "dy4": 12}  # dy1=主空间0
_RECAPTURE_SCRIPT = r"D:\code\android\androidre\douyin\tools\e120_recapture.py"
_RECAPTURE_TOKEN_DIR = r"D:\code\android\androidre\douyin\logs\accounts"
_recapture_lock = _threading.Lock()
_recapture_state: dict = {"running": False, "current": "", "log": []}  # log: 已完成账户结果
_recapture_stop = _threading.Event()     # 2026-12-14: 终止请求 (杀当前进程+队列不再继续)
_recapture_proc: list = [None]           # 当前 e120 子进程引用 (供 stop kill)


# ---- 榜单面板 (阶段一: 纯 web 可达榜单, 2026-11-15) ----
from . import boards_fetch as _boards


@app.get("/api/boards/hot")
def boards_hot() -> dict:
    """抖音热榜 (直连, 无浏览器)。"""
    try:
        return _boards.fetch_hot_board()
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/boards/live")
def boards_live(web_rid: str = "") -> dict:
    """直播间榜单: 在线观众榜 + 小时榜/人气榜 (CDP 进房拦响应+页内重放)。
    web_rid 空则自动抓一个在播房间 (小时榜/人气榜是全站榜, 房间只是签名载体)。
    app 域并行拉两条链 (probe52/73/74): 人气榜 gap_description 官方精确串
    (封顶行 "100万+" 保留官方串, exact=False); 小时榜 rt=12 delta 显示与
    上一名差值 (probe74: 人气榜 rt=3 无 delta 字段, 无链可回推)。"""
    if not web_rid.strip():
        found = _boards.find_live_room()
        if not found.get("ok"):
            return {"ok": False, "reason": f"自动找房间失败: {found.get('reason', '')}"}
        web_rid = found["web_rid"]
    import concurrent.futures as _fut
    with _fut.ThreadPoolExecutor(max_workers=3) as pool:
        fut_web = pool.submit(_boards.fetch_live_boards, web_rid, timeout_ms=40000)
        fut_pop = pool.submit(_boards.fetch_popularity_board, 100)
        fut_hour = pool.submit(_boards.fetch_hour_deltas, 100)
        result = fut_web.result()
        app_pop = fut_pop.result()
        app_hour = fut_hour.result()
    if result.get("ok") and app_pop.get("ok") and app_pop.get("rows"):
        result["popularity_board"] = app_pop["rows"]
        result["popularity_source"] = "app"
    if result.get("ok") and app_hour.get("ok"):
        # app rt=12 delta merge into hour_board rows by rank + expose real
        # deltas at top level (web chain rows carry all-zero placeholders)
        deltas = app_hour.get("deltas") or []
        dmap = {d.get("rank"): d.get("delta") for d in deltas}
        for row in result.get("hour_board") or []:
            rk = row.get("rank")
            if rk in dmap and dmap[rk]:
                row["delta"] = dmap[rk]
        result["hour_deltas"] = deltas
    return result


@app.get("/api/boards/fans-club")
def boards_fans_club() -> dict:
    """全抖音粉丝团人气榜 (app 域 unidbg 离线签名, 只读)。"""
    try:
        return _boards.fetch_fans_club_board(50)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/boards/game")
def boards_game() -> dict:
    """游戏分区主播榜 (gamecp/ranklist/anchor, tpl_824896 枚举 2026-11-21)。"""
    try:
        return _boards.fetch_game_board(100)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/boards/cities")
def boards_cities() -> dict:
    """地级市 code+name 列表 (地区榜城市下拉, 24h 缓存)。"""
    try:
        return _boards.fetch_city_list()
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/boards/city")
def boards_city(city_code: str = "") -> dict:
    """地区直播榜: 指定城市在播房间按在看人数降序 (app 域 unidbg 签名)。"""
    if not city_code.strip():
        return {"ok": False, "reason": "缺少 city_code"}
    try:
        return _boards.fetch_city_rooms(city_code, 20)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


# ---- e155: PK 战况 / 红包·福袋 看板 (读 lab 仓 ws 捕获 JSONL, 零浏览器) ----

from .pk_battle import read_pk_events, read_box_events, capture_status as pk_capture_status  # noqa: E402


@app.get("/api/pk/status")
def pk_status() -> dict:
    """e155 ws 捕获器状态 (挂哪个房/最后事件时间)。"""
    try:
        return pk_capture_status()
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/pk/battle")
def pk_battle(web_rid: str = "") -> dict:
    """PK 战况: 双方精确分值/助力榜/finish 结算 (e155 JSONL)。"""
    if not web_rid.strip():
        return {"ok": False, "reason": "缺少 web_rid (须 lab 侧已挂房的 room_id)"}
    try:
        return read_pk_events(web_rid)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/pk/records")
def pk_records() -> dict:
    """PK 场次记录 (2026-12-12): e155 JSONL 聚合落库, 任意主播通用。"""
    from .pk_recorder import get_recorder
    return get_recorder().status()


@app.post("/api/pk/records/delete")
def pk_records_delete(payload: dict) -> dict:
    """删除 PK 记录 (2026-12-12): {all:true} 清空 或 {room_id} 删该主播的。"""
    from .pk_recorder import get_recorder
    p = payload or {}
    if not p.get("all") and not str(p.get("room_id") or "").strip():
        raise HTTPException(status_code=400, detail="all 或 room_id 必填其一")
    return get_recorder().delete_records(room_id=str(p.get("room_id") or ""),
                                         all=bool(p.get("all")))


@app.get("/api/pk/boxes")
def pk_boxes(web_rid: str = "") -> dict:
    """红包/福袋事件: 个数/倒计时/类型 (e155 JSONL)。"""
    if not web_rid.strip():
        return {"ok": False, "reason": "缺少 web_rid"}
    try:
        return read_box_events(web_rid)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}


@app.get("/api/fansclub/recapture-status")
def fansclub_recapture_status() -> dict:
    return {**_recapture_state}


@app.post("/api/fansclub/recapture-clear")
def fansclub_recapture_clear() -> dict:
    """清除重抓日志 (2026-12-14): log 存后端内存, 前端轮询永远拉回来 →
    删不掉/刷新还在。运行中禁清 (会吞掉正在进行的进度)。"""
    with _recapture_lock:
        if _recapture_state["running"]:
            return {"ok": False, "reason": "重抓进行中, 不能清"}
        _recapture_state["log"] = []
    return {"ok": True}


@app.post("/api/fansclub/recapture-stop")
def fansclub_recapture_stop() -> dict:
    """终止重抓 (2026-12-14, 用户要求暂停按钮): 杀当前 e120 子进程 +
    置停止标志 → 队列剩余账户跳过。线程会在当前账户收尾后自然退出。"""
    with _recapture_lock:
        if not _recapture_state["running"]:
            return {"ok": False, "reason": "没有进行中的重抓"}
        _recapture_stop.set()
    p = _recapture_proc[0]
    if p and p.poll() is None:
        try:
            p.kill()  # e120 被 kill 不走 finally 恢复 → 下面手动兜底收尾
        except Exception:
            pass
    # 兜底设备收尾 (e120 finally 不会执行): 关保活+息屏+回主空间
    def _cleanup() -> None:
        try:
            _sp.run("adb -s 192.168.43.35:5555 shell svc power stayon false",
                    shell=True, capture_output=True, timeout=15)
            _sp.run("adb -s 192.168.43.35:5555 shell input keyevent KEYCODE_SLEEP",
                    shell=True, capture_output=True, timeout=15)
            _sp.run("adb -s 192.168.43.35:5555 shell am switch-user 0",
                    shell=True, capture_output=True, timeout=15)
        except Exception:
            pass
    _threading.Thread(target=_cleanup, daemon=True).start()
    return {"ok": True}


@app.post("/api/fansclub/recapture")
def fansclub_recapture(body: dict) -> dict:
    """触发一键重抓 (异步): 无 label=只抓超龄账户 (age_days ≥ 阈值, 默认10天;
    2026-12-15 用户定论: 多账户全量抓改为按龄筛选), 有 label=单账户手动强抓。

    前置条件 (前端弹窗负责告知用户): 真机在线、屏幕解锁、抖音未被人手动操作中。
    全链约 1.5 分钟/账户。抓到并校验通过后自动部署到 data/fansclub_tokens/。
    """
    label = str(body.get("label", "")).strip() or None
    if label and label not in _FC_RECAPTURE_USER_IDS:
        raise HTTPException(400, f"未知账户 {label}")
    try:
        min_age = float(body.get("min_age_days", 10))
    except (TypeError, ValueError):
        min_age = 10.0
    if label is None:
        # 按龄筛选: 只把超龄账户进队列 (age_days 未知=无抓取记录, 视为需要抓)
        try:
            health = _fc.token_health().get("accounts") or []
        except Exception:
            health = []
        age_by_label = {a.get("label"): a.get("age_days") for a in health}
        stale = [lb for lb in _FC_RECAPTURE_USER_IDS
                 if (d := age_by_label.get(lb)) is None or d >= min_age]
        if not stale:
            return {"ok": False,
                    "reason": f"所有账户 token 均 <{min_age:g} 天, 无需重抓"}
        label = None  # 保持全量语义, 但队列缩为 stale
    # 2026-12-19 fix: single-label path never entered the age-filter block,
    # so `stale` was undefined -> NameError -> HTTP 500 on every manual
    # single-account recapture. Build the queue explicitly per path.
    stale_labels = [label] if label is not None else stale
    with _recapture_lock:
        if _recapture_state["running"]:
            return {"ok": False, "reason": f"重抓进行中 ({_recapture_state['current'] or '准备中'})"}
        _recapture_state["running"] = True
        _recapture_state["current"] = label or "全部账户"
        _recapture_state["log"] = []
        _recapture_stop.clear()

    def _run() -> None:
        labels = stale_labels if label is None else [label]
        import json as _json
        for lb in labels:
            if _recapture_stop.is_set():  # 2026-12-14: 队列级终止 — 剩余账户不再启动
                _recapture_state["log"].append({"label": lb, "ok": False, "detail": "已终止, 跳过"})
                continue
            try:
                # 逐行流式: e120 的 log() 里程碑 (重抓开始/adb/切用户/拉起抖音/
                # attach/校验/完成) 实时进 state log, 前端轮询即可见 (用户要求
                # "抓取dy1/打开抖音/抓取成功"这类关键进度可见, 非黑盒等待)
                _recapture_state["log"].append({"label": lb, "ok": None, "detail": "排队中…"})
                p = _sp.Popen(["D:/tools/Dev/Runtime/uvenvs/tools/Scripts/python.exe",
                               "-X", "utf8", _RECAPTURE_SCRIPT, lb],
                              stdout=_sp.PIPE, stderr=_sp.STDOUT)
                _recapture_proc[0] = p
                ok = False
                detail = ""
                try:
                    for raw in iter(p.stdout.readline, b""):
                        line = raw.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        low = line.lower()
                        # 里程碑 + 失败诊断都透传 (frida 报错/超时根因用户要看得见)
                        if ("fatal" in low or "traceback" in low or "error" in low
                                or "failed" in low or "frida" in low or "timeout" in low):
                            _recapture_state["log"].append({"label": lb, "ok": False, "detail": line[:200]})
                        elif (line.startswith("==") or line.startswith("[")
                                or "attached" in low or "validate" in low
                                or "awake" in low or "launched" in low or "switch" in low):
                            _recapture_state["log"].append({"label": lb, "ok": None, "detail": line[:200]})
                    p.wait(timeout=420)
                except _sp.TimeoutExpired:
                    p.kill()
                    p.wait()
                    _recapture_state["log"].append({"label": lb, "ok": False, "detail": "exit=timeout(420s)"})
                ok = p.returncode == 0 and not _recapture_stop.is_set()
                detail = ""
                if _recapture_stop.is_set():
                    ok = False
                    detail = "已终止"
                elif ok:
                    # 抓取成功 → 自动部署 (读 lab 侧落盘的 token)
                    src = _os.path.join(_RECAPTURE_TOKEN_DIR, f"{lb}.json")
                    tok = _json.load(open(src, encoding="utf-8")).get("x_tt_token", "")
                    d = _fc.deploy_token(lb, tok, source="recapture")
                    ok = bool(d.get("ok"))
                    detail = d.get("reason", "已部署")
                else:
                    detail = f"exit={p.returncode}"
                _recapture_state["log"].append({"label": lb, "ok": ok, "detail": detail})
            except Exception as e:
                _recapture_state["log"].append({"label": lb, "ok": False, "detail": str(e)[:120]})
        _recapture_proc[0] = None
        _recapture_state["running"] = False
        _recapture_state["current"] = ""

    queue_desc = label if label else "+".join(stale_labels)
    _threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "reason": f"重抓已启动 ({queue_desc}, 约 1.5 分钟/账户)"}


@app.get("/api/fansclub/token-health")
def fansclub_token_health() -> dict:
    """各账户 token 年龄 + 最近事件日志 (掉登录/刷新史)。"""
    return _fc.token_health()


@app.post("/api/fansclub/deploy-token")
def fansclub_deploy_token(body: dict) -> dict:
    """把 lab 侧刚抓到的 token 登记部署 (label + token 字段; 可选 captured_at)。

    抓取本体走 lab 工具链 (e79_token_grab.py), 此处只落盘+记日志,
    让前端'重新拉取登录态'按钮的闭环可追溯。
    """
    label = str(body.get("label", "")).strip()
    token = str(body.get("token", "")).strip()
    if not label or not token:
        raise HTTPException(400, "需要 label 和 token")
    if label not in _FC_RECAPTURE_USER_IDS:
        raise HTTPException(400, f"未知账户 {label}")
    _fc.deploy_token(label, token, source="manual")
    return {"ok": True, "label": label}
