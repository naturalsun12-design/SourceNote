#!/usr/bin/env python3
"""Multi-source content ingestion for the AI workbench (phase 1: audio + web articles)."""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import auto_note
import llm_service
import note_options as note_opt
import url_utils

log = logging.getLogger("workbench")

ALLOWED_AUDIO_EXTS = {
    ".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".webm", ".wma", ".amr",
}
MAX_AUDIO_BYTES = 200 * 1024 * 1024
MAX_AUDIO_SECONDS = 3 * 3600
MAX_ARTICLE_BYTES = 6 * 1024 * 1024
MAX_REDIRECTS = 5
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# ---------------- formatting helpers ----------------

def fmt_duration_text(seconds: float) -> str:
    seconds = max(0, int(round(seconds or 0)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_ts(seconds: float) -> str:
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_srt_ts(seconds: float) -> str:
    ms = int(round(max(0.0, float(seconds or 0)) * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def safe_filename(name: str, default: str = "audio") -> str:
    base = Path(str(name or default)).name
    base = re.sub(r"[^\w\-\u4e00-\u9fa5.]+", "_", base).strip("._") or default
    return base[:80]


def ffprobe_duration(path: Path) -> float:
    try:
        cp = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return max(0.0, float((cp.stdout or "0").strip().splitlines()[0]))
    except Exception:
        return 0.0


# ---------------- note budget / scoring ----------------

def build_budget(title: str, content_chars: int, evidence_count: int, *, duration_seconds: float = 0, source_type: str = "") -> dict[str, Any]:
    chars = max(1, int(content_chars))
    if chars < 400:
        low = max(300, min(500, int(chars * 0.55)))
        # Short recordings/articles still need room for the fixed note sections
        # (overview / key points / action list / self-test), so keep at least 1000.
        high = max(low + 300, 1000, min(1400, int(chars * 2.2) + 200))
    else:
        low = max(450, min(1500, int(chars * 0.32)))
        # Keep a sensible floor so structured LLM notes for short-medium sources
        # are not mislabeled as too_long merely because of section overhead.
        high = max(low + 350, 1200, min(3400, int(chars * 0.62)))
    high = max(high, low + 120)
    duration_min = duration_seconds / 60.0 if duration_seconds else 0
    return {
        "title": title,
        "source_type": source_type,
        "recommended_note_chars_min": int(low),
        "recommended_note_chars_max": int(high),
        "base_note_chars_min": int(low),
        "base_note_chars_max": int(high),
        "quality_multiplier": 1.0,
        "quality_metrics": {"source": source_type},
        "subtitle_chars": int(chars),
        "content_chars": int(chars),
        "duration_seconds": round(duration_seconds or 0, 1),
        "duration_minutes": round(duration_min, 2),
        "reading_minutes_estimate": round(chars / 450.0, 1),
        "all_evidence_blocks": int(evidence_count),
        "target_compression_ratio_min": 0.1,
        "target_compression_ratio_max": 0.55,
        "granularity": "multi_source_phase1",
        "visual_dependency": {
            "risk": "none",
            "guidance": "录音或纯文本来源无画面依赖，笔记仅依据转写/正文证据整理。",
            "warnings": [],
        },
        "visual_review": {"visual_review": "off", "reason": "非视频来源不需要关键帧视觉理解"},
        "evidence_warnings": [],
        "writing_guidance": "只依据证据块整理，所有观点必须带可回溯引用。",
    }


def score_note_md(
    markdown: str, budget: dict[str, Any], *, note_path: Path | None = None,
    archive_dir: Path | None = None, options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    actual = auto_note.visible_chars(markdown)
    low = int(budget.get("recommended_note_chars_min") or 0)
    high = int(budget.get("recommended_note_chars_max") or 0)
    char_status = "too_short" if actual < low else ("too_long" if actual > high else "ok")
    opts = options or budget.get("note_options")
    if isinstance(opts, dict):
        opts = note_opt.normalize(opts, str(budget.get("source_type") or "article"))
    else:
        opts = None
    body = "\n".join(
        ln for ln in markdown.splitlines()
        if not re.match(r"^\s*\[\d{1,3}\]:", ln)
    )
    cited = {int(n) for n in re.findall(r"\[(\d{1,3})\]", body)}
    total = int(budget.get("all_evidence_blocks") or 0)
    refs = len(cited) if total else 0
    content_chars = int(budget.get("content_chars") or budget.get("subtitle_chars") or 0)
    duration_minutes = float(budget.get("duration_minutes") or 0)
    reading = float(budget.get("reading_minutes_estimate") or 0)

    # ---- quality metrics beyond length ----
    meaningful: list[str] = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        s = re.sub(r"\[(\d{1,3})\]", "", s)
        s = re.sub(r"^\s*(?:[-*]|\d+[.、)]|>\s*)\s*", "", s)
        s = re.sub(r"\*\*要点\s*\d+\*\*\s*[：:]?", "", s)
        norm = re.sub(r"\s+", "", s)
        if len(norm) >= 10:
            meaningful.append(norm)
    dup_count = max(0, len(meaningful) - len(set(meaningful)))
    duplicate_rate = round(dup_count / len(meaningful), 4) if meaningful else 0.0

    present_sections: list[str] = []
    missing_sections: list[str] = []
    section_coverage = 1.0
    if opts:
        present_sections, missing_sections = note_opt.section_presence(markdown, opts)
        expected_n = max(1, len(opts.get("sections") or []))
        section_coverage = round(len(present_sections) / expected_n, 4)

    def _section_text(sid: str) -> str:
        pat = note_opt.SECTION_MATCHERS.get(sid)
        if not pat:
            return ""
        lines = markdown.splitlines()
        collecting = False
        out: list[str] = []
        for ln in lines:
            if re.match(r"^\s*##\s+", ln):
                if collecting:
                    break
                if re.search(pat, ln, flags=re.I):
                    collecting = True
                continue
            if collecting:
                out.append(ln)
        return "\n".join(out)

    quiz_text = _section_text("quiz")
    quiz_count = len(re.findall(r"(?m)^\s*\d+[.、)]", quiz_text)) if quiz_text else 0
    actions_text = _section_text("actions")
    action_items = len(re.findall(r"(?m)^\s*(?:[-*]|\d+[.、)])\s+", actions_text)) if actions_text else 0

    must_include_hits: list[str] = []
    must_include_missing: list[str] = []
    if opts:
        body_lower = body.lower()
        for item in opts.get("must_include") or []:
            if str(item).lower() in body_lower:
                must_include_hits.append(item)
            else:
                must_include_missing.append(item)
    must_exclude_hits: list[str] = []
    if opts:
        body_lower = body.lower()
        for item in opts.get("must_exclude") or []:
            if str(item).lower() in body_lower:
                must_exclude_hits.append(item)

    issues: list[dict[str, str]] = []
    if char_status == "too_short":
        issues.append({"level": "warn", "code": "too_short", "message": f"笔记字数偏少（{actual} < {low}）"})
    elif char_status == "too_long":
        issues.append({"level": "warn", "code": "too_long", "message": f"笔记字数偏多（{actual} > {high}）"})
    if duplicate_rate > 0.12:
        issues.append({"level": "fail", "code": "duplicate_high", "message": f"重复内容偏多（重复行占比 {round(duplicate_rate*100)}%）"})
    elif duplicate_rate > 0.05:
        issues.append({"level": "warn", "code": "duplicate", "message": f"存在少量重复行（{round(duplicate_rate*100)}%）"})
    if opts and missing_sections:
        lvl = "fail" if len(missing_sections) > max(1, len(opts.get("sections") or []) // 2) else "warn"
        issues.append({"level": lvl, "code": "missing_sections", "message": "缺少所选章节：" + "、".join(missing_sections)})
    if must_include_missing:
        issues.append({"level": "fail", "code": "must_include_missing", "message": "未覆盖必含内容：" + "、".join(must_include_missing)})
    if must_exclude_hits:
        issues.append({"level": "fail", "code": "must_exclude_hit", "message": "包含要求排除的内容：" + "、".join(must_exclude_hits)})
    if opts and "quiz" in (opts.get("sections") or []) and quiz_count < 3:
        issues.append({"level": "warn", "code": "quiz_weak", "message": f"自测题数量偏少（{quiz_count} 题）"})
    if opts and "actions" in (opts.get("sections") or []) and action_items < 2:
        issues.append({"level": "warn", "code": "action_weak", "message": "可执行清单条目偏少或未列成动作"})

    has_fail = any(x["level"] == "fail" for x in issues)
    has_warn = any(x["level"] == "warn" for x in issues)
    quality_status = "fail" if has_fail else ("warn" if has_warn else "ok")
    quality_multiplier = 1.0 if quality_status == "ok" else (0.9 if quality_status == "warn" else 0.75)

    out: dict[str, Any] = {
        "actual_note_chars": actual,
        "base_note_chars_min": budget.get("base_note_chars_min"),
        "base_note_chars_max": budget.get("base_note_chars_max"),
        "recommended_note_chars_min": low,
        "recommended_note_chars_max": high,
        "status": quality_status,
        "char_status": char_status,
        "quality_status": quality_status,
        "issues": issues,
        "quality_multiplier": quality_multiplier,
        "quality_metrics": budget.get("quality_metrics"),
        "duplicate_line_ratio": duplicate_rate,
        "duplicate_lines": dup_count,
        "section_coverage": section_coverage,
        "sections_present": present_sections,
        "sections_missing": missing_sections,
        "must_include_hits": must_include_hits,
        "must_include_missing": must_include_missing,
        "must_exclude_hits": must_exclude_hits,
        "quiz_count": quiz_count,
        "action_items_count": action_items,
        "note_options": opts or {},
        "note_options_summary": note_opt.option_summary(opts) if opts else "",
        "actual_compression_ratio": round(actual / content_chars, 4) if content_chars else None,
        "target_compression_ratio_min": budget.get("target_compression_ratio_min"),
        "target_compression_ratio_max": budget.get("target_compression_ratio_max"),
        "note_chars_per_minute": round(actual / duration_minutes, 3) if duration_minutes else None,
        "note_chars_per_reading_minute": round(actual / reading, 3) if reading else None,
        "subtitle_chars_per_minute": budget.get("subtitle_chars_per_minute"),
        "visual_dependency": budget.get("visual_dependency"),
        "visual_review": budget.get("visual_review"),
        "evidence_warnings": budget.get("evidence_warnings") or [],
        "evidence_refs_in_note": refs,
        "all_evidence_blocks": total,
        "evidence_reference_ratio": round(refs / total, 4) if total else None,
        "granularity": budget.get("granularity"),
        "writing_guidance": budget.get("writing_guidance"),
        "archive_dir": str(archive_dir) if archive_dir else "",
        "note_path": str(note_path) if note_path else "",
    }
    return out


# ---------------- archive writers ----------------

def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_evidence(archive_dir: Path, records: list[dict[str, Any]]) -> None:
    p = archive_dir / "indexes" / "证据索引.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------- audio transcription ----------------

_WHISPER_CACHE: dict[str, Any] = {}
_WHISPER_CACHE_LOCK = threading.Lock()
_WHISPER_STATE: dict[str, Any] = {
    "loaded": False,
    "model": "",
    "cpu_threads": 0,
    "load_sec": 0.0,
    "loaded_at": "",
}


def _whisper_cpu_threads() -> int:
    try:
        configured = int(os.environ.get("WHISPER_CPU_THREADS", "0") or 0)
    except ValueError:
        configured = 0
    if configured > 0:
        return configured
    return max(1, min(4, os.cpu_count() or 4))


def _get_whisper_model():
    """Lazy singleton cache so repeated tasks don't reload the ~500MB model."""
    from faster_whisper import WhisperModel

    model_name = os.environ.get("WHISPER_MODEL", "small")
    device = os.environ.get("WHISPER_DEVICE", "cpu")
    compute_type = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")
    cpu_threads = _whisper_cpu_threads()
    download_root = os.environ.get("WHISPER_CACHE_DIR", os.path.expanduser("~/.cache/faster-whisper"))
    key = f"{model_name}:{device}:{compute_type}:{download_root}:{cpu_threads}"
    model = _WHISPER_CACHE.get(key)
    if model is None:
        with _WHISPER_CACHE_LOCK:
            model = _WHISPER_CACHE.get(key)
            if model is None:
                started = time.time()
                model = WhisperModel(
                    model_name,
                    device=device,
                    compute_type=compute_type,
                    download_root=download_root,
                    cpu_threads=cpu_threads,
                    num_workers=1,
                )
                _WHISPER_CACHE[key] = model
                _WHISPER_STATE.update({
                    "loaded": True,
                    "model": model_name,
                    "cpu_threads": cpu_threads,
                    "load_sec": round(time.time() - started, 2),
                    "loaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
    return model, model_name


def clear_whisper_cache() -> None:
    with _WHISPER_CACHE_LOCK:
        _WHISPER_CACHE.clear()
        _WHISPER_STATE.update({"loaded": False})


def whisper_status() -> dict[str, Any]:
    model_name = os.environ.get("WHISPER_MODEL", "small")
    out = {
        "loaded": bool(_WHISPER_STATE.get("loaded")),
        "model": str(_WHISPER_STATE.get("model") or model_name),
        "cpu_threads": int(_WHISPER_STATE.get("cpu_threads") or _whisper_cpu_threads()),
        "load_sec": float(_WHISPER_STATE.get("load_sec") or 0),
        "loaded_at": str(_WHISPER_STATE.get("loaded_at") or ""),
        "preload_enabled": os.environ.get("WHISPER_PRELOAD", "1").strip().lower() not in ("0", "false", "no", "off"),
    }
    return out


def preload_whisper_model() -> bool:
    """Load the model once so the first video task does not pay the cold-start cost."""
    try:
        _get_whisper_model()
        return True
    except Exception as exc:
        log.warning("whisper preload failed: %s", exc)
        return False


def _wav_duration_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wf:
            rate = wf.getframerate() or 1
            return round(wf.getnframes() / float(rate), 2)
    except Exception:
        return 0.0


def transcribe_wav(
    wav_path: Path,
    language: str = "zh",
    log_fn: Callable[[str], None] | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Transcribe a 16k mono WAV with faster-whisper small (CPU int8)."""
    if log_fn:
        log_fn("正在加载 faster-whisper small 模型（CPU int8）…")
    load_started = time.time()
    model, model_name = _get_whisper_model()
    load_sec = time.time() - load_started
    if log_fn:
        log_fn(f"语音转写模型已就绪（{model_name}，{_whisper_cpu_threads()} 线程，进程内缓存复用）")
    if check_cancel:
        check_cancel()
    lang = (language or "zh").strip()
    lang_map = {
        "中文": "zh", "汉语": "zh", "普通话": "zh", "zh": "zh", "zh-cn": "zh", "zh-hans": "zh",
        "英文": "en", "英语": "en", "en": "en", "en-us": "en", "en-gb": "en",
    }
    kwargs: dict[str, Any] = {"beam_size": 1, "vad_filter": True, "condition_on_previous_text": False}
    if lang and lang not in ("auto", "自动"):
        kwargs["language"] = lang_map.get(lang.lower(), lang_map.get(lang, lang))
        if kwargs["language"] == "zh":
            kwargs["initial_prompt"] = "以下是普通话录音内容，请使用简体中文并加上标点符号。"
    asr_started = time.time()
    segments_iter, info = model.transcribe(str(wav_path), **kwargs)
    segments: list[dict[str, Any]] = []
    for seg in segments_iter:
        if check_cancel:
            check_cancel()
        text = re.sub(r"\s+", " ", str(seg.text or "")).strip()
        if not text:
            continue
        segments.append({"start": round(float(seg.start or 0), 2), "end": round(float(seg.end or 0), 2), "text": text})
        if log_fn and len(segments) % 12 == 0:
            log_fn(f"语音转写进行中：已识别 {len(segments)} 段，进度至 {fmt_ts(seg.end)}")
    elapsed_sec = round(time.time() - asr_started, 2)
    audio_sec = _wav_duration_seconds(Path(wav_path))
    realtime_factor = round(audio_sec / elapsed_sec, 2) if elapsed_sec > 0 and audio_sec > 0 else 0.0
    if log_fn:
        log_fn(f"语音转写完成：用时 {elapsed_sec} 秒 · 音频 {fmt_ts(audio_sec)} · 实时倍率 {realtime_factor}x · 模型加载 {round(load_sec, 2)} 秒")
    meta = {
        "language": getattr(info, "language", lang),
        "language_probability": round(float(getattr(info, "language_probability", 0) or 0), 3),
        "model": model_name,
        "cpu_threads": _whisper_cpu_threads(),
        "elapsed_sec": elapsed_sec,
        "audio_sec": audio_sec,
        "realtime_factor": realtime_factor,
        "model_load_sec": round(load_sec, 2),
    }
    return segments, meta


def write_transcript_files(work_dir: Path, archive_dir: Path, segments: list[dict[str, Any]], title: str) -> dict[str, str]:
    work_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "subtitles" / "txt").mkdir(parents=True, exist_ok=True)
    (archive_dir / "subtitles" / "srt").mkdir(parents=True, exist_ok=True)
    (archive_dir / "transcripts").mkdir(parents=True, exist_ok=True)

    lines = [f"[{fmt_ts(s['start'])}] {s['text']}" for s in segments]
    txt = "\n".join(lines) + ("\n" if lines else "")
    plain = "\n".join(s["text"] for s in segments) + ("\n" if segments else "")

    srt_lines: list[str] = []
    for i, s in enumerate(segments, 1):
        srt_lines += [str(i), f"{fmt_srt_ts(s['start'])} --> {fmt_srt_ts(s['end'])}", s["text"], ""]
    srt = "\n".join(srt_lines)

    (archive_dir / "subtitles" / "txt" / "p01.txt").write_text(txt, encoding="utf-8")
    (archive_dir / "subtitles" / "srt" / "p01.srt").write_text(srt, encoding="utf-8")
    _write_json(archive_dir / "transcripts" / "p01.json", {"title": title, "segments": segments})
    (work_dir / "transcript.txt").write_text(txt, encoding="utf-8")
    (work_dir / "transcript_plain.txt").write_text(plain, encoding="utf-8")
    return {"txt": txt, "plain": plain, "srt": srt}


def build_audio_evidence(segments: list[dict[str, Any]], max_seconds: float = 50.0, max_chars: int = 420) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    chars = 0

    def flush() -> None:
        nonlocal cur, chars
        if not cur:
            return
        idx = len(blocks) + 1
        start = cur[0]["start"]
        end = cur[-1]["end"]
        text = " ".join(x["text"] for x in cur).strip()
        blocks.append({
            "evidence_id": f"AU-E{idx:03d}",
            "type": "audio_transcript",
            "start": start,
            "end": end,
            "start_label": fmt_ts(start),
            "end_label": fmt_ts(end),
            "text": text,
        })
        cur = []
        chars = 0

    for seg in segments:
        t = seg["text"].strip()
        if not t:
            continue
        if cur and (
            (seg["end"] - cur[0]["start"] > max_seconds)
            or (chars + len(t) > max_chars)
        ):
            flush()
        cur.append(seg)
        chars += len(t)
    flush()
    return blocks


def write_audio_archive(
    archive_dir: Path,
    *,
    title: str,
    filename: str,
    segments: list[dict[str, Any]],
    language: str,
    model_name: str,
    duration: float,
) -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    txt = "\n".join(f"[{fmt_ts(s['start'])}] {s['text']}" for s in segments) + ("\n" if segments else "")
    plain = "\n".join(s["text"] for s in segments).strip()
    blocks = build_audio_evidence(segments)
    content_chars = len(re.sub(r"\s+", "", plain))
    created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    meta = {
        "data": {
            "title": title,
            "owner": {"name": "本地录音"},
            "source_type": "audio",
            "filename": filename,
            "duration": round(duration, 1),
            "language": language,
            "desc": f"本地录音文件 {filename}，时长 {fmt_duration_text(duration)}，经 faster-whisper {model_name} 转写。",
        },
        "source_type": "audio",
    }
    _write_json(archive_dir / "metadata" / "metadata.json", meta)
    source_md = (
        f"# {title}\n\n"
        f"- 来源：本地录音文件\n- 文件名：{filename}\n- 时长：{fmt_duration_text(duration)}\n"
        f"- 识别语言：{language}\n- 转写模型：faster-whisper {model_name}（CPU int8）\n- 生成时间：{created}\n"
    )
    (archive_dir / "source.md").write_text(source_md, encoding="utf-8")
    (archive_dir / "content.md").write_text(f"# {title}\n\n## 录音转写全文\n\n{txt}", encoding="utf-8")
    _write_evidence(archive_dir, blocks)
    budget = build_budget(title, content_chars, len(blocks), duration_seconds=duration, source_type="audio")
    budget["subtitle_chars_per_minute"] = round(content_chars / max(1.0, duration / 60.0), 2) if duration else None
    _write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title,
        "blocks": len(blocks),
        "chars": content_chars,
        "budget": budget,
        "subtitle_text": txt,
        "duration_text": fmt_duration_text(duration),
        "owner": "本地录音",
    }


# ---------------- web / WeChat article extraction ----------------

def _ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (
        addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
        or addr.is_multicast or addr.is_unspecified
    )


def validate_public_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise ValueError("请填写文章链接")
    if not re.match(r"^https?://", raw, flags=re.I):
        extracted = url_utils.extract_first_url(raw)
        if extracted:
            raw = extracted
        else:
            raise ValueError("仅支持 http:// 或 https:// 开头的公网链接")
    p = urlparse(raw)
    host = (p.hostname or "").strip().lower()
    if not host:
        raise ValueError("链接缺少域名")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("不允许访问内网或本机地址")
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败：{host}") from exc
    ips = {info[4][0] for info in infos if info and info[4]}
    if not ips:
        raise ValueError("域名解析结果为空")
    for ip in ips:
        if not _ip_is_public(ip):
            raise ValueError("不允许访问内网、回环或保留地址")
    return raw


def _decode_html(raw: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w\-]+)", content_type or "", flags=re.I)
    candidates = []
    if m:
        candidates.append(m.group(1))
    head = raw[:4096].decode("ascii", errors="ignore")
    m2 = re.search(r'<meta[^>]+charset=["\']?([\w\-]+)', head, flags=re.I)
    if m2:
        candidates.append(m2.group(1))
    candidates += ["utf-8", "gb18030", "big5"]
    # Prefer explicit utf-8 before gb18030 if no declaration.
    seen: set[str] = set()
    for enc in candidates:
        enc_l = enc.lower()
        if enc_l in seen:
            continue
        seen.add(enc_l)
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_public_html(url: str) -> tuple[str, str]:
    """Fetch a public HTML page with manual redirect validation and size limits."""
    current = validate_public_url(url)
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    for _ in range(MAX_REDIRECTS + 1):
        try:
            resp = requests.get(current, headers=headers, timeout=(8, 25), allow_redirects=False, stream=True)
        except requests.RequestException as exc:
            raise ValueError(f"抓取页面失败：{exc}") from exc
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                if not loc:
                    raise ValueError("页面重定向缺少目标地址")
                current = validate_public_url(urljoin(current, loc))
                continue
            if resp.status_code >= 400:
                raise ValueError(f"页面返回 HTTP {resp.status_code}，可能已被删除、限制访问或需要登录")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not any(x in ctype for x in ("text/html", "application/xhtml", "text/plain")):
                raise ValueError(f"链接不是网页正文（Content-Type: {ctype[:60]}）")
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ARTICLE_BYTES:
                    raise ValueError("页面体积超过 6MB 上限，无法安全提取")
                chunks.append(chunk)
            raw = b"".join(chunks)
            html = _decode_html(raw, ctype)
            return current, html
        finally:
            resp.close()
    raise ValueError("页面重定向次数过多")


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\xa0", " ")).strip()


BOILERPLATE_RE = re.compile(
    r"^(登录|注册|首页|返回首页|更多|查看更多|查看原文|阅读原文|打开APP|打开App|下载APP|下载App|"
    r"微信扫一扫|分享|分享到|点赞|在看|收藏|关注|关注我们|上一篇|下一篇|版权声明|免责声明|"
    r"关于我们|联系我们|广告合作|意见反馈|举报|扫码|长按识别|点击上方|点击下方)"
)


def _choose_container(soup: BeautifulSoup, url: str):
    host = (urlparse(url).hostname or "").lower()
    if "mp.weixin.qq.com" in host:
        node = soup.select_one("#js_content")
        if node and len(_norm_text(node.get_text(" "))) >= 30:
            return node
    selectors = [
        "article", "main", '[role="main"]', ".rich_media_content",
        ".article-content", ".post-content", ".entry-content", ".article_content",
        ".content-body", "#article-content", "#content", ".content",
    ]
    cands = []
    for sel in selectors:
        try:
            cands.extend(soup.select(sel))
        except Exception:
            continue
    if not cands and soup.body:
        cands = [soup.body]
    if not cands:
        cands = [soup]
    def score(el):
        ps = el.find_all(["p", "li"])
        ptext = sum(len(_norm_text(x.get_text(" "))) for x in ps)
        alltext = len(_norm_text(el.get_text(" ")))
        return ptext * 3 + alltext * 0.2
    return max(cands, key=score)


def extract_article_from_html(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    host = (urlparse(url).hostname or "").lower()
    is_wx = "mp.weixin.qq.com" in host

    def meta_content(*names: str) -> str:
        for name in names:
            tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
            if tag and tag.get("content"):
                val = _norm_text(tag.get("content"))
                if val:
                    return val
        return ""

    title = ""
    for sel in ("#activity-name", "h1.rich_media_title", "h1", "article h1", "main h1"):
        node = soup.select_one(sel)
        if node and _norm_text(node.get_text(" ")):
            title = _norm_text(node.get_text(" "))
            break
    if not title:
        title = meta_content("og:title", "twitter:title")
    if not title and soup.title:
        title = _norm_text(soup.title.get_text(" "))
        title = re.sub(r"\s*[-_|–—]\s*[^-_|–—]{1,30}$", "", title).strip()
    title = title or "网页文章"

    author = ""
    if is_wx:
        for sel in ("#js_name", ".rich_media_meta_nickname"):
            node = soup.select_one(sel)
            if node and _norm_text(node.get_text(" ")):
                author = _norm_text(node.get_text(" "))
                break
    if not author:
        author = meta_content("author", "article:author", "og:article:author")
    if author.startswith("http"):
        author = ""

    publish_date = meta_content("article:published_time", "og:release_date", "publishdate", "pubdate")
    if is_wx:
        node = soup.select_one("#publish_time")
        if node and _norm_text(node.get_text(" ")):
            publish_date = _norm_text(node.get_text(" "))
    publish_date = publish_date[:32]

    description = meta_content("og:description", "description", "twitter:description")
    site = meta_content("og:site_name")
    if not site:
        if is_wx:
            site = "微信公众号"
        else:
            site = host or "网页文章"

    container = _choose_container(soup, url)
    for bad in container.select(
        "script,style,noscript,iframe,svg,canvas,form,button,input,select,textarea,"
        "nav,footer,aside,header,.comment,.comments,.share,.social,.sidebar,.advert,.ads,"
        ".recommend,.related,.toolbar,.rich_media_tool,.qr_code,.reward,.original_area_primary"
    ):
        bad.decompose()

    blocks: list[dict[str, str]] = []
    seen_texts: set[str] = set()
    for node in container.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre"]):
        if node.name == "li" and node.find(["li"]):
            continue
        if node.find_parent(["nav", "footer", "aside", "form", "blockquote"]):
            continue
        if node.name in ("p", "li") and node.find(["p", "li"]):
            continue
        raw = node.get_text("\n" if node.name == "pre" else " ", strip=True)
        text = re.sub(r"[ \t]+", " ", str(raw or "").replace("\xa0", " ")).strip()
        text = re.sub(r"\n{2,}", "\n", text)
        if not text:
            continue
        key = re.sub(r"\s+", "", text)
        if key in seen_texts:
            continue
        if node.name in ("h1", "h2", "h3", "h4"):
            if len(text) > 90:
                continue
            if len(text) < 2:
                continue
            blocks.append({"type": "heading", "text": text})
            seen_texts.add(key)
            continue
        if node.name == "li":
            if len(text) < 4:
                continue
            blocks.append({"type": "list", "text": text})
            seen_texts.add(key)
            continue
        if node.name == "blockquote":
            if len(text) < 6:
                continue
            blocks.append({"type": "quote", "text": text})
            seen_texts.add(key)
            continue
        if node.name == "pre":
            if len(text) < 4:
                continue
            blocks.append({"type": "pre", "text": text[:4000]})
            seen_texts.add(key)
            continue
        # paragraph
        if len(text) < 6:
            continue
        if len(text) < 25 and BOILERPLATE_RE.search(text):
            continue
        blocks.append({"type": "paragraph", "text": text})
        seen_texts.add(key)

    # Drop blocks that are only boilerplate long lines
    blocks = [
        b for b in blocks
        if not (len(b["text"]) < 30 and BOILERPLATE_RE.search(b["text"]))
    ]

    # Build markdown and plain content
    md_lines: list[str] = [f"# {title}", ""]
    plain_lines: list[str] = []
    for b in blocks:
        t = b["text"]
        tp = b["type"]
        if tp == "heading":
            md_lines += [f"## {t}", ""]
            plain_lines.append(t)
        elif tp == "list":
            md_lines.append(f"- {t}")
            plain_lines.append(t)
        elif tp == "quote":
            md_lines.append(f"> {t}")
            plain_lines.append(t)
        elif tp == "pre":
            md_lines += ["```", t, "```", ""]
            plain_lines.append(t)
        else:
            md_lines += [t, ""]
            plain_lines.append(t)
    content_md = "\n".join(md_lines).strip() + "\n"
    content_text = "\n".join(plain_lines).strip()

    # Fallback to meta description if the extracted body is too thin.
    if len(re.sub(r"\s+", "", content_text)) < 120 and len(description) >= 80:
        blocks.append({"type": "paragraph", "text": description})
        content_text = description
        content_md = f"# {title}\n\n{description}\n"

    content_chars = len(re.sub(r"\s+", "", content_text))
    if content_chars < 80:
        raise ValueError("未能从页面提取到足够正文（页面可能是动态渲染、需要登录或并非文章页）")

    image_count = len(container.find_all("img"))
    excerpt = _norm_text(content_text)[:180]
    return {
        "url": url,
        "title": title,
        "author": author,
        "site": site,
        "publish_date": publish_date,
        "description": description or excerpt,
        "excerpt": excerpt,
        "blocks": blocks,
        "content_md": content_md,
        "content_text": content_text,
        "content_chars": content_chars,
        "image_count": image_count,
        "word_count": content_chars,
        "estimated_minutes": max(1, round(content_chars / 450)),
        "is_wechat": is_wx,
    }


def extract_article(url: str) -> dict[str, Any]:
    final_url, html = fetch_public_html(url)
    art = extract_article_from_html(html, final_url)
    art["requested_url"] = url
    return art


def preflight_article(url: str) -> dict[str, Any]:
    art = extract_article(url)
    title = art["title"]
    short_title = title[:42] + ("…" if len(title) > 42 else "")
    return {
        "ok": True,
        "url": art["url"],
        "title": title,
        "shortTitle": short_title,
        "site": art["site"],
        "author": art["author"],
        "publishDate": art["publish_date"],
        "wordCount": art["word_count"],
        "estimatedMinutes": art["estimated_minutes"],
        "imageCount": art["image_count"],
        "contentPreview": art["excerpt"][:220],
        "risk": "low",
        "riskLabel": "可直接生成笔记",
        "recommendation": "正文已成功提取，可直接生成证据化学习笔记",
        "reason": "链接为公网网页，正文段落可正常读取。",
        "notSample": True,
        "isWechat": art["is_wechat"],
    }


def split_long_text(text: str, max_chars: int = 520) -> list[str]:
    text = _norm_text(text)
    if len(text) <= max_chars:
        return [text] if text else []
    sents = re.split(r"(?<=[。！？!?；;])", text)
    chunks: list[str] = []
    cur = ""
    for s in sents:
        if not s.strip():
            continue
        if len(cur) + len(s) > max_chars and cur:
            chunks.append(cur.strip())
            cur = s
        else:
            cur += s
    if cur.strip():
        chunks.append(cur.strip())
    # Hard split any oversized chunk.
    out: list[str] = []
    for c in chunks:
        while len(c) > max_chars * 2:
            out.append(c[:max_chars])
            c = c[max_chars:]
        if c:
            out.append(c)
    return out


def build_article_evidence(article: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    cur_parts: list[str] = []
    cur_chars = 0
    section = ""
    block_index = 0

    def flush() -> None:
        nonlocal cur_parts, cur_chars
        text = " ".join(x for x in cur_parts if x).strip()
        if not text:
            cur_parts, cur_chars = [], 0
            return
        # If a single accumulated text is very long, split it into ~520-char chunks.
        pieces = split_long_text(text, 520) or [text]
        for piece in pieces:
            blocks.append({
                "evidence_id": f"WEB-E{len(blocks)+1:03d}",
                "type": "article_paragraph",
                "section": section,
                "para_index": block_index,
                "url": article.get("url") or "",
                "text": piece,
            })
        cur_parts, cur_chars = [], 0

    for b in article["blocks"]:
        if b["type"] == "heading":
            if cur_chars >= 240:
                flush()
            section = b["text"]
            if cur_parts:
                cur_parts.append(f"〔{b['text']}〕")
            else:
                cur_parts.append(f"〔{b['text']}〕")
            cur_chars += len(b["text"]) + 2
            continue
        t = _norm_text(b["text"])
        if not t:
            continue
        if cur_parts and cur_chars + len(t) > 540:
            flush()
        cur_parts.append(t)
        cur_chars += len(t)
    flush()
    return blocks


def write_article_archive(archive_dir: Path, article: dict[str, Any]) -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    title = article["title"]
    blocks = build_article_evidence(article)
    content_chars = article["content_chars"]
    created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    owner = article.get("author") or article.get("site") or "网页文章"
    meta = {
        "data": {
            "title": title,
            "owner": {"name": owner},
            "source_type": "article",
            "url": article["url"],
            "site": article.get("site") or "",
            "author": article.get("author") or "",
            "publish_date": article.get("publish_date") or "",
            "desc": article.get("description") or article.get("excerpt") or "",
        },
        "source_type": "article",
    }
    _write_json(archive_dir / "metadata" / "metadata.json", meta)
    source_md = (
        f"# {title}\n\n"
        f"- 来源：网页 / 公众号文章\n- 链接：{article['url']}\n- 站点：{article.get('site') or '—'}\n"
        f"- 作者：{article.get('author') or '—'}\n- 发布时间：{article.get('publish_date') or '—'}\n"
        f"- 正文字数：约 {content_chars} 字\n- 生成时间：{created}\n\n"
        f"## 摘要\n\n{article.get('description') or article.get('excerpt') or ''}\n"
    )
    (archive_dir / "source.md").write_text(source_md, encoding="utf-8")
    (archive_dir / "content.md").write_text(article["content_md"], encoding="utf-8")
    _write_evidence(archive_dir, blocks)
    budget = build_budget(title, content_chars, len(blocks), source_type="article")
    _write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title,
        "blocks": len(blocks),
        "chars": content_chars,
        "budget": budget,
        "subtitle_text": article["content_md"],
        "owner": owner,
        "article": article,
    }


# ---------------- unified note generation ----------------

def cleanup_note_markdown(markdown: str, options: dict[str, Any] | None = None) -> str:
    """Remove duplicate lines/headings produced by models while keeping citations intact."""
    text = str(markdown or "").replace("\r\n", "\n")
    out: list[str] = []
    seen_h2: set[str] = set()
    seen_lines: set[str] = set()
    in_evidence_index = False
    for raw in text.splitlines():
        line = raw.rstrip()
        h2 = re.match(r"^\s*##\s+(.+?)\s*$", line)
        if h2:
            title = re.sub(r"[^\w\u4e00-\u9fff]+", "", h2.group(1)).lower()
            in_evidence_index = ("证据索引" in title)
            if title and title in seen_h2:
                # Collapse repeated section headings; keep following unique content.
                continue
            seen_h2.add(title)
            out.append(line)
            continue
        if re.match(r"^\s*#\s+", line):
            in_evidence_index = False
            out.append(line)
            continue
        if in_evidence_index:
            out.append(line)
            continue
        stripped = line.strip()
        if stripped and not stripped.startswith(">") and not stripped.startswith("|") and not stripped.startswith("```"):
            norm = re.sub(r"\[(\d{1,3})\]", "", stripped)
            norm = re.sub(r"^\s*(?:[-*]|\d+[.、)])\s*", "", norm)
            norm = re.sub(r"\*\*要点\s*\d+\*\*\s*[：:]?", "", norm)
            norm = re.sub(r"[\s*_`]+", "", norm)
            if len(norm) >= 10:
                if norm in seen_lines:
                    continue
                seen_lines.add(norm)
        out.append(line)
    # Rebuild to remove empty sections and excess blank lines.
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
    # Drop heading blocks that became empty.
    lines = cleaned.splitlines()
    final: list[str] = []
    for i, ln in enumerate(lines):
        if re.match(r"^\s*##\s+", ln):
            nxt = ""
            for j in range(i + 1, len(lines)):
                if lines[j].strip():
                    nxt = lines[j].strip()
                    break
            if not nxt or re.match(r"^#{1,3}\s+", nxt):
                continue
        final.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(final)).strip() + "\n"


def generate_note(
    archive_dir: Path,
    out_dir: Path,
    work_dir: Path,
    *,
    source_type: str,
    context: dict[str, Any] | None = None,
    log_fn: Callable[..., None] | None = None,
    note_options: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Generate the note with LLM when available; fall back to auto_note on any failure."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = context or {}
    opts = note_opt.normalize(note_options, source_type)
    try:
        (archive_dir / "metadata").mkdir(parents=True, exist_ok=True)
        _write_json(archive_dir / "metadata" / "note_options.json", opts)
    except Exception:
        pass
    note_path = out_dir / "学习笔记.md"
    engine = "extractive"
    model_name = ""
    llm_error = ""
    info: dict[str, Any] = {}
    if llm_service.llm_ready():
        if log_fn:
            log_fn(f"正在调用大模型生成个性化学习笔记（{note_opt.option_summary(opts)}）…")
        try:
            res = llm_service.generate_llm_note(archive_dir, source_type, ctx, note_options=opts)
            md = cleanup_note_markdown(res["markdown"], opts)
            note_path.write_text(md, encoding="utf-8")
            engine = "llm"
            model_name = res.get("model") or ""
            usage = res.get("usage") or {}
            info = {
                "low": int(res["budget"].get("recommended_note_chars_min") or 0),
                "high": int(res["budget"].get("recommended_note_chars_max") or 0),
                "actual_chars": auto_note.visible_chars(md),
                "evidence_count": int(res["budget"].get("all_evidence_blocks") or 0),
                "cited_refs": len(res.get("cited_refs") or []),
                "map_reduce": res.get("map_reduce") or {},
            }
            if log_fn:
                extra = " · 长材料分块压缩" if info["map_reduce"].get("map_reduce") else ""
                log_fn(
                    f"AI 笔记已生成（{model_name}）· {info['actual_chars']} 字 · "
                    f"引用 {info['cited_refs']} 处证据{extra} · tokens {usage.get('total_tokens', '—')}"
                )
        except Exception as exc:
            llm_error = str(exc)
            if log_fn:
                log_fn(f"大模型笔记生成失败，回退抽取式笔记：{llm_error[:180]}", "lg-warn")
    else:
        if log_fn:
            log_fn("大模型未启用或未配置 API Key，使用抽取式笔记引擎")
    if engine != "llm":
        try:
            np, ainfo = auto_note.write_note(archive_dir, work_dir, note_path)
            note_path = np
            md_fb = cleanup_note_markdown(note_path.read_text(encoding="utf-8", errors="replace"), opts)
            note_path.write_text(md_fb, encoding="utf-8")
            info = ainfo or {}
            info["actual_chars"] = auto_note.visible_chars(md_fb)
        except Exception as exc:
            if log_fn:
                log_fn(f"抽取式笔记生成失败：{exc}", "lg-error")
            content = ""
            cf = archive_dir / "content.md"
            if cf.exists():
                content = cf.read_text(encoding="utf-8", errors="replace")
            note_path.write_text(
                f"# {ctx.get('title') or '内容'} · 学习笔记\n\n本次自动笔记失败，以下保留正文材料：\n\n{content}",
                encoding="utf-8",
            )
            info = {"low": 0, "high": 0, "actual_chars": auto_note.visible_chars(note_path.read_text(encoding="utf-8")), "evidence_count": 0}
    try:
        (archive_dir / "学习笔记.md").write_text(note_path.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        pass
    status = {
        "engine": engine,
        "model": model_name,
        "llm_error": llm_error,
        "actual_chars": info.get("actual_chars") or auto_note.visible_chars(note_path.read_text(encoding="utf-8")),
        "evidence_count": info.get("evidence_count") or 0,
        "low": info.get("low") or 0,
        "high": info.get("high") or 0,
        "note_options": opts,
        "map_reduce": info.get("map_reduce") or {},
    }
    _write_json(archive_dir / "metadata" / "note_engine.json", status)
    return note_path, status


def write_score(
    archive_dir: Path, note_path: Path, out_path: Path, *, source_type: str = "",
    note_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bp = archive_dir / "metadata" / "note_budget.json"
    budget: dict[str, Any] = {}
    try:
        budget = json.loads(bp.read_text(encoding="utf-8"))
    except Exception:
        pass
    if source_type:
        budget.setdefault("source_type", source_type)
    opts = note_options
    if opts is None:
        try:
            opts = json.loads((archive_dir / "metadata" / "note_options.json").read_text(encoding="utf-8"))
        except Exception:
            opts = None
    if opts:
        budget = note_opt.apply_to_budget(budget, note_opt.normalize(opts, source_type or str(budget.get("source_type") or "article")))
    md = note_path.read_text(encoding="utf-8", errors="replace") if note_path.exists() else ""
    sc = score_note_md(md, budget, note_path=note_path, archive_dir=archive_dir, options=opts)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(sc, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_json(archive_dir / "metadata" / "note_score.json", sc)
    return sc


def longimage_meta(archive_dir: Path, *, title: str, source: str, duration_text: str = "", published: str = "", source_url: str = "") -> dict[str, Any]:
    budget: dict[str, Any] = {}
    try:
        budget = json.loads((archive_dir / "metadata" / "note_budget.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    return {
        "byline": f"来源：{source}",
        "source": (source_url[:80] + "…") if len(source_url) > 80 else source_url,
        "duration": duration_text,
        "published": published,
        "evidence_count": budget.get("all_evidence_blocks") or 0,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }