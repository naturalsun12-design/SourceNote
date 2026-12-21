#!/usr/bin/env python3
"""QR-code login helper for community shared cookies (admin-only).

Supported platforms: Zhihu, Weibo, Xiaohongshu.
The server opens the official login page in its headless Chromium via CDP,
captures only the QR code region as a PNG data URL, polls for login success,
then saves the resulting cookie string into the existing shared-cookie store.
Cookie values are never returned to the browser or written to logs.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
import uuid
from typing import Any

import bili_service as bili
import community_service as community

log = logging.getLogger("workbench")

SUPPORTED_PLATFORMS = ("zhihu", "weibo", "xiaohongshu")
QR_TTL_SECONDS = 180
MAX_SESSIONS = 12

PLATFORM_CONFIG: dict[str, dict[str, Any]] = {
    "zhihu": {
        "label": "知乎",
        "login_url": "https://www.zhihu.com/signin?next=%2F",
        "home_url": "https://www.zhihu.com/",
        "domains": ["zhihu.com"],
        "qr_selectors": [".Qrcode-qrcode", ".SignFlow-qrcode img", ".SignFlow-qrcode canvas", "img[alt*='二维码']", "img[src*='qrcode']"],
        "success_cookie": "z_c0",
        "app_hint": "请使用知乎 App 扫码并确认登录",
        "close_markers": ["zhihu.com/signin"],
    },
    "weibo": {
        "label": "微博",
        "login_url": "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F",
        "home_url": "https://weibo.com/",
        "domains": ["weibo.com", "weibo.cn"],
        "qr_selectors": ["img.w-full.h-full", "img[src*='qr.weibo.cn']", "img[src*='qrcode']", ".W_login_qrcode img", ".qrcode img"],
        "success_cookie": "SUB",
        "app_hint": "请使用微博 App 扫码并确认登录",
        "close_markers": ["passport.weibo.com/sso/signin", "weibo.com/login.php", "weibo.com/newlogin"],
    },
    "xiaohongshu": {
        "label": "小红书",
        "login_url": "https://www.xiaohongshu.com/login",
        "home_url": "https://www.xiaohongshu.com/",
        "domains": ["xiaohongshu.com"],
        "qr_selectors": [".qrcode-img", ".reds-qrcode img", ".qrcode img", "img[src*='qrcode']", "canvas"],
        "success_cookie": "web_session",
        "app_hint": "请使用小红书 App 扫码并确认登录",
        "close_markers": ["xiaohongshu.com/login"],
    },
}

_QR_LOCK = threading.Lock()
_QR_SESSIONS: dict[str, dict[str, Any]] = {}
_ACTIVE_TOKEN: str | None = None

# Find the visible QR element, scroll it into view, and return its rect in CSS px.
_FIND_QR_JS = r"""
(() => {
  const selectors = %s;
  const visible = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    if (!r || r.width < 80 || r.height < 80) return null;
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity || 1) < 0.1) return null;
    if (el.tagName === 'IMG' && (!el.complete || el.naturalWidth < 50)) return null;
    return r;
  };
  const squareScore = (r) => {
    const ratio = r.width / Math.max(1, r.height);
    return ratio > 0.72 && ratio < 1.38;
  };
  let picked = null;
  const seen = new Set();
  for (const sel of selectors) {
    let nodes = [];
    try { nodes = [...document.querySelectorAll(sel)]; } catch (e) { continue; }
    for (const el of nodes) {
      if (seen.has(el)) continue;
      seen.add(el);
      let r = visible(el);
      if (!r) continue;
      if (!squareScore(r)) {
        const child = el.querySelector && el.querySelector('img,canvas');
        if (child) { const cr = visible(child); if (cr && squareScore(cr)) { el = child; r = cr; } }
      }
      if (!squareScore(r)) continue;
      if (r.width < 90 || r.width > 520) continue;
      picked = {el, r};
      break;
    }
    if (picked) break;
  }
  if (!picked) {
    // Fallback: largest visible square-ish image/canvas.
    let best = null;
    for (const el of document.querySelectorAll('img,canvas')) {
      const r = visible(el);
      if (!r || !squareScore(r) || r.width < 100 || r.width > 520) continue;
      if (!best || r.width > best.r.width) best = {el, r};
    }
    picked = best;
  }
  if (!picked) return null;
  try { picked.el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
  const r2 = picked.el.getBoundingClientRect();
  const pad = 14;
  return {
    x: Math.max(0, Math.round(r2.left - pad)),
    y: Math.max(0, Math.round(r2.top - pad)),
    width: Math.round(r2.width + pad * 2),
    height: Math.round(r2.height + pad * 2),
    tag: picked.el.tagName || '',
    cls: String(picked.el.className || '').slice(0, 80),
    pageUrl: location.href,
    title: document.title || ''
  };
})()
"""

_PAGE_TEXT_JS = r"""
(() => {
  const text = document.body ? String(document.body.innerText || '').slice(0, 8000) : '';
  return {text, href: location.href, title: document.title || ''};
})()
"""


def _ws_call(ws_url: str, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    import websocket  # type: ignore

    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        ws.settimeout(timeout)
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}, ensure_ascii=False))
        while True:
            raw = ws.recv()
            if not raw:
                raise RuntimeError("CDP WebSocket 提前关闭")
            msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if msg.get("id") != 1:
                continue
            if msg.get("error"):
                raise RuntimeError(f"CDP {method} 失败：{msg['error']}")
            return msg.get("result") or {}
    finally:
        try:
            ws.close()
        except Exception:
            pass


class _CdpConn:
    """Persistent CDP WebSocket: keeps UA/script overrides alive for the whole tab lifetime."""

    def __init__(self, ws_url: str):
        import websocket  # type: ignore

        self.ws = websocket.create_connection(ws_url, timeout=25, suppress_origin=True)
        self.lock = threading.Lock()
        self.next_id = 0
        self.closed = False

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
        with self.lock:
            if self.closed:
                raise RuntimeError("CDP 连接已关闭")
            self.next_id += 1
            mid = self.next_id
            self.ws.settimeout(timeout)
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}, ensure_ascii=False))
            while True:
                raw = self.ws.recv()
                if not raw:
                    raise RuntimeError("CDP WebSocket 提前关闭")
                msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                if msg.get("id") != mid:
                    continue
                if msg.get("error"):
                    raise RuntimeError(f"CDP {method} 失败：{msg['error']}")
                return msg.get("result") or {}

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.ws.close()
        except Exception:
            pass


def _get_all_cookies(ws_url: str) -> list[dict[str, Any]]:
    res = _ws_call(ws_url, "Network.getAllCookies", {}, timeout=15)
    return [c for c in (res.get("cookies") or []) if isinstance(c, dict)]


def _clear_platform_cookies(ws_url: str, domains: list[str]) -> None:
    try:
        cookies = _get_all_cookies(ws_url)
    except Exception:
        return
    for c in cookies:
        dom = str(c.get("domain") or "").lower()
        if any(d in dom for d in domains):
            try:
                _ws_call(ws_url, "Network.deleteCookies", {
                    "name": c.get("name") or "",
                    "domain": c.get("domain") or "",
                    "path": c.get("path") or "/",
                }, timeout=8)
            except Exception:
                pass


def _platform_cookies(cookies: list[dict[str, Any]], platform: str) -> list[dict[str, Any]]:
    cfg = PLATFORM_CONFIG[platform]
    domains = [d.lower() for d in cfg["domains"]]
    now = time.time()
    out = []
    for c in cookies:
        dom = str(c.get("domain") or "").lower()
        if not any(d in dom for d in domains):
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        if c.get("name") and c.get("value") is not None:
            out.append(c)
    return out


def _cookie_valid(platform: str, cookies: list[dict[str, Any]]) -> bool:
    key = PLATFORM_CONFIG[platform]["success_cookie"]
    wanted = key.lower()
    for c in _platform_cookies(cookies, platform):
        if str(c.get("name") or "").lower() != wanted:
            continue
        val = str(c.get("value") or "").strip()
        if len(val) < 6:
            continue
        # Xiaohongshu sets a guest web_session (prefix 0300...) on the login page even when
        # not logged in; a logged-in web session uses the 0400... family. Do not treat
        # the guest cookie as a successful login.
        if platform == "xiaohongshu" and val.startswith("0300"):
            continue
        return True
    return False


def _build_cookie_header(cookies: list[dict[str, Any]], platform: str) -> str:
    cfg = PLATFORM_CONFIG[platform]
    main_host = (cfg["home_url"].split("://", 1)[-1].split("/", 1)[0] or "").lower()
    items = _platform_cookies(cookies, platform)

    def score(c: dict[str, Any]) -> tuple[int, int, int]:
        dom = str(c.get("domain") or "").lower().lstrip(".")
        # Prefer cookies that apply to the main host; then broader root domain; then longer path.
        exact = 1 if main_host == dom or main_host.endswith("." + dom) else 0
        root = 1 if str(c.get("domain") or "").startswith(".") else 0
        return exact, root, len(str(c.get("path") or "/"))

    best: dict[str, dict[str, Any]] = {}
    for c in items:
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        if not name or not val:
            continue
        if name not in best or score(c) > score(best[name]):
            best[name] = c
    ordered = sorted(best.values(), key=lambda c: (str(c.get("path") or "/"), str(c.get("name") or "")))
    return "; ".join(f"{c.get('name')}={c.get('value')}" for c in ordered)


def _find_qr(ws_url: str, selectors: list[str]) -> dict[str, Any] | None:
    try:
        val = bili.cdp_eval(ws_url, _FIND_QR_JS % (json.dumps(selectors),), await_promise=True, timeout=12)
        if isinstance(val, dict) and val.get("width") and val.get("height"):
            return val
    except Exception:
        pass
    return None


def _capture_qr_png(ws_url: str, rect: dict[str, Any]) -> str:
    res = _ws_call(ws_url, "Page.captureScreenshot", {
        "format": "png",
        "fromSurface": True,
        "captureBeyondViewport": False,
        "clip": {
            "x": float(rect["x"]),
            "y": float(rect["y"]),
            "width": float(rect["width"]),
            "height": float(rect["height"]),
            "scale": 1,
        },
    }, timeout=25)
    data = res.get("data")
    if not data:
        raise RuntimeError("二维码截图失败")
    return "data:image/png;base64," + data


def _snapshot(st: dict[str, Any] | None) -> dict[str, Any]:
    if not st:
        return {"state": "expired", "message": "二维码会话已失效，请刷新二维码", "logged_in": False}
    remaining = max(0, int(st.get("expires_at", 0) - time.time()))
    return {
        "token": st.get("token", ""),
        "platform": st.get("platform", ""),
        "label": st.get("label", ""),
        "state": st.get("state", "pending"),
        "message": st.get("message", ""),
        "logged_in": bool(st.get("logged_in")),
        "expires_in": remaining,
        "cookie_status": st.get("cookie_status"),
    }


def _close_session_tab(st: dict[str, Any] | None) -> None:
    if not st:
        return
    conn = st.pop("conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    tab_id = st.pop("tab_id", None)
    if tab_id:
        try:
            bili.cdp_close_tab(tab_id)
        except Exception:
            pass
    # Some platforms open an extra popup login tab; close only known login-page markers
    # belonging to this platform (never close unrelated Bilibili / workbench tabs).
    platform = str(st.get("platform") or "")
    markers = (PLATFORM_CONFIG.get(platform) or {}).get("close_markers") or []
    if markers:
        try:
            for t in bili.cdp_targets():
                url = str(t.get("url") or "")
                if any(m in url for m in markers):
                    bili.cdp_close_tab(t.get("id"))
        except Exception:
            pass


def _prune_sessions() -> None:
    now = time.time()
    dead = []
    for tok, st in _QR_SESSIONS.items():
        if st.get("state") in ("success", "expired", "failed", "cancelled") and now - float(st.get("updated_at") or st.get("created") or 0) > 600:
            dead.append(tok)
    for tok in dead:
        _QR_SESSIONS.pop(tok, None)
    # Hard cap, oldest first.
    if len(_QR_SESSIONS) > MAX_SESSIONS:
        for tok in sorted(_QR_SESSIONS, key=lambda k: _QR_SESSIONS[k].get("created") or 0)[: len(_QR_SESSIONS) - MAX_SESSIONS]:
            st = _QR_SESSIONS.pop(tok, None)
            _close_session_tab(st)



DESKTOP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _wait_conn_ready(conn: _CdpConn, timeout: float, check_js: str) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            res = conn.call("Runtime.evaluate", {
                "expression": check_js, "returnByValue": True, "awaitPromise": True,
            }, timeout=8)
            if (res.get("result") or {}).get("value"):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _clear_cookies_conn(conn: _CdpConn, domains: list[str]) -> None:
    try:
        cookies = (conn.call("Network.getAllCookies", {}, timeout=15).get("cookies") or [])
    except Exception:
        return
    for c in cookies:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "").lower()
        if any(d in dom for d in domains):
            try:
                conn.call("Network.deleteCookies", {
                    "name": c.get("name") or "",
                    "domain": c.get("domain") or "",
                    "path": c.get("path") or "/",
                }, timeout=8)
            except Exception:
                pass


def _prepare_browser_conn(conn: _CdpConn, url: str, domains: list[str]) -> None:
    """Set a normal desktop UA before first navigation; some sites block HeadlessChrome."""
    try:
        conn.call("Network.enable", {}, timeout=10)
    except Exception:
        pass
    conn.call("Network.setUserAgentOverride", {
        "userAgent": DESKTOP_UA,
        "acceptLanguage": "zh-CN,zh;q=0.9,en;q=0.6",
        "platform": "Win32",
    }, timeout=10)
    try:
        conn.call("Page.enable", {}, timeout=10)
    except Exception:
        pass
    try:
        conn.call("Page.addScriptToEvaluateOnNewDocument", {
            "source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});",
        }, timeout=10)
    except Exception:
        pass
    conn.call("Page.navigate", {"url": url}, timeout=15)
    if not _wait_conn_ready(conn, 22.0, "document.readyState === 'complete' && !!document.body && location.href !== 'about:blank'"):
        raise RuntimeError("登录页面加载超时")
    # Clear only this platform's browser cookies and reload so a fresh QR is shown.
    _clear_cookies_conn(conn, domains)
    conn.call("Page.reload", {"ignoreCache": True}, timeout=10)
    if not _wait_conn_ready(conn, 22.0, "document.readyState === 'complete' && !!document.body && location.href !== 'about:blank'"):
        raise RuntimeError("登录页面加载超时")


def _find_qr_conn(conn: _CdpConn, selectors: list[str]) -> dict[str, Any] | None:
    try:
        res = conn.call("Runtime.evaluate", {
            "expression": _FIND_QR_JS % (json.dumps(selectors),),
            "awaitPromise": True, "returnByValue": True,
        }, timeout=12)
        val = (res.get("result") or {}).get("value")
        if isinstance(val, dict) and val.get("width") and val.get("height"):
            return val
    except Exception:
        pass
    return None


def _capture_qr_png_conn(conn: _CdpConn, rect: dict[str, Any]) -> str:
    res = conn.call("Page.captureScreenshot", {
        "format": "png", "fromSurface": True, "captureBeyondViewport": False,
        "clip": {
            "x": float(rect["x"]), "y": float(rect["y"]),
            "width": float(rect["width"]), "height": float(rect["height"]), "scale": 1,
        },
    }, timeout=25)
    data = res.get("data")
    if not data:
        raise RuntimeError("二维码截图失败")
    return "data:image/png;base64," + data


def start_qr_login(platform: str) -> dict[str, Any]:
    """Open the platform login page, capture its QR code, and create a session."""
    global _ACTIVE_TOKEN
    platform = str(platform or "").strip().lower()
    if platform not in PLATFORM_CONFIG:
        raise ValueError("扫码登录目前仅支持：知乎、微博、小红书；微信公众号建议保持公开抓取或使用手动 Cookie")
    cfg = PLATFORM_CONFIG[platform]

    # Only one live QR login session at a time; cancel older live session first.
    old_sessions: list[dict[str, Any]] = []
    with _QR_LOCK:
        if _ACTIVE_TOKEN:
            old = _QR_SESSIONS.get(_ACTIVE_TOKEN)
            if old and old.get("state") not in ("success", "expired", "failed", "cancelled"):
                old["state"] = "cancelled"
                old["message"] = "已被新的扫码会话取代"
                old["updated_at"] = time.time()
                old_sessions.append(dict(old))
        _ACTIVE_TOKEN = None
    for old in old_sessions:
        _close_session_tab(old)

    target = None
    tab_id = None
    ws_url = ""
    conn: _CdpConn | None = None
    try:
        target = bili.cdp_new_tab("about:blank")
        tab_id = target.get("id")
        ws_url = target.get("webSocketDebuggerUrl") or ""
        if not ws_url:
            raise RuntimeError("服务器无头浏览器未返回页面连接地址")
        conn = _CdpConn(ws_url)

        # Set normal desktop UA before first request so platforms do not reject HeadlessChrome.
        _prepare_browser_conn(conn, cfg["login_url"], cfg["domains"])

        # Check if the platform is already logged in after cookie clearing (rare but harmless).
        cookies = (conn.call("Network.getAllCookies", {}, timeout=15).get("cookies") or [])
        if _cookie_valid(platform, cookies):
            cookie_str = _build_cookie_header(cookies, platform)
            status = community.set_shared_cookie(platform, cookie_str, updated_by="admin", mode="qrcode")
            token = uuid.uuid4().hex[:24]
            now = time.time()
            st = {
                "token": token, "platform": platform, "label": cfg["label"],
                "state": "success", "message": "检测到浏览器已有登录态，已保存共享 Cookie",
                "logged_in": True, "created": now, "updated_at": now, "expires_at": now,
                "cookie_status": status,
            }
            with _QR_LOCK:
                _QR_SESSIONS[token] = st
                _prune_sessions()
            if conn:
                conn.close()
            if tab_id:
                bili.cdp_close_tab(tab_id)
            log.info("community qr login: platform=%s saved_existing_session=true", platform)
            return _snapshot(st)

        rect = None
        deadline = time.time() + 20.0
        while time.time() < deadline:
            rect = _find_qr_conn(conn, cfg["qr_selectors"])
            if rect:
                break
            time.sleep(0.9)
        if not rect:
            title = ""
            try:
                res = conn.call("Runtime.evaluate", {
                    "expression": _PAGE_TEXT_JS, "awaitPromise": True, "returnByValue": True,
                }, timeout=6)
                info = (res.get("result") or {}).get("value") or {}
                title = str(info.get("title") or "")[:60]
            except Exception:
                pass
            raise RuntimeError("未找到登录二维码，可能触发了平台验证码或页面已改版，请改用手动粘贴 Cookie" + (f"（页面：{title}）" if title else ""))

        qr_data_url = _capture_qr_png_conn(conn, rect)
        token = uuid.uuid4().hex[:24]
        now = time.time()
        st = {
            "token": token, "platform": platform, "label": cfg["label"],
            "state": "pending", "message": cfg["app_hint"],
            "logged_in": False, "created": now, "updated_at": now,
            "expires_at": now + QR_TTL_SECONDS, "tab_id": tab_id, "ws_url": ws_url,
            "conn": conn,
            "qr_data_url": qr_data_url, "last_poll": 0.0, "cookie_status": None,
        }
        with _QR_LOCK:
            _QR_SESSIONS[token] = st
            _ACTIVE_TOKEN = token
            _prune_sessions()
        log.info("community qr login started: platform=%s token=%s", platform, token[:8])
        return {
            "token": token, "platform": platform, "label": cfg["label"],
            "qr_data_url": qr_data_url, "state": "pending", "message": cfg["app_hint"],
            "expires_in": QR_TTL_SECONDS,
        }
    except Exception as exc:
        if conn:
            conn.close()
        if tab_id:
            try:
                bili.cdp_close_tab(tab_id)
            except Exception:
                pass
        log.warning("community qr login start failed: platform=%s error=%s", platform, str(exc)[:160])
        raise


def poll_qr_login(token: str, updated_by: str = "admin") -> dict[str, Any]:
    global _ACTIVE_TOKEN
    token = str(token or "").strip()
    with _QR_LOCK:
        st = _QR_SESSIONS.get(token)
        if not st:
            return {"state": "expired", "message": "二维码会话已失效，请刷新二维码", "logged_in": False}
        if st.get("state") in ("success", "expired", "failed", "cancelled"):
            return _snapshot(st)
        now = time.time()
        if now > float(st.get("expires_at") or 0):
            st["state"] = "expired"
            st["message"] = "二维码已过期，请刷新二维码"
            st["updated_at"] = now
            closing = dict(st)
            snap = _snapshot(st)
            _close_session_tab(closing)
            return snap
        if now - float(st.get("last_poll") or 0) < 0.7:
            return _snapshot(st)
        st["last_poll"] = now
        platform = st["platform"]
        ws_url = st.get("ws_url") or ""
        label = st.get("label") or platform

    cfg = PLATFORM_CONFIG[platform]
    conn_obj = st.get("conn") if isinstance(st, dict) else None
    try:
        if conn_obj is not None:
            cookies = [c for c in (conn_obj.call("Network.getAllCookies", {}, timeout=15).get("cookies") or []) if isinstance(c, dict)]
        else:
            cookies = _get_all_cookies(ws_url)
    except Exception as exc:
        with _QR_LOCK:
            st = _QR_SESSIONS.get(token)
            if st and st.get("state") not in ("success", "expired", "failed", "cancelled"):
                # Page may be navigating; keep pending for a couple of polls, fail after 12s of repeated errors.
                st["poll_errors"] = int(st.get("poll_errors") or 0) + 1
                st["updated_at"] = time.time()
                if st["poll_errors"] >= 6:
                    st["state"] = "failed"
                    st["message"] = "无法读取登录状态，请刷新二维码后重试，或改用手动粘贴 Cookie"
                    closing = dict(st)
                    _close_session_tab(closing)
                    return _snapshot(st)
                return _snapshot(st)
            return _snapshot(st)

    with _QR_LOCK:
        st = _QR_SESSIONS.get(token)
        if not st or st.get("state") in ("success", "expired", "failed", "cancelled"):
            return _snapshot(st)
        st["poll_errors"] = 0

    if _cookie_valid(platform, cookies):
        cookie_str = _build_cookie_header(cookies, platform)
        if not cookie_str:
            with _QR_LOCK:
                st["state"] = "failed"
                st["message"] = "登录成功但未读取到有效 Cookie，请改用手动粘贴 Cookie"
                st["updated_at"] = time.time()
                return _snapshot(st)
        try:
            status = community.set_shared_cookie(platform, cookie_str, updated_by=updated_by, mode="qrcode")
        except Exception as exc:
            with _QR_LOCK:
                st["state"] = "failed"
                st["message"] = f"登录成功但保存 Cookie 失败：{str(exc)[:80]}"
                st["updated_at"] = time.time()
                closing = dict(st)
                _close_session_tab(closing)
                return _snapshot(st)
        with _QR_LOCK:
            st = _QR_SESSIONS.get(token) or st
            st["state"] = "success"
            st["message"] = "登录成功，已保存共享 Cookie"
            st["logged_in"] = True
            st["updated_at"] = time.time()
            st["cookie_status"] = status
            closing = dict(st)
            _close_session_tab(closing)
            if _ACTIVE_TOKEN == token:
                _ACTIVE_TOKEN = None
            snap = _snapshot(st)
        log.info("community qr login success: platform=%s updated_by=%s", platform, updated_by)
        return snap

    # Not logged in yet: inspect page text for scanned / expired states.
    page_info = {}
    try:
        conn_obj2 = st.get("conn") if isinstance(st, dict) else None
        if conn_obj2 is not None:
            res = conn_obj2.call("Runtime.evaluate", {
                "expression": _PAGE_TEXT_JS, "awaitPromise": True, "returnByValue": True,
            }, timeout=8)
            page_info = (res.get("result") or {}).get("value") or {}
        else:
            page_info = bili.cdp_eval(ws_url, _PAGE_TEXT_JS, await_promise=True, timeout=8) or {}
    except Exception:
        page_info = {}
    text = str(page_info.get("text") or "")
    expired_words = ("二维码已失效", "二维码已过期", "二维码过期", "二维码失效", "点击刷新", "重新获取二维码")
    scanned_words = ("已扫码", "扫描成功", "已扫描", "请在手机", "在手机上确认", "手机确认登录", "等待确认")
    new_state = "pending"
    new_message = "等待扫码…"
    if any(w in text for w in expired_words):
        new_state = "expired"
        new_message = "二维码已过期，请刷新二维码"
    elif any(w in text for w in scanned_words):
        new_state = "scanned"
        new_message = f"已扫码，请在手机上确认登录（{label}）"
    with _QR_LOCK:
        st = _QR_SESSIONS.get(token)
        if st and st.get("state") not in ("success", "expired", "failed", "cancelled"):
            st["state"] = new_state
            st["message"] = new_message
            st["updated_at"] = time.time()
            if new_state == "expired":
                closing = dict(st)
                _close_session_tab(closing)
                if _ACTIVE_TOKEN == token:
                    _ACTIVE_TOKEN = None
            return _snapshot(st)
        return _snapshot(st)


def cancel_qr_login(token: str) -> dict[str, Any]:
    global _ACTIVE_TOKEN
    token = str(token or "").strip()
    with _QR_LOCK:
        st = _QR_SESSIONS.get(token)
        if not st:
            return {"state": "cancelled", "message": "扫码会话已结束", "logged_in": False}
        if st.get("state") not in ("success", "failed"):
            st["state"] = "cancelled"
            st["message"] = "已取消扫码登录"
            st["updated_at"] = time.time()
            closing = dict(st)
            _close_session_tab(closing)
        if _ACTIVE_TOKEN == token:
            _ACTIVE_TOKEN = None
        snap = _snapshot(st)
    log.info("community qr login cancelled: token=%s", token[:8])
    return snap


def qr_available() -> tuple[bool, str]:
    """Quick env check: can we reach CDP? Does not open a new page."""
    try:
        ver = bili.cdp_http_json("/json/version", timeout=3)
        return bool(ver.get("Browser")), str(ver.get("Browser") or "")
    except Exception as exc:
        return False, f"Chrome CDP 不可用：{str(exc)[:80]}"