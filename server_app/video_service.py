#!/usr/bin/env python3
"""Video / podcast adapter for the AI workbench (phase 2).

Pipeline: platform metadata via yt-dlp -> native subtitles if available ->
otherwise download audio only and transcribe with faster-whisper -> unified
VID-E evidence blocks -> DeepSeek note / score / longimage / ZIP.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests

import bili_service as bili
import content_service as content

ALLOWED_UPLOAD_EXTS = {
    ".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".webm", ".wma", ".amr",
    ".mp4", ".mkv", ".mov", ".m4v", ".flv", ".avi", ".ts",
}
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
MAX_MEDIA_SECONDS = 3 * 3600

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
    """Fetch public CC subtitles if the uploader provided any; AI subtitles need login."""
    cid = info.get("cid")
    bvid = info.get("bvid")
    if not cid or not bvid:
        return []
    try:
        pv = bili.bili_api("https://api.bilibili.com/x/player/v2", {"bvid": bvid, "cid": cid})
        subs = (((pv.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
    except Exception:
        return []
    for item in subs:
        if not isinstance(item, dict):
            continue
        surl = str(item.get("subtitle_url") or item.get("subtitle_url_v2") or "").strip()
        if not surl:
            continue
        if surl.startswith("//"):
            surl = "https:" + surl
        try:
            resp = requests.get(surl, headers=bili.bili_headers(f"https://www.bilibili.com/video/{bvid}"), cookies=bili.buvid_cookies(), timeout=20)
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
        "subtitleLangs": ["public-cc"] if has_sub else [],
        "subtitleSource": "平台公开字幕" if has_sub else "语音转写（faster-whisper）",
        "recommendation": "检测到公开字幕，将优先使用字幕并保留时间戳" if has_sub else "未检测到公开字幕，将下载音频后使用 faster-whisper 转写",
        "risk": "low",
    }


def preflight_video(url: str) -> dict[str, Any]:
    content.validate_public_url(url)
    platform = detect_platform(url)
    if platform == "B站":
        return _bilibili_preflight(url)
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
    with requests.get(audio_url, headers=headers, stream=True, timeout=60) as resp:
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