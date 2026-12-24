#!/usr/bin/env python3
"""Bilibili helpers for the workbench server: preflight, CDP, QR login, env checks."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

import url_utils

BASE_DIR = Path(os.environ.get("WORKBENCH_BASE_DIR", "/opt/ai-workbench"))
SCRIPTS_DIR = BASE_DIR / "bili-note" / "scripts"
SEED_DIR = BASE_DIR / "seed"
VENV_PY = str(BASE_DIR / "venv" / "bin" / "python")
CDP_BASE = os.environ.get("WORKBENCH_CDP_BASE", "http://127.0.0.1:9222").rstrip("/")
CHROME_BIN = BASE_DIR / "browsers" / "chrome-headless-shell-linux64" / "chrome-headless-shell"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
SEED_BVID = "BV13UxXzDE6q"

_buvid_cache: dict[str, str] | None = None
_buvid_ts = 0.0
_login_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_env_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_login_state: dict[str, Any] = {}
_login_lock = threading.Lock()


# ---------------- Bilibili HTTP helpers ----------------

def buvid_cookies() -> dict[str, str]:
    global _buvid_cache, _buvid_ts
    if _buvid_cache and time.time() - _buvid_ts < 1800:
        return dict(_buvid_cache)
    cookies: dict[str, str] = {}
    try:
        r = requests.get(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
            timeout=10,
        )
        j = r.json()
        data = j.get("data") or {}
        if data.get("b_3"):
            cookies["buvid3"] = data["b_3"]
        if data.get("b_4"):
            cookies["buvid4"] = data["b_4"]
    except Exception:
        pass
    _buvid_cache = cookies
    _buvid_ts = time.time()
    return dict(cookies)


def bili_headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    return {
        "User-Agent": UA,
        "Referer": referer,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


def bili_api(url: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
    last = None
    for _ in range(2):
        try:
            r = requests.get(url, params=params, headers=bili_headers(), cookies=buvid_cookies(), timeout=timeout)
            if r.status_code == 412:
                time.sleep(0.6)
                continue
            return r.json()
        except Exception as exc:
            last = exc
            time.sleep(0.4)
    raise RuntimeError(f"B站接口请求失败：{last}")


_WBI_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]
_wbi_cache: dict[str, Any] = {"ts": 0.0, "mixin": ""}


def _wbi_mixin_key(headers: dict[str, str] | None = None, cookies: dict[str, Any] | None = None) -> str:
    """Fetch and cache Bilibili's WBI mixin key (required to avoid poisoned subtitle responses)."""
    now = time.time()
    if _wbi_cache.get("mixin") and now - float(_wbi_cache.get("ts") or 0) < 1800:
        return str(_wbi_cache["mixin"])
    req_headers = headers or bili_headers()
    req_cookies = cookies if cookies is not None else buvid_cookies()
    r = requests.get(
        "https://api.bilibili.com/x/web-interface/nav",
        headers=req_headers,
        cookies=req_cookies,
        timeout=10,
    )
    data = (r.json().get("data") or {})
    wbi = data.get("wbi_img") or {}
    img_key = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    if len(raw) < 64:
        raise RuntimeError("B站 WBI 签名密钥获取失败")
    mixin = "".join(raw[i] for i in _WBI_TAB)[:32]
    _wbi_cache["ts"] = now
    _wbi_cache["mixin"] = mixin
    return mixin


