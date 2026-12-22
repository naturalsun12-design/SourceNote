"""Health check and authentication routes."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

import auth_db as auth

router = APIRouter()


@router.get("/api/health")
def api_health():
    import main as m
    return {"ok": True, "time": m.now_text(), "service": "ai-workbench", "version": m.APP_VERSION}


@router.get("/api/auth/status")
def api_auth_status():
    import main as m
    info = auth.registration_info()
    info.update({"app_version": m.APP_VERSION, "app_name": "AI 能力工作台"})
    return info


@router.post("/api/auth/register")
async def api_register(request: Request, response: Response):
    import main as m
    try:
        body = await request.json()
    except Exception:
        body = {}
    username = str((body or {}).get("username") or "").strip()
    password = str((body or {}).get("password") or "")
    invite = str((body or {}).get("invite_code") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fa5]{2,24}", username):
        raise HTTPException(400, "用户名需为 2–24 位中文、字母、数字、下划线")
    if len(password) < 8 or len(password) > 128:
        raise HTTPException(400, "密码长度需为 8–128 位")
    if len(invite) > 64:
        raise HTTPException(400, "邀请码格式不正确")
    user, err = await asyncio.to_thread(auth.create_user, username, password, invite)
    if err or not user:
        raise HTTPException(400, err or "注册失败")
    if user.get("role") == "admin":
        with m.TASKS_LOCK:
            for t in m._tasks:
                if t.get("id") != m.SEED_ID and t.get("_userId") is None:
                    t["_userId"] = user["id"]
                    auth.save_task(t)
    token = auth.create_session(user["id"])
    m._set_session_cookie(response, token, request)
    return {"ok": True, "user": user}


@router.post("/api/auth/login")
async def api_login(request: Request, response: Response):
    import main as m
    try:
        body = await request.json()
    except Exception:
        body = {}
    username = str((body or {}).get("username") or "").strip()
    password = str((body or {}).get("password") or "")
    if not username or not password:
        raise HTTPException(400, "请输入用户名和密码")
    key = m._client_ip(request) + "|" + username.lower()
    now_ts = time.time()
    with m.TASKS_LOCK:
        fails = [x for x in m._login_failures.get(key, []) if now_ts - x < 600]
        m._login_failures[key] = fails
        if len(fails) >= 5:
            raise HTTPException(429, "登录失败次数过多，请 10 分钟后再试")
    user = await asyncio.to_thread(auth.authenticate, username, password)
    if not user:
        with m.TASKS_LOCK:
            m._login_failures.setdefault(key, []).append(now_ts)
        raise HTTPException(401, "用户名或密码错误")
    with m.TASKS_LOCK:
        m._login_failures.pop(key, None)
    token = auth.create_session(user["id"])
    m._set_session_cookie(response, token, request)
    return {"ok": True, "user": user}


@router.post("/api/auth/logout")
async def api_logout(request: Request, response: Response):
    token = request.cookies.get(auth.COOKIE_NAME)
    auth.revoke_session(token)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def api_me(request: Request):
    import main as m
    token = request.cookies.get(auth.COOKIE_NAME)
    user = auth.get_user_by_session(token)
    if not user:
        raise HTTPException(401, "请先登录")
    used = m.user_storage_bytes(user["id"])
    count, active = m._user_counts(user["id"])
    info = dict(user)
    info["storage_bytes"] = used
    info["storage_text"] = m.human_size(used)
    info["quota_text"] = m.human_size(int(user.get("quota_bytes") or 0))
    info["quota_percent"] = round(min(100, used / max(1, int(user.get("quota_bytes") or 1)) * 100), 1)
    info["task_count"] = count
    info["active_tasks"] = active
    return {"user": info}


@router.post("/api/auth/change-password")
async def api_change_password(request: Request):
    import main as m
    user = m.current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    old = str((body or {}).get("old_password") or "")
    new = str((body or {}).get("new_password") or "")
    if len(new) < 8 or len(new) > 128:
        raise HTTPException(400, "新密码长度需为 8–128 位")
    ok, err = await asyncio.to_thread(
        auth.change_password, user["id"], old, new, current_token=request.cookies.get(auth.COOKIE_NAME)
    )
    if not ok:
        raise HTTPException(400, err or "修改失败")
    return {"ok": True}