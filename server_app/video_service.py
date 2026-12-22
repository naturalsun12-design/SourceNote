#!/usr/bin/env python3
"""Video / podcast adapter for the AI workbench (phase 2).

Pipeline: platform metadata (Bilibili public API / Douyin public share page / yt-dlp fallback) ->
native subtitles if available -> otherwise download media, extract audio and transcribe with
faster-whisper -> unified VID-E evidence blocks -> DeepSeek note / score / longimage / ZIP.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests

import bili_service as bili
import content_service as content

# Short-lived cache for Bilibili login cookies read through CDP and subtitle results.
_BILI_COOKIE_CACHE: dict[str, Any] = {"ts": 0.0, "cookies": {}}
_BILI_COOKIE_LOCK = threading.Lock()
_BILI_SUB_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
_BILI_SUB_LOCK = threading.Lock()


def _bili_request_cookies() -> dict[str, str]:
    """Return buvid cookies merged with the server browser's Bilibili login cookies."""
    enabled = os.environ.get("BILI_USE_LOGIN_SUBTITLES", "1").strip().lower() not in ("0", "false", "no", "off")
    now_ts = time.time()
    if enabled:
        with _BILI_COOKIE_LOCK:
            cached = _BILI_COOKIE_CACHE.get("cookies") or {}
            if cached and now_ts - float(_BILI_COOKIE_CACHE.get("ts") or 0) < 60:
                merged = bili.buvid_cookies()
                merged.update(cached)
                return merged
        cookies: dict[str, str] = {}
        try:
            cookies = bili.get_cdp_cookies() or {}
        except Exception:
            cookies = {}
        cookies = {str(k): str(v) for k, v in cookies.items() if k and v}
        if cookies:
            with _BILI_COOKIE_LOCK:
                _BILI_COOKIE_CACHE["ts"] = now_ts
                _BILI_COOKIE_CACHE["cookies"] = dict(cookies)
    merged = bili.buvid_cookies()
    merged.update(cookies if enabled else {})
    return merged

ALLOWED_UPLOAD_EXTS = {
    ".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".webm", ".wma", ".amr",
    ".mp4", ".mkv", ".mov", ".m4v", ".flv", ".avi", ".ts",
}
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
MAX_MEDIA_SECONDS = 3 * 3600


def _safe_get(url: str, *, headers: dict[str, str] | None = None, timeout: Any = 20,
              stream: bool = False, max_hops: int = 5, cookies: Any = None) -> requests.Response:
    """GET with manual redirect following that re-validates every hop (blocks SSRF redirects)."""
    current = url
    for hop in range(max_hops + 1):
        content.validate_public_url(current)
        resp = requests.get(current, headers=headers, cookies=cookies, timeout=timeout, stream=stream, allow_redirects=False)
        if resp.is_redirect:
            loc = resp.headers.get("Location") or resp.headers.get("location")
            resp.close()
            if not loc:
                raise RuntimeError("重定向响应缺少 Location")
            if hop >= max_hops:
                raise RuntimeError("重定向次数过多")
            current = urljoin(current, loc)
            continue
        return resp
    raise RuntimeError("重定向次数过多")

PLATFORMS = {
    "bilibili.com": "B站", "b23.tv": "B站",
    "douyin.com": "抖音", "iesdouyin.com": "抖音",
    "kuaishou.com": "快手", "gifshow.com": "快手",
    "xiaohongshu.com": "小红书", "xhslink.com": "小红书",
    "weibo.com": "微博视频", "weibo.cn": "微博视频",
    "ixigua.com": "西瓜视频", "ixiguavideo.com": "西瓜视频",
    "haokan.baidu.com": "好看视频",
    "ximalaya.com": "喜马拉雅", "xmly.com": "喜马拉雅",
    "xiaoyuzhoufm.com": "小宇宙", "lizhi.fm": "荔枝",
    "music.163.com": "网易云音乐",
}


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for key, label in PLATFORMS.items():
        if host == key or host.endswith("." + key) or host.endswith(key):
            return label
    return host or "公开视频"


def _yt_dlp():
    try:
        import yt_dlp  # type: ignore
        return yt_dlp
    except Exception as exc:
        raise RuntimeError("服务器未安装 yt-dlp，无法解析视频链接；请上传本地音视频文件") from exc


def _base_opts(work_dir: Path | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "nocheckcertificate": False,
        "restrictfilenames": True,
        "windowsfilenames": False,
    }
    if work_dir:
        opts["outtmpl"] = {"default": str(work_dir / "media.%(ext)s")}
    return opts


def _is_bilibili(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "b23.tv" or host.endswith(".bilibili.com") or host == "bilibili.com"


def _bilibili_page_number(url: str) -> int:
    qs = parse_qs(urlparse(url).query or "")
    try:
        val = int((qs.get("p") or ["1"])[0])
        return val if val >= 1 else 1
    except Exception:
        return 1


def _bilibili_video_info(url: str) -> dict[str, Any]:
    """Resolve a Bilibili video through the public Web API (no login required)."""
    src = bili.normalize_source(url)
    if src.get("kind") != "video":
        raise ValueError("B站图文（opus）请使用专用图文入口；当前视频 / 播客入口仅支持视频链接")
    bvid = src["bvid"]
    view = bili.bili_api("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
    if view.get("code") != 0 or not view.get("data"):
        raise ValueError(f"读取 B站视频元数据失败：{view.get('message') or '视频不存在或受风控限制'}")
    d = view["data"]
    pages = [p for p in (d.get("pages") or []) if isinstance(p, dict)] or [{"cid": d.get("cid"), "page": 1, "part": d.get("title") or ""}]
    pno = min(_bilibili_page_number(url), len(pages))
    page = pages[pno - 1]
    cid = page.get("cid") or d.get("cid")
    duration = float(page.get("duration") or d.get("duration") or 0)
    owner = d.get("owner") or {}
    stat = d.get("stat") or {}
    pub = ""
    if d.get("pubdate"):
        try:
            pub = datetime.fromtimestamp(int(d["pubdate"])).strftime("%Y-%m-%d")
        except Exception:
            pub = ""
    title = str(d.get("title") or "B站视频").strip()
    part_title = str(page.get("part") or "").strip()
    if len(pages) > 1 and part_title and part_title != title:
        title = f"{title} · P{pno} {part_title}"
    return {
        "bvid": bvid,
        "aid": int(d.get("aid") or 0),
        "cid": cid,
        "page": pno,
        "parts": len(pages),
        "title": title,
        "author": str(owner.get("name") or "").strip(),
        "owner": owner,
        "duration": duration,
        "publishDate": pub,
        "views": int(stat.get("view") or 0),
        "likes": int(stat.get("like") or 0),
        "coins": int(stat.get("coin") or 0),
        "favs": int(stat.get("favorite") or 0),
        "desc": str(d.get("desc") or ""),
        "url": f"https://www.bilibili.com/video/{bvid}/" + (f"?p={pno}" if pno > 1 else ""),
        "platform": "B站",
        "extractor": "BiliBili",
    }


def _bilibili_public_subtitles(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch Bilibili subtitles, including AI subtitles available to the logged-in server browser."""
    cid = info.get("cid")
    bvid = info.get("bvid")
    if not cid or not bvid:
        return []
    cache_key = (str(bvid), str(cid))
    now_ts = time.time()
    with _BILI_SUB_LOCK:
        cached = _BILI_SUB_CACHE.get(cache_key)
        if cached and now_ts - cached[0] < 600:
            return [dict(s) for s in cached[1]]
    cookies = _bili_request_cookies()
    headers = bili.bili_headers(f"https://www.bilibili.com/video/{bvid}")
    pv: dict[str, Any] = {}
    for _ in range(2):
        try:
            resp = requests.get(
                "https://api.bilibili.com/x/player/v2",
                params={"bvid": bvid, "cid": cid},
                headers=headers,
                cookies=cookies,
                timeout=12,
            )
            if resp.status_code == 412:
                time.sleep(0.6)
                continue
            pv = resp.json()
            break
        except Exception:
            time.sleep(0.4)
    subs = (((pv.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
    if not isinstance(subs, list):
        subs = []

    def _subtitle_rank(item: dict[str, Any]) -> tuple[int, int]:
        lan = str(item.get("lan") or "").lower()
        if lan in ("ai-zh", "zh-cn", "zh-hans", "zh"):
            return (0, 0)
        if "zh" in lan:
            return (1, 0)
        if lan.startswith("ai-"):
            return (2, 0)
        return (3, 0)

    ordered = sorted([x for x in subs if isinstance(x, dict)], key=_subtitle_rank)
    for item in ordered:
        surl = str(item.get("subtitle_url") or item.get("subtitle_url_v2") or "").strip()
        if not surl:
            continue
        if surl.startswith("//"):
            surl = "https:" + surl
        try:
            resp = _safe_get(surl, headers=headers, cookies=cookies, timeout=20)
            data = resp.json()
            body = data.get("body") or []
            segs: list[dict[str, Any]] = []
            for row in body:
                if not isinstance(row, dict):
                    continue
                text = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
                if not text:
                    continue
                start = float(row.get("from") or 0)
                end = float(row.get("to") or start + 1)
                if segs and text == segs[-1]["text"]:
                    segs[-1]["end"] = max(segs[-1]["end"], end)
                else:
                    segs.append({"start": round(start, 2), "end": round(end, 2), "text": text})
            if segs:
                with _BILI_SUB_LOCK:
                    _BILI_SUB_CACHE[cache_key] = (time.time(), [dict(s) for s in segs])
                    if len(_BILI_SUB_CACHE) > 200:
                        for k in sorted(_BILI_SUB_CACHE, key=lambda x: _BILI_SUB_CACHE[x][0])[:50]:
                            _BILI_SUB_CACHE.pop(k, None)
                return segs
        except Exception:
            continue
    return []


def _bilibili_preflight(url: str) -> dict[str, Any]:
    info = _bilibili_video_info(url)
    subs = _bilibili_public_subtitles(info) if info.get("cid") else []
    has_sub = bool(subs)
    duration = float(info.get("duration") or 0)
    title = info["title"]
    return {
        "ok": True,
        "kind": "link",
        "platform": "B站",
        "extractor": "BiliBili",
        "url": info["url"],
        "title": title,
        "shortTitle": title[:40] + ("…" if len(title) > 40 else ""),
        "author": info["author"],
        "bvid": info["bvid"],
        "aid": info["aid"],
        "cid": info["cid"],
        "page": info["page"],
        "parts": info["parts"],
        "publishDate": info["publishDate"],
        "views": info["views"],
        "likes": info["likes"],
        "coins": info["coins"],
        "favs": info["favs"],
        "durationSec": round(duration, 1),
        "durationText": content.fmt_duration_text(duration) if duration else "",
        "hasSubtitle": has_sub,
        "subtitleLangs": ["B站字幕"] if has_sub else [],
        "subtitleSource": "B站字幕（公开 / AI）" if has_sub else "语音转写（faster-whisper）",
        "recommendation": "检测到平台或登录态字幕，将优先使用字幕并保留时间戳" if has_sub else "未检测到可用字幕，将下载音频后使用 faster-whisper 转写",
        "risk": "low",
    }


DOUYIN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
)
DOUYIN_HEADERS = {
    "User-Agent": DOUYIN_MOBILE_UA,
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def _is_douyin(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "douyin.com" or host.endswith(".douyin.com") or host == "iesdouyin.com" or host.endswith(".iesdouyin.com")


def _douyin_parse_video_id(url: str) -> str:
    """Extract aweme_id from a long Douyin URL and reject unsupported kinds early."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host.startswith("live.") or path.startswith("/live"):
        raise ValueError("抖音直播链接暂不支持；请等直播结束后上传录屏，或提供已发布的视频链接")
    if "/note/" in path:
        raise ValueError("抖音图文 / 图集作品暂不支持链接解析；请复制正文或上传本地音视频")
    m = re.search(r"/(?:share/)?video/(\d{10,})", path)
    if m:
        return m.group(1)
    qs = parse_qs(parsed.query or "")
    for key in ("modal_id", "aweme_id"):
        for val in qs.get(key) or []:
            val = str(val).strip()
            if val.isdigit() and len(val) >= 10:
                return val
    return ""


def _douyin_video_id(url: str) -> str:
    aweme_id = _douyin_parse_video_id(url)
    if aweme_id:
        return aweme_id
    host = (urlparse(url).hostname or "").lower()
    if host == "v.douyin.com" or host.endswith(".douyin.com"):
        # Short share links (v.douyin.com/xxxx/) need one redirect resolution.
        try:
            resp = _safe_get(url, headers=DOUYIN_HEADERS, timeout=(8, 15), stream=True)
            final_url = resp.url
            status = resp.status_code
            resp.close()
        except Exception as exc:
            raise RuntimeError(f"抖音短链展开失败：{str(exc)[:120]}") from exc
        final_host = (urlparse(final_url).hostname or "").lower()
        if final_host != "douyin.com" and not final_host.endswith(".douyin.com") and not final_host.endswith(".iesdouyin.com"):
            raise RuntimeError("抖音短链跳转到了非抖音域名，已停止解析")
        if status >= 400:
            raise RuntimeError(f"抖音短链访问失败（HTTP {status}）")
        aweme_id = _douyin_parse_video_id(final_url)
        if aweme_id:
            return aweme_id
    raise ValueError(
        "未能从抖音链接中识别视频 ID；请重新复制完整分享链接（如 https://v.douyin.com/... 或 https://www.douyin.com/video/...），"
        "也可改用「上传本地音视频」继续"
    )


def _extract_router_data(html: str) -> dict[str, Any] | None:
    marker = "window._ROUTER_DATA"
    idx = html.find(marker)
    if idx < 0:
        return None
    brace = html.find("{", idx + len(marker))
    if brace < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html[brace:])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _find_nested(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for val in obj.values():
            found = _find_nested(val, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = _find_nested(val, key)
            if found is not None:
                return found
    return None


def _douyin_resolve_info(url: str) -> dict[str, Any]:
    """Resolve public Douyin metadata through the mobile share page (no login required)."""
    aweme_id = _douyin_video_id(url)
    share_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    try:
        resp = _safe_get(share_url, headers=DOUYIN_HEADERS, timeout=(8, 25))
    except Exception as exc:
        raise RuntimeError(f"抖音分享页访问失败：{str(exc)[:120]}") from exc
    if resp.status_code >= 400:
        raise RuntimeError(f"抖音分享页访问失败（HTTP {resp.status_code}）")
    html = resp.text or ""
    data = _extract_router_data(html)
    if not data:
        raise RuntimeError("抖音分享页未返回可解析数据（可能触发验证或被风控）")
    res = _find_nested(data, "videoInfoRes")
    if not isinstance(res, dict):
        raise RuntimeError("抖音分享页数据结构异常，未找到视频信息")
    items = [x for x in (res.get("item_list") or []) if isinstance(x, dict)]
    if not items:
        filter_detail = res.get("filter_detail") if isinstance(res.get("filter_detail"), dict) else {}
        reason = str(filter_detail.get("filter_reason") or filter_detail.get("notice") or "").strip()
        if reason:
            raise ValueError(f"抖音作品暂不可解析：{reason}。可改用「上传本地音视频」继续")
        raise RuntimeError("抖音分享页未返回视频信息（作品可能已删除、仅自己可见，或为图文 / 直播）")
    item = items[0]
    video = item.get("video") if isinstance(item.get("video"), dict) else {}
    play = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
    play_urls = [str(u) for u in (play.get("url_list") or []) if str(u).strip()]
    uri = str(play.get("uri") or "").strip()
    if not uri and play_urls:
        uri = (parse_qs(urlparse(play_urls[0]).query or {}).get("video_id") or [""])[0]
    if not uri and not play_urls:
        if item.get("images"):
            raise ValueError("抖音图文 / 图集作品暂不支持链接解析；请复制正文或上传本地音视频")
        raise ValueError("抖音作品未返回可下载的视频流（可能为图文、直播或受限作品），可改用「上传本地音视频」继续")

    raw_duration = video.get("duration") or item.get("duration") or 0
    try:
        duration = float(raw_duration)
    except Exception:
        duration = 0.0
    if duration > 10000:  # Douyin reports milliseconds
        duration = duration / 1000.0

    author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
    title = re.sub(r"\s+", " ", str(item.get("desc") or item.get("preview_title") or "")).strip()
    if not title:
        title = f"抖音视频 {aweme_id}"
    cover = ""
    for key in ("cover", "origin_cover", "dynamic_cover"):
        obj = video.get(key)
        if isinstance(obj, dict):
            urls = [str(u) for u in (obj.get("url_list") or []) if str(u).strip()]
            if urls:
                cover = urls[0]
                break
    return {
        "awemeId": aweme_id,
        "url": f"https://www.douyin.com/video/{aweme_id}",
        "shareUrl": share_url,
        "title": title,
        "author": str(author_obj.get("nickname") or author_obj.get("unique_id") or "").strip(),
        "durationSec": round(duration, 1),
        "playUri": uri,
        "playUrls": play_urls,
        "cover": cover,
    }


def _douyin_preflight(url: str) -> dict[str, Any]:
    info = _douyin_resolve_info(url)
    duration = float(info.get("durationSec") or 0)
    if duration > MAX_MEDIA_SECONDS:
        raise ValueError(
            f"抖音视频时长 {content.fmt_duration_text(duration)} 超过 3 小时上限，请裁剪或分段后上传"
        )
    title = str(info.get("title") or "抖音视频")
    return {
        "ok": True,
        "kind": "link",
        "platform": "抖音",
        "extractor": "DouyinShare",
        "url": info["url"],
        "title": title,
        "shortTitle": title[:40] + ("…" if len(title) > 40 else ""),
        "author": info.get("author") or "",
        "awemeId": info["awemeId"],
        "cover": info.get("cover") or "",
        "durationSec": round(duration, 1),
        "durationText": content.fmt_duration_text(duration) if duration else "",
        "hasSubtitle": False,
        "subtitleLangs": [],
        "subtitleSource": "语音转写（faster-whisper）",
        "recommendation": "抖音视频无公开字幕，将下载 480p 视频流并提取音频，使用 faster-whisper 转写（长视频可能需要数分钟）",
        "risk": "low",
    }


def _douyin_download_candidates(info: dict[str, Any]) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    uri = str(info.get("playUri") or "").strip()
    if uri:
        q = quote(uri, safe="")
        candidates.append(("480p", f"https://aweme.snssdk.com/aweme/v1/play/?video_id={q}&ratio=480p&line=0"))
        candidates.append(("720p", f"https://aweme.snssdk.com/aweme/v1/play/?video_id={q}&ratio=720p&line=0"))
    for idx, u in enumerate(info.get("playUrls") or []):
        label = "分享页直链" if idx == 0 else f"分享页直链{idx + 1}"
        candidates.append((label, str(u)))
    # Deduplicate while preserving priority.
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for label, u in candidates:
        if u and u not in seen:
            seen.add(u)
            out.append((label, u))
    return out


def _download_douyin_media(
    url: str,
    work_dir: Path,
    log_fn: Callable[[str], None] | None = None,
    max_bytes: int = MAX_UPLOAD_BYTES,
    check_cancel: Callable[[], None] | None = None,
) -> Path:
    info = _douyin_resolve_info(url)
    if float(info.get("durationSec") or 0) > MAX_MEDIA_SECONDS:
        raise RuntimeError(
            f"抖音视频时长 {content.fmt_duration_text(float(info.get('durationSec') or 0))} 超过 3 小时上限，请裁剪或分段后上传"
        )
    candidates = _douyin_download_candidates(info)
    if not candidates:
        raise RuntimeError("抖音作品未返回可下载的视频流；可改用「上传本地音视频」继续")
    work_dir.mkdir(parents=True, exist_ok=True)
    media = work_dir / "media.mp4"
    if log_fn:
        log_fn("正在下载抖音视频流（优先 480p，仅用于提取音频转写）…")
    headers = {
        "User-Agent": DOUYIN_MOBILE_UA,
        "Referer": "https://www.iesdouyin.com/",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    last_error = ""
    for label, media_url in candidates:
        part = work_dir / "media.mp4.part"
        part.unlink(missing_ok=True)
        try:
            with _safe_get(media_url, headers=headers, stream=True, timeout=(15, 120)) as resp:
                if resp.status_code not in (200, 206):
                    last_error = f"{label} 视频流返回 HTTP {resp.status_code}"
                    continue
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if ctype.startswith("text/") or "json" in ctype:
                    last_error = f"{label} 返回的不是视频流（{ctype[:40]}）"
                    continue
                content_length = 0
                try:
                    content_length = int(resp.headers.get("Content-Length") or 0)
                except Exception:
                    content_length = 0
                if content_length and content_length > max_bytes:
                    last_error = f"{label} 文件约 {content_length / 1024 / 1024:.0f}MB，超过 {max_bytes / 1024 / 1024:.0f}MB 上限"
                    continue
                total = 0
                chunks = 0
                with part.open("wb") as fw:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if not chunk:
                            continue
                        chunks += 1
                        if check_cancel and chunks % 8 == 0:
                            check_cancel()
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError(f"抖音视频文件超过 {max_bytes / 1024 / 1024:.0f}MB 上限，请上传更小的本地文件或分段处理")
                        fw.write(chunk)
                if total <= 0:
                    last_error = f"{label} 下载结果为空"
                    part.unlink(missing_ok=True)
                    continue
                part.replace(media)
                if log_fn:
                    log_fn(f"抖音视频流已下载（{label}）：{media.name} · {total / 1024 / 1024:.1f} MB")
                return media
        except Exception as exc:
            part.unlink(missing_ok=True)
            if "取消" in str(exc):
                raise
            if "超过" in str(exc) and "上限" in str(exc):
                last_error = str(exc)
                continue
            last_error = f"{label} 下载失败：{str(exc)[:120]}"
            continue
    raise RuntimeError(
        (last_error or "抖音视频流下载失败") + "；可改用「上传本地音视频」继续"
    )


def preflight_video(url: str) -> dict[str, Any]:
    content.validate_public_url(url)
    platform = detect_platform(url)
    if platform == "B站":
        return _bilibili_preflight(url)
    if platform == "抖音":
        try:
            return _douyin_preflight(url)
        except ValueError:
            raise
        except Exception as ded_exc:
            # Fallback to yt-dlp (may work if a future yt-dlp extractor avoids cookies).
            try:
                return _ytdlp_preflight(url, platform)
            except Exception:
                raise ValueError(
                    f"抖音链接解析失败：{str(ded_exc)[:180]}。请确认作品为公开视频且链接完整，"
                    "也可改用「上传本地音视频」继续"
                ) from ded_exc
    return _ytdlp_preflight(url, platform)


def _ytdlp_preflight(url: str, platform: str) -> dict[str, Any]:
    yt_dlp = _yt_dlp()
    opts = _base_opts()
    opts.update({"skip_download": True, "extract_flat": False})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception as exc:
        msg = str(exc)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
        msg = re.sub(r"ERROR:\s*", "", msg).strip()
        raise ValueError(f"{platform} 链接解析失败：{msg[:220]}。可改用「上传本地音视频」继续") from exc

    subs = info.get("subtitles") or {}
    autos = info.get("automatic_captions") or {}
    subtitle_langs = sorted(set(list(subs.keys()) + list(autos.keys())))
    has_sub = any(
        str(k).lower().startswith(("zh", "ai-zh", "en")) or str(k).lower() in ("chinese", "zh")
        for k in subtitle_langs
    )
    title = str(info.get("title") or "").strip() or f"{platform} 视频"
    author = str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
    duration = float(info.get("duration") or 0)
    return {
        "ok": True,
        "kind": "link",
        "platform": platform,
        "extractor": info.get("extractor_key") or info.get("extractor") or "",
        "url": info.get("webpage_url") or url,
        "title": title,
        "shortTitle": title[:40] + ("…" if len(title) > 40 else ""),
        "author": author,
        "durationSec": round(duration, 1),
        "durationText": content.fmt_duration_text(duration) if duration else "",
        "hasSubtitle": bool(has_sub),
        "subtitleLangs": subtitle_langs[:20],
        "subtitleSource": "平台字幕" if has_sub else "语音转写（faster-whisper）",
        "recommendation": "检测到平台字幕，将优先使用字幕并保留时间戳" if has_sub else "未检测到可用字幕，将下载音频后使用 faster-whisper 转写",
        "risk": "low",
    }


def _pick_subtitle_langs(info: dict[str, Any], language: str = "中文") -> list[str]:
    avail: list[str] = []
    for k in list((info.get("subtitles") or {}).keys()) + list((info.get("automatic_captions") or {}).keys()):
        if k not in avail:
            avail.append(k)
    lower = {k.lower(): k for k in avail}
    pref = ["zh-hans", "zh-cn", "zh", "ai-zh", "zh-hant", "zh-tw", "en", "en-us", "en-gb"] if language != "英文" else ["en", "en-us", "en-gb", "zh-hans", "zh-cn", "zh", "ai-zh"]
    picked: list[str] = []
    for p in pref:
        for lk, original in lower.items():
            if lk == p or lk.startswith(p + "-") or lk.startswith(p + "_"):
                if original not in picked:
                    picked.append(original)
    for k in avail:
        if k not in picked and ("zh" in k.lower() or "chinese" in k.lower()):
            picked.append(k)
    return picked[:6] or avail[:3]


def _parse_timestamp(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except Exception:
        return 0.0


def _clean_cue_text(lines: list[str]) -> str:
    text = " ".join(x.strip() for x in lines if x.strip())
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\{\\[^}]+\}", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_vtt_or_srt(raw: str) -> list[dict[str, Any]]:
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = raw.split("\n")
    segments: list[dict[str, Any]] = []
    i = 0
    ts_re = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})")
    while i < len(lines):
        line = lines[i]
        m = ts_re.search(line)
        if not m:
            i += 1
            continue
        start = _parse_timestamp(m.group(1))
        end = _parse_timestamp(m.group(2))
        i += 1
        text_lines: list[str] = []
        while i < len(lines) and lines[i].strip() and not ts_re.search(lines[i]) and not re.match(r"^\d{1,2}:\d{2}", lines[i]):
            text_lines.append(lines[i])
            i += 1
        text = _clean_cue_text(text_lines)
        if text:
            if segments and text == segments[-1]["text"]:
                segments[-1]["end"] = max(segments[-1]["end"], round(end, 2))
            else:
                segments.append({"start": round(start, 2), "end": round(end if end > start else start + 1, 2), "text": text})
    # yt-dlp VTT sometimes repeats whole sentence per rolling cue. Merge consecutive duplicate-ish lines.
    merged: list[dict[str, Any]] = []
    for seg in segments:
        if merged:
            prev = merged[-1]
            if seg["text"] == prev["text"]:
                prev["end"] = seg["end"]
                continue
            if seg["text"].startswith(prev["text"]) and len(seg["text"]) - len(prev["text"]) <= 80:
                added = seg["text"][len(prev["text"]):].strip()
                if added:
                    prev["text"] = (prev["text"] + " " + added).strip()[:500]
                prev["end"] = seg["end"]
                continue
        merged.append(seg)
    return merged


def _download_subtitles(url: str, work_dir: Path, language: str) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    if _is_bilibili(url):
        try:
            binfo = _bilibili_video_info(url)
            segs = _bilibili_public_subtitles(binfo)
            return segs, ("bilibili_public_cc" if segs else ""), binfo
        except Exception:
            return [], "", {}
    if _is_douyin(url):
        # Douyin share pages don't expose public subtitles; go straight to media + ASR.
        return [], "", {}
    yt_dlp = _yt_dlp()
    work_dir.mkdir(parents=True, exist_ok=True)
    opts = _base_opts(work_dir)
    opts.update({
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitlesformat": "vtt/srt/best",
        "subtitleslangs": [],
    })
    # First fetch metadata to pick existing subtitle languages.
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
        langs = _pick_subtitle_langs(info, language)
        if not langs:
            return [], "", info
        opts["subtitleslangs"] = langs
        with yt_dlp.YoutubeDL(opts) as ydl2:
            ydl2.download([url])
    files = sorted([p for p in work_dir.glob("media*") if p.suffix.lower() in (".vtt", ".srt")])
    if not files:
        files = sorted([p for p in work_dir.iterdir() if p.is_file() and p.suffix.lower() in (".vtt", ".srt")])
    best_segments: list[dict[str, Any]] = []
    best_name = ""
    for f in files:
        try:
            raw = f.read_text(encoding="utf-8", errors="replace")
            segs = parse_vtt_or_srt(raw)
            if len("".join(s["text"] for s in segs)) > len("".join(s["text"] for s in best_segments)):
                best_segments = segs
                best_name = f.name
        except Exception:
            continue
    return best_segments, best_name, info


def _find_media(work_dir: Path) -> Path | None:
    files = [p for p in work_dir.glob("media.*") if p.is_file() and p.suffix.lower() not in (".vtt", ".srt", ".part", ".ytdl")]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def _download_bilibili_audio(url: str, work_dir: Path, log_fn: Callable[[str], None] | None = None, max_bytes: int = MAX_UPLOAD_BYTES, check_cancel: Callable[[], None] | None = None) -> Path:
    """Download the best audio stream of a Bilibili video via the public playurl API."""
    info = _bilibili_video_info(url)
    bvid, cid = info["bvid"], info["cid"]
    if not cid:
        raise RuntimeError("B站视频缺少 cid，无法获取音频")
    play = bili.bili_api(
        "https://api.bilibili.com/x/player/playurl",
        {"bvid": bvid, "cid": cid, "fnval": 16, "fnver": 0, "fourk": 1, "qn": 64},
    )
    if play.get("code") != 0:
        raise RuntimeError(f"获取 B站音频流失败：{play.get('message') or play.get('code')}")
    data = play.get("data") or {}
    audios = [a for a in ((data.get("dash") or {}).get("audio") or []) if isinstance(a, dict) and (a.get("baseUrl") or a.get("base_url"))]
    audios.sort(key=lambda a: int(a.get("bandwidth") or 0), reverse=True)
    audio_url = ""
    if audios:
        audio_url = str(audios[0].get("baseUrl") or audios[0].get("base_url") or "")
    elif data.get("durl"):
        audio_url = str((data["durl"][0] or {}).get("url") or "")
    if not audio_url:
        raise RuntimeError("B站接口未返回可用音频流（可能需要登录 Cookie 或视频受限）")
    if log_fn:
        log_fn(f"正在下载 B站音频（{bvid} P{info.get('page') or 1} · 时长 {content.fmt_duration_text(info.get('duration') or 0)}）…")
    work_dir.mkdir(parents=True, exist_ok=True)
    media = work_dir / "media.m4s"
    headers = {
        "User-Agent": bili.UA,
        "Referer": f"https://www.bilibili.com/video/{bvid}",
        "Origin": "https://www.bilibili.com",
    }
    total = 0
    chunks = 0
    with _safe_get(audio_url, headers=headers, stream=True, timeout=60) as resp:
        if resp.status_code >= 400:
            raise RuntimeError(f"下载 B站音频失败：HTTP {resp.status_code}")
        with media.open("wb") as fw:
            for chunk in resp.iter_content(chunk_size=1024 * 512):
                if not chunk:
                    continue
                chunks += 1
                if check_cancel and chunks % 8 == 0:
                    check_cancel()
                total += len(chunk)
                if total > max_bytes:
                    fw.close()
                    media.unlink(missing_ok=True)
                    raise RuntimeError("音频文件超过大小上限；请上传更小的本地文件或分段处理")
                fw.write(chunk)
    if total <= 0 or not media.exists():
        media.unlink(missing_ok=True)
        raise RuntimeError("B站音频下载为空，请稍后重试或改用「上传本地音视频」")
    if log_fn:
        log_fn(f"B站音频已下载：{media.name} · {total / 1024 / 1024:.1f} MB")
    return media


def fetch_bilibili_comments(url: str, limit: int = 20) -> list[dict[str, Any]]:
    """Fetch public top comments for a Bilibili video (best effort)."""
    info = _bilibili_video_info(url)
    aid = info.get("aid")
    if not aid:
        return []
    try:
        res = bili.bili_api("https://api.bilibili.com/x/v2/reply/main", {"type": 1, "oid": aid, "mode": 3, "next": 0})
    except Exception:
        return []
    if res.get("code") != 0:
        return []
    data = res.get("data") or {}
    rows: list[dict[str, Any]] = []
    for key in ("top_replies", "replies"):
        for r in (data.get(key) or []):
            if isinstance(r, dict):
                rows.append(r)
    if not rows:
        try:
            alt = bili.bili_api("https://api.bilibili.com/x/v2/reply", {"type": 1, "oid": aid, "sort": 2, "pn": 1, "ps": max(1, min(limit, 20))})
            rows = [r for r in (((alt.get("data") or {}).get("replies") or [])) if isinstance(r, dict)]
        except Exception:
            rows = []
    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        rpid = r.get("rpid")
        if rpid in seen:
            continue
        seen.add(rpid)
        content_obj = r.get("content") or {}
        msg = re.sub(r"\s+", " ", str(content_obj.get("message") or "")).strip()
        if not msg:
            continue
        member = r.get("member") or {}
        out.append({
            "author": str(member.get("uname") or "匿名用户"),
            "content": msg,
            "likes": int(r.get("like") or 0),
        })
        if len(out) >= limit:
            break
    return out


def download_audio_only(url: str, work_dir: Path, log_fn: Callable[[str], None] | None = None, max_bytes: int = MAX_UPLOAD_BYTES, check_cancel: Callable[[], None] | None = None) -> Path:
    if _is_bilibili(url):
        return _download_bilibili_audio(url, work_dir, log_fn=log_fn, max_bytes=max_bytes, check_cancel=check_cancel)
    if _is_douyin(url):
        return _download_douyin_media(url, work_dir, log_fn=log_fn, max_bytes=max_bytes, check_cancel=check_cancel)
    yt_dlp = _yt_dlp()
    work_dir.mkdir(parents=True, exist_ok=True)
    opts = _base_opts(work_dir)
    opts.update({
        "format": "bestaudio/best",
        "max_filesize": max_bytes,
        "nopart": False,
    })
    if log_fn:
        log_fn("未取得可用字幕，正在下载音频（仅保留音频，任务结束后清理）…")
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    media = _find_media(work_dir)
    if not media:
        raise RuntimeError("音频下载失败或文件超过大小上限；可改用「上传本地音视频」继续")
    if media.stat().st_size > max_bytes:
        raise RuntimeError("音频文件超过大小上限；请上传更小的本地文件或分段处理")
    if log_fn:
        log_fn(f"音频已下载：{media.name} · {media.stat().st_size / 1024 / 1024:.1f} MB")
    return media


def extract_audio_wav(media_path: Path, wav_path: Path, log_fn: Callable[[str], None] | None = None) -> float:
    duration = content.ffprobe_duration(media_path)
    if duration <= 0:
        raise RuntimeError("无法读取音视频时长，请确认文件有效")
    if duration > MAX_MEDIA_SECONDS:
        raise RuntimeError(f"音视频时长 {content.fmt_duration_text(duration)} 超过 3 小时上限，请裁剪或分段后上传")
    if log_fn:
        log_fn(f"正在提取音频：时长 {content.fmt_duration_text(duration)} · ffmpeg 转 16k 单声道 WAV…")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(media_path),
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)]
    cp = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    if cp.returncode != 0 or not wav_path.exists():
        raise RuntimeError(f"音频转码失败：{(cp.stderr or cp.stdout or '')[-240:]}")
    return duration


def build_video_evidence(segments: list[dict[str, Any]], *, max_seconds: float = 50.0, max_chars: int = 420) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    chars = 0

    def flush() -> None:
        nonlocal cur, chars
        if not cur:
            return
        idx = len(blocks) + 1
        blocks.append({
            "evidence_id": f"VID-E{idx:03d}",
            "type": "video_transcript",
            "start": cur[0]["start"],
            "end": cur[-1]["end"],
            "start_label": content.fmt_ts(cur[0]["start"]),
            "end_label": content.fmt_ts(cur[-1]["end"]),
            "text": " ".join(x["text"] for x in cur).strip(),
        })
        cur = []
        chars = 0

    for seg in segments:
        t = str(seg.get("text") or "").strip()
        if not t:
            continue
        if cur and ((seg["end"] - cur[0]["start"] > max_seconds) or (chars + len(t) > max_chars)):
            flush()
        cur.append({"start": float(seg.get("start") or 0), "end": float(seg.get("end") or seg.get("start") or 0), "text": t})
        chars += len(t)
    flush()
    return blocks


def write_video_archive(
    archive_dir: Path,
    *,
    title: str,
    platform: str,
    author: str,
    url: str,
    segments: list[dict[str, Any]],
    duration: float,
    filename: str = "",
    source_mode: str = "link",
    language: str = "中文",
    subtitle_source: str = "",
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "subtitles" / "txt").mkdir(parents=True, exist_ok=True)
    (archive_dir / "subtitles" / "srt").mkdir(parents=True, exist_ok=True)
    (archive_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    lines = [f"[{content.fmt_ts(s['start'])}] {s['text']}" for s in segments]
    txt = "\n".join(lines) + ("\n" if lines else "")
    plain = "\n".join(s["text"] for s in segments).strip()
    srt_lines: list[str] = []
    for i, s in enumerate(segments, 1):
        srt_lines += [str(i), f"{content.fmt_srt_ts(s['start'])} --> {content.fmt_srt_ts(s['end'])}", s["text"], ""]
    (archive_dir / "subtitles" / "txt" / "p01.txt").write_text(txt, encoding="utf-8")
    (archive_dir / "subtitles" / "srt" / "p01.srt").write_text("\n".join(srt_lines), encoding="utf-8")
    content._write_json(archive_dir / "transcripts" / "p01.json", {"title": title, "segments": segments})
    blocks = build_video_evidence(segments)
    comment_rows = [c for c in (comments or []) if isinstance(c, dict) and str(c.get("content") or "").strip()]
    if comment_rows:
        (archive_dir / "comments").mkdir(parents=True, exist_ok=True)
        md_lines = ["# 评论区", ""]
        for i, c in enumerate(comment_rows, 1):
            author = str(c.get("author") or "匿名用户").strip()
            body = re.sub(r"\s+", " ", str(c.get("content") or "")).strip()
            likes = int(c.get("likes") or 0)
            md_lines.append(f"- **{author}**（{likes} 赞）：{body}")
            blocks.append({
                "evidence_id": f"VID-C{i:03d}",
                "type": "video_comment",
                "author": author,
                "likes": likes,
                "text": f"评论（{author}，{likes} 赞）：{body}",
            })
        (archive_dir / "comments" / "comments.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    content_chars = len(re.sub(r"\s+", "", plain))
    created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    owner_label = f"{platform} · {author}".strip(" ·")
    meta = {
        "data": {
            "title": title,
            "owner": {"name": owner_label},
            "source_type": "video",
            "url": url,
            "platform": platform,
            "author": author,
            "duration": round(duration, 1),
            "language": language,
            "subtitle_source": subtitle_source,
            "filename": filename,
            "desc": f"{'本地音视频文件' if source_mode == 'upload' else platform + ' 公开视频 / 播客'}，时长 {content.fmt_duration_text(duration)}，内容来源：{subtitle_source or '转写'}。",
        },
        "source_type": "video",
    }
    content._write_json(archive_dir / "metadata" / "metadata.json", meta)
    source_md = (
        f"# {title}\n\n"
        f"- 来源：{'本地音视频上传' if source_mode == 'upload' else platform + ' 公开链接'}\n"
        f"- 平台：{platform or '—'}\n- 作者 / UP：{author or '—'}\n"
        f"- 链接：{url or '—'}\n- 时长：{content.fmt_duration_text(duration)}\n"
        f"- 内容来源：{subtitle_source or '语音转写'}\n- 识别 / 输出语言：{language}\n"
        f"- 生成时间：{created}\n"
    )
    (archive_dir / "source.md").write_text(source_md, encoding="utf-8")
    (archive_dir / "content.md").write_text(f"# {title}\n\n## 转写 / 字幕全文\n\n{txt}", encoding="utf-8")
    content._write_evidence(archive_dir, blocks)
    budget = content.build_budget(title, content_chars, len(blocks), duration_seconds=duration, source_type="video")
    budget["subtitle_chars_per_minute"] = round(content_chars / max(1.0, duration / 60.0), 2) if duration else None
    content._write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title,
        "blocks": len(blocks),
        "chars": content_chars,
        "budget": budget,
        "subtitle_text": txt,
        "duration_text": content.fmt_duration_text(duration),
        "owner": owner_label,
        "platform": platform,
        "subtitle_source": subtitle_source,
        "comments": len(comment_rows),
    }