def bili_wbi_api(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, Any] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Call a Bilibili WBI endpoint with wts/w_rid signature and retry on 412."""
    last: Exception | None = None
    for _ in range(2):
        try:
            req_headers = headers or bili_headers()
            req_cookies = cookies if cookies is not None else buvid_cookies()
            mixin = _wbi_mixin_key(req_headers, req_cookies)
            signed = dict(params or {})
            signed["wts"] = int(time.time())
            signed = {
                str(k): "".join(ch for ch in str(v) if ch not in "!'()*")
                for k, v in sorted(signed.items())
            }
            query = urllib.parse.urlencode(signed, quote_via=urllib.parse.quote)
            signed["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
            r = requests.get(url, params=signed, headers=req_headers, cookies=req_cookies, timeout=timeout)
            if r.status_code == 412:
                time.sleep(0.6)
                continue
            return r.json()
        except Exception as exc:
            last = exc
            time.sleep(0.4)
    raise RuntimeError(f"B站 WBI 接口请求失败：{last}")


def normalize_source(raw: str) -> dict[str, Any]:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("请填写 B站链接或 BV 号")
    extracted = url_utils.extract_first_url(value)
    if extracted:
        value = extracted
    if re.search(r"[;|`$<>\\\n\r\t]", value) or ".." in value:
        raise ValueError("输入包含不允许的字符")
    # Pure IDs
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", value):
        return {"url": f"https://www.bilibili.com/video/{value}/", "kind": "video", "bvid": value, "opus_id": "", "source_id": value}
    if re.fullmatch(r"\d{12,}", value):
        return {"url": f"https://www.bilibili.com/opus/{value}", "kind": "opus", "bvid": "", "opus_id": value, "source_id": value}
    if not re.match(r"^https?://", value):
        value = "https://" + value
    host = (urllib.parse.urlsplit(value).hostname or "").lower()
    if "b23.tv" in host:
        try:
            r = requests.get(value, headers={"User-Agent": UA}, allow_redirects=True, timeout=10)
            value = r.url or value
        except Exception as exc:
            raise ValueError(f"短链展开失败：{exc}") from exc
        host = (urllib.parse.urlsplit(value).hostname or "").lower()
    if "bilibili.com" not in host:
        raise ValueError("仅支持 bilibili.com / b23.tv 链接")
    m = re.search(r"BV[0-9A-Za-z]{10}", value)
    if m:
        bvid = m.group(0)
        return {"url": f"https://www.bilibili.com/video/{bvid}/", "kind": "video", "bvid": bvid, "opus_id": "", "source_id": bvid}
    m = re.search(r"(?:opus|dynamic)/(\d+)", value)
    if m:
        oid = m.group(1)
        return {"url": value, "kind": "opus", "bvid": "", "opus_id": oid, "source_id": oid}
    raise ValueError("无法识别链接中的 BV 号或图文 /opus ID")


def seeded_preflight() -> dict[str, Any]:
    return {
        "bvid": SEED_BVID,
        "title": "【中配】13年程序员总结：让你少走10年弯路 - Web Developete",
        "shortTitle": "13年程序员总结：让你少走10年弯路",
        "up": "黑纹白斑马",
        "durationSec": 518,
        "parts": 1,
        "publishDate": "2025-10-07",
        "views": 89683,
        "likes": 4422,
        "coins": 1737,
        "favs": 7423,
        "subtitleSource": "网页 AI 字幕（ai-zh）· 已归档",
        "subtitleLines": 295,
        "subtitleChars": 2786,
        "density": 322.7,
        "evidenceBlocks": 22,
        "risk": "low",
        "recommendation": "关闭关键帧视觉理解",
        "reason": "字幕密度 322.7 字/分钟、证据分块完整，未发现明显画面依赖风险；示例归档已就绪，可秒出完整结果。",
        "notSample": False,
        "kind": "video",
        "archived": True,
    }


def preflight_url(raw: str) -> dict[str, Any]:
    src = normalize_source(raw)
    if src["kind"] == "video" and src["bvid"] == SEED_BVID and (SEED_DIR / "note.md").exists():
        return seeded_preflight()
    if src["kind"] == "video":
        bvid = src["bvid"]
        view = bili_api("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
        if view.get("code") != 0 or not view.get("data"):
            raise ValueError(f"读取视频元数据失败：{view.get('message') or '视频不存在或受风控限制'}")
        d = view["data"]
        pages = d.get("pages") or []
        cid = pages[0].get("cid") if pages else None
        subtitle_source = "未检测到公开字幕 · 将尝试网页 AI 字幕 / 本地转写"
        public_found = False
        ai_found = False
        if cid:
            try:
                pv = bili_wbi_api("https://api.bilibili.com/x/player/wbi/v2", {"bvid": bvid, "cid": cid})
                subs = (((pv.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
                names = []
                for s in subs:
                    if not isinstance(s, dict):
                        continue
                    lan = str(s.get("lan") or "")
                    doc = str(s.get("lan_doc") or lan or "字幕")
                    if s.get("subtitle_url") or s.get("subtitle_url_v2"):
                        public_found = True
                        names.append(doc)
                    elif lan.startswith("ai"):
                        ai_found = True
                if public_found:
                    subtitle_source = "公开字幕：" + "、".join(dict.fromkeys(names))
                elif ai_found:
                    subtitle_source = "网页 AI 字幕（需登录）"
            except Exception:
                pass
        pub = ""
        if d.get("pubdate"):
            try:
                pub = datetime.fromtimestamp(int(d["pubdate"])).strftime("%Y-%m-%d")
            except Exception:
                pub = ""
        stat = d.get("stat") or {}
        has_text_source = public_found or ai_found
        if public_found:
            recommendation = "关闭关键帧视觉理解"
            reason = "检测到公开字幕，可直接走字幕提取与归档流程；画面依赖风险需在字幕提取后再评估。"
            risk = "low"
        elif ai_found:
            recommendation = "关闭关键帧视觉理解（若未登录则自动转写兜底）"
            reason = "该视频提供网页 AI 字幕；服务器已登录 B站时可直接获取，否则自动使用 faster-whisper 转写。"
            risk = "low"
        else:
            recommendation = "关闭关键帧视觉理解（字幕不足时自动转写）"
            reason = "公开接口没有返回可用字幕；将优先尝试服务器浏览器 AI 字幕，失败后下载音频并用 faster-whisper 转写。"
            risk = "medium"
        title = str(d.get("title") or "B站视频")
        owner = d.get("owner") or {}
        return {
            "bvid": bvid,
            "title": title,
            "shortTitle": title[:30],
            "up": owner.get("name") or "—",
            "durationSec": int(d.get("duration") or 0),
            "parts": int(d.get("videos") or 1),
            "publishDate": pub,
            "views": int(stat.get("view") or 0),
            "likes": int(stat.get("like") or 0),
            "coins": int(stat.get("coin") or 0),
            "favs": int(stat.get("favorite") or 0),
            "subtitleSource": subtitle_source,
            "subtitleLines": 0,
            "subtitleChars": 0,
            "density": 0,
            "evidenceBlocks": 0,
            "risk": risk,
            "recommendation": recommendation,
            "reason": reason,
            "notSample": False,
            "kind": "video",
            "url": src["url"],
        }
    # opus / dynamic
    oid = src["opus_id"]
    if not (SCRIPTS_DIR / "extract_bilibili_opus.py").exists():
        raise ValueError("B站图文（opus）解析组件未安装：当前仓库内置 B站视频解析；请粘贴视频链接，或安装 bili-note 组件后重试")
    tmp = BASE_DIR / "data" / "tmp" / f"opus_pre_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        proc = subprocess.run(
            [VENV_PY, str(SCRIPTS_DIR / "extract_bilibili_opus.py"), src["url"], "--out", str(tmp), "--no-download-images"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, env=env,
        )
        summary_path = tmp / "run_summary.json"
        if not summary_path.exists():
            raise ValueError((proc.stderr or proc.stdout or "图文解析失败")[-300:])
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        norm = json.loads((tmp / "opus_normalized.json").read_text(encoding="utf-8")) if (tmp / "opus_normalized.json").exists() else {}
        title = str(summary.get("title") or norm.get("title") or f"图文 {oid}")
        author = norm.get("author") or {}
        chars = int(summary.get("content_chars") or 0)
        blocks = int(summary.get("evidence_blocks") or 0)
        return {
            "bvid": f"OPUS{oid}",
            "title": title,
            "shortTitle": title[:30],
            "up": author.get("name") or "—",
            "durationSec": 0,
            "parts": 1,
            "publishDate": str(author.get("pub_time") or "")[:10],
            "views": 0,
            "likes": 0,
            "coins": 0,
            "favs": 0,
            "subtitleSource": "图文正文",
            "subtitleLines": 0,
            "subtitleChars": chars,
            "density": 0,
            "evidenceBlocks": blocks,
            "risk": "low",
            "recommendation": "无需关键帧（图文自带图片、代码块与正文）",
            "reason": f"已解析图文正文 {chars} 字、{blocks} 条证据块，将直接归档并生成学习笔记。",
            "notSample": False,
            "kind": "opus",
            "url": src["url"],
            "imageCount": int(summary.get("image_count") or 0),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------- Direct CDP helpers ----------------

def cdp_http_json(path: str, method: str = "GET", timeout: float = 5.0) -> Any:
    req = urllib.request.Request(f"{CDP_BASE}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cdp_targets() -> list[dict[str, Any]]:
    try:
        data = cdp_http_json("/json/list", timeout=3.5)
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        return []


def cdp_new_tab(url: str = "about:blank") -> dict[str, Any]:
    encoded = urllib.parse.quote(url, safe="")
    return cdp_http_json(f"/json/new?{encoded}", method="PUT", timeout=8.0)


def cdp_close_tab(tab_id: str | None) -> None:
    if not tab_id:
        return
    try:
        urllib.request.urlopen(f"{CDP_BASE}/json/close/{urllib.parse.quote(tab_id)}", timeout=4).read()
    except Exception:
        pass


def cdp_eval(ws_url: str, expression: str, await_promise: bool = True, timeout: float = 25.0) -> Any:
    import websocket  # type: ignore
    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        ws.settimeout(timeout)
        ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": await_promise, "returnByValue": True, "userGesture": True},
        }, ensure_ascii=False))
        while True:
            raw = ws.recv()
            if not raw:
                raise RuntimeError("CDP WebSocket 提前关闭")
            msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if msg.get("id") != 1:
                continue
            if msg.get("error"):
                raise RuntimeError(f"CDP 执行失败：{msg['error']}")
            res = msg.get("result") or {}
            if res.get("exceptionDetails"):
                raise RuntimeError("页面脚本执行异常：%s" % (res["exceptionDetails"].get("text") or ""))
            return (res.get("result") or {}).get("value")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def wait_page_ready(ws_url: str, timeout: float = 12.0, check_js: str = "document.readyState") -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if cdp_eval(ws_url, check_js, await_promise=True, timeout=4):
                return True
        except Exception:
            pass
        time.sleep(0.45)
    return False


def close_bili_video_tabs(keep_id: str | None = None) -> None:
    for t in cdp_targets():
        url = str(t.get("url") or "")
        if keep_id and t.get("id") == keep_id:
            continue
        if "bilibili.com/video/" in url:
            cdp_close_tab(t.get("id"))


def open_video_page(url: str) -> dict[str, Any]:
    """Open a Bilibili video page in the server Chromium and wait until hydrated."""
    close_bili_video_tabs()
    target = cdp_new_tab(url)
    ws_url = target.get("webSocketDebuggerUrl")
    tab_id = target.get("id")
    if not ws_url:
        raise RuntimeError("无法创建浏览器页面")
    check_js = "(() => { const t = document.title || ''; return document.readyState === 'complete' && !!window.__INITIAL_STATE__ && t.length > 0 && !t.includes('出错啦'); })()"
    ok = wait_page_ready(ws_url, timeout=13.0, check_js=check_js)
    if not ok:
        # one reload attempt for transient anti-bot error page
        try:
            cdp_eval(ws_url, "location.reload(); true", await_promise=False, timeout=5)
        except Exception:
            pass
        ok = wait_page_ready(ws_url, timeout=13.0, check_js=check_js)
    info = None
    try:
        info = cdp_eval(ws_url, "(() => ({title: document.title, url: location.href, hasState: !!window.__INITIAL_STATE__}))()", timeout=6)
    except Exception:
        pass
    return {"targetId": tab_id, "ws": ws_url, "ready": ok, "info": info or {}}


def ensure_bili_page() -> dict[str, Any] | None:
    targets = [t for t in cdp_targets() if "bilibili.com" in str(t.get("url") or "")]
    if targets:
        return targets[0]
    try:
        target = cdp_new_tab("https://www.bilibili.com/")
        ws = target.get("webSocketDebuggerUrl")
        if ws:
            wait_page_ready(ws, timeout=8.0)
        return target
    except Exception:
        return None


def get_cdp_cookies() -> dict[str, str]:
    import websocket  # type: ignore
    target = ensure_bili_page()
    if not target or not target.get("webSocketDebuggerUrl"):
        return {}
    ws = None
    try:
        ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=12, suppress_origin=True)
        ws.send(json.dumps({"id": 101, "method": "Network.getAllCookies", "params": {}}))
        deadline = time.time() + 8
        while time.time() < deadline:
            raw = ws.recv()
            if not raw:
                break
            msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if msg.get("id") != 101:
                continue
            cookies = (msg.get("result") or {}).get("cookies") or []
            out = {}
            for c in cookies:
                domain = str(c.get("domain") or "")
                if "bilibili.com" in domain and c.get("name"):
                    out[str(c["name"])] = str(c.get("value") or "")
            return out
    except Exception:
        return {}
    finally:
        try:
            if ws:
                ws.close()
        except Exception:
            pass
    return {}


def set_cdp_cookies(cookies: list[dict[str, Any]]) -> int:
    """Write cookies obtained from official QR login into server Chromium via CDP."""
    import websocket  # type: ignore
    target = ensure_bili_page()
    if not target or not target.get("webSocketDebuggerUrl"):
        raise RuntimeError("无法连接服务器浏览器，无法写入登录态")
    ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=15, suppress_origin=True)
    seq = 0
    count = 0
    try:
        def call(method: str, params: dict[str, Any]):
            nonlocal seq
            seq += 1
            cid = seq
            ws.send(json.dumps({"id": cid, "method": method, "params": params}, ensure_ascii=False))
            while True:
                raw = ws.recv()
                if not raw:
                    raise RuntimeError("CDP 连接已关闭")
                msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                if msg.get("id") == cid:
                    return msg.get("result") or {}
        call("Network.enable", {})
        for c in cookies:
            name = c.get("name")
            value = c.get("value")
            domain = str(c.get("domain") or ".bilibili.com").lower()
            if not name or value is None:
                continue
            if "bilibili.com" not in domain:
                continue
            if not domain.startswith("."):
                domain = "." + domain
            params = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": c.get("path") or "/",
                "secure": bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False)),
            }
            try:
                res = call("Network.setCookie", params)
                if res.get("success", True):
                    count += 1
            except Exception:
                continue
        # reload a fresh bilibili page so the page picks up the login cookies
        try:
            call("Page.navigate", {"url": "https://www.bilibili.com/"})
            time.sleep(2.5)
        except Exception:
            pass
    finally:
        try:
            ws.close()
        except Exception:
            pass
    return count


def bili_login_status(refresh: bool = False) -> dict[str, Any]:
    global _login_cache
    if not refresh and _login_cache.get("data") and time.time() - float(_login_cache.get("ts") or 0) < 15:
        return dict(_login_cache["data"])
    result = {"logged_in": False, "uname": "", "mid": 0, "detail": "未登录"}
    try:
        cookies = get_cdp_cookies()
        sess = cookies.copy()
        for k, v in buvid_cookies().items():
            sess.setdefault(k, v)
        r = requests.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers=bili_headers(),
            cookies=sess,
            timeout=8,
        )
        j = r.json()
        if j.get("code") == 0 and (j.get("data") or {}).get("isLogin"):
            d = j["data"]
            result = {"logged_in": True, "uname": d.get("uname") or "已登录用户", "mid": int(d.get("mid") or 0), "detail": f"已登录：{d.get('uname') or 'B站用户'}"}
    except Exception:
        pass
    _login_cache = {"ts": time.time(), "data": result}
    return dict(result)


# ---------------- QR login ----------------

def start_qr_login() -> dict[str, Any]:
    global _login_state
    import qrcode  # type: ignore
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    })
    api = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
    r = sess.get(api, params={"source": "main-fe-header"}, timeout=10)
    j = r.json()
    if j.get("code") != 0 or not (j.get("data") or {}).get("url"):
        raise RuntimeError(f"生成登录二维码失败：{j.get('message') or '未知错误'}")
    data = j["data"]
    qr_url = data["url"]
    qr_key = data.get("qrcode_key") or ""
    img = qrcode.make(qr_url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    token = uuid.uuid4().hex[:16]
    with _login_lock:
        _login_state = {
            "token": token,
            "state": "pending",
            "message": "请使用 B站 App 扫码登录",
            "session": sess,
            "qr_key": qr_key,
            "qr_url": qr_url,
            "qr_data_url": data_url,
            "created": time.time(),
            "last_poll": 0.0,
            "logged_in": False,
            "uname": "",
        }
    return {"token": token, "qr_data_url": data_url, "state": "pending", "expires_in": 180}


def poll_qr_login(token: str) -> dict[str, Any]:
    global _login_state
    with _login_lock:
        st = dict(_login_state) if _login_state.get("token") == token else None
        if not st:
            return {"state": "expired", "message": "二维码会话已失效，请刷新二维码", "logged_in": False}
        if st["state"] in ("success", "expired"):
            return {"state": st["state"], "message": st["message"], "logged_in": st.get("logged_in", False), "uname": st.get("uname", "")}
        now = time.time()
        if now - st.get("last_poll", 0) < 0.7:
            return {"state": st["state"], "message": st["message"], "logged_in": False}
        _login_state["last_poll"] = now
        sess = st["session"]
        qr_key = st["qr_key"]
    try:
        r = sess.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": qr_key, "source": "main-fe-header"},
            timeout=10,
        )
        j = r.json()
        data = j.get("data") or {}
        code = data.get("code", j.get("code"))
        if code == 86101:
            with _login_lock:
                if _login_state.get("token") == token:
                    _login_state.update({"state": "pending", "message": "等待扫码…"})
            return {"state": "pending", "message": "等待扫码…", "logged_in": False}
        if code == 86090:
            with _login_lock:
                if _login_state.get("token") == token:
                    _login_state.update({"state": "scanned", "message": "已扫码，请在手机上确认登录"})
            return {"state": "scanned", "message": "已扫码，请在手机上确认登录", "logged_in": False}
        if code == 86038:
            with _login_lock:
                if _login_state.get("token") == token:
                    _login_state.update({"state": "expired", "message": "二维码已失效"})
            return {"state": "expired", "message": "二维码已失效", "logged_in": False}
        if code == 0 or j.get("code") == 0:
            # collect all cookies from the session (poll response Set-Cookie merged by requests)
            cookie_list = []
            for c in sess.cookies:
                domain = str(c.domain or ".bilibili.com")
                if "bilibili.com" in domain:
                    cookie_list.append({
                        "name": c.name,
                        "value": c.value,
                        "domain": domain,
                        "path": c.path or "/",
                        "secure": bool(c.secure),
                        "httpOnly": False,
                    })
            # also include any cookies from redirect url query fallback if session missed
            cnt = 0
            try:
                cnt = set_cdp_cookies(cookie_list)
            except Exception as exc:
                with _login_lock:
                    if _login_state.get("token") == token:
                        _login_state.update({"state": "pending", "message": f"登录成功但写入浏览器失败：{exc}"})
                return {"state": "pending", "message": f"登录成功但写入浏览器失败：{exc}", "logged_in": False}
            time.sleep(1.2)
            status = bili_login_status(refresh=True)
            if status.get("logged_in"):
                with _login_lock:
                    if _login_state.get("token") == token:
                        _login_state.update({"state": "success", "message": f"登录成功：{status.get('uname')}", "logged_in": True, "uname": status.get("uname", "")})
                return {"state": "success", "message": f"登录成功：{status.get('uname')}", "logged_in": True, "uname": status.get("uname", "")}
            with _login_lock:
                if _login_state.get("token") == token:
                    _login_state.update({"state": "pending", "message": f"已写入 {cnt} 个 Cookie，正在等待登录态生效…"})
            return {"state": "pending", "message": f"已写入 {cnt} 个 Cookie，正在等待登录态生效…", "logged_in": False}
        msg = str(data.get("message") or j.get("message") or "等待扫码…")
        return {"state": "pending", "message": msg, "logged_in": False}
    except Exception as exc:
        return {"state": "pending", "message": f"轮询状态失败：{exc}", "logged_in": False}


# ---------------- Environment check ----------------

def check_env(force: bool = False) -> dict[str, Any]:
    global _env_cache
    if not force and _env_cache.get("data") and time.time() - float(_env_cache.get("ts") or 0) < 12:
        return json.loads(json.dumps(_env_cache["data"], ensure_ascii=False))
    items: list[dict[str, Any]] = []
    ok_scores = 0

    def add(icon: str, name: str, status: str, detail: str, hint: str):
        items.append({"icon": icon, "name": name, "status": status, "detail": detail, "hint": hint})

    # built-in pipeline modules (no external bili-note scripts required for video)
    required_modules = ["content_service.py", "video_service.py", "llm_service.py", "book_service.py", "rss_service.py", "community_service.py"]
    app_dir = Path(__file__).resolve().parent
    missing = [f for f in required_modules if not (app_dir / f).exists()]
    if missing:
        add("⚙️", "核心流程", "fail", f"缺少模块：{', '.join(missing)}", "请检查 server_app 目录")
    else:
        add("⚙️", "核心流程", "ok", "内置解析管线就绪（视频 / 播客 / 录音 / 文章 / 书籍 / RSS / 社区）＋ 后台模型笔记。", "server_app built-in pipeline")

    # ffmpeg
    ffmpeg_bin = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    ffmpeg_ok = False
    try:
        proc = subprocess.run([ffmpeg_bin, "-version"], capture_output=True, text=True, timeout=8)
        first_line = (proc.stdout or proc.stderr or "").splitlines()[0] if (proc.stdout or proc.stderr) else ""
        if proc.returncode == 0 and first_line:
            ffmpeg_ok = True
            add("🎬", "ffmpeg", "ok", first_line[:90], "用于音频转写抽取与关键帧截图")
        else:
            add("🎬", "ffmpeg", "fail", f"不可用：{(proc.stderr or '')[-120:]}", "请安装 ffmpeg / vulkan-loader")
    except Exception as exc:
        add("🎬", "ffmpeg", "fail", f"不可用：{exc}", "请安装 ffmpeg / vulkan-loader")

    # chrome / CDP
    chrome_ok = CHROME_BIN.exists() or bool(shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome") or shutil.which("chrome"))
    cdp_version = ""
    cdp_up = False
    try:
        v = cdp_http_json("/json/version", timeout=3.5)
        cdp_version = str(v.get("Browser") or "Chrome")
        cdp_up = True
    except Exception:
        pass
    if cdp_up:
        add("🧭", "无头 Chrome CDP", "ok", f"127.0.0.1:9222 可连接 · {cdp_version}", "独立 profile · 用于长图渲染与网页抓取")
    elif chrome_ok:
        add("🧭", "无头 Chrome CDP", "warn", "已安装 Chrome，但 127.0.0.1:9222 未就绪", "请以 --remote-debugging-port=9222 启动无头浏览器")
    else:
        add("🧭", "无头 Chrome CDP", "fail", "Chrome 或 CDP 未就绪", "安装 Chrome/Chromium 并开启 9222 调试端口")

    # bili login
    login = bili_login_status(refresh=force)
    if login.get("logged_in"):
        add("🌐", "B站登录态（网页 AI 字幕）", "ok", f"{login.get('detail')} · 可请求 ai-zh 字幕", "登录态保存在服务器无头浏览器 profile")
    else:
        add("🌐", "B站登录态（网页 AI 字幕）", "warn", "未登录 · 将走公开字幕 / faster-whisper 转写兜底", "可在 B站提取页点击「扫码登录服务器浏览器」")

    # whisper
    try:
        proc = subprocess.run([sys.executable, "-c", "import faster_whisper, av; print('faster-whisper', faster_whisper.__version__)"], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0:
            cache_root = Path.home() / ".cache" / "faster-whisper"
            model_dir = cache_root / "models--Systran--faster-whisper-small"
            ready = model_dir.exists() and any((model_dir / "snapshots").glob("*/model.bin")) if (model_dir / "snapshots").exists() else False
            if not ready:
                # fall back: check any snapshot model.bin
                ready = any(cache_root.glob("models--*/snapshots/*/model.bin"))
            if ready:
                add("🎙️", "本地语音转写（faster-whisper）", "ok", f"{proc.stdout.strip()} · small 模型缓存就绪", "CPU int8 · 串行执行 · 4GB swap 防 OOM")
            else:
                add("🎙️", "本地语音转写（faster-whisper）", "ok", f"{proc.stdout.strip()} · 模型首次使用时自动下载", "HF 镜像 hf-mirror.com")
        else:
            add("🎙️", "本地语音转写（faster-whisper）", "warn", "faster-whisper 导入失败", proc.stderr[-120:])
    except Exception as exc:
        add("🎙️", "本地语音转写（faster-whisper）", "warn", f"检测失败：{exc}", "无字幕时将无法转写")

    # keyframes
    if ffmpeg_ok and (SCRIPTS_DIR / "extract_video_keyframes.py").exists():
        add("🖼️", "关键帧视觉抽取", "ok", "ffmpeg 可抽帧 · 最多 12 帧合成 4×3 联系图", "extract_video_keyframes.py · 可选步骤")
    else:
        add("🖼️", "关键帧视觉抽取", "warn", "ffmpeg 或抽帧脚本不可用", "关闭关键帧即可继续")

    # disk
    try:
        usage = shutil.disk_usage(str(BASE_DIR))
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        add("💽", "磁盘空间", "ok" if free_gb > 2 else "warn", f"剩余 {free_gb:.1f} GB / 共 {total_gb:.1f} GB", "归档与临时文件保存在数据目录")
    except Exception as exc:
        add("💽", "磁盘空间", "warn", f"检测失败：{exc}", "请检查磁盘")

    ok_count = sum(1 for i in items if i["status"] == "ok")
    warn_count = sum(1 for i in items if i["status"] == "warn")
    fail_count = sum(1 for i in items if i["status"] == "fail")
    summary = f"核心脚本、ffmpeg、无头 Chrome、语音转写与磁盘检查完成：{ok_count} 项正常，{warn_count} 项提醒，{fail_count} 项异常。"
    data = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "items": items,
        "logged_in": bool(login.get("logged_in")),
    }
    _env_cache = {"ts": time.time(), "data": data}
    out = json.loads(json.dumps(data, ensure_ascii=False))
    out["logged_in"] = bool(login.get("logged_in"))
    return out