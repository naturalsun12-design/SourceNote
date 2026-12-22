#!/usr/bin/env python3
"""FastAPI backend for AI 能力工作台 on the user's server."""
from __future__ import annotations

import copy
import asyncio
import contextlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

import auth_db as auth

from bili_service import (
    BASE_DIR,
    SCRIPTS_DIR,
    SEED_DIR,
    SEED_BVID,
    VENV_PY,
    bili_login_status,
    check_env,
    close_bili_video_tabs,
    normalize_source,
    open_video_page,
    preflight_url,
    poll_qr_login,
    seeded_preflight,
    start_qr_login,
)
import auto_note
import content_service as content
import book_service
import community_service
import community_qr_service
import llm_service
import note_options as note_opt
import render_long_image
import rss_service
import source_adapters
import video_service
import url_utils

APP_DIR = BASE_DIR / "app"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
OUTPUTS_DIR = BASE_DIR / "outputs"
WORK_ROOT = DATA_DIR / "work"
TASKS_FILE = DATA_DIR / "tasks.json"
LOG_DIR = BASE_DIR / "logs"
SEED_ID = "T-20261220-001"

for d in (DATA_DIR, OUTPUTS_DIR, WORK_ROOT, LOG_DIR, DATA_DIR / "tmp"):
    d.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_DIR / "app.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("workbench")

APP_VERSION = "3.6.0"


def _resolve_note_options(raw: Any, source_type: str, uid: int | None = None) -> dict[str, Any]:
    val = raw
    if isinstance(val, str):
        try:
            val = json.loads(val) if val.strip() else {}
        except Exception:
            val = {}
    if (val is None or val == {}) and uid is not None:
        try:
            pref = auth.get_user_note_preferences(int(uid))
            if pref:
                val = pref
        except Exception:
            pass
    return note_opt.normalize(val if isinstance(val, dict) else {}, source_type)


def _attach_note_options(options: dict[str, Any], task: dict[str, Any], opts: dict[str, Any]) -> None:
    options["note_options"] = opts
    task["note_options"] = opts
    task["note_options_summary"] = note_opt.option_summary(opts)


def _task_source_type(task: dict[str, Any]) -> str:
    kind = str(task.get("kind") or "")
    if kind in ("video", "video-source", "audio", "article", "book", "rss", "community"):
        return "video" if kind == "video-source" else kind
    if kind == "opus":
        return "article"
    mapping = {
        "bilibili-extract": "video", "audio-note": "audio", "web-article": "article",
        "video-note": "video", "book-note": "book", "rss-news": "rss", "community-note": "community",
    }
    return mapping.get(str(task.get("pluginId") or ""), "article")


def _task_context_for_note(task: dict[str, Any]) -> dict[str, Any]:
    pre = task.get("preflight") if isinstance(task.get("preflight"), dict) else {}
    ctx: dict[str, Any] = {
        "title": task.get("title") or pre.get("title") or "内容学习笔记",
        "owner": pre.get("up") or pre.get("author") or pre.get("feedTitle") or pre.get("platform") or "",
        "url": task.get("url") or pre.get("url") or "",
        "platform": pre.get("platform") or pre.get("site") or "",
        "duration_text": pre.get("durationText") or (fmt_mmss(pre.get("durationSec") or 0) if pre.get("durationSec") else ""),
        "publish_date": pre.get("publishDate") or pre.get("publish_date") or "",
    }
    for key in ("article_count", "comment_count", "chapter_count", "word_count", "feedTitle"):
        if pre.get(key) is not None:
            ctx[key] = pre.get(key)
    return ctx


def _record_revision(task: dict[str, Any], note_md: str, score: dict[str, Any] | None, opts: dict[str, Any], *, engine: str, model: str, summary: str = "") -> dict[str, Any] | None:
    try:
        uid = task.get("_userId")
        uid = int(uid) if uid is not None else None
        rev = auth.save_note_revision(
            str(task["id"]), uid, note_md, engine=engine, model=model,
            options=opts, score=score or {}, summary=summary or "生成笔记",
        )
        task["noteRevision"] = rev["version"]
        task["noteRevisionCount"] = rev["version"]
        return rev
    except Exception as exc:
        log.warning("save note revision failed for %s: %s", task.get("id"), exc)
        return None


def _clean_url_input(raw: str, empty_msg: str = "请填写链接") -> str:
    """Extract a clean http(s) URL from pasted share text; reject text without a URL."""
    text = str(raw or "").strip()
    if not text:
        raise HTTPException(400, empty_msg)
    extracted = url_utils.extract_first_url(text)
    if extracted:
        return extracted
    if re.match(r"^https?://", text, flags=re.I):
        return text
    raise HTTPException(400, "未识别到 http:// 或 https:// 链接，请粘贴包含完整链接的分享文案或手动输入链接")
app = FastAPI(title="AI 能力工作台", version=APP_VERSION)

TASKS_LOCK = threading.RLock()
# 双任务队列：CPU 队列（Whisper/ffmpeg）与 IO 队列（网页/RSS/LLM）彼此独立。
# IO 队列允许可配置的有限并发（默认 3），CPU 队列默认单并发，避免 4 核服务器上互相抢核。
def _env_int(name: str, default: int, minimum: int = 1, maximum: int = 16) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


CPU_CONCURRENCY = _env_int("WORKBENCH_CPU_CONCURRENCY", 1, 1, 4)
IO_CONCURRENCY = _env_int("WORKBENCH_IO_CONCURRENCY", 3, 1, 8)
MAX_ACTIVE_PER_USER = _env_int("WORKBENCH_MAX_ACTIVE_PER_USER", 1, 1, 4)
CPU_LOCK = threading.Semaphore(CPU_CONCURRENCY)
IO_LOCK = threading.Semaphore(IO_CONCURRENCY)
RUN_LOCK = CPU_LOCK  # 兼容旧引用
NOTE_LOCK = threading.Lock()
_active_procs: dict[str, subprocess.Popen] = {}
_tasks: list[dict[str, Any]] = []
_login_failures: dict[str, list[float]] = {}
IO_LANE_MIN_MEM_MB = int(os.environ.get("WORKBENCH_IO_MIN_MEM_MB", "550"))
_LANE_METRICS_LOCK = threading.Lock()
_LANE_ACTIVE: dict[str, int] = {"cpu": 0, "io": 0}
_LANE_WAITING: dict[str, int] = {"cpu": 0, "io": 0}


def _mem_available_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return None


def _preload_whisper_if_needed() -> None:
    flag = os.environ.get("WHISPER_PRELOAD", "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return
    if os.environ.get("WORKBENCH_TESTING", "0").strip().lower() in ("1", "true", "yes", "on"):
        return
    try:
        min_mem = int(os.environ.get("WHISPER_PRELOAD_MIN_MEM_MB", "1200"))
    except ValueError:
        min_mem = 1200
    avail = _mem_available_mb()
    if avail is not None and avail < min_mem:
        log.info("whisper preload skipped: available memory %d MB < %d MB", avail, min_mem)
        return
    log.info("whisper preload started model=%s threads=%s", os.environ.get("WHISPER_MODEL", "small"), content._whisper_cpu_threads())
    ok = content.preload_whisper_model()
    log.info("whisper preload %s", "ready" if ok else "failed")


def _lane_sem_for(task: dict[str, Any]) -> tuple[str, threading.Semaphore]:
    lane = source_adapters.lane_for(task)
    if lane == "cpu":
        return "cpu", CPU_LOCK
    avail = _mem_available_mb()
    if avail is not None and avail < IO_LANE_MIN_MEM_MB:
        # 内存吃紧时不与 Whisper 并行，退化为串行等待 CPU 队列。
        return "cpu", CPU_LOCK
    return "io", IO_LOCK


def _lane_lock_for(task: dict[str, Any]) -> threading.Semaphore:
    """Backward-compatible alias: returns the semaphore guarding the task's lane."""
    return _lane_sem_for(task)[1]


def _queue_snapshot() -> dict[str, Any]:
    with _LANE_METRICS_LOCK:
        active = dict(_LANE_ACTIVE)
        waiting = dict(_LANE_WAITING)
    return {
        "io": {"active": active.get("io", 0), "waiting": waiting.get("io", 0), "concurrency": IO_CONCURRENCY},
        "cpu": {"active": active.get("cpu", 0), "waiting": waiting.get("cpu", 0), "concurrency": CPU_CONCURRENCY},
        "max_active_per_user": MAX_ACTIVE_PER_USER,
        "io_fallback_to_cpu_min_mem_mb": IO_LANE_MIN_MEM_MB,
    }


@contextlib.contextmanager
def _lane_slot(task: dict[str, Any]):
    lane, sem = _lane_sem_for(task)
    with _LANE_METRICS_LOCK:
        _LANE_WAITING[lane] = _LANE_WAITING.get(lane, 0) + 1
        task["queueLane"] = lane
        task["queuePosition"] = _LANE_WAITING[lane]
    acquired = False
    try:
        sem.acquire()
        acquired = True
        with _LANE_METRICS_LOCK:
            _LANE_WAITING[lane] = max(0, _LANE_WAITING.get(lane, 1) - 1)
            _LANE_ACTIVE[lane] = _LANE_ACTIVE.get(lane, 0) + 1
            task["queuePosition"] = 0
        yield lane
    finally:
        if acquired:
            with _LANE_METRICS_LOCK:
                _LANE_ACTIVE[lane] = max(0, _LANE_ACTIVE.get(lane, 1) - 1)
            try:
                sem.release()
            except Exception:
                pass
        else:
            with _LANE_METRICS_LOCK:
                _LANE_WAITING[lane] = max(0, _LANE_WAITING.get(lane, 1) - 1)


class TaskCancelled(Exception):
    pass


# ---------------- Utilities ----------------

def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def safe_slug(value: Any, default: str = "item", limit: int = 60) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", str(value or ""), flags=re.UNICODE).strip("._-")
    return (s or default)[:limit]


def user_work_root(user_id: int) -> Path:
    return WORK_ROOT / str(int(user_id))


def user_outputs_root(user_id: int) -> Path:
    return OUTPUTS_DIR / str(int(user_id))


def ensure_user_dirs(user_id: int) -> tuple[Path, Path]:
    w = user_work_root(user_id)
    o = user_outputs_root(user_id)
    w.mkdir(parents=True, exist_ok=True)
    o.mkdir(parents=True, exist_ok=True)
    return w, o


def dir_size(path: Path) -> int:
    total = 0
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
        for root, _dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += (Path(root) / fn).stat().st_size
                except Exception:
                    pass
    except Exception:
        pass
    return total


def user_storage_bytes(user_id: int) -> int:
    roots = [user_work_root(user_id), user_outputs_root(user_id)]
    total = sum(dir_size(p) for p in roots)
    # legacy single-user tasks that live outside the per-user namespace
    seen: set[Path] = set()
    with TASKS_LOCK:
        snap = list(_tasks)
    for t in snap:
        if t.get("id") == SEED_ID or t.get("_userId") != user_id:
            continue
        for key in ("_workDir", "_archiveDir", "_outDir"):
            raw = t.get(key)
            if not raw:
                continue
            pth = Path(raw)
            try:
                rp = pth.resolve()
            except Exception:
                rp = pth
            if any(str(rp).startswith(str(r.resolve()) + os.sep) or rp == r.resolve() for r in roots):
                continue
            if rp in seen:
                continue
            seen.add(rp)
            total += dir_size(pth)
    return total


def cleanup_task_intermediate(task: dict[str, Any]) -> None:
    raw = task.get("_workDir")
    if not raw:
        return
    try:
        wd = Path(raw).resolve()
        root = WORK_ROOT.resolve()
        if not str(wd).startswith(str(root) + os.sep):
            return
        up = task.get("_uploadPath")
        if up:
            try:
                u = Path(up).resolve()
                if str(u).startswith(str(wd) + os.sep) and u.is_file():
                    u.unlink()
            except Exception:
                pass
        for pat in ("*.wav", "*.m4s", "*.flv", "*.mp4", "*.mp3", "*.m4a", "*.webm", "*.mkv", "*.mov", "*.part", "*.ytdl", "*.vtt", "*.srt", "*.epub", "*.pdf"):
            for f in wd.rglob(pat):
                try:
                    f.unlink()
                except Exception:
                    pass
        if task.get("_cleanupWorkDir") and wd.exists():
            shutil.rmtree(wd, ignore_errors=True)
    except Exception:
        pass


def enrich_env(env: dict[str, Any]) -> dict[str, Any]:
    """Add shared non-Bilibili checks to the environment payload."""
    out = dict(env or {})
    items = list(out.get("items") or [])
    if not any(str(it.get("name") or "").startswith("AI 笔记模型") for it in items):
        try:
            cfg = llm_service.masked_llm_config()
        except Exception:
            cfg = {"ready": False, "model": "", "configured": False}
        items.append({
            "icon": "🤖",
            "name": "AI 笔记模型",
            "status": "ok" if cfg.get("ready") else "warn",
            "detail": (f"{cfg.get('model') or 'DeepSeek'} 已配置 · 生成证据化学习笔记" if cfg.get("ready")
                       else "未配置 API Key · 自动回退抽取式笔记"),
            "hint": "OpenAI 兼容接口 · API Key 仅保存在服务器后端，不会下发到浏览器",
        })
    if not any(str(it.get("name") or "").startswith("多源解析组件") for it in items):
        missing = []
        for mod, label in (("feedparser", "RSS"), ("yt_dlp", "视频"), ("pypdf", "PDF")):
            try:
                __import__(mod)
            except Exception:
                missing.append(label)
        items.append({
            "icon": "🧩",
            "name": "多源解析组件",
            "status": "ok" if not missing else "warn",
            "detail": "RSS / 视频 / PDF / EPUB 解析组件就绪" if not missing else ("缺少：" + "、".join(missing) + "（其余功能可用）"),
            "hint": "feedparser · yt-dlp · pypdf · faster-whisper · BeautifulSoup",
        })
    if not any("社区共享" in str(it.get("name") or "") for it in items):
        try:
            cs = community_service.cookie_status()
            configured = [v["label"] for v in (cs.get("platforms") or {}).values() if v.get("configured")]
        except Exception:
            configured = []
        items.append({
            "icon": "🍪",
            "name": "社区共享Cookie",
            "status": "ok" if configured else "warn",
            "detail": ("已配置共享 Cookie：" + "、".join(configured) + " · 所有用户任务共用") if configured else "未配置共享 Cookie · 可使用粘贴正文兜底",
            "hint": "管理员在后台统一配置，所有用户任务共用同一份；普通用户不可见具体值",
        })
    if not any("社区扫码登录" in str(it.get("name") or "") for it in items):
        try:
            qr_ok, qr_detail = community_qr_service.qr_available()
        except Exception as exc:
            qr_ok, qr_detail = False, str(exc)[:80]
        items.append({
            "icon": "📱",
            "name": "社区扫码登录",
            "status": "ok" if qr_ok else "warn",
            "detail": ("无头 Chrome 可连接 · 管理员可扫码配置知乎 / 微博 / 小红书共享 Cookie" if qr_ok else (qr_detail or "扫码登录暂不可用 · 可手动粘贴 Cookie")),
            "hint": "仅管理员可用 · 二维码登录需手机 App 确认 · Cookie 值不返回前端",
        })
    out["items"] = items
    ok = sum(1 for it in items if it.get("status") == "ok")
    warn = sum(1 for it in items if it.get("status") == "warn")
    fail = sum(1 for it in items if it.get("status") == "fail")
    out["summary"] = f"核心脚本、ffmpeg、无头 Chrome、语音转写、内容提取与磁盘检查完成：{ok} 项正常，{warn} 项提醒，{fail} 项异常。"
    return out


def human_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def task_visible_to(task: dict[str, Any] | None, user: dict[str, Any]) -> bool:
    if not task:
        return False
    if user.get("role") == "admin":
        return True
    return task.get("_userId") == user.get("id")


def get_task_for_user(task_id: str, user: dict[str, Any]) -> dict[str, Any] | None:
    if task_id == SEED_ID:
        return seed_task_obj()
    t = find_task(task_id)
    if not t or not task_visible_to(t, user):
        return None
    return t


def current_user(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "请先登录")
    return user


def require_admin(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


def env_for_user(env: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if user.get("role") == "admin":
        return env
    out = copy.deepcopy(env)
    out["logged_in"] = False
    items = out.get("items") or []
    ok = warn = fail = 0
    for it in items:
        name = str(it.get("name") or "")
        if "B站登录" in name:
            it["name"] = "字幕与转写通道"
            it["status"] = "ok"
            it["icon"] = "🎧"
            it["detail"] = "公共通道就绪 · 公开字幕优先，无字幕自动语音转写"
            it["hint"] = "服务器统一处理，普通用户不共享账号登录态"
        if "社区共享Cookie" in name or "社区共享 Cookie" in name:
            detail = str(it.get("detail") or "")
            it["detail"] = detail if "已配置" in detail else "未配置共享 Cookie · 可用粘贴正文兜底"
            it["hint"] = "管理员统一配置，所有用户任务使用同一份共享 Cookie（不显示具体值）"
        if "社区扫码登录" in name:
            it["name"] = "社区扫码登录（管理员）"
            it["detail"] = "仅管理员可在后台扫码配置共享 Cookie"
            it["hint"] = "普通用户不可见 Cookie 值与扫码入口"
        st = it.get("status")
        if st == "ok":
            ok += 1
        elif st == "warn":
            warn += 1
        elif st == "fail":
            fail += 1
    out["summary"] = f"核心脚本、ffmpeg、无头 Chrome、语音转写与磁盘检查完成：{ok} 项正常，{warn} 项提醒，{fail} 项异常。"
    return out


def fmt_duration_text(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_mmss(seconds: int) -> str:
    seconds = int(seconds or 0)
    m, s = divmod(seconds, 60)
    return f"{m:02d}:{s:02d}"


def public_task(task: dict[str, Any]) -> dict[str, Any]:
    def clean(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: clean(v) for k, v in obj.items() if not str(k).startswith("_")}
        if isinstance(obj, list):
            return [clean(x) for x in obj]
        return obj
    return clean(task)


def save_tasks_locked() -> None:
    auth.save_all_tasks(_tasks)


def save_tasks() -> None:
    with TASKS_LOCK:
        save_tasks_locked()


def find_task(task_id: str) -> dict[str, Any] | None:
    with TASKS_LOCK:
        for t in _tasks:
            if t.get("id") == task_id:
                return t
    return None


def add_log(task: dict[str, Any], text: str, cls: str = "lg-info") -> None:
    text = str(text or "").strip()
    if not text:
        return
    pending: list[dict[str, str]] = []
    ts = datetime.now().strftime("%H:%M:%S")
    with TASKS_LOCK:
        logs = task.setdefault("logs", [])
        for raw in text.splitlines()[-40:]:
            line = raw.strip()
            if not line:
                continue
            if len(line) > 400:
                line = line[:397] + "…"
            entry = {"t": ts, "text": line, "cls": cls}
            logs.append(entry)
            pending.append(entry)
        if len(logs) > 600:
            del logs[: len(logs) - 600]
        tid = str(task.get("id") or "")
    if tid and pending:
        try:
            auth.append_task_logs(tid, pending)
        except Exception:
            pass


def step_index(task: dict[str, Any], key: str) -> int:
    for i, s in enumerate(task.get("steps") or []):
        if s.get("key") == key:
            return i
    return -1


def set_step(task: dict[str, Any], key: str, status: str, message: str | None = None) -> None:
    with TASKS_LOCK:
        i = step_index(task, key)
        if i >= 0:
            task["steps"][i]["status"] = status
        auth.save_task(task)
    if message:
        add_log(task, message, "lg-info" if status != "failed" else "lg-error")


def check_cancel(task: dict[str, Any]) -> None:
    if task.get("_cancel"):
        raise TaskCancelled()


def terminate_proc(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=4)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def run_stream(task: dict[str, Any], cmd: list[str], *, cwd: str | None = None, env_extra: dict[str, str] | None = None, timeout: float | None = None, log_output: bool = True) -> int:
    check_cancel(task)
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONUNBUFFERED"] = "1"
    if env_extra:
        env.update(env_extra)
    add_log(task, "$ " + " ".join(str(x) for x in cmd))
    proc = subprocess.Popen(
        cmd,
        cwd=cwd or str(BASE_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    _active_procs[task["id"]] = proc
    start = time.time()
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if log_output and line.strip():
                # keep visible logs compact: skip very verbose JSON snapshot lines
                if len(line) > 500 and (line.lstrip().startswith(("{", "["))):
                    line = line[:240] + " …"
                add_log(task, line)
            if task.get("_cancel"):
                terminate_proc(proc)
                raise TaskCancelled()
            if timeout and time.time() - start > timeout:
                terminate_proc(proc)
                add_log(task, f"命令超时（>{int(timeout)}s），已终止", "lg-error")
                return 124
        rc = proc.wait(timeout=20)
        return int(rc)
    finally:
        _active_procs.pop(task["id"], None)


def run_capture(cmd: list[str], *, cwd: str | None = None, env_extra: dict[str, str] | None = None, timeout: float = 180) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(cmd, cwd=cwd or str(BASE_DIR), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


# ---------------- Seed & task results ----------------

def seed_note_text() -> str:
    p = SEED_DIR / "note.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def seed_subtitle_text() -> str:
    txt_dir = SEED_DIR / "archive" / "subtitles" / "txt"
    if txt_dir.exists():
        parts = []
        for p in sorted(txt_dir.glob("*.txt")):
            try:
                parts.append(p.read_text(encoding="utf-8", errors="replace").strip())
            except Exception:
                pass
        if parts:
            return "\n".join(x for x in parts if x).strip() + "\n"
    md = SEED_DIR / "archive" / "indexes" / "字幕全集.md"
    return md.read_text(encoding="utf-8") if md.exists() else ""


def seed_score() -> dict[str, Any]:
    p = SEED_DIR / "archive" / "metadata" / "note_score.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def seed_result(task_id: str) -> dict[str, Any]:
    return {
        "noteMd": seed_note_text(),
        "subtitleTxt": seed_subtitle_text(),
        "score": seed_score(),
        "archivePath": "seed/archive/BV13UxXzDE6q_13年程序员总结",
        "longImage": f"/api/tasks/{task_id}/longimage.png",
        "imageSize": "1784 × 13626 px",
        "downloads": {
            "note": f"/api/tasks/{task_id}/files/note.md",
            "subtitles": f"/api/tasks/{task_id}/files/subtitles.txt",
            "score": f"/api/tasks/{task_id}/files/score.json",
            "longImage": f"/api/tasks/{task_id}/longimage.png",
            "zip": f"/api/tasks/{task_id}/files/bundle.zip",
        },
    }


def seed_task_obj() -> dict[str, Any]:
    pre = seeded_preflight()
    options = {
        "form": {
            "url": f"https://www.bilibili.com/video/{SEED_BVID}",
            "comments": False,
            "note": True,
            "longimage": True,
            "subdir": "",
        },
        "keyframe": "off",
    }
    steps = [
        {"key": "parse", "name": "解析输入与轻量预检", "log": "命中已归档示例视频 BV13UxXzDE6q", "status": "done"},
        {"key": "subtitle", "name": "获取网页 AI 字幕（ai-zh）", "log": "归档字幕 295 行 / 2,786 字", "status": "done"},
        {"key": "asr", "name": "语音转写兜底", "log": "已命中归档字幕，无需转写", "status": "done"},
        {"key": "archive", "name": "归档原始材料与证据索引", "log": "22 条证据块 · indexes/证据索引.jsonl", "status": "done"},
        {"key": "note", "name": "生成学习型笔记", "log": "2,181 字 · 学习型笔记", "status": "done"},
        {"key": "score", "name": "内容验收评分", "log": "score ok · 证据覆盖 100%", "status": "done"},
        {"key": "longimage", "name": "渲染图文长图", "log": "1784 × 13626 px · PNG", "status": "done"},
        {"key": "package", "name": "打包产物", "log": "笔记、长图、字幕与归档已就绪", "status": "done"},
    ]
    t = {
        "id": SEED_ID,
        "pluginId": "bilibili-extract",
        "title": "13年程序员总结：让你少走10年弯路",
        "shortTitle": "13年程序员总结：让你少走10年弯路",
        "bvid": SEED_BVID,
        "url": f"https://www.bilibili.com/video/{SEED_BVID}",
        "kind": "video",
        "status": "done",
        "createdAt": "2026-12-20 13:42:10",
        "finishedAt": "2026-12-20 13:43:46",
        "durationText": "01:36",
        "options": options,
        "preflight": pre,
        "result": seed_result(SEED_ID),
        "steps": steps,
        "logs": [
            {"t": "13:42:10", "text": "命中服务器已归档示例视频 BV13UxXzDE6q，直接加载完整产物", "cls": "lg-info"},
            {"t": "13:42:11", "text": "笔记验收 score=ok · 证据引用 22/22", "cls": "lg-ok"},
            {"t": "13:42:12", "text": "图文长图 1784 × 13626 px 已就绪", "cls": "lg-ok"},
        ],
        "error": None,
        "isSeed": True,
        "_archiveDir": str(SEED_DIR / "archive"),
        "_imagePath": str(SEED_DIR / "longimage.png"),
        "_notePath": str(SEED_DIR / "note.md"),
        "_subtitlePath": str(ensure_seed_assets()["subtitle"]),
        "_scorePath": str(ensure_seed_assets()["score"]),
        "_zipPath": str(ensure_seed_assets()["zip"]),
        "_imageSize": "1784 × 13626 px",
    }
    return t


def ensure_seed_assets() -> dict[str, Path]:
    tmp = DATA_DIR / "tmp" / "seed_assets"
    tmp.mkdir(parents=True, exist_ok=True)
    sub = tmp / "字幕全集.txt"
    sub.write_text(seed_subtitle_text(), encoding="utf-8")
    score = tmp / "note_score.json"
    score.write_text(json.dumps(seed_score(), ensure_ascii=False, indent=2), encoding="utf-8")
    zpath = tmp / "seed_bundle.zip"
    if not zpath.exists() or zpath.stat().st_size == 0:
        try:
            make_zip(tmp, SEED_DIR / "archive", SEED_DIR / "note.md", SEED_DIR / "longimage.png", sub, score)
            if (tmp / "产物包.zip").exists():
                (tmp / "产物包.zip").replace(zpath)
        except Exception as exc:
            log.warning("seed bundle build failed: %s", exc)
    return {"subtitle": sub, "score": score, "zip": zpath}


def load_tasks() -> None:
    global _tasks
    auth.init_db()
    try:
        imported = auth.import_legacy_json(TASKS_FILE)
        if imported:
            log.info("imported %d legacy tasks", imported)
    except Exception as exc:
        log.warning("legacy task import failed: %s", exc)
    loaded = auth.load_all_tasks()
    # Recover interrupted tasks from a previous server run
    for t in loaded:
        if t.get("status") == "running":
            t["status"] = "failed"
            t["error"] = "服务重启导致任务中断，请重新运行"
            entry = {"t": datetime.now().strftime("%H:%M:%S"), "text": "服务重启：任务中断", "cls": "lg-error"}
            t.setdefault("logs", []).append(entry)
            try:
                if t.get("id"):
                    auth.append_task_logs(str(t["id"]), [entry])
                auth.save_task(t)
            except Exception:
                pass
    loaded = [t for t in loaded if t.get("id") != SEED_ID]
    loaded.insert(0, seed_task_obj())
    _tasks = loaded


def build_steps(kind: str, options: dict[str, Any]) -> list[dict[str, Any]]:
    form = options.get("form") or {}
    kf = options.get("keyframe") == "on"
    if kind == "audio":
        steps = [
            {"key": "parse", "name": "解析录音文件", "log": "校验格式、时长与文件大小", "status": "pending"},
            {"key": "transcode", "name": "提取音频", "log": "ffmpeg 转为 16k 单声道 WAV", "status": "pending"},
            {"key": "asr", "name": "语音转写", "log": "faster-whisper small · CPU int8 · 带时间戳", "status": "pending"},
            {"key": "archive", "name": "归档转写与证据索引", "log": "写入字幕/转写、证据索引与 note_budget", "status": "pending"},
        ]
        if form.get("note", True):
            steps += [
                {"key": "note", "name": "生成学习型笔记", "log": "DeepSeek 证据化笔记（失败自动回退抽取式）", "status": "pending"},
                {"key": "score", "name": "内容验收评分", "log": "字数、压缩比、证据覆盖率", "status": "pending"},
            ]
        if form.get("longimage"):
            steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
        steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、转写与归档下载", "status": "pending"})
        return steps
    if kind == "article":
        steps = [
            {"key": "parse", "name": "抓取网页正文", "log": "公网校验 · 正文段落与元数据提取", "status": "pending"},
            {"key": "archive", "name": "归档正文与证据索引", "log": "写入正文、证据索引与 note_budget", "status": "pending"},
        ]
        if form.get("note", True):
            steps += [
                {"key": "note", "name": "生成学习型笔记", "log": "DeepSeek 证据化笔记（失败自动回退抽取式）", "status": "pending"},
                {"key": "score", "name": "内容验收评分", "log": "字数、压缩比、证据覆盖率", "status": "pending"},
            ]
        if form.get("longimage"):
            steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
        steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、正文与归档下载", "status": "pending"})
        return steps
    if kind == "video-source":
        upload_mode = bool(options.get("upload"))
        if upload_mode:
            steps = [
                {"key": "parse", "name": "解析本地音视频", "log": "校验格式、时长与文件大小", "status": "pending"},
                {"key": "transcode", "name": "提取音频", "log": "ffmpeg 转为 16k 单声道 WAV", "status": "pending"},
                {"key": "asr", "name": "语音转写", "log": "faster-whisper small · CPU int8 · 带时间戳", "status": "pending"},
                {"key": "archive", "name": "归档转写与证据索引", "log": "写入字幕/转写、VID 证据索引与 note_budget", "status": "pending"},
            ]
        else:
            steps = [
                {"key": "parse", "name": "解析视频 / 播客链接", "log": "平台识别、标题/作者/时长等元数据", "status": "pending"},
                {"key": "subtitle", "name": "获取平台字幕", "log": "优先读取公开 / 自动字幕并保留时间戳", "status": "pending"},
                {"key": "asr", "name": "语音转写兜底（无字幕时）", "log": "下载音频 → faster-whisper small · CPU int8", "status": "pending"},
                {"key": "archive", "name": "归档转写与证据索引", "log": "写入字幕/转写、VID 证据索引与 note_budget", "status": "pending"},
            ]
        if form.get("note", True):
            steps += [
                {"key": "note", "name": "生成学习型笔记", "log": "DeepSeek 证据化笔记（失败自动回退抽取式）", "status": "pending"},
                {"key": "score", "name": "内容验收评分", "log": "字数、压缩比、证据覆盖率", "status": "pending"},
            ]
        if form.get("longimage"):
            steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
        steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、转写与归档下载", "status": "pending"})
        return steps
    if kind == "book":
        steps = [
            {"key": "parse", "name": "解析电子书章节", "log": "校验 EPUB / PDF / TXT / Markdown 并提取章节", "status": "pending"},
            {"key": "archive", "name": "归档章节与证据索引", "log": "写入正文、BOOK 证据索引与 note_budget", "status": "pending"},
        ]
        if form.get("note", True):
            steps += [
                {"key": "note", "name": "生成拆书笔记", "log": "DeepSeek 证据化拆书（失败自动回退抽取式）", "status": "pending"},
                {"key": "score", "name": "内容验收评分", "log": "字数、压缩比、证据覆盖率", "status": "pending"},
            ]
        if form.get("longimage"):
            steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
        steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、正文与归档下载", "status": "pending"})
        return steps
    if kind in ("rss", "community"):
        is_rss = kind == "rss"
        steps = [
            {"key": "parse", "name": "解析订阅源 / 文章列表" if is_rss else "抓取帖子正文与评论",
             "log": "RSS / Atom 解析 + 正文抽取" if is_rss else "公开页面抽取 + 服务器共享 Cookie", "status": "pending"},
            {"key": "archive", "name": "归档正文与证据索引", "log": "写入正文、证据索引与 note_budget", "status": "pending"},
        ]
        if form.get("note", True):
            steps += [
                {"key": "note", "name": "生成资讯笔记" if is_rss else "生成社区观点笔记",
                 "log": "DeepSeek 证据化笔记（失败自动回退抽取式）", "status": "pending"},
                {"key": "score", "name": "内容验收评分", "log": "字数、压缩比、证据覆盖率", "status": "pending"},
            ]
        if form.get("longimage"):
            steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
        steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、正文与归档下载", "status": "pending"})
        return steps
    steps: list[dict[str, Any]] = [{"key": "parse", "name": "解析输入与轻量预检", "log": "读取元数据并校验来源", "status": "pending"}]
    if kind == "video":
        steps.append({"key": "subtitle", "name": "获取字幕（公开 / 网页 AI 字幕）", "log": "公开字幕接口 → 服务器浏览器 AI 字幕", "status": "pending"})
        steps.append({"key": "asr", "name": "语音转写兜底（无字幕时）", "log": "faster-whisper small · CPU int8", "status": "pending"})
        if form.get("comments"):
            steps.append({"key": "comments", "name": "抓取评论区", "log": "抓取主评论与子评论并过滤无关内容", "status": "pending"})
        if kf:
            steps.append({"key": "keyframes", "name": "关键帧视觉理解", "log": "抽取最多 12 帧并生成 4×3 联系图", "status": "pending"})
    else:
        steps.append({"key": "opus", "name": "提取图文正文与图片", "log": "正文、图片清单与代码块", "status": "pending"})
        if form.get("comments"):
            steps.append({"key": "comments", "name": "抓取图文评论区", "log": "抓取主评论与子评论", "status": "pending"})
    steps.append({"key": "archive", "name": "归档原始材料与证据索引", "log": "写入字幕/正文、证据索引与 note_budget", "status": "pending"})
    if form.get("note", True):
        steps.append({"key": "note", "name": "生成学习型笔记", "log": "基于归档证据自动生成结构化笔记", "status": "pending"})
        steps.append({"key": "score", "name": "内容验收评分", "log": "score_bili_note.py：字数、压缩比、证据覆盖率", "status": "pending"})
    if form.get("longimage"):
        steps.append({"key": "longimage", "name": "渲染图文长图", "log": "HTML 排版 + 无头 Chrome 高清截图", "status": "pending"})
    steps.append({"key": "package", "name": "打包产物", "log": "汇总笔记、长图、字幕与归档下载", "status": "pending"})
    return steps


def subtitle_stats(work_dir: Path) -> dict[str, Any]:
    dirs = [
        ("browser_ai_subtitles", work_dir / "browser_ai_subtitles"),
        ("subtitles", work_dir / "subtitles"),
        ("transcripts", work_dir / "transcripts"),
    ]
    best = {"source": "", "lines": 0, "chars": 0}
    for source, d in dirs:
        if not d.exists():
            continue
        txts = sorted(d.rglob("*.txt"))
        if not txts:
            continue
        lines = 0
        chars = 0
        raw_parts = []
        for p in txts:
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            raw_parts.append(raw)
            ls = [x.strip() for x in raw.splitlines() if x.strip()]
            lines += len(ls)
            chars += sum(len(x) for x in ls)
        if chars > best["chars"]:
            best = {"source": source, "lines": lines, "chars": chars, "text": "\n".join(raw_parts).strip()}
    # ASR transcripts are written directly next to work_dir files and listed in run_summary.json
    try:
        rs = json.loads((work_dir / "run_summary.json").read_text(encoding="utf-8"))
        parts = []
        lines = 0
        chars = 0
        for item in rs.get("transcripts") or []:
            if not isinstance(item, dict):
                continue
            pth = item.get("transcript_txt") or item.get("transcript_text") or item.get("txt")
            if not pth:
                continue
            p = Path(str(pth))
            if not p.is_absolute():
                p = work_dir / p
            if not p.exists():
                continue
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
            if not raw:
                continue
            parts.append(raw)
            ls = [x.strip() for x in raw.splitlines() if x.strip()]
            lines += len(ls)
            chars += sum(len(x) for x in ls)
        if chars > best["chars"]:
            best = {"source": "transcripts", "lines": lines, "chars": chars, "text": "\n".join(parts).strip()}
    except Exception:
        pass
    return best


def merge_archive_subtitle_text(archive_dir: Path, work_dir: Path, kind: str) -> str:
    if kind == "opus":
        for p in [archive_dir / "indexes" / "图文全集.md", work_dir / "article_content.txt", archive_dir / "indexes" / "图文全集.txt"]:
            if p.exists():
                return p.read_text(encoding="utf-8", errors="replace")
    txt_dir = archive_dir / "subtitles" / "txt"
    if txt_dir.exists():
        parts = []
        for p in sorted(txt_dir.glob("*.txt")):
            try:
                t = p.read_text(encoding="utf-8", errors="replace").strip()
                if t:
                    parts.append(t)
            except Exception:
                pass
        if parts:
            return "\n".join(parts) + "\n"
    for p in [work_dir / "article_content.txt", work_dir / "source.md"]:
        if p.exists():
            return p.read_text(encoding="utf-8", errors="replace")
    return ""


def make_zip(out_dir: Path, archive_dir: Path, note_path: Path | None, image_path: Path | None, subtitle_path: Path | None, score_path: Path | None) -> Path:
    zip_path = out_dir / "产物包.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        def add(path: Path | None, arcname: str):
            if path and path.exists() and path.is_file():
                zf.write(path, arcname)
        add(note_path, "学习笔记.md")
        add(image_path, "图文长图.png")
        add(subtitle_path, subtitle_path.name if subtitle_path else "字幕全集.txt")
        add(score_path, "note_score.json")
        for rel, arc in [
            (archive_dir / "metadata" / "note_budget.json", "metadata/note_budget.json"),
            (archive_dir / "metadata" / "note_engine.json", "metadata/note_engine.json"),
            (archive_dir / "indexes" / "证据索引.jsonl", "indexes/证据索引.jsonl"),
            (archive_dir / "metadata" / "metadata.json", "metadata/metadata.json"),
            (archive_dir / "source.md", "archive/source.md"),
            (archive_dir / "content.md", "archive/content.md"),
        ]:
            add(rel, arc)
        for sub in ("subtitles", "transcripts"):
            d = archive_dir / sub
            if d.exists() and d.is_dir():
                for f in sorted(d.rglob("*")):
                    if f.is_file():
                        add(f, f"archive/{f.relative_to(archive_dir).as_posix()}")
    return zip_path


def build_result(task: dict[str, Any], archive_dir: Path, out_dir: Path) -> dict[str, Any]:
    tid = task["id"]
    note_path = Path(task["_notePath"]) if task.get("_notePath") else None
    subtitle_path = Path(task["_subtitlePath"]) if task.get("_subtitlePath") else None
    score_path = Path(task["_scorePath"]) if task.get("_scorePath") else None
    image_path = Path(task["_imagePath"]) if task.get("_imagePath") else None
    zip_path = Path(task["_zipPath"]) if task.get("_zipPath") else None
    note_md = note_path.read_text(encoding="utf-8", errors="replace") if note_path and note_path.exists() else ""
    subtitle_txt = subtitle_path.read_text(encoding="utf-8", errors="replace") if subtitle_path and subtitle_path.exists() else ""
    score = {}
    if score_path and score_path.exists():
        try:
            score = json.loads(score_path.read_text(encoding="utf-8"))
        except Exception:
            score = {}
    rel_archive = ""
    try:
        rel_archive = "outputs/" + archive_dir.resolve().relative_to(OUTPUTS_DIR.resolve()).as_posix() + "/"
    except Exception:
        rel_archive = str(archive_dir)
    result: dict[str, Any] = {
        "noteMd": note_md,
        "subtitleTxt": subtitle_txt,
        "score": score,
        "archivePath": rel_archive,
        "longImage": f"/api/tasks/{tid}/longimage.png" if image_path and image_path.exists() else None,
        "imageSize": task.get("_imageSize") or "",
        "downloads": {
            "note": f"/api/tasks/{tid}/files/note.md",
            "subtitles": f"/api/tasks/{tid}/files/subtitles.txt",
            "score": f"/api/tasks/{tid}/files/score.json",
            "longImage": f"/api/tasks/{tid}/longimage.png",
            "zip": f"/api/tasks/{tid}/files/bundle.zip" if zip_path and zip_path.exists() else None,
        },
    }
    return result


# ---------------- Task runner ----------------

def run_seed_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for key in [s["key"] for s in task["steps"]]:
        check_cancel(task)
        set_step(task, key, "running")
        if key == "parse":
            add_log(task, "命中已归档示例视频 BV13UxXzDE6q，加载完整归档数据")
        elif key == "subtitle":
            if (SEED_DIR / "archive").exists():
                shutil.copytree(SEED_DIR / "archive", archive_dir, dirs_exist_ok=True)
            add_log(task, "网页 AI 字幕（ai-zh）295 行 / 2,786 字 · 来自示例归档")
        elif key == "asr":
            add_log(task, "已有完整字幕，跳过语音转写")
        elif key == "archive":
            if (SEED_DIR / "archive").exists():
                shutil.copytree(SEED_DIR / "archive", archive_dir, dirs_exist_ok=True)
            add_log(task, "归档原始材料与 22 条证据块")
        elif key == "note":
            if task["options"]["form"].get("note", True):
                shutil.copy2(SEED_DIR / "note.md", archive_dir / "学习笔记.md")
                shutil.copy2(SEED_DIR / "note.md", out_dir / "学习笔记.md")
                task["_notePath"] = str(out_dir / "学习笔记.md")
                add_log(task, "学习型笔记 2,181 字 · 来自示例归档")
            else:
                add_log(task, "未勾选生成学习型笔记")
        elif key == "score":
            note_path = out_dir / "学习笔记.md"
            score_path = out_dir / "note_score.json"
            if note_path.exists():
                cp = run_capture([VENV_PY, str(SCRIPTS_DIR / "score_bili_note.py"), "--archive-dir", str(archive_dir), "--note-path", str(note_path), "--out", str(score_path)], timeout=60)
                if cp.returncode != 0:
                    add_log(task, (cp.stderr or cp.stdout)[-300:], "lg-error")
                    shutil.copy2(SEED_DIR / "archive" / "metadata" / "note_score.json", score_path)
                task["_scorePath"] = str(score_path)
                try:
                    sc = json.loads(score_path.read_text(encoding="utf-8"))
                    add_log(task, f"验收 score={sc.get('status')} · 证据 {sc.get('evidence_refs_in_note')}/{sc.get('all_evidence_blocks')} · 字数 {sc.get('actual_note_chars')}")
                except Exception:
                    pass
        elif key == "longimage":
            if task["options"]["form"].get("longimage"):
                shutil.copy2(SEED_DIR / "longimage.png", out_dir / "图文长图.png")
                task["_imagePath"] = str(out_dir / "图文长图.png")
                task["_imageSize"] = "1784 × 13626 px"
                add_log(task, "图文长图 1784 × 13626 px · 来自示例归档")
            else:
                add_log(task, "未勾选生成图文长图")
        elif key == "package":
            sub_txt = merge_archive_subtitle_text(archive_dir, work_dir, "video")
            sub_path = out_dir / "字幕全集.txt"
            sub_path.write_text(sub_txt, encoding="utf-8")
            task["_subtitlePath"] = str(sub_path)
            task["_archiveDir"] = str(archive_dir)
            note_path = Path(task["_notePath"]) if task.get("_notePath") else None
            score_path = Path(task["_scorePath"]) if task.get("_scorePath") else None
            image_path = Path(task["_imagePath"]) if task.get("_imagePath") else None
            zip_path = make_zip(out_dir, archive_dir, note_path, image_path, sub_path, score_path)
            task["_zipPath"] = str(zip_path)
            add_log(task, "产物包已生成")
        set_step(task, key, "done")
        time.sleep(0.15)
    task["result"] = build_result(task, archive_dir, out_dir)


def run_real_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    opts = task["options"]
    form = opts.get("form") or {}
    kf = opts.get("keyframe") or "off"
    source = task["_source"]
    src_url = source["url"]
    kind = source["kind"]

    # B站视频统一走内置的视频/播客管线：公开 API 元数据 → 公开字幕 / B站音频流 → ASR → 证据归档 → 后台模型笔记。
    # 不再依赖仓库外的 bili-note 脚本，因此干净部署也能直接使用。
    if kind == "video":
        form.setdefault("language", "中文")
        opts["form"] = form
        task["_pipeline"] = "video-source"
        task["url"] = src_url
        add_log(task, "使用内置统一视频解析管线（B站公开 API + 字幕/转写 + 后台模型）")
        if kf == "on":
            add_log(task, "关键帧视觉理解为可选增强，当前内置管线按字幕/转写生成证据笔记", "lg-warn")
        run_video_source_task(task, archive_dir, out_dir, work_dir)
        return

    if kind == "opus" and not (SCRIPTS_DIR / "extract_bilibili_opus.py").exists():
        raise RuntimeError("B站图文（opus）解析组件未安装：当前版本内置 B站视频解析；请改用视频链接，或安装 bili-note 组件后重试")

    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    # parse step already verified preflight
    set_step(task, "parse", "running")
    add_log(task, f"来源：{src_url} · 类型：{'视频' if kind == 'video' else '图文'} · 关键帧：{kf}")
    set_step(task, "parse", "done")

    if kind != "video":
        # opus / dynamic
        for key in ["opus"]:
            set_step(task, key, "running")
        cmd = [
            VENV_PY, str(SCRIPTS_DIR / "run_bili_note.py"), src_url,
            "--work-dir", str(work_dir), "--archive-dir", str(archive_dir), "--parts", "all",
        ]
        if form.get("comments"):
            cmd.append("--comments")
        rc = run_stream(task, cmd, timeout=600)
        if not (archive_dir / "indexes" / "证据索引.jsonl").exists():
            raise RuntimeError(f"图文提取/归档失败（rc={rc}），请查看任务日志")
        add_log(task, "图文正文、图片清单与证据索引已归档")
        set_step(task, "opus", "done")
        if "comments" in [s["key"] for s in task["steps"]]:
            set_step(task, "comments", "running")
            add_log(task, "图文评论抓取完成（如存在）")
            set_step(task, "comments", "done")

    check_cancel(task)

    # Archive step verification
    set_step(task, "archive", "running")
    ev_index = archive_dir / "indexes" / "证据索引.jsonl"
    if not ev_index.exists():
        add_log(task, "归档索引缺失，直接调用 archive_bili_materials.py 重建")
        rc = run_stream(task, [VENV_PY, str(SCRIPTS_DIR / "archive_bili_materials.py"), "--extract-dir", str(work_dir), "--archive-dir", str(archive_dir)], timeout=300)
        ev_index = archive_dir / "indexes" / "证据索引.jsonl"
    if not ev_index.exists():
        raise RuntimeError("归档失败：未生成 indexes/证据索引.jsonl")
    ev_count = len([x for x in ev_index.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()])
    add_log(task, f"归档完成：{ev_count} 条证据块 → outputs/{archive_dir.name}/")
    set_step(task, "archive", "done")

    note_path: Path | None = None
    score_path: Path | None = None
    image_path: Path | None = None

    # Note generation
    if form.get("note", True):
        set_step(task, "note", "running")
        note_path = archive_dir / "学习笔记.md"
        try:
            written, info = auto_note.write_note(archive_dir, work_dir, note_path)
            shutil.copy2(written, out_dir / "学习笔记.md")
            note_path = out_dir / "学习笔记.md"
            task["_notePath"] = str(note_path)
            add_log(task, f"学习型笔记已生成：{info.get('actual_chars')} 字 · 目标 {info.get('low')}–{info.get('high')} 字 · 证据 {info.get('evidence_count')} 条")
            set_step(task, "note", "done")
        except Exception as exc:
            add_log(task, f"笔记生成异常：{exc}", "lg-error")
            fallback = f"# 学习笔记\n\n本次笔记自动生成失败：{exc}\n\n请查看归档目录中的字幕与证据索引。\n"
            (out_dir / "学习笔记.md").write_text(fallback, encoding="utf-8")
            note_path = out_dir / "学习笔记.md"
            task["_notePath"] = str(note_path)
            set_step(task, "note", "done")

        # Score
        set_step(task, "score", "running")
        score_path = out_dir / "note_score.json"
        cp = run_capture([
            VENV_PY, str(SCRIPTS_DIR / "score_bili_note.py"),
            "--archive-dir", str(archive_dir), "--note-path", str(note_path), "--out", str(score_path),
        ], timeout=90)
        if cp.returncode != 0 or not score_path.exists():
            add_log(task, f"评分脚本异常：{(cp.stderr or cp.stdout)[-300:]}", "lg-error")
            score_path.write_text(json.dumps({"status": "unknown", "error": (cp.stderr or "")[-500:]}, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            try:
                sc = json.loads(score_path.read_text(encoding="utf-8"))
                add_log(task, f"验收 score={sc.get('status')} · 字数 {sc.get('actual_note_chars')} · 证据覆盖 {sc.get('evidence_refs_in_note')}/{sc.get('all_evidence_blocks')}")
            except Exception:
                pass
        task["_scorePath"] = str(score_path)
        set_step(task, "score", "done")

    check_cancel(task)

    # Long image
    if form.get("longimage"):
        set_step(task, "longimage", "running")
        try:
            md_for_image = note_path.read_text(encoding="utf-8") if note_path and note_path.exists() else "# 提取结果\n\n本次未生成学习笔记，以下为字幕/正文原文。\n\n" + merge_archive_subtitle_text(archive_dir, work_dir, kind)
            pre = task.get("preflight") or {}
            budget = {}
            try:
                budget = json.loads((archive_dir / "metadata" / "note_budget.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            meta = {
                "up": pre.get("up") or "",
                "bvid": task.get("bvid") or "",
                "duration": fmt_mmss(pre.get("durationSec") or 0) if pre.get("durationSec") else "",
                "published": pre.get("publishDate") or "",
                "views": pre.get("views") or 0,
                "likes": pre.get("likes") or 0,
                "evidence_count": budget.get("all_evidence_blocks") or pre.get("evidenceBlocks") or 0,
                "note_chars": auto_note.visible_chars(md_for_image),
                "generated_at": now_text(),
            }
            image_path = out_dir / "图文长图.png"
            add_log(task, "正在通过无头 Chrome 渲染高清长图…")
            info = render_long_image.render_long_image(md_for_image, image_path, meta, out_dir / "图文长图.html")
            task["_imagePath"] = str(image_path)
            task["_imageSize"] = f"{info.get('width')} × {info.get('height')} px"
            add_log(task, f"图文长图已生成：{task['_imageSize']} · PNG")
        except Exception as exc:
            add_log(task, f"长图渲染失败（笔记与字幕仍可下载）：{exc}", "lg-error")
        set_step(task, "longimage", "done")

    check_cancel(task)

    # Package
    set_step(task, "package", "running")
    sub_txt = merge_archive_subtitle_text(archive_dir, work_dir, kind)
    sub_path = out_dir / ("图文全集.txt" if kind == "opus" else "字幕全集.txt")
    sub_path.write_text(sub_txt, encoding="utf-8")
    task["_subtitlePath"] = str(sub_path)
    task["_archiveDir"] = str(archive_dir)
    zip_path = make_zip(out_dir, archive_dir, note_path, image_path, sub_path, score_path)
    task["_zipPath"] = str(zip_path)
    task["result"] = build_result(task, archive_dir, out_dir)
    add_log(task, "全部产物已打包，任务完成")
    set_step(task, "package", "done")


def _run_content_common(
    task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path,
    *, source_type: str, title: str, context: dict[str, Any], meta_factory,
    fallback_text: str,
) -> None:
    """Shared note -> score -> longimage -> package flow for phase-1 sources."""
    form = (task.get("options") or {}).get("form") or {}
    opts = _resolve_note_options((task.get("options") or {}).get("note_options") or task.get("note_options"), source_type)
    task["note_options"] = opts
    note_path: Path | None = None
    score_path: Path | None = None
    image_path: Path | None = None

    if form.get("note", True):
        set_step(task, "note", "running")
        try:
            note_path, ninfo = content.generate_note(
                archive_dir, out_dir, work_dir,
                source_type=source_type, context=context,
                log_fn=lambda t, cls="lg-info": add_log(task, t, cls),
                note_options=opts,
            )
            task["_notePath"] = str(note_path)
            task["_noteEngine"] = ninfo.get("engine")
            task["_noteModel"] = ninfo.get("model")
            # Public (non-underscore) fields so the frontend can display the engine used.
            task["noteEngine"] = ninfo.get("engine")
            task["noteModel"] = ninfo.get("model")
            task["fallbackReason"] = ninfo.get("llm_error") or ("" if ninfo.get("engine") == "llm" else "大模型未配置、未启用或调用失败")
            task["note_options"] = opts
            task["noteOptionsSummary"] = note_opt.option_summary(opts)
            if ninfo.get("engine") != "llm":
                add_log(task, f"抽取式笔记已生成：{ninfo.get('actual_chars')} 字 · 证据 {ninfo.get('evidence_count')} 条 · 原因：{task['fallbackReason']}")
        except Exception as exc:
            add_log(task, f"笔记生成异常，保留正文材料：{exc}", "lg-error")
            note_path = out_dir / "学习笔记.md"
            note_path.write_text(f"# {title} · 学习笔记\n\n本次自动笔记失败，以下为正文原文。\n\n{fallback_text}", encoding="utf-8")
            task["_notePath"] = str(note_path)
            task["noteEngine"] = "error"
            task["fallbackReason"] = str(exc)[:300]
        set_step(task, "note", "done")

        check_cancel(task)
        set_step(task, "score", "running")
        score_obj: dict[str, Any] = {}
        try:
            score_path = out_dir / "note_score.json"
            sc = content.write_score(archive_dir, note_path, score_path, source_type=source_type, note_options=opts)
            score_obj = sc
            task["_scorePath"] = str(score_path)
            add_log(task, f"验收 score={sc.get('status')} · 字数 {sc.get('actual_note_chars')} · 证据覆盖 {sc.get('evidence_refs_in_note')}/{sc.get('all_evidence_blocks')}")
            if sc.get("issues"):
                add_log(task, "质量提示：" + "；".join(str(i.get("message") or "") for i in sc["issues"][:4]), "lg-warn")
        except Exception as exc:
            add_log(task, f"自动评分异常：{exc}", "lg-error")
            score_path = out_dir / "note_score.json"
            score_path.write_text(json.dumps({"status": "unknown", "error": str(exc)[:500]}, ensure_ascii=False, indent=2), encoding="utf-8")
            task["_scorePath"] = str(score_path)
        set_step(task, "score", "done")
        try:
            _record_revision(
                task, note_path.read_text(encoding="utf-8", errors="replace"), score_obj, opts,
                engine=str(task.get("noteEngine") or "extractive"),
                model=str(task.get("noteModel") or ""),
                summary="初始生成",
            )
        except Exception:
            pass

    check_cancel(task)
    if form.get("longimage"):
        set_step(task, "longimage", "running")
        try:
            if note_path and note_path.exists():
                md_for_image = note_path.read_text(encoding="utf-8", errors="replace")
            else:
                md_for_image = f"# {title}\n\n{fallback_text}"
            meta = meta_factory()
            meta["note_chars"] = auto_note.visible_chars(md_for_image)
            image_path = out_dir / "图文长图.png"
            add_log(task, "正在通过无头 Chrome 渲染高清长图…")
            info = render_long_image.render_long_image(md_for_image, image_path, meta, out_dir / "图文长图.html")
            task["_imagePath"] = str(image_path)
            task["_imageSize"] = f"{info.get('width')} × {info.get('height')} px"
            add_log(task, f"图文长图已生成：{task['_imageSize']} · PNG")
        except Exception as exc:
            add_log(task, f"长图渲染失败（笔记与原文仍可下载）：{exc}", "lg-error")
        set_step(task, "longimage", "done")

    check_cancel(task)
    set_step(task, "package", "running")
    sub_map = {
        "audio": "录音转写全集.txt",
        "video": "字幕与转写全集.txt",
        "book": "书籍正文全集.md",
        "rss": "资讯正文全集.md",
        "community": "社区正文与评论全集.md",
    }
    sub_name = sub_map.get(source_type, "文章正文全集.txt")
    sub_path = out_dir / sub_name
    sub_txt = fallback_text
    try:
        if source_type in ("audio", "video"):
            tp = archive_dir / "subtitles" / "txt" / "p01.txt"
            cp = archive_dir / "content.md"
            if tp.exists():
                sub_txt = tp.read_text(encoding="utf-8", errors="replace")
            elif cp.exists():
                sub_txt = cp.read_text(encoding="utf-8", errors="replace")
        else:
            cp = archive_dir / "content.md"
            if cp.exists():
                sub_txt = cp.read_text(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sub_path.write_text(sub_txt, encoding="utf-8")
    task["_subtitlePath"] = str(sub_path)
    task["_archiveDir"] = str(archive_dir)
    zip_path = make_zip(out_dir, archive_dir, note_path, image_path, sub_path, score_path)
    task["_zipPath"] = str(zip_path)
    task["result"] = build_result(task, archive_dir, out_dir)
    add_log(task, "全部产物已打包，任务完成")
    set_step(task, "package", "done")


def run_audio_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    upload_path = Path(str(task.get("_uploadPath") or ""))
    filename = str(task.get("fileName") or upload_path.name or "录音文件")
    title = str(task.get("title") or "录音学习笔记")
    language = str(form.get("language") or "中文")

    # 1) parse
    set_step(task, "parse", "running")
    if not upload_path.is_file():
        raise RuntimeError("找不到已上传的录音文件（可能已被清理），请重新上传")
    duration = content.ffprobe_duration(upload_path)
    add_log(task, f"录音文件：{filename} · {human_size(upload_path.stat().st_size)} · 时长 {content.fmt_duration_text(duration)} · 语言 {language}")
    if duration <= 0:
        raise RuntimeError("无法读取音频时长，请确认文件是有效的音频")
    if duration > content.MAX_AUDIO_SECONDS:
        raise RuntimeError(f"录音时长 {content.fmt_duration_text(duration)} 超过 3 小时上限")
    task["preflight"] = {"durationSec": round(duration, 1), "durationText": content.fmt_duration_text(duration)}
    set_step(task, "parse", "done")

    # 2) transcode
    check_cancel(task)
    set_step(task, "transcode", "running")
    wav_path = work_dir / "audio_16k.wav"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(upload_path),
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)]
    rc = run_stream(task, cmd, timeout=900)
    if rc != 0 or not wav_path.exists():
        raise RuntimeError("音频转码失败：请确认文件未损坏且 ffmpeg 支持该格式")
    add_log(task, f"已转为 16k 单声道 WAV · {human_size(wav_path.stat().st_size)}")
    set_step(task, "transcode", "done")

    # 3) ASR
    check_cancel(task)
    set_step(task, "asr", "running")
    add_log(task, "开始 faster-whisper small 语音转写（CPU int8，长录音可能需要数分钟）…")
    segments, asr_info = content.transcribe_wav(
        wav_path, language=language,
        log_fn=lambda t: add_log(task, t),
        check_cancel=lambda: check_cancel(task),
    )
    if not segments:
        raise RuntimeError("未识别到语音文本（录音可能为纯音乐、静音或音质过低）")
    add_log(task, f"语音转写完成：{len(segments)} 段 · 识别语言 {asr_info.get('language')} · 置信度 {asr_info.get('language_probability')}")
    set_step(task, "asr", "done")

    # 4) archive
    check_cancel(task)
    set_step(task, "archive", "running")
    content.write_transcript_files(work_dir, archive_dir, segments, title)
    info = content.write_audio_archive(
        archive_dir, title=title, filename=filename, segments=segments,
        language=str(asr_info.get("language") or language), model_name="small", duration=duration,
    )
    add_log(task, f"归档完成：{info['chars']} 字正文 · {info['blocks']} 条证据块 · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")

    fallback = (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace") if (archive_dir / "content.md").exists() else ""
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="audio",
        title=title,
        context={"title": title, "owner": "本地录音", "duration_text": info["duration_text"], "filename": filename},
        meta_factory=lambda: content.longimage_meta(
            archive_dir, title=title, source="本地录音", duration_text=info["duration_text"], source_url=""
        ),
        fallback_text=fallback,
    )


def run_article_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    url = str(task.get("url") or (task.get("_source") or {}).get("url") or "")

    set_step(task, "parse", "running")
    try:
        article = content.extract_article(url)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    title = article["title"]
    task["title"] = title[:80]
    task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
    task["preflight"] = {
        "title": title, "site": article.get("site") or "", "author": article.get("author") or "",
        "publishDate": article.get("publish_date") or "", "wordCount": article.get("word_count") or 0,
        "estimatedMinutes": article.get("estimated_minutes") or 1,
    }
    add_log(task, f"正文抓取成功：《{title}》· 站点 {article.get('site') or '—'} · 作者 {article.get('author') or '—'} · 约 {article.get('word_count')} 字 · {article.get('estimated_minutes')} 分钟阅读")
    set_step(task, "parse", "done")

    check_cancel(task)
    set_step(task, "archive", "running")
    info = content.write_article_archive(archive_dir, article)
    add_log(task, f"归档完成：{info['chars']} 字正文 · {info['blocks']} 条证据块 · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")

    fallback = article.get("content_md") or (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace")
    meta_source = f"网页文章 · {article.get('site') or ''}".strip(" ·")
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="article",
        title=title,
        context={
            "title": title, "owner": info.get("owner"), "url": article["url"],
            "word_count": article.get("word_count"),
        },
        meta_factory=lambda: content.longimage_meta(
            archive_dir, title=title, source=meta_source,
            published=article.get("publish_date") or "", source_url=article["url"],
        ),
        fallback_text=fallback,
    )


def run_video_source_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    src = task.get("_source") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    language = str(form.get("language") or "中文")
    upload_raw = str(task.get("_uploadPath") or "")
    upload_mode = bool(upload_raw)
    status = lambda t: add_log(task, t)
    title = str(task.get("title") or "视频学习笔记")
    author = ""
    platform = ""
    url = ""
    duration = 0.0
    segments: list[dict[str, Any]] = []
    subtitle_source = ""

    if upload_mode:
        set_step(task, "parse", "running")
        upload_path = Path(upload_raw)
        if not upload_path.is_file():
            raise RuntimeError("找不到已上传的音视频文件（可能已被清理），请重新上传")
        filename = str(task.get("fileName") or upload_path.name)
        ext = Path(filename).suffix.lower() or upload_path.suffix.lower()
        if ext not in video_service.ALLOWED_UPLOAD_EXTS:
            raise RuntimeError("不支持的音视频格式")
        size = upload_path.stat().st_size
        duration = content.ffprobe_duration(upload_path)
        if duration <= 0:
            raise RuntimeError("无法读取音视频时长，请确认文件有效")
        if duration > video_service.MAX_MEDIA_SECONDS:
            raise RuntimeError(f"音视频时长 {content.fmt_duration_text(duration)} 超过 3 小时上限")
        platform = "本地音视频"
        author = "本地上传"
        title = Path(filename).stem[:80] or "本地视频"
        task["title"] = title
        task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
        task["preflight"] = {"title": title, "platform": platform, "durationSec": round(duration, 1), "durationText": content.fmt_duration_text(duration), "fileName": filename}
        add_log(task, f"本地文件：{filename} · {human_size(size)} · 时长 {content.fmt_duration_text(duration)} · 语言 {language}")
        set_step(task, "parse", "done")

        check_cancel(task)
        set_step(task, "transcode", "running")
        wav_path = work_dir / "audio_16k.wav"
        video_service.extract_audio_wav(upload_path, wav_path, log_fn=status)
        if not wav_path.exists():
            raise RuntimeError("音频转码失败：请确认文件未损坏且 ffmpeg 支持该格式")
        add_log(task, f"已转为 16k 单声道 WAV · {human_size(wav_path.stat().st_size)}")
        set_step(task, "transcode", "done")

        check_cancel(task)
        set_step(task, "asr", "running")
        add_log(task, "开始 faster-whisper small 语音转写（CPU int8，长音视频可能需要数分钟）…")
        segments, asr_info = content.transcribe_wav(
            wav_path, language=language,
            log_fn=status,
            check_cancel=lambda: check_cancel(task),
        )
        if not segments:
            raise RuntimeError("未识别到语音文本（文件可能为纯音乐、静音或音质过低）")
        subtitle_source = "语音转写（faster-whisper）"
        add_log(task, f"语音转写完成：{len(segments)} 段 · 识别语言 {asr_info.get('language')}")
        set_step(task, "asr", "done")
        filename_for_archive = filename
    else:
        url = str(task.get("url") or src.get("url") or "")
        filename_for_archive = ""
        set_step(task, "parse", "running")
        info = video_service.preflight_video(url)
        platform = info.get("platform") or "公开视频"
        author = info.get("author") or ""
        title = info.get("title") or f"{platform} 视频"
        duration = float(info.get("durationSec") or 0)
        url = info.get("url") or url
        task["title"] = title[:100]
        task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
        existing_pre = task.get("preflight") or {}
        if isinstance(existing_pre, dict) and existing_pre.get("bvid"):
            merged = {**existing_pre, **info}
            merged["up"] = existing_pre.get("up") or info.get("author") or ""
            merged["bvid"] = existing_pre.get("bvid") or info.get("bvid") or ""
            task["preflight"] = merged
        else:
            task["preflight"] = info
        add_log(task, f"链接解析成功：{platform} · 《{title}》" + (f" · 作者 {author}" if author else "") + (f" · 时长 {info.get('durationText')}" if info.get("durationText") else ""))
        if info.get("extractor") == "DouyinShare":
            add_log(task, f"抖音专用解析：分享页解析成功（aweme_id={info.get('awemeId') or '—'}，时长={info.get('durationText') or '—'}）")
        set_step(task, "parse", "done")

        check_cancel(task)
        set_step(task, "subtitle", "running")
        subtitle_started = time.time()
        try:
            sub_segs, sub_name, _meta = video_service._download_subtitles(url, work_dir, language)
        except Exception as exc:
            add_log(task, f"平台字幕获取失败，转为语音转写：{str(exc)[:160]}", "lg-warn")
            sub_segs, sub_name = [], ""
        add_log(task, f"字幕检测用时 {round(time.time() - subtitle_started, 2)} 秒")
        if sub_segs:
            segments = sub_segs
            subtitle_source = f"平台字幕（{sub_name or 'auto'}）"
            add_log(task, f"已获取平台字幕：{len(segments)} 条 · {content.fmt_duration_text(max(s['end'] for s in segments))}")
            set_step(task, "subtitle", "done")
            set_step(task, "asr", "done")
            add_log(task, "已取得平台字幕，跳过语音转写")
            if duration <= 0:
                duration = max(float(s["end"]) for s in segments)
        else:
            set_step(task, "subtitle", "done")
            add_log(task, "未检测到可用平台字幕，进入语音转写兜底")
            check_cancel(task)
            set_step(task, "asr", "running")
            check_cancel(task)
            media = video_service.download_audio_only(
                url, work_dir, log_fn=status, max_bytes=video_service.MAX_UPLOAD_BYTES,
                check_cancel=lambda: check_cancel(task),
            )
            check_cancel(task)
            wav_path = work_dir / "audio_16k.wav"
            wav_duration = video_service.extract_audio_wav(media, wav_path, log_fn=status)
            check_cancel(task)
            duration = duration or wav_duration
            add_log(task, "开始 faster-whisper small 语音转写（CPU int8，长音视频可能需要数分钟）…")
            segments, asr_info = content.transcribe_wav(
                wav_path, language=language,
                log_fn=status,
                check_cancel=lambda: check_cancel(task),
            )
            if not segments:
                raise RuntimeError("未识别到语音文本（视频可能为纯音乐、静音或音质过低）")
            subtitle_source = "语音转写（faster-whisper）"
            add_log(task, f"语音转写完成：{len(segments)} 段 · 识别语言 {asr_info.get('language')}")
            set_step(task, "asr", "done")

    check_cancel(task)
    comments: list[dict[str, Any]] = []
    step_keys = [s.get("key") for s in (task.get("steps") or [])]
    if "comments" in step_keys:
        set_step(task, "comments", "running")
        try:
            comments = video_service.fetch_bilibili_comments(url, limit=20)
            if comments:
                add_log(task, f"已抓取公开评论 {len(comments)} 条，将作为 VID-C 证据一并归档")
            else:
                add_log(task, "未获取到公开评论（评论区可能关闭或接口受限），继续生成笔记", "lg-warn")
        except Exception as exc:
            add_log(task, f"评论抓取失败（不影响笔记）：{str(exc)[:160]}", "lg-warn")
        set_step(task, "comments", "done")

    set_step(task, "archive", "running")
    info = video_service.write_video_archive(
        archive_dir, title=title, platform=platform, author=author, url=url,
        segments=segments, duration=duration, filename=filename_for_archive,
        source_mode="upload" if upload_mode else "link", language=language, subtitle_source=subtitle_source,
        comments=comments,
    )
    task["preflight"] = {**(task.get("preflight") or {}), "subtitleSource": subtitle_source, "durationSec": round(float(duration or 0), 1), "durationText": info.get("duration_text") or ""}
    add_log(task, f"归档完成：{info['chars']} 字正文 · {info['blocks']} 条 VID 证据块" + (f"（含评论 {info.get('comments') or 0} 条）" if info.get("comments") else "") + f" · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")
    if "keyframes" in step_keys:
        set_step(task, "keyframes", "running")
        add_log(task, "关键帧视觉理解未启用，已按字幕/转写与评论证据生成笔记", "lg-warn")
        set_step(task, "keyframes", "done")

    fallback = (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace") if (archive_dir / "content.md").exists() else ""
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="video",
        title=title,
        context={
            "title": title, "owner": info.get("owner"), "url": url, "platform": platform,
            "duration_text": info.get("duration_text"), "word_count": info.get("chars"),
            "comment_count": info.get("comments") or 0,
        },
        meta_factory=lambda: content.longimage_meta(
            archive_dir, title=title, source=(platform + (f" · {author}" if author else "")), duration_text=info.get("duration_text"), source_url=url,
        ),
        fallback_text=fallback,
    )


def run_book_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    src = task.get("_source") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    upload_path = Path(str(task.get("_uploadPath") or ""))
    filename = str(task.get("fileName") or upload_path.name or "电子书")
    mode = str(form.get("mode") or src.get("mode") or "完整拆解")

    set_step(task, "parse", "running")
    if not upload_path.is_file():
        raise RuntimeError("找不到已上传的电子书文件（可能已被清理），请重新上传")
    book = book_service.parse_book(upload_path, filename)
    title = str(book.get("title") or Path(filename).stem)[:100]
    task["title"] = title
    task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
    task["preflight"] = {
        "title": title, "format": book.get("format") or "", "author": book.get("author") or "",
        "chapterCount": book.get("chapter_count") or 0, "pages": book.get("pages") or 0,
        "charCount": book.get("char_count") or 0, "mode": mode,
    }
    add_log(task, f"电子书解析成功：《{title}》· {book.get('format')} · {book.get('chapter_count')} 章" + (f" · {book.get('pages')} 页" if book.get("pages") else "") + f" · 约 {book.get('char_count')} 字 · 档位：{mode}")
    set_step(task, "parse", "done")

    check_cancel(task)
    set_step(task, "archive", "running")
    info = book_service.write_book_archive(archive_dir, book, mode=mode, filename=filename)
    add_log(task, f"归档完成：{info['chars']} 字正文 · {info['blocks']} 条 BOOK 证据块 · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")

    fallback = info.get("content_md") or (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace")
    meta_source = f"电子书 · {info.get('format') or ''}" + (f" · {info.get('author')}" if info.get("author") else "")
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="book",
        title=title,
        context={
            "title": title, "owner": info.get("owner"), "word_count": info.get("chars"),
            "chapter_count": info.get("chapter_count"), "mode": mode,
        },
        meta_factory=lambda: content.longimage_meta(archive_dir, title=title, source=meta_source, source_url=""),
        fallback_text=fallback,
    )


def run_rss_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    src = task.get("_source") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    url = str(task.get("url") or src.get("url") or "")
    try:
        limit = max(1, min(rss_service.MAX_ARTICLES, int(form.get("limit") or 3)))
    except Exception:
        limit = 3
    indices = src.get("indices") or []

    set_step(task, "parse", "running")
    feed = rss_service.fetch_rss_articles(url, limit=limit, indices=indices, log_fn=lambda t: add_log(task, t))
    arts = feed.get("articles") or []
    title = str(feed.get("feedTitle") or "新闻资讯")[:100]
    task["title"] = title
    task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
    task["preflight"] = {
        "title": title, "feedTitle": feed.get("feedTitle") or "", "site": feed.get("site") or "",
        "articleCount": len(arts), "articles": [{"title": a.get("title") or "", "url": a.get("url") or ""} for a in arts],
        "wordCount": sum(int(a.get("word_count") or 0) for a in arts),
    }
    add_log(task, f"资讯解析成功：{title} · 共 {len(arts)} 篇 · 约 {task['preflight']['wordCount']} 字")
    set_step(task, "parse", "done")

    check_cancel(task)
    set_step(task, "archive", "running")
    info = rss_service.write_rss_archive(archive_dir, feed)
    title = info["title"]
    task["title"] = title[:100]
    task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
    add_log(task, f"归档完成：{info['chars']} 字正文 · {info['blocks']} 条 RSS 证据块 · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")

    fallback = (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace") if (archive_dir / "content.md").exists() else info.get("content_md") or ""
    meta_source = f"RSS / 新闻资讯 · {feed.get('feedTitle') or ''}".strip(" ·")
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="rss",
        title=title,
        context={
            "title": title, "owner": info.get("owner"), "url": info.get("first_url") or url,
            "article_count": info.get("article_count") or len(arts), "word_count": info.get("chars"),
            "publish_date": (arts[0].get("publish_date") if len(arts) == 1 else "") or "",
        },
        meta_factory=lambda: content.longimage_meta(
            archive_dir, title=title, source=meta_source, published=(arts[0].get("publish_date") if len(arts) == 1 else "") or "",
            source_url=info.get("first_url") or url,
        ),
        fallback_text=fallback,
    )


def run_community_task(task: dict[str, Any], archive_dir: Path, out_dir: Path, work_dir: Path) -> None:
    form = (task.get("options") or {}).get("form") or {}
    src = task.get("_source") or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    url = str(task.get("url") or src.get("url") or "")
    platform = str(form.get("platform") or "auto")
    manual = src.get("manual") if isinstance(src.get("manual"), dict) else None

    set_step(task, "parse", "running")
    if manual:
        post = community_service.build_manual_post(
            str(manual.get("title") or ""), str(manual.get("body") or ""), url,
            str(manual.get("platform") or platform), str(manual.get("comments") or ""),
        )
        add_log(task, f"使用粘贴正文：{post['title']} · 正文 {post.get('paragraph_count')} 段 · 评论 {post.get('comment_count')} 条")
    else:
        post = community_service.extract_community(url, platform, log_fn=lambda t: add_log(task, t))
        add_log(task, f"抓取成功：{post['platform']} · 《{post['title']}》" + (f" · 作者 {post.get('author')}" if post.get("author") else "") + f" · 正文 {post.get('paragraph_count')} 段 · 评论 {post.get('comment_count')} 条")
    if form.get("comments") is False:
        kept = [b for b in (post.get("blocks") or []) if b.get("type") != "community_comment"]
        if kept:
            post["blocks"] = kept
            post["comment_count"] = 0
            post["comments"] = []
            lines = [x for x in str(post.get("content_md") or "").split("\n\n## 评论区")[0].splitlines() if x.strip()]
            post["content_md"] = "\n".join(lines)
    title = str(post.get("title") or "社区讨论")[:100]
    task["title"] = title
    task["shortTitle"] = title[:36] + ("…" if len(title) > 36 else "")
    task["preflight"] = {
        "title": title, "platform": post.get("platform") or "", "author": post.get("author") or "",
        "publishDate": post.get("publish_date") or "", "wordCount": post.get("content_chars") or 0,
        "commentCount": post.get("comment_count") or 0, "site": post.get("site") or "",
    }
    set_step(task, "parse", "done")

    check_cancel(task)
    set_step(task, "archive", "running")
    info = community_service.write_community_archive(archive_dir, post)
    add_log(task, f"归档完成：{info['chars']} 字正文与评论 · {info['blocks']} 条 COM 证据块 · 预算 {info['budget'].get('recommended_note_chars_min')}–{info['budget'].get('recommended_note_chars_max')} 字")
    set_step(task, "archive", "done")

    fallback = (archive_dir / "content.md").read_text(encoding="utf-8", errors="replace") if (archive_dir / "content.md").exists() else info.get("content_md") or ""
    meta_source = post.get("platform") or "社区讨论"
    _run_content_common(
        task, archive_dir, out_dir, work_dir,
        source_type="community",
        title=title,
        context={
            "title": title, "owner": info.get("owner"), "url": post.get("url") or url,
            "platform": post.get("platform") or "", "publish_date": post.get("publish_date") or "",
            "comment_count": post.get("comment_count") or 0, "word_count": info.get("chars"),
        },
        meta_factory=lambda: content.longimage_meta(
            archive_dir, title=title, source=meta_source + (f" · {post.get('author')}" if post.get("author") else ""),
            published=post.get("publish_date") or "", source_url=post.get("url") or url,
        ),
        fallback_text=fallback,
    )


def run_task_worker(task_id: str) -> None:
    task = find_task(task_id)
    if not task:
        return
    archive_dir = Path(task["_archiveDir"])
    out_dir = Path(task.get("_outDir") or (OUTPUTS_DIR / task_id))
    work_dir = Path(task["_workDir"])
    try:
        with TASKS_LOCK:
            if task.get("_cancel") or task.get("status") == "cancelled":
                task["status"] = "cancelled"
                save_tasks_locked()
                return
        add_log(task, "任务已创建，等待执行队列…")
        with _lane_slot(task) as lane:
            task = find_task(task_id)
            if not task:
                return
            if task.get("_cancel") or task.get("status") == "cancelled":
                task["status"] = "cancelled"
                task["finishedAt"] = now_text()
                save_tasks()
                return
            adapter = source_adapters.adapter_for(task)
            task["queueLane"] = lane
            task["queuePosition"] = 0
            add_log(task, f"开始执行（队列：{lane}，并发槽位 {IO_CONCURRENCY if lane == 'io' else CPU_CONCURRENCY}）")
            try:
                runner = globals().get(adapter["runner"])
                if not callable(runner):
                    raise RuntimeError(f"未注册的来源执行器：{adapter['runner']}")
                runner(task, archive_dir, out_dir, work_dir)
                with TASKS_LOCK:
                    if task.get("_cancel"):
                        task["status"] = "cancelled"
                        task["error"] = None
                    else:
                        task["status"] = "done"
                        task["error"] = None
                    task["finishedAt"] = now_text()
                    task["durationText"] = fmt_duration_text(time.time() - float(task.get("_createdTs") or time.time()))
                    save_tasks_locked()
                try:
                    if (
                        task.get("status") == "done" and not task.get("_seedFastPath")
                        and not task.get("isSeed") and not task.get("noteRevision")
                        and task.get("_notePath") and Path(task["_notePath"]).is_file()
                    ):
                        md_cur = Path(task["_notePath"]).read_text(encoding="utf-8", errors="replace")
                        opts_cur = note_opt.normalize(
                            (task.get("options") or {}).get("note_options") or task.get("note_options") or {},
                            _task_source_type(task),
                        )
                        task["note_options"] = opts_cur
                        rev = _record_revision(
                            task, md_cur, _load_task_score(task), opts_cur,
                            engine=str(task.get("noteEngine") or "extractive"),
                            model=str(task.get("noteModel") or ""), summary="初始生成",
                        )
                        if rev:
                            with TASKS_LOCK:
                                auth.save_task(task)
                except Exception as exc:
                    log.warning("initial revision hook failed for %s: %s", task_id, exc)
            except TaskCancelled:
                with TASKS_LOCK:
                    task["status"] = "cancelled"
                    task["finishedAt"] = now_text()
                    task["durationText"] = fmt_duration_text(time.time() - float(task.get("_createdTs") or time.time()))
                    save_tasks_locked()
                add_log(task, "任务已取消", "lg-error")
            except Exception as exc:
                log.exception("task %s failed", task_id)
                with TASKS_LOCK:
                    task["status"] = "failed"
                    task["error"] = str(exc)
                    task["finishedAt"] = now_text()
                    task["durationText"] = fmt_duration_text(time.time() - float(task.get("_createdTs") or time.time()))
                    save_tasks_locked()
                add_log(task, f"任务失败：{exc}", "lg-error")
    except Exception as exc:
        log.exception("worker failed %s", task_id)
        with TASKS_LOCK:
            task = find_task(task_id)
            if task:
                task["status"] = "failed"
                task["error"] = str(exc)
                task["finishedAt"] = now_text()
                save_tasks_locked()
    finally:
        try:
            t2 = find_task(task_id)
            if t2:
                cleanup_task_intermediate(t2)
        except Exception:
            pass


# ---------------- API routes ----------------

PUBLIC_API = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


_TRUSTED_PROXIES = {
    x.strip() for x in os.environ.get("WORKBENCH_TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if x.strip()
}


def _client_ip(request: Request) -> str:
    peer = (request.client.host if request.client else "") or "unknown"
    # Only trust forwarding headers from a local/configured reverse proxy.
    # External clients cannot bypass login rate limits by forging X-Real-IP.
    if peer in _TRUSTED_PROXIES:
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff
    return peer


def _origin_ok(request: Request) -> bool:
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return False
    from urllib.parse import urlparse
    host = request.headers.get("host") or ""
    origin = request.headers.get("origin")
    if origin:
        try:
            return urlparse(origin).netloc == host
        except Exception:
            return False
    referer = request.headers.get("referer")
    if referer:
        try:
            return urlparse(referer).netloc == host
        except Exception:
            return False
    return True


def _cookie_secure(request: Request) -> bool:
    mode = os.environ.get("WORKBENCH_COOKIE_SECURE", "auto").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if request.method in UNSAFE_METHODS and not _origin_ok(request):
        return JSONResponse({"detail": "来源校验失败"}, status_code=403)
    if path.startswith("/api/") and path not in PUBLIC_API:
        token = request.cookies.get(auth.COOKIE_NAME)
        user = auth.get_user_by_session(token)
        if not user:
            return JSONResponse({"detail": "请先登录"}, status_code=401)
        request.state.user = user
    return await call_next(request)


def _set_session_cookie(response: Response, token: str, request: Request | None = None) -> None:
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        secure=_cookie_secure(request) if request is not None else False,
        samesite="lax",
        path="/",
    )


def _visible_tasks(user: dict[str, Any]) -> list[dict[str, Any]]:
    with TASKS_LOCK:
        snap = list(_tasks)
    if user.get("role") == "admin":
        return [public_task(t) for t in snap]
    return [public_task(t) for t in snap if t.get("id") == SEED_ID or t.get("_userId") == user.get("id")]


def _user_counts(user_id: int) -> tuple[int, int]:
    with TASKS_LOCK:
        snap = list(_tasks)
    own = [t for t in snap if t.get("id") != SEED_ID and t.get("_userId") == user_id]
    active = sum(1 for t in own if t.get("status") in ("running", "queued"))
    return len(own), active


def _check_user_can_create(user: dict[str, Any]) -> None:
    fresh = auth.get_user_by_id(user["id"]) or user
    count, active = _user_counts(user["id"])
    max_tasks = int(fresh.get("max_tasks") or auth.DEFAULT_MAX_TASKS)
    if count >= max_tasks:
        raise HTTPException(400, f"任务记录已达上限（{max_tasks} 条），请先删除不再需要的旧任务")
    if active >= MAX_ACTIVE_PER_USER:
        raise HTTPException(429, f"你已有 {active} 个任务正在进行或排队中，请等待完成后再提交")
    used = user_storage_bytes(user["id"])
    quota = int(fresh.get("quota_bytes") or 0)
    if quota > 0 and used >= quota:
        raise HTTPException(400, f"存储空间已用 {human_size(used)}（配额 {human_size(quota)}），请先删除旧任务释放空间")


def _remove_task_files(task: dict[str, Any]) -> None:
    roots = [WORK_ROOT.resolve(), OUTPUTS_DIR.resolve()]
    uid = task.get("_userId")
    protected = set(roots)
    if uid is not None:
        protected.add(user_work_root(int(uid)).resolve())
        protected.add(user_outputs_root(int(uid)).resolve())
    seen: set[Path] = set()
    for key in ("_workDir", "_outDir", "_archiveDir"):
        raw = task.get(key)
        if not raw:
            continue
        try:
            pth = Path(raw).resolve()
        except Exception:
            continue
        if pth in protected or pth in seen:
            continue
        if not any(str(pth).startswith(str(r) + os.sep) for r in roots):
            continue
        seen.add(pth)
        shutil.rmtree(pth, ignore_errors=True)


# ---------------- Auth API ----------------

# Health and auth routes live in routers/auth.py


# ---------------- Admin API ----------------

SUGGESTED_LLM_MODELS = [
    {"id": "deepseek-flash", "label": "deepseek-flash（速度优先，默认推荐）"},
    {"id": "deepseek-v4-pro", "label": "deepseek-v4-pro（高质量 / 深度分析）"},
]


def _admin_system_snapshot() -> dict[str, Any]:
    """Aggregate-only resource snapshot for the admin panel (no secrets / command lines)."""
    mem: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                mem[key.strip()] = int(parts[0]) * 1024
    except Exception:
        mem = {}
    total = int(mem.get("MemTotal") or 0)
    available = int(mem.get("MemAvailable") or (mem.get("MemFree", 0) + mem.get("Cached", 0)))
    used = max(0, total - available)
    swap_total = int(mem.get("SwapTotal") or 0)
    swap_free = int(mem.get("SwapFree") or 0)
    swap_used = max(0, swap_total - swap_free)
    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1 = load5 = load15 = 0.0
    try:
        uptime_sec = int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
    except Exception:
        uptime_sec = 0
    days, rem = divmod(uptime_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    uptime_text = (f"{days}天 " if days else "") + f"{hours}小时{minutes}分"
    usage = shutil.disk_usage(str(BASE_DIR))
    with TASKS_LOCK:
        snap = list(_tasks)
    running = sum(1 for t in snap if t.get("status") == "running")
    queued = sum(1 for t in snap if t.get("status") == "queued")
    whisper_cache = Path(os.environ.get("WHISPER_CACHE_DIR", Path.home() / ".cache" / "faster-whisper"))
    try:
        whisper_cache_bytes = dir_size(whisper_cache) if whisper_cache.exists() else 0
    except Exception:
        whisper_cache_bytes = 0
    return {
        "memory": {
            "total_bytes": total,
            "used_bytes": used,
            "available_bytes": available,
            "free_bytes": int(mem.get("MemFree") or 0),
            "cached_bytes": int(mem.get("Cached") or 0) + int(mem.get("SReclaimable") or 0),
            "swap_total_bytes": swap_total,
            "swap_used_bytes": swap_used,
            "total_text": human_size(total),
            "used_text": human_size(used),
            "available_text": human_size(available),
            "swap_total_text": human_size(swap_total),
            "swap_used_text": human_size(swap_used),
        },
        "cpu": {
            "count": os.cpu_count() or 1,
            "load_1": round(load1, 2),
            "load_5": round(load5, 2),
            "load_15": round(load15, 2),
        },
        "uptime_sec": uptime_sec,
        "uptime_text": uptime_text,
        "disk": {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "total_text": human_size(usage.total),
            "used_text": human_size(usage.used),
            "free_text": human_size(usage.free),
        },
        "queue": {"running": running, "queued": queued, **_queue_snapshot()},
        "asr": {
            **content.whisper_status(),
            "model": os.environ.get("WHISPER_MODEL", "small"),
            "engine": "faster-whisper",
            "device": "CPU int8",
            "cache_bytes": whisper_cache_bytes,
            "cache_text": human_size(whisper_cache_bytes),
            "mem_available_mb": _mem_available_mb(),
        },
        "llm": llm_service.masked_llm_config(),
        "llm_presets": SUGGESTED_LLM_MODELS,
    }


@app.get("/api/admin/system")
def api_admin_system(request: Request):
    require_admin(request)
    return _admin_system_snapshot()


@app.get("/api/admin/users")
def api_admin_users(request: Request):
    require_admin(request)
    users = auth.list_users()
    out = []
    now = time.time()
    for u in users:
        count, active = _user_counts(u["id"])
        used = user_storage_bytes(u["id"])
        item = dict(u)
        item["task_count"] = count
        item["active_tasks"] = active
        item["storage_bytes"] = used
        item["storage_text"] = human_size(used)
        item["quota_text"] = human_size(int(u.get("quota_bytes") or 0))
        item["quota_percent"] = round(min(100, used / max(1, int(u.get("quota_bytes") or 1)) * 100), 1)
        out.append(item)
    usage = shutil.disk_usage(str(BASE_DIR))
    total_user_bytes = sum(x["storage_bytes"] for x in out)
    return {
        "users": out,
        "disk": {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "total_text": human_size(usage.total),
            "used_text": human_size(usage.used),
            "free_text": human_size(usage.free),
            "users_bytes": total_user_bytes,
            "users_text": human_size(total_user_bytes),
        },
        "settings": auth.registration_info(),
    }


@app.post("/api/admin/users/{user_id}/status")
async def api_admin_user_status(user_id: int, request: Request):
    me = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    status = str((body or {}).get("status") or "")
    if status not in ("active", "disabled"):
        raise HTTPException(400, "状态只能是 active 或 disabled")
    target = auth.get_user_by_id(user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    if status == "disabled":
        if user_id == me["id"]:
            raise HTTPException(400, "不能停用当前登录的管理员账号")
        if target.get("role") == "admin":
            admins = [u for u in auth.list_users() if u.get("role") == "admin" and u.get("status") == "active"]
            if len(admins) <= 1:
                raise HTTPException(400, "至少需要保留一个可用的管理员账号")
    auth.set_user_status(user_id, status)
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/reset-password")
async def api_admin_reset_password(user_id: int, request: Request):
    me = require_admin(request)
    if user_id == me["id"]:
        raise HTTPException(400, "请在右上角个人菜单修改自己的密码")
    try:
        body = await request.json()
    except Exception:
        body = {}
    new = str((body or {}).get("new_password") or "")
    if len(new) < 8 or len(new) > 128:
        raise HTTPException(400, "新密码长度需为 8–128 位")
    if not await asyncio.to_thread(auth.admin_reset_password, user_id, new):
        raise HTTPException(404, "用户不存在")
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/limits")
async def api_admin_user_limits(user_id: int, request: Request):
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    quota_mb = (body or {}).get("quota_mb")
    max_tasks = (body or {}).get("max_tasks")
    quota_bytes = None
    if quota_mb is not None:
        try:
            quota_bytes = int(float(quota_mb) * 1024 * 1024)
        except Exception:
            raise HTTPException(400, "空间配额格式不正确")
        if quota_bytes < 50 * 1024 * 1024:
            raise HTTPException(400, "空间配额至少 50 MB")
    mt = None
    if max_tasks is not None:
        try:
            mt = int(max_tasks)
        except Exception:
            raise HTTPException(400, "任务条数格式不正确")
        if mt < 1 or mt > 500:
            raise HTTPException(400, "任务上限需在 1–500 之间")
    if not auth.set_user_limits(user_id, quota_bytes, mt):
        raise HTTPException(404, "用户不存在")
    return {"ok": True}


@app.get("/api/admin/invites")
def api_admin_invites(request: Request):
    require_admin(request)
    return {"invites": auth.list_invites(), "settings": auth.registration_info()}


@app.post("/api/admin/invites")
async def api_admin_create_invite(request: Request):
    me = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        max_uses = int((body or {}).get("max_uses") or 1)
    except Exception:
        max_uses = 1
    max_uses = max(1, min(100, max_uses))
    return {"ok": True, "invite": auth.create_invite(me["id"], max_uses)}


@app.post("/api/admin/invites/{code}/disable")
def api_admin_disable_invite(code: str, request: Request):
    require_admin(request)
    if not auth.disable_invite(code):
        raise HTTPException(404, "邀请码不存在")
    return {"ok": True}


@app.get("/api/admin/settings")
def api_admin_settings(request: Request):
    require_admin(request)
    return {"settings": auth.registration_info()}


@app.put("/api/admin/settings")
async def api_admin_update_settings(request: Request):
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if "open_registration" in (body or {}):
        auth.set_setting("open_registration", "1" if (body or {}).get("open_registration") else "0")
    return {"ok": True, "settings": auth.registration_info()}


@app.get("/api/admin/llm")
def api_admin_llm(request: Request):
    require_admin(request)
    return {"llm": llm_service.masked_llm_config(), "suggested_models": SUGGESTED_LLM_MODELS}


@app.put("/api/admin/llm")
async def api_admin_update_llm(request: Request):
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    if "api_key" in body:
        key = str(body.get("api_key") or "").strip()
        if key:
            if not key.startswith("sk-"):
                raise HTTPException(400, "API Key 格式看起来不正确（通常以 sk- 开头）")
            auth.set_setting("llm_api_key", key)
        elif body.get("clear_api_key"):
            auth.set_setting("llm_api_key", "")
    if "base_url" in body:
        base = str(body.get("base_url") or "").strip().rstrip("/")
        if base and not re.match(r"^https?://", base, flags=re.I):
            raise HTTPException(400, "Base URL 必须以 http:// 或 https:// 开头")
        auth.set_setting("llm_base_url", base or llm_service.DEFAULT_BASE_URL)
    if "model" in body:
        model = str(body.get("model") or "").strip()
        auth.set_setting("llm_model", model or llm_service.DEFAULT_MODEL)
    if "enabled" in body:
        auth.set_setting("llm_enabled", "1" if body.get("enabled") else "0")
    log.info("admin updated LLM settings")
    return {"ok": True, "llm": llm_service.masked_llm_config()}


@app.post("/api/admin/llm/test")
def api_admin_llm_test(request: Request):
    require_admin(request)
    return llm_service.test_connection()


@app.get("/api/admin/community-cookie")
def api_admin_community_cookie(request: Request):
    require_admin(request)
    return {"cookie": community_service.cookie_status()}


@app.put("/api/admin/community-cookie")
async def api_admin_update_community_cookie(request: Request):
    admin = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    platform = str(body.get("platform") or "default").strip()
    value = str(body.get("value") or body.get("cookie") or "").strip()
    try:
        status = community_service.set_shared_cookie(platform, value, updated_by=str(admin.get("username") or "admin"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"保存共享 Cookie 失败：{exc}")
    log.info("admin updated community shared cookie platform=%s configured=%s", platform, bool(value))
    return {"ok": True, "cookie": status}


@app.post("/api/admin/community-cookie/qr/start")
async def api_admin_community_cookie_qr_start(request: Request):
    admin = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    platform = str((body or {}).get("platform") or "").strip().lower()
    try:
        res = community_qr_service.start_qr_login(platform)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"扫码登录启动失败：{exc}")
    log.info("admin started community qr login platform=%s by=%s", platform, admin.get("username"))
    return {"ok": True, **res}


@app.get("/api/admin/community-cookie/qr/status")
def api_admin_community_cookie_qr_status(request: Request, token: str = ""):
    admin = require_admin(request)
    token = str(token or "").strip()
    if not token:
        raise HTTPException(400, "缺少扫码会话 token")
    res = community_qr_service.poll_qr_login(token, updated_by=str(admin.get("username") or "admin"))
    if res.get("state") == "success" and res.get("cookie_status"):
        log.info("admin community qr login completed by=%s", admin.get("username"))
    return res


@app.post("/api/admin/community-cookie/qr/cancel")
async def api_admin_community_cookie_qr_cancel(request: Request):
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = str((body or {}).get("token") or "").strip()
    if not token:
        raise HTTPException(400, "缺少扫码会话 token")
    return community_qr_service.cancel_qr_login(token)


@app.get("/api/admin/tasks")
def api_admin_tasks(request: Request):
    require_admin(request)
    users = {u["id"]: u["username"] for u in auth.list_users()}
    with TASKS_LOCK:
        snap = list(_tasks)
    rows = []
    for t in snap:
        if t.get("id") == SEED_ID:
            continue
        rows.append({
            "id": t.get("id"),
            "userId": t.get("_userId"),
            "username": users.get(t.get("_userId"), "未分配/历史任务"),
            "title": t.get("title"),
            "status": t.get("status"),
            "kind": t.get("kind"),
            "createdAt": t.get("createdAt"),
            "finishedAt": t.get("finishedAt"),
            "durationText": t.get("durationText"),
            "error": t.get("error"),
        })
    usage = shutil.disk_usage(str(BASE_DIR))
    total_workbench = sum(user_storage_bytes(u["id"]) for u in auth.list_users()) + dir_size(SEED_DIR)
    return {
        "tasks": rows,
        "disk": {
            "total_text": human_size(usage.total),
            "used_text": human_size(usage.used),
            "free_text": human_size(usage.free),
            "workbench_text": human_size(total_workbench),
        },
    }


# ---------------- Workbench API (authenticated) ----------------

def load_plugins() -> list[dict[str, Any]]:
    plugins = []
    pdir = STATIC_DIR / "plugins"
    if pdir.exists():
        for p in sorted(pdir.glob("*/plugin.json")):
            try:
                m = json.loads(p.read_text(encoding="utf-8"))
                if m.get("id") == "bilibili-extract":
                    props = (m.get("inputSchema") or {}).get("properties") or {}
                    if "longimage" in props:
                        props["longimage"]["default"] = True
                        props["longimage"]["description"] = "复用 HTML 模板 + 无头 Chrome 渲染高清 PNG 长图"
                plugins.append(m)
            except Exception as exc:
                log.warning("bad plugin manifest %s: %s", p, exc)
    return plugins


@app.get("/api/bootstrap")
def api_bootstrap(request: Request):
    user = current_user(request)
    env = env_for_user(enrich_env(check_env(force=False)), user)
    fresh = auth.get_user_by_id(user["id"]) or user
    used = user_storage_bytes(user["id"])
    count, active = _user_counts(user["id"])
    me = dict(fresh)
    me["storage_bytes"] = used
    me["storage_text"] = human_size(used)
    me["quota_text"] = human_size(int(fresh.get("quota_bytes") or 0))
    me["quota_percent"] = round(min(100, used / max(1, int(fresh.get("quota_bytes") or 1)) * 100), 1)
    me["task_count"] = count
    me["active_tasks"] = active
    return {
        "plugins": load_plugins(),
        "tasks": _visible_tasks(user),
        "seed": {
            "noteMd": seed_note_text(),
            "subtitleTxt": seed_subtitle_text(),
            "score": seed_score(),
            "preflight": seeded_preflight(),
        },
        "env": env,
        "logged_in": bool(env.get("logged_in")) if user.get("role") == "admin" else False,
        "user": me,
        "registration": auth.registration_info(),
        "noteOptions": note_opt.public_catalog(),
        "userNoteDefaults": auth.get_user_note_preferences(user["id"]),
    }


@app.get("/api/plugins")
def api_plugins(request: Request):
    current_user(request)
    return {"plugins": load_plugins()}


@app.get("/api/env")
def api_env(request: Request, refresh: int = 0):
    user = current_user(request)
    env = env_for_user(enrich_env(check_env(force=bool(refresh))), user)
    return {"env": env, "logged_in": bool(env.get("logged_in")) if user.get("role") == "admin" else False}


@app.get("/api/tasks")
def api_tasks(request: Request):
    user = current_user(request)
    return {"tasks": _visible_tasks(user)}


@app.get("/api/tasks/{task_id}")
def api_task(task_id: str, request: Request):
    user = current_user(request)
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    return public_task(task)


# ---------------- Personalized note controller / revisions / task chat ----------------

_RATE_LOCK = threading.Lock()
_CHAT_RATE: dict[str, list[float]] = {}
_REGEN_RATE: dict[str, list[float]] = {}


def _rate_check(store: dict[str, list[float]], key: str, limit: int, window_sec: float, msg: str) -> None:
    now = time.time()
    with _RATE_LOCK:
        arr = [t for t in store.get(key, []) if now - t < window_sec]
        if len(arr) >= limit:
            store[key] = arr
            raise HTTPException(429, msg)
        arr.append(now)
        store[key] = arr


def _require_task_owner(task_id: str, user: dict[str, Any]) -> dict[str, Any]:
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task_id == SEED_ID or task.get("isSeed"):
        raise HTTPException(400, "示例任务不支持此操作，请选择自己创建的任务")
    try:
        owner_id = int(task.get("_userId"))
    except Exception:
        owner_id = -1
    if owner_id != int(user["id"]):
        raise HTTPException(403, "仅任务所有者可以执行此操作")
    if task.get("status") != "done":
        raise HTTPException(400, "任务尚未完成，暂时不能操作笔记")
    return task


def _archive_has_evidence(task: dict[str, Any]) -> bool:
    ad = task.get("_archiveDir")
    if not ad:
        return False
    p = Path(ad) / "indexes" / "证据索引.jsonl"
    try:
        return p.is_file() and any(line.strip() for line in p.read_text(encoding="utf-8", errors="replace").splitlines())
    except Exception:
        return False


def _load_task_score(task: dict[str, Any]) -> dict[str, Any]:
    sp = task.get("_scorePath")
    if not sp:
        return {}
    try:
        return json.loads(Path(sp).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_task_note_files(task: dict[str, Any], md: str, score: dict[str, Any] | None = None) -> tuple[Path, dict[str, Any]]:
    note_path = Path(task.get("_notePath") or (Path(task["_outDir"]) / "学习笔记.md"))
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(md, encoding="utf-8")
    task["_notePath"] = str(note_path)
    archive_dir = Path(task["_archiveDir"])
    try:
        (archive_dir / "学习笔记.md").write_text(md, encoding="utf-8")
    except Exception:
        pass
    opts = note_opt.normalize(task.get("note_options") or {}, _task_source_type(task))
    score_path = Path(task.get("_scorePath") or (Path(task["_outDir"]) / "note_score.json"))
    task["_scorePath"] = str(score_path)
    return note_path, score or {}


def _update_task_result_note(task: dict[str, Any], md: str, sc: dict[str, Any]) -> None:
    res = task.get("result")
    if not isinstance(res, dict):
        return
    res["noteMd"] = md
    res["score"] = sc
    res["noteEngine"] = task.get("noteEngine")
    res["noteModel"] = task.get("noteModel")
    res["fallbackReason"] = task.get("fallbackReason") or ""
    res["noteOptionsSummary"] = task.get("noteOptionsSummary") or ""
    res["noteRevision"] = task.get("noteRevision")


def _maybe_rerender_longimage(task: dict[str, Any], md: str, log_msg: bool = True) -> None:
    form = (task.get("options") or {}).get("form") or {}
    if not form.get("longimage"):
        return
    try:
        out_dir = Path(task["_outDir"])
        archive_dir = Path(task["_archiveDir"])
        meta = content.longimage_meta(archive_dir, title=str(task.get("title") or ""), source=str(task.get("preflight", {}).get("platform") or "内容材料"), source_url=str(task.get("url") or ""))
        meta["note_chars"] = auto_note.visible_chars(md)
        image_path = out_dir / "图文长图.png"
        if log_msg:
            add_log(task, "正在重新渲染图文长图…")
        info = render_long_image.render_long_image(md, image_path, meta, out_dir / "图文长图.html")
        task["_imagePath"] = str(image_path)
        task["_imageSize"] = f"{info.get('width')} × {info.get('height')} px"
        if isinstance(task.get("result"), dict):
            task["result"]["longImage"] = f"/api/tasks/{task['id']}/longimage.png"
    except Exception as exc:
        add_log(task, f"长图重渲染失败（笔记仍可下载）：{exc}", "lg-warn")


def _meta_revision(rev: dict[str, Any], include_md: bool = False) -> dict[str, Any]:
    sc = rev.get("score") or {}
    out = {
        "version": rev.get("version"), "engine": rev.get("engine") or "", "model": rev.get("model") or "",
        "options": rev.get("options") or {},
        "optionsSummary": note_opt.option_summary(rev.get("options") or {}) if isinstance(rev.get("options"), dict) and rev.get("options") else "",
        "summary": rev.get("summary") or "", "created_at": rev.get("created_at") or "",
        "score": {
            "status": sc.get("status"), "quality_status": sc.get("quality_status") or sc.get("status"),
            "actual_note_chars": sc.get("actual_note_chars"), "duplicate_line_ratio": sc.get("duplicate_line_ratio"),
            "section_coverage": sc.get("section_coverage"), "issues": sc.get("issues") or [],
        },
    }
    if include_md:
        out["noteMd"] = rev.get("note_md") or ""
        out["note_md"] = out["noteMd"]
    return out


@app.get("/api/note-options")
def api_note_options(request: Request):
    user = current_user(request)
    return {
        "catalog": note_opt.public_catalog(),
        "userDefaults": auth.get_user_note_preferences(user["id"]),
        "defaultsBySource": {st: note_opt.normalize({}, st) for st in note_opt.SOURCE_TYPES},
    }


@app.put("/api/note-preferences")
async def api_set_note_preferences(request: Request):
    user = current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = (body or {}).get("note_options") if isinstance(body, dict) else None
    src = str((body or {}).get("source_type") or "article") if isinstance(body, dict) else "article"
    opts = note_opt.normalize(raw if isinstance(raw, dict) else {}, src if src in note_opt.SOURCE_TYPES else "article")
    auth.set_user_note_preferences(int(user["id"]), opts)
    return {"ok": True, "userDefaults": opts, "summary": note_opt.option_summary(opts)}


@app.post("/api/tasks/{task_id}/note/regenerate")
async def api_note_regenerate(task_id: str, request: Request):
    user = current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    return await asyncio.to_thread(_note_regenerate_sync, task_id, user, body)


def _note_regenerate_sync(task_id: str, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    task = _require_task_owner(task_id, user)
    if task.get("status") in ("running", "queued"):
        raise HTTPException(409, "任务仍在处理中，请等待完成后再重新生成笔记")
    if not _archive_has_evidence(task):
        raise HTTPException(400, "当前任务没有已归档证据，无法复用证据重新生成（请重新运行任务）")
    if not llm_service.llm_ready():
        raise HTTPException(400, "未配置可用的大模型 API Key，暂时无法重新生成")
    source_type = _task_source_type(task)
    if body.get("note_options") is not None:
        opts = _resolve_note_options(body.get("note_options"), source_type, int(user["id"]))
    else:
        opts = note_opt.normalize(task.get("note_options") or {}, source_type)
    _rate_check(_REGEN_RATE, f"{user['id']}:{task_id}", 12, 3600, "该任务一小时内重新生成次数过多，请稍后再试")
    ctx = _task_context_for_note(task)
    log_fn = lambda t, cls="lg-info": add_log(task, t, cls)
    with NOTE_LOCK:
        old_note_path = Path(task.get("_notePath") or (Path(task["_outDir"]) / "学习笔记.md"))
        old_md = old_note_path.read_text(encoding="utf-8", errors="replace") if old_note_path.is_file() else ""
        old_opts_raw = task.get("note_options") or {}
        try:
            set_step(task, "note", "running")
            out_dir = Path(task["_outDir"]); archive_dir = Path(task["_archiveDir"]); work_dir = Path(task.get("_workDir") or out_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            note_path, ninfo = content.generate_note(
                archive_dir, out_dir, work_dir, source_type=source_type, context=ctx,
                log_fn=log_fn, note_options=opts,
            )
            if ninfo.get("engine") != "llm":
                raise RuntimeError("大模型生成失败：" + str(ninfo.get("llm_error") or "未返回可用结果"))
            md = note_path.read_text(encoding="utf-8", errors="replace")
            sc = content.write_score(archive_dir, note_path, Path(task.get("_scorePath") or (out_dir / "note_score.json")), source_type=source_type, note_options=opts)
            task["noteEngine"] = ninfo.get("engine")
            task["noteModel"] = ninfo.get("model")
            task["fallbackReason"] = ""
            task["note_options"] = opts
            task["noteOptionsSummary"] = note_opt.option_summary(opts)
            task["_noteEngine"] = task["noteEngine"]
            task["_noteModel"] = task["noteModel"]
            _maybe_rerender_longimage(task, md)
            rev = auth.save_note_revision(
                task_id, int(user["id"]), md, engine=str(task["noteEngine"]), model=str(task["noteModel"] or ""),
                options=opts, score=sc, summary=str(body.get("summary") or f"重新生成 · {note_opt.option_summary(opts)}"),
            )
            task["noteRevision"] = rev["version"]
            task["noteRevisionCount"] = rev["version"]
            _update_task_result_note(task, md, sc)
            try:
                _refresh_task_zip(task)
            except Exception:
                pass
            with TASKS_LOCK:
                auth.save_task(task)
            set_step(task, "note", "done")
            add_log(task, f"已按新调控参数重新生成笔记 v{rev['version']}：{note_opt.option_summary(opts)}")
            return {"ok": True, "task": public_task(task), "revision": _meta_revision(rev), "score": sc}
        except HTTPException:
            raise
        except Exception as exc:
            # Restore the previous good note if regeneration failed.
            try:
                if old_md:
                    old_note_path.write_text(old_md, encoding="utf-8")
                    (Path(task["_archiveDir"]) / "学习笔记.md").write_text(old_md, encoding="utf-8")
                (Path(task["_archiveDir"]) / "metadata" / "note_options.json").write_text(
                    json.dumps(note_opt.normalize(old_opts_raw, source_type), ensure_ascii=False, indent=2), encoding="utf-8",
                )
            except Exception:
                pass
            add_log(task, f"重新生成笔记失败：{exc}", "lg-error")
            set_step(task, "note", "done")
            raise HTTPException(500, f"重新生成失败：{str(exc)[:300]}")


def _refresh_task_zip(task: dict[str, Any]) -> None:
    np = task.get("_notePath"); sp = task.get("_subtitlePath"); zp = task.get("_zipPath"); ad = task.get("_archiveDir")
    if not zp or not ad:
        return
    image_path = Path(task["_imagePath"]) if task.get("_imagePath") else None
    sub_path = Path(sp) if sp else None
    make_zip(Path(zp).parent, Path(ad), Path(np) if np else None, image_path, sub_path, Path(task["_scorePath"]) if task.get("_scorePath") else None)


@app.get("/api/tasks/{task_id}/note/revisions")
def api_note_revisions(task_id: str, request: Request):
    user = current_user(request)
    task = _require_task_owner(task_id, user)
    revs = auth.list_note_revisions(task_id, limit=30)
    if not revs and task.get("_notePath") and Path(task["_notePath"]).is_file():
        md = Path(task["_notePath"]).read_text(encoding="utf-8", errors="replace")
        opts = note_opt.normalize(task.get("note_options") or {}, _task_source_type(task))
        saved = auth.save_note_revision(
            task_id, int(user["id"]), md, engine=str(task.get("noteEngine") or "extractive"),
            model=str(task.get("noteModel") or ""), options=opts, score=_load_task_score(task), summary="初始生成",
        )
        task["noteRevision"] = saved["version"]
        with TASKS_LOCK:
            auth.save_task(task)
        revs = auth.list_note_revisions(task_id, limit=30)
    return {
        "taskId": task_id,
        "currentRevision": task.get("noteRevision") or (revs[0]["version"] if revs else None),
        "revisions": [_meta_revision(r, include_md=True) for r in revs],
    }


@app.post("/api/tasks/{task_id}/note/revisions/{version}/restore")
async def api_note_revision_restore(task_id: str, version: int, request: Request):
    user = current_user(request)
    return await asyncio.to_thread(_note_revision_restore_sync, task_id, version, user)


def _note_revision_restore_sync(task_id: str, version: int, user: dict[str, Any]) -> dict[str, Any]:
    task = _require_task_owner(task_id, user)
    if task.get("status") in ("running", "queued"):
        raise HTTPException(409, "任务仍在处理中，请等待完成后再恢复笔记版本")
    rev = auth.get_note_revision(task_id, version)
    if not rev:
        raise HTTPException(404, "笔记版本不存在")
    with NOTE_LOCK:
        md = rev.get("note_md") or ""
        if not md.strip():
            raise HTTPException(400, "该版本内容为空，无法恢复")
        source_type = _task_source_type(task)
        opts = note_opt.normalize(rev.get("options") or task.get("note_options") or {}, source_type)
        note_path, _ = _write_task_note_files(task, md, score=None)
        sc = content.write_score(Path(task["_archiveDir"]), note_path, Path(task.get("_scorePath") or (Path(task["_outDir"]) / "note_score.json")), source_type=source_type, note_options=opts)
        task["noteEngine"] = rev.get("engine") or task.get("noteEngine") or "extractive"
        task["noteModel"] = rev.get("model") or task.get("noteModel") or ""
        task["fallbackReason"] = ""
        task["note_options"] = opts
        task["noteOptionsSummary"] = note_opt.option_summary(opts)
        task["_noteEngine"] = task["noteEngine"]
        task["_noteModel"] = task["noteModel"]
        _maybe_rerender_longimage(task, md)
        new_rev = auth.save_note_revision(
            task_id, int(user["id"]), md, engine=str(task["noteEngine"]), model=str(task["noteModel"] or ""),
            options=opts, score=sc, summary=f"恢复自 v{version}",
        )
        task["noteRevision"] = new_rev["version"]
        task["noteRevisionCount"] = new_rev["version"]
        _update_task_result_note(task, md, sc)
        try:
            _refresh_task_zip(task)
        except Exception:
            pass
        with TASKS_LOCK:
            auth.save_task(task)
        add_log(task, f"已恢复笔记 v{version}，并保存为 v{new_rev['version']}")
        return {"ok": True, "task": public_task(task), "revision": _meta_revision(new_rev), "restoredFrom": version, "score": sc}


@app.post("/api/tasks/{task_id}/note/apply")
async def api_note_apply(task_id: str, request: Request):
    user = current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    return await asyncio.to_thread(_note_apply_sync, task_id, user, body)


def _note_apply_sync(task_id: str, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    task = _require_task_owner(task_id, user)
    if task.get("status") in ("running", "queued"):
        raise HTTPException(409, "任务仍在处理中，请等待完成后再应用笔记修改")
    md = str((body or {}).get("markdown") or "").strip()
    if not md:
        raise HTTPException(400, "缺少要应用的笔记内容")
    if len(md) > 250000:
        raise HTTPException(400, "笔记内容过长（超过 250000 字符）")
    if not re.search(r"\[\d{1,3}\]", md):
        raise HTTPException(400, "该修改稿缺少证据引用，不能直接应用")
    with NOTE_LOCK:
        source_type = _task_source_type(task)
        opts = note_opt.normalize(task.get("note_options") or {}, source_type)
        cleaned = content.cleanup_note_markdown(md, opts)
        note_path, _ = _write_task_note_files(task, cleaned, score=None)
        sc = content.write_score(Path(task["_archiveDir"]), note_path, Path(task.get("_scorePath") or (Path(task["_outDir"]) / "note_score.json")), source_type=source_type, note_options=opts)
        rev = auth.save_note_revision(
            task_id, int(user["id"]), cleaned, engine="chat-rewrite",
            model=str((body or {}).get("model") or task.get("noteModel") or ""),
            options=opts, score=sc, summary=str((body or {}).get("summary") or "AI 问答改写")[:200],
        )
        task["noteRevision"] = rev["version"]
        task["noteRevisionCount"] = rev["version"]
        _maybe_rerender_longimage(task, cleaned)
        _update_task_result_note(task, cleaned, sc)
        try:
            _refresh_task_zip(task)
        except Exception:
            pass
        with TASKS_LOCK:
            auth.save_task(task)
        add_log(task, f"已应用 AI 改写，保存为笔记 v{rev['version']}")
        return {"ok": True, "task": public_task(task), "revision": _meta_revision(rev), "score": sc}


@app.post("/api/tasks/{task_id}/chat")
async def api_task_chat(task_id: str, request: Request):
    user = current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    return await asyncio.to_thread(_task_chat_sync, task_id, user, body)


@app.post("/api/tasks/{task_id}/chat/stream")
async def api_task_chat_stream(task_id: str, request: Request):
    user = current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    task, message, mode, hist_simple, ctx, source_type, archive_dir = await asyncio.to_thread(
        _prepare_chat_sync, task_id, user, body
    )
    if mode != "qa":
        raise HTTPException(400, "改写笔记请使用普通问答接口")
    stop_event = threading.Event()
    events: queue.Queue = queue.Queue()

    def worker():
        try:
            for ev in llm_service.stream_task_question(
                archive_dir, source_type, ctx, question=message, history=hist_simple,
                should_stop=stop_event.is_set,
            ):
                if stop_event.is_set():
                    return
                if ev.get("type") == "done":
                    answer = str(ev.get("answer") or "").strip() or "当前材料未提及，无法回答这个问题。"
                    meta = {
                        "type": "qa", "citations": ev.get("citations") or [],
                        "model": ev.get("model") or "", "usage": ev.get("usage") or {},
                        "cited_refs": ev.get("cited_refs") or [],
                    }
                    user_row = auth.add_chat_message(task_id, int(user["id"]), "user", message, {"mode": mode})
                    asst_row = auth.add_chat_message(task_id, int(user["id"]), "assistant", answer, meta)
                    ev["answer"] = answer
                    ev["userMessage"] = user_row
                    ev["message"] = asst_row
                events.put(ev)
        except Exception as exc:
            log.warning("chat stream failed for %s: %s", task_id, exc)
            try:
                add_log(task, f"AI 流式问答失败：{str(exc)[:180]}", "lg-error")
            except Exception:
                pass
            events.put({"type": "error", "message": f"AI 问答失败：{str(exc)[:240]}"})
        finally:
            events.put(None)

    threading.Thread(target=worker, daemon=True).start()

    async def gen():
        try:
            while True:
                ev = await asyncio.to_thread(events.get)
                if ev is None:
                    break
                yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
                if ev.get("type") == "error":
                    break
        finally:
            stop_event.set()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _prepare_chat_sync(task_id: str, user: dict[str, Any], body: dict[str, Any]):
    task = _require_task_owner(task_id, user)
    if not _archive_has_evidence(task):
        raise HTTPException(400, "当前任务没有已归档证据，无法进行问答")
    if not llm_service.llm_ready():
        raise HTTPException(400, "未配置可用的大模型 API Key，暂时无法使用 AI 问答")
    message = str(body.get("message") or "").strip()
    if not message:
        raise HTTPException(400, "请输入问题或改写指令")
    if len(message) > 2000:
        raise HTTPException(400, "输入内容过长（最多 2000 字）")
    mode = str(body.get("mode") or "qa").strip().lower()
    if mode not in ("qa", "rewrite"):
        mode = "qa"
    _rate_check(_CHAT_RATE, f"chat:{user['id']}", 30, 600, "AI 问答请求过于频繁，请稍后再试")
    if auth.count_chat_messages(task_id) >= 200:
        raise HTTPException(429, "该任务的对话记录已达上限（200 条），请清空对话后继续")
    history = auth.list_chat_messages(task_id, limit=20)
    hist_simple = [{"role": m["role"], "content": m["content"]} for m in history]
    ctx = _task_context_for_note(task)
    source_type = _task_source_type(task)
    archive_dir = Path(task["_archiveDir"])
    return task, message, mode, hist_simple, ctx, source_type, archive_dir


def _task_chat_sync(task_id: str, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    task, message, mode, hist_simple, ctx, source_type, archive_dir = _prepare_chat_sync(task_id, user, body)
    try:
        if mode == "rewrite":
            current_md = ""
            if task.get("_notePath") and Path(task["_notePath"]).is_file():
                current_md = Path(task["_notePath"]).read_text(encoding="utf-8", errors="replace")
            res = llm_service.rewrite_task_note(
                archive_dir, source_type, ctx, current_note=current_md, instruction=message, history=hist_simple,
            )
            answer = str(res.get("summary") or "已生成改写草稿，请预览后决定是否应用。")
            meta = {
                "type": "rewrite", "citations": res.get("citations") or [], "proposedNote": res.get("proposedNote") or "",
                "model": res.get("model") or "", "usage": res.get("usage") or {}, "cited_refs": res.get("cited_refs") or [],
            }
        else:
            res = llm_service.answer_task_question(archive_dir, source_type, ctx, question=message, history=hist_simple)
            answer = str(res.get("answer") or "").strip() or "当前材料未提及，无法回答这个问题。"
            meta = {
                "type": "qa", "citations": res.get("citations") or [], "model": res.get("model") or "",
                "usage": res.get("usage") or {}, "cited_refs": res.get("cited_refs") or [],
            }
    except HTTPException:
        raise
    except Exception as exc:
        add_log(task, f"AI 问答失败：{str(exc)[:180]}", "lg-error")
        raise HTTPException(502, f"AI 问答失败：{str(exc)[:240]}")
    user_row = auth.add_chat_message(task_id, int(user["id"]), "user", message, {"mode": mode})
    asst_row = auth.add_chat_message(task_id, int(user["id"]), "assistant", answer, meta)
    return {
        "ok": True, "mode": mode, "userMessage": user_row, "message": asst_row,
        "citations": meta.get("citations") or [], "proposedNote": meta.get("proposedNote") or "",
        "model": meta.get("model") or "", "usage": meta.get("usage") or {},
    }


@app.get("/api/tasks/{task_id}/chat/history")
def api_task_chat_history(task_id: str, request: Request):
    user = current_user(request)
    _require_task_owner(task_id, user)
    msgs = auth.list_chat_messages(task_id, limit=200)
    return {"taskId": task_id, "messages": msgs, "count": len(msgs)}


@app.delete("/api/tasks/{task_id}/chat")
def api_task_chat_clear(task_id: str, request: Request):
    user = current_user(request)
    _require_task_owner(task_id, user)
    n = auth.clear_chat_messages(task_id)
    return {"ok": True, "deleted": n}


@app.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: str, request: Request):
    user = current_user(request)
    if task_id == SEED_ID:
        raise HTTPException(400, "示例任务不可删除")
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("status") == "running":
        with TASKS_LOCK:
            task["_cancel"] = True
            proc = _active_procs.get(task_id)
        if proc:
            terminate_proc(proc)
    with TASKS_LOCK:
        global _tasks
        _tasks = [t for t in _tasks if t.get("id") != task_id]
    try:
        auth.delete_task_row(task_id)
    except Exception as exc:
        log.warning("delete task row failed: %s", exc)
    _remove_task_files(task)
    return {"ok": True}


@app.post("/api/tasks/{task_id}/cancel")
def api_cancel_task(task_id: str, request: Request):
    user = current_user(request)
    if task_id == SEED_ID:
        raise HTTPException(400, "示例任务不可取消")
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    with TASKS_LOCK:
        task["_cancel"] = True
        if task.get("status") == "running":
            proc = _active_procs.get(task_id)
            if not proc:
                task["status"] = "cancelled"
                task["finishedAt"] = now_text()
        else:
            task["status"] = "cancelled"
        auth.save_task(task)
    proc = _active_procs.get(task_id)
    if proc:
        terminate_proc(proc)
    task = find_task(task_id) or task
    return public_task(task)


@app.post("/api/audio/tasks")
async def api_create_audio_task(
    request: Request,
    file: UploadFile = File(...),
    note: bool = Form(True),
    longimage: bool = Form(False),
    language: str = Form("中文"),
    title: str = Form(""),
    note_options: str = Form(""),
):
    user = current_user(request)
    _check_user_can_create(user)
    orig_name = content.safe_filename(file.filename or "audio", "audio")
    ext = Path(orig_name).suffix.lower()
    if ext not in content.ALLOWED_AUDIO_EXTS:
        raise HTTPException(400, "不支持的音频格式；请上传 mp3 / m4a / wav / aac / flac / ogg / opus / webm 等音频文件")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = "T-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
    out_dir = u_out_root / tid
    work_dir = u_work_root / tid
    work_dir.mkdir(parents=True, exist_ok=True)
    upload_path = work_dir / ("input_" + orig_name)
    total = 0
    try:
        with upload_path.open("wb") as fw:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > content.MAX_AUDIO_BYTES:
                    raise HTTPException(400, "音频文件超过 200MB 上限，请压缩或分段后上传")
                fw.write(chunk)
    except HTTPException:
        try:
            upload_path.unlink(missing_ok=True)
            shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass
        raise
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"保存上传文件失败：{exc}")
    finally:
        try:
            await file.close()
        except Exception:
            pass
    if total <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, "上传的文件为空")
    fresh = auth.get_user_by_id(uid) or user
    quota = int(fresh.get("quota_bytes") or 0)
    if quota > 0 and user_storage_bytes(uid) + total > quota:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"存储空间不足：本文件 {human_size(total)}，超出你的剩余配额，请先删除旧任务")
    lang = str(language or "中文").strip()
    if lang not in ("中文", "zh", "自动", "auto"):
        lang = "中文"
    duration = content.ffprobe_duration(upload_path)
    if duration <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, "无法读取音频时长，请确认上传的是有效音频文件")
    if duration > content.MAX_AUDIO_SECONDS:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"录音时长 {content.fmt_duration_text(duration)} 超过 3 小时上限，请分段后上传")
    clean_title = re.sub(r"\s+", " ", str(title or "").strip())
    if not clean_title:
        clean_title = Path(orig_name).stem[:60] or "录音学习笔记"
    options = {"form": {"note": bool(note), "longimage": bool(longimage), "language": lang, "title": clean_title}}
    steps = build_steps("audio", options)
    task = {
        "id": tid,
        "pluginId": "audio-note",
        "title": clean_title,
        "shortTitle": clean_title[:32],
        "bvid": "",
        "url": "",
        "kind": "audio",
        "fileName": orig_name,
        "fileSize": total,
        "status": "running",
        "createdAt": now_text(),
        "finishedAt": None,
        "durationText": "",
        "options": options,
        "preflight": {
            "filename": orig_name, "size": total, "sizeText": human_size(total),
            "durationSec": round(duration, 1), "durationText": content.fmt_duration_text(duration),
        },
        "result": None,
        "steps": steps,
        "logs": [],
        "error": None,
        "isSeed": False,
        "_userId": uid,
        "_createdTs": time.time(),
        "_source": {"url": "", "kind": "audio", "source_id": Path(orig_name).stem},
        "_pipeline": "audio",
        "_workDir": str(work_dir),
        "_outDir": str(out_dir),
        "_archiveDir": str(out_dir / f"{tid}_audio"),
        "_uploadPath": str(upload_path),
        "_cleanupWorkDir": True,
        "_cancel": False,
        "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options(note_options, "audio", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    Path(task["_archiveDir"]).mkdir(parents=True, exist_ok=True)
    try:
        with TASKS_LOCK:
            _check_user_can_create(user)
            _tasks.insert(0, task)
            auth.save_task(task)
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        shutil.rmtree(out_dir, ignore_errors=True)
        Path(task["_archiveDir"]).mkdir(parents=True, exist_ok=True)
        shutil.rmtree(Path(task["_archiveDir"]), ignore_errors=True)
        raise
    add_log(task, f"创建录音任务 {tid} · {clean_title} · {orig_name}")
    threading.Thread(target=run_task_worker, args=(tid,), daemon=True).start()
    return public_task(task)


# ---------------- 统一链接分析入口（v3.6.0） ----------------
ANALYZE_VIDEO_HOSTS = (
    "douyin.com", "iesdouyin.com", "youtube.com", "youtu.be", "v.qq.com", "iqiyi.com",
    "youku.com", "ximalaya.com", "xiaoyuzhoufm.com", "music.163.com", "ted.com",
    "bilibili.com", "b23.tv",
)


def _analyze_extract_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise HTTPException(400, "请粘贴需要分析的内容链接")
    extracted = url_utils.extract_first_url(value)
    if extracted:
        return extracted
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", value) or re.fullmatch(r"\d{12,}", value):
        return value
    if re.match(r"^https?://", value, flags=re.I):
        return value
    raise HTTPException(400, "未识别到 http:// 或 https:// 链接，请粘贴包含完整链接的分享文案或手动输入链接")


def _analyze_detect_kind(url: str) -> str:
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", url) or re.fullmatch(r"\d{12,}", url):
        return "bili"
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if host == "b23.tv" or host == "bilibili.com" or host.endswith(".bilibili.com"):
        return "bili"
    if any(host == h or host.endswith("." + h) for h in ANALYZE_VIDEO_HOSTS):
        return "video"
    if community_service.detect_platform(url) != "generic":
        return "community"
    path = ""
    try:
        from urllib.parse import urlparse
        path = (urlparse(url).path or "").lower()
    except Exception:
        pass
    if any(tok in path for tok in ("/rss", "/feed", "/atom", ".rss", ".xml")) or host.startswith("feed."):
        return "rss"
    return "article"


def _analyze_preflight_sync(url: str, kind: str = "") -> dict[str, Any]:
    kind = kind or _analyze_detect_kind(url)
    if kind == "bili":
        raw = preflight_url(url)
        sub = str(raw.get("subtitleSource") or "")
        has_sub = ("未检测到" not in sub) and bool(sub)
        return {
            "ok": True, "kind": "bili", "platform": "B站",
            "title": raw.get("title") or "B站内容",
            "author": raw.get("up") or raw.get("author") or "",
            "durationSec": raw.get("durationSec") or 0,
            "durationText": content.fmt_duration_text(float(raw.get("durationSec") or 0)) if raw.get("durationSec") else "",
            "hasSubtitle": has_sub, "subtitleSource": sub,
            "recommendation": raw.get("recommendation") or "将先尝试获取字幕，失败时自动语音转写",
            "preflight": raw,
        }
    if kind == "video":
        raw = video_service.preflight_video(url)
        return {
            "ok": True, "kind": "video", "platform": raw.get("platform") or "视频 / 播客",
            "title": raw.get("title") or "视频学习笔记",
            "author": raw.get("author") or "",
            "durationSec": raw.get("durationSec") or 0,
            "durationText": raw.get("durationText") or "",
            "hasSubtitle": bool(raw.get("hasSubtitle")), "subtitleSource": raw.get("subtitleSource") or "",
            "recommendation": raw.get("recommendation") or "将优先使用字幕，否则语音转写",
            "preflight": raw,
        }
    if kind == "community":
        raw = community_service.preflight_community(url, "auto")
        if not raw.get("ok"):
            raise ValueError(str(raw.get("error") or "社区页面抓取失败，请检查共享 Cookie 或粘贴正文"))
        return {
            "ok": True, "kind": "community", "platform": raw.get("platform") or "问答社区",
            "title": raw.get("title") or "社区讨论",
            "author": raw.get("author") or "", "durationSec": 0, "durationText": "",
            "hasSubtitle": None, "subtitleSource": "社区正文与评论",
            "recommendation": "已识别社区页面，可直接生成带引用的学习笔记",
            "preflight": raw,
        }
    if kind == "rss":
        raw = rss_service.preflight_rss(url)
        is_feed = raw.get("kind") == "feed"
        return {
            "ok": True, "kind": "rss" if is_feed else "article", "platform": "RSS 订阅源" if is_feed else (raw.get("site") or "网页文章"),
            "title": raw.get("feedTitle") or raw.get("title") or "资讯",
            "author": raw.get("author") or "", "durationSec": 0, "durationText": "",
            "hasSubtitle": None, "subtitleSource": "RSS 订阅内容" if is_feed else "网页正文",
            "recommendation": raw.get("recommendation") or ("订阅源包含多篇文章，默认取最新 3 篇" if is_feed else "正文可正常读取"),
            "preflight": raw,
        }
    # article / generic webpage
    raw = content.preflight_article(url)
    return {
        "ok": True, "kind": "article", "platform": raw.get("site") or "网页文章",
        "title": raw.get("title") or "网页文章",
        "author": raw.get("author") or "", "durationSec": 0, "durationText": "",
        "hasSubtitle": None, "subtitleSource": "网页正文",
        "recommendation": raw.get("recommendation") or "正文已提取，可直接生成证据化学习笔记",
        "preflight": raw,
    }


def _analyze_preflight_with_fallback(url: str, kind: str = "") -> dict[str, Any]:
    if kind:
        try:
            return _analyze_preflight_sync(url, kind)
        except Exception as exc:
            raise ValueError(str(exc) or "链接预检失败")
    errors: list[str] = []
    detected = _analyze_detect_kind(url)
    order = [detected]
    for k in ("article", "rss", "video"):
        if k not in order:
            order.append(k)
    for k in order:
        try:
            return _analyze_preflight_sync(url, k)
        except Exception as exc:
            errors.append(f"{k}: {str(exc)[:180]}")
    raise ValueError("暂不支持或无法解析该链接：" + "；".join(errors[:3]))


@app.post("/api/analyze/preflight")
async def api_analyze_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _analyze_extract_url((body or {}).get("url") or "")
    try:
        result = await asyncio.to_thread(_analyze_preflight_with_fallback, url, str((body or {}).get("kind") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"链接预检失败：{exc}")
    result["url"] = url
    return result


async def _clone_json_request(request: Request, payload: dict[str, Any]) -> Request:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [(k, v) for k, v in request.scope.get("headers", []) if k.lower() not in (b"content-length", b"content-type")]
    headers.extend([(b"content-length", str(len(data)).encode("ascii")), (b"content-type", b"application/json")])
    scope = dict(request.scope)
    scope.update({"type": "http", "method": "POST", "headers": headers})
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": data, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, receive)


@app.post("/api/analyze/tasks")
async def api_analyze_create_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    url = _analyze_extract_url(body.get("url") or "")
    kind = str(body.get("kind") or "").strip()
    pre = body.get("preflight")
    if not kind:
        kind = _analyze_detect_kind(url)
    if not isinstance(pre, dict) or not pre:
        try:
            result = await asyncio.to_thread(_analyze_preflight_with_fallback, url, kind)
            kind = result.get("kind") or kind
            pre = result.get("preflight") or {}
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"链接预检失败：{exc}")
    note = bool(body.get("note", True))
    longimage = bool(body.get("longimage", True))
    note_options = body.get("note_options")
    if kind == "bili":
        payload = {
            "url": url, "keyframe": str(body.get("keyframe") or "off"),
            "comments": bool(body.get("comments", False)), "note": note, "longimage": longimage,
            "preflight": pre, "note_options": note_options,
        }
        return await api_create_bili_task(await _clone_json_request(request, payload))
    if kind == "video":
        payload = {
            "url": url, "preflight": pre, "language": str(body.get("language") or "中文"),
            "note": note, "longimage": longimage, "note_options": note_options,
        }
        return await api_create_video_task(await _clone_json_request(request, payload))
    if kind == "community":
        payload = {
            "url": url, "preflight": pre, "platform": str(body.get("platform") or "auto"),
            "comments": bool(body.get("comments", True)), "note": note, "longimage": longimage,
            "note_options": note_options,
        }
        return await api_create_community_task(await _clone_json_request(request, payload))
    if kind == "rss":
        payload = {
            "url": url, "preflight": pre, "limit": int(body.get("limit") or 3),
            "note": note, "longimage": longimage, "note_options": note_options,
        }
        return await api_create_rss_task(await _clone_json_request(request, payload))
    payload = {
        "url": url, "preflight": pre, "note": note, "longimage": longimage, "note_options": note_options,
    }
    return await api_create_web_task(await _clone_json_request(request, payload))


@app.post("/api/web/preflight")
async def api_web_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写文章链接")
    try:
        return await asyncio.to_thread(content.preflight_article, url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"文章预检失败：{exc}")


@app.post("/api/web/tasks")
async def api_create_web_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写文章链接")
    pre = (body or {}).get("preflight")
    if not isinstance(pre, dict) or not pre.get("title"):
        try:
            pre = await asyncio.to_thread(content.preflight_article, url)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"文章预检失败：{exc}")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = "T-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
    out_name = f"{tid}_{safe_slug(urlparse_host(url) or 'web', 'web', 40)}"
    out_dir = u_out_root / tid
    archive_dir = u_out_root / out_name
    work_dir = u_work_root / tid
    options = {
        "form": {
            "url": url,
            "note": bool((body or {}).get("note", True)),
            "longimage": bool((body or {}).get("longimage", True)),
        }
    }
    steps = build_steps("article", options)
    title = str(pre.get("title") or "网页文章")[:120]
    task = {
        "id": tid,
        "pluginId": "web-article",
        "title": title,
        "shortTitle": str(pre.get("shortTitle") or title[:32]),
        "bvid": "",
        "url": url,
        "kind": "article",
        "status": "running",
        "createdAt": now_text(),
        "finishedAt": None,
        "durationText": "",
        "options": options,
        "preflight": pre,
        "result": None,
        "steps": steps,
        "logs": [],
        "error": None,
        "isSeed": False,
        "_userId": uid,
        "_createdTs": time.time(),
        "_source": {"url": url, "kind": "article", "source_id": urlparse_host(url) or "web"},
        "_pipeline": "article",
        "_workDir": str(work_dir),
        "_outDir": str(out_dir),
        "_archiveDir": str(archive_dir),
        "_cancel": False,
        "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options((body or {}).get("note_options"), "article", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    with TASKS_LOCK:
        _check_user_can_create(user)
        _tasks.insert(0, task)
        auth.save_task(task)
    add_log(task, f"创建文章任务 {tid} · {title}")
    threading.Thread(target=run_task_worker, args=(tid,), daemon=True).start()
    return public_task(task)


def urlparse_host(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(url).hostname or "").replace(":", "_")
    except Exception:
        return ""


async def _stream_upload_to_path(file: UploadFile, dest: Path, max_bytes: int, too_large_msg: str) -> int:
    total = 0
    try:
        with dest.open("wb") as fw:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(400, too_large_msg)
                fw.write(chunk)
    finally:
        try:
            await file.close()
        except Exception:
            pass
    return total


def _new_task_id() -> str:
    return "T-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()


def _register_task(task: dict[str, Any], user: dict[str, Any], log_line: str) -> dict[str, Any]:
    with TASKS_LOCK:
        _check_user_can_create(user)
        _tasks.insert(0, task)
        auth.save_task(task)
    add_log(task, log_line)
    threading.Thread(target=run_task_worker, args=(task["id"],), daemon=True).start()
    return public_task(task)


# ---------------- Phase 2: video / podcast ----------------

@app.post("/api/video/preflight")
async def api_video_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写视频 / 播客链接")
    try:
        return await asyncio.to_thread(video_service.preflight_video, url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"视频链接预检失败：{exc}")


@app.post("/api/video/tasks")
async def api_create_video_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写视频 / 播客链接")
    pre = (body or {}).get("preflight")
    if not isinstance(pre, dict) or not pre.get("title"):
        try:
            pre = await asyncio.to_thread(video_service.preflight_video, url)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"视频链接预检失败：{exc}")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = _new_task_id()
    out_dir = u_out_root / tid
    archive_dir = out_dir / f"{tid}_video"
    work_dir = u_work_root / tid
    language = str((body or {}).get("language") or pre.get("language") or "中文").strip()
    if language not in ("中文", "英文"):
        language = "中文"
    options = {"form": {"url": url, "language": language, "note": bool((body or {}).get("note", True)), "longimage": bool((body or {}).get("longimage", True))}}
    steps = build_steps("video-source", options)
    title = str(pre.get("title") or "视频学习笔记")[:120]
    task = {
        "id": tid, "pluginId": "video-note", "title": title,
        "shortTitle": str(pre.get("shortTitle") or title[:32]), "bvid": "",
        "url": str(pre.get("url") or url), "kind": "video-source", "status": "running",
        "createdAt": now_text(), "finishedAt": None, "durationText": "",
        "options": options, "preflight": pre, "result": None, "steps": steps, "logs": [],
        "error": None, "isSeed": False,
        "_userId": uid, "_createdTs": time.time(),
        "_source": {"url": url, "kind": "video", "source_id": str(pre.get("extractor") or pre.get("platform") or "video")},
        "_pipeline": "video-source", "_workDir": str(work_dir), "_outDir": str(out_dir),
        "_archiveDir": str(archive_dir), "_cancel": False, "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options((body or {}).get("note_options"), "video", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    return _register_task(task, user, f"创建视频任务 {tid} · {pre.get('platform') or ''} · {title}")


@app.post("/api/video/upload")
async def api_video_upload_task(
    request: Request,
    file: UploadFile = File(...),
    note: bool = Form(True),
    longimage: bool = Form(True),
    language: str = Form("中文"),
    title: str = Form(""),
    note_options: str = Form(""),
):
    user = current_user(request)
    _check_user_can_create(user)
    orig_name = content.safe_filename(file.filename or "video", "video")
    ext = Path(orig_name).suffix.lower()
    if ext not in video_service.ALLOWED_UPLOAD_EXTS:
        raise HTTPException(400, "不支持的音视频格式；支持 mp4 / mkv / mov / webm / mp3 / m4a / wav / flac 等")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = _new_task_id()
    out_dir = u_out_root / tid
    archive_dir = out_dir / f"{tid}_video"
    work_dir = u_work_root / tid
    work_dir.mkdir(parents=True, exist_ok=True)
    upload_path = work_dir / ("input_" + orig_name)
    try:
        total = await _stream_upload_to_path(file, upload_path, video_service.MAX_UPLOAD_BYTES, "音视频文件超过 300MB 上限，请压缩或分段后上传")
    except HTTPException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"保存上传文件失败：{exc}")
    if total <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, "上传的文件为空")
    fresh = auth.get_user_by_id(uid) or user
    quota = int(fresh.get("quota_bytes") or 0)
    if quota > 0 and user_storage_bytes(uid) + total > quota:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"存储空间不足：本文件 {human_size(total)}，超出你的剩余配额，请先删除旧任务")
    duration = content.ffprobe_duration(upload_path)
    if duration <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, "无法读取音视频时长，请确认上传的是有效音视频文件")
    if duration > video_service.MAX_MEDIA_SECONDS:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"音视频时长 {content.fmt_duration_text(duration)} 超过 3 小时上限，请分段后上传")
    lang = str(language or "中文").strip()
    if lang not in ("中文", "英文"):
        lang = "中文"
    clean_title = re.sub(r"\s+", " ", str(title or "").strip()) or Path(orig_name).stem[:60] or "本地视频学习笔记"
    options = {"form": {"note": bool(note), "longimage": bool(longimage), "language": lang}, "upload": True}
    steps = build_steps("video-source", options)
    pre = {"title": clean_title, "platform": "本地音视频", "durationSec": round(duration, 1), "durationText": content.fmt_duration_text(duration), "fileName": orig_name, "size": total, "sizeText": human_size(total)}
    task = {
        "id": tid, "pluginId": "video-note", "title": clean_title, "shortTitle": clean_title[:32], "bvid": "", "url": "",
        "kind": "video-source", "fileName": orig_name, "fileSize": total, "status": "running",
        "createdAt": now_text(), "finishedAt": None, "durationText": "",
        "options": options, "preflight": pre, "result": None, "steps": steps, "logs": [], "error": None, "isSeed": False,
        "_userId": uid, "_createdTs": time.time(),
        "_source": {"url": "", "kind": "video-upload", "source_id": Path(orig_name).stem, "mode": "upload"},
        "_pipeline": "video-source", "_workDir": str(work_dir), "_outDir": str(out_dir), "_archiveDir": str(archive_dir),
        "_uploadPath": str(upload_path), "_cleanupWorkDir": True, "_cancel": False, "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options(note_options, "video", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    return _register_task(task, user, f"创建视频上传任务 {tid} · {orig_name} · {content.fmt_duration_text(duration)}")


# ---------------- Phase 2: e-book / document ----------------

@app.post("/api/book/tasks")
async def api_create_book_task(
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form("完整拆解"),
    note: bool = Form(True),
    longimage: bool = Form(True),
    note_options: str = Form(""),
):
    user = current_user(request)
    _check_user_can_create(user)
    orig_name = content.safe_filename(file.filename or "book", "book")
    ext = Path(orig_name).suffix.lower()
    if ext not in book_service.ALLOWED_BOOK_EXTS:
        raise HTTPException(400, "仅支持 EPUB / PDF（文字版）/ TXT / Markdown 电子书文件")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = _new_task_id()
    out_dir = u_out_root / tid
    archive_dir = out_dir / f"{tid}_book"
    work_dir = u_work_root / tid
    work_dir.mkdir(parents=True, exist_ok=True)
    upload_path = work_dir / ("input_" + orig_name)
    try:
        total = await _stream_upload_to_path(file, upload_path, book_service.MAX_BOOK_BYTES, "电子书文件超过 50MB 上限，请压缩或拆分后上传")
    except HTTPException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"保存上传文件失败：{exc}")
    if total <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, "上传的文件为空")
    try:
        book_service.validate_book_file(upload_path, orig_name)
    except ValueError as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, str(exc))
    fresh = auth.get_user_by_id(uid) or user
    quota = int(fresh.get("quota_bytes") or 0)
    if quota > 0 and user_storage_bytes(uid) + total > quota:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(400, f"存储空间不足：本文件 {human_size(total)}，超出你的剩余配额，请先删除旧任务")
    mode_val = str(mode or "完整拆解").strip()
    if mode_val not in ("完整拆解", "精简笔记"):
        mode_val = "完整拆解"
    title = Path(orig_name).stem[:80] or "电子书拆解"
    options = {"form": {"mode": mode_val, "note": bool(note), "longimage": bool(longimage)}}
    steps = build_steps("book", options)
    pre = {"title": title, "filename": orig_name, "size": total, "sizeText": human_size(total), "mode": mode_val, "ext": ext}
    task = {
        "id": tid, "pluginId": "book-note", "title": title, "shortTitle": title[:32], "bvid": "", "url": "",
        "kind": "book", "fileName": orig_name, "fileSize": total, "status": "running",
        "createdAt": now_text(), "finishedAt": None, "durationText": "",
        "options": options, "preflight": pre, "result": None, "steps": steps, "logs": [], "error": None, "isSeed": False,
        "_userId": uid, "_createdTs": time.time(),
        "_source": {"url": "", "kind": "book", "source_id": Path(orig_name).stem, "filename": orig_name, "mode": mode_val},
        "_pipeline": "book", "_workDir": str(work_dir), "_outDir": str(out_dir), "_archiveDir": str(archive_dir),
        "_uploadPath": str(upload_path), "_cleanupWorkDir": True, "_cancel": False, "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options(note_options, "book", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    return _register_task(task, user, f"创建电子书任务 {tid} · {orig_name} · {mode_val}")


# ---------------- Phase 2: RSS / news ----------------

@app.post("/api/rss/preflight")
async def api_rss_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写 RSS / Atom 订阅源链接或新闻文章链接")
    try:
        return await asyncio.to_thread(rss_service.preflight_rss, url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"订阅源预检失败：{exc}")


@app.post("/api/rss/tasks")
async def api_create_rss_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写 RSS / Atom 订阅源链接或新闻文章链接")
    try:
        limit = max(1, min(rss_service.MAX_ARTICLES, int((body or {}).get("limit") or 3)))
    except Exception:
        limit = 3
    indices_raw = (body or {}).get("indices") or []
    indices: list[int] = []
    if isinstance(indices_raw, list):
        for x in indices_raw[:rss_service.MAX_ARTICLES]:
            try:
                indices.append(int(x))
            except Exception:
                pass
    pre = (body or {}).get("preflight")
    if not isinstance(pre, dict) or not pre.get("ok"):
        try:
            pre = await asyncio.to_thread(rss_service.preflight_rss, url)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"订阅源预检失败：{exc}")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = _new_task_id()
    out_dir = u_out_root / tid
    archive_dir = out_dir / f"{tid}_rss"
    work_dir = u_work_root / tid
    options = {"form": {"url": url, "limit": limit, "note": bool((body or {}).get("note", True)), "longimage": bool((body or {}).get("longimage", True))}}
    steps = build_steps("rss", options)
    title = str(pre.get("feedTitle") or pre.get("title") or "新闻资讯")[:120]
    task = {
        "id": tid, "pluginId": "rss-news", "title": title, "shortTitle": title[:32], "bvid": "", "url": url,
        "kind": "rss", "status": "running", "createdAt": now_text(), "finishedAt": None, "durationText": "",
        "options": options, "preflight": pre, "result": None, "steps": steps, "logs": [], "error": None, "isSeed": False,
        "_userId": uid, "_createdTs": time.time(),
        "_source": {"url": url, "kind": "rss", "source_id": urlparse_host(url) or "rss", "indices": indices},
        "_pipeline": "rss", "_workDir": str(work_dir), "_outDir": str(out_dir), "_archiveDir": str(archive_dir),
        "_cancel": False, "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options((body or {}).get("note_options"), "rss", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    return _register_task(task, user, f"创建资讯任务 {tid} · {title} · 最多 {limit} 篇")


# ---------------- Phase 2: community / forum ----------------

@app.post("/api/community/preflight")
async def api_community_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = _clean_url_input((body or {}).get("url") or "", "请填写社区帖子链接")
    platform = str((body or {}).get("platform") or "auto").strip()
    try:
        return await asyncio.to_thread(community_service.preflight_community, url, platform)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"社区页面预检失败：{exc}")


@app.post("/api/community/tasks")
async def api_create_community_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    raw_url = str(body.get("url") or "").strip()
    platform = str(body.get("platform") or "auto").strip()
    manual_raw = body.get("manual")
    has_manual = isinstance(manual_raw, dict) and bool(str(manual_raw.get("body") or "").strip())
    url = ""
    if raw_url:
        extracted = url_utils.extract_first_url(raw_url)
        if extracted:
            url = extracted
        elif re.match(r"^https?://", raw_url, flags=re.I):
            url = raw_url
        elif not has_manual:
            raise HTTPException(400, "未识别到 http:// 或 https:// 链接，请粘贴包含完整链接的分享文案或手动输入链接")
    manual = None
    if has_manual:
        try:
            mpost = community_service.build_manual_post(
                str(manual_raw.get("title") or ""), str(manual_raw.get("body") or ""), url,
                str(manual_raw.get("platform") or platform), str(manual_raw.get("comments") or ""),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        manual = {
            "title": mpost["title"], "body": str(manual_raw.get("body") or ""), "comments": str(manual_raw.get("comments") or ""),
            "platform": mpost.get("platform_key") or platform,
        }
        pre = {
            "ok": True, "title": mpost["title"], "platform": mpost["platform"], "platform_key": mpost["platform_key"],
            "author": "", "publishDate": "", "wordCount": mpost["content_chars"], "commentCount": mpost["comment_count"],
            "contentPreview": mpost["description"], "manual": True,
        }
    else:
        if not url:
            raise HTTPException(400, "请填写社区帖子链接，或粘贴正文后继续")
        pre = body.get("preflight")
        if not isinstance(pre, dict) or not pre.get("ok"):
            pre = await asyncio.to_thread(community_service.preflight_community, url, platform)
        if not pre.get("ok"):
            raise HTTPException(400, str(pre.get("error") or "自动抓取失败，请检查共享 Cookie 或粘贴正文后继续"))
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = _new_task_id()
    out_dir = u_out_root / tid
    archive_dir = out_dir / f"{tid}_community"
    work_dir = u_work_root / tid
    options = {"form": {"url": url, "platform": platform, "comments": bool(body.get("comments", True)), "note": bool(body.get("note", True)), "longimage": bool(body.get("longimage", True))}}
    steps = build_steps("community", options)
    title = str(pre.get("title") or "社区讨论")[:120]
    task = {
        "id": tid, "pluginId": "community-note", "title": title, "shortTitle": str(pre.get("shortTitle") or title[:32]), "bvid": "", "url": url,
        "kind": "community", "status": "running", "createdAt": now_text(), "finishedAt": None, "durationText": "",
        "options": options, "preflight": pre, "result": None, "steps": steps, "logs": [], "error": None, "isSeed": False,
        "_userId": uid, "_createdTs": time.time(),
        "_source": {"url": url, "kind": "community", "source_id": platform or "auto", "manual": manual},
        "_pipeline": "community", "_workDir": str(work_dir), "_outDir": str(out_dir), "_archiveDir": str(archive_dir),
        "_cancel": False, "_seedFastPath": False,
    }
    _attach_note_options(options, task, _resolve_note_options(body.get("note_options"), "community", uid))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    return _register_task(task, user, f"创建社区任务 {tid} · {pre.get('platform') or ''} · {title}")


@app.post("/api/bili/preflight")
async def api_preflight(request: Request):
    current_user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw_url = str((body or {}).get("url") or "").strip()
    if not raw_url:
        raise HTTPException(400, "请填写 B站链接或 BV 号")
    url = url_utils.extract_first_url(raw_url) or raw_url
    try:
        return await asyncio.to_thread(preflight_url, url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"预检失败：{exc}")


@app.post("/api/bili/tasks")
async def api_create_bili_task(request: Request):
    user = current_user(request)
    _check_user_can_create(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw_url = str((body or {}).get("url") or "").strip()
    keyframe = str((body or {}).get("keyframe") or "").strip()
    if not raw_url:
        raise HTTPException(400, "请填写 B站链接或 BV 号")
    url = url_utils.extract_first_url(raw_url) or raw_url
    if keyframe not in ("on", "off"):
        raise HTTPException(400, "必须先明确选择关键帧视觉理解 on 或 off")
    subdir = str((body or {}).get("subdir") or "").strip()
    if subdir and not re.fullmatch(r"[\u4e00-\u9fa5A-Za-z0-9_-]{0,40}", subdir):
        raise HTTPException(400, "保存子目录名只允许中文、字母、数字、下划线与短横线")
    try:
        src = await asyncio.to_thread(normalize_source, url)
        pre = (body or {}).get("preflight")
        if not pre:
            pre = await asyncio.to_thread(preflight_url, url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"预检失败：{exc}")
    uid = int(user["id"])
    u_work_root, u_out_root = ensure_user_dirs(uid)
    tid = "T-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
    options = {
        "form": {
            "url": url,
            "comments": bool((body or {}).get("comments")),
            "note": bool((body or {}).get("note", True)),
            "longimage": bool((body or {}).get("longimage")),
            "subdir": subdir,
        },
        "keyframe": keyframe,
    }
    out_name = subdir or f"{tid}_{safe_slug(src['source_id'], 'bili', 40)}"
    archive_dir = u_out_root / out_name
    if archive_dir.exists() and subdir:
        archive_dir = u_out_root / f"{subdir}_{tid}"
    out_dir = u_out_root / tid
    work_dir = u_work_root / tid
    steps = build_steps(src["kind"], options)
    seed_fast = (
        src["kind"] == "video" and src["bvid"] == SEED_BVID
        and not options["form"]["comments"] and keyframe != "on"
        and (SEED_DIR / "note.md").exists()
    )
    task = {
        "id": tid,
        "pluginId": "bilibili-extract",
        "title": pre.get("shortTitle") or pre.get("title") or src["source_id"],
        "shortTitle": pre.get("shortTitle") or (pre.get("title") or "")[:30],
        "bvid": pre.get("bvid") or src.get("bvid") or (("OPUS" + src["opus_id"]) if src.get("opus_id") else ""),
        "url": url,
        "kind": src["kind"],
        "status": "running",
        "createdAt": now_text(),
        "finishedAt": None,
        "durationText": "",
        "options": options,
        "preflight": pre,
        "result": None,
        "steps": steps,
        "logs": [],
        "error": None,
        "isSeed": False,
        "_userId": uid,
        "_createdTs": time.time(),
        "_source": src,
        "_workDir": str(work_dir),
        "_outDir": str(out_dir),
        "_archiveDir": str(archive_dir),
        "_cancel": False,
        "_seedFastPath": seed_fast,
    }
    _attach_note_options(
        options, task,
        _resolve_note_options((body or {}).get("note_options"), "article" if src["kind"] == "opus" else "video", uid),
    )
    with TASKS_LOCK:
        _check_user_can_create(user)
        _tasks.insert(0, task)
        auth.save_task(task)
    add_log(task, f"创建任务 {tid} · {task['title']}")
    threading.Thread(target=run_task_worker, args=(tid,), daemon=True).start()
    return public_task(task)


@app.get("/api/tasks/{task_id}/evidence")
def api_task_evidence(task_id: str, request: Request):
    user = current_user(request)
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    items: list[dict[str, Any]] = []
    ad = task.get("_archiveDir")
    idx = Path(ad) / "indexes" / "证据索引.jsonl" if ad else None
    if idx and idx.is_file():
        for line in idx.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            text = auto_note.evidence_text(rec)
            eid = auto_note.evidence_id(rec)
            if not text or not eid:
                continue
            items.append({"eid": eid, "time": auto_note.time_label(rec), "text": text})
    return {"taskId": task_id, "items": items[:300]}


@app.get("/api/tasks/{task_id}/longimage.png")
def api_task_long_image(task_id: str, request: Request):
    user = current_user(request)
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    path_str = task.get("_imagePath")
    if not path_str and task.get("_archiveDir"):
        path_str = str(Path(task["_archiveDir"]) / "图文长图.png")
    if not path_str or not Path(path_str).is_file():
        raise HTTPException(404, "长图尚未生成")
    return FileResponse(path_str, media_type="image/png", filename="图文长图.png")


@app.get("/api/tasks/{task_id}/files/{name}")
def api_task_file(task_id: str, name: str, request: Request):
    user = current_user(request)
    task = get_task_for_user(task_id, user)
    if not task:
        raise HTTPException(404, "任务不存在")
    mapping = {
        "note.md": ("_notePath", "text/markdown; charset=utf-8", "学习笔记.md"),
        "subtitles.txt": ("_subtitlePath", "text/plain; charset=utf-8", "字幕全集.txt"),
        "score.json": ("_scorePath", "application/json; charset=utf-8", "note_score.json"),
        "bundle.zip": ("_zipPath", "application/zip", "产物包.zip"),
    }
    if name not in mapping:
        raise HTTPException(404, "文件不存在")
    key, media, filename = mapping[name]
    if name == "subtitles.txt":
        if task.get("kind") == "audio":
            filename = "录音转写全集.txt"
        elif task.get("kind") == "article":
            filename = "文章正文全集.txt"
    p = task.get(key)
    if not p or not Path(p).is_file():
        raise HTTPException(404, "文件尚未生成")
    return FileResponse(p, media_type=media, filename=filename)


@app.post("/api/bili/login/qr")
def api_login_qr(request: Request):
    require_admin(request)
    try:
        return start_qr_login()
    except Exception as exc:
        raise HTTPException(502, f"生成二维码失败：{exc}")


@app.get("/api/bili/login/status")
def api_login_status(request: Request, token: str = ""):
    require_admin(request)
    if not token:
        raise HTTPException(400, "缺少 token")
    return poll_qr_login(token)


@app.get("/")
def index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse({"error": "frontend not built"}, status_code=500)
    return FileResponse(index_path, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/index.html")
def index_alias():
    return index()


@app.get("/favicon.ico")
def favicon():
    return JSONResponse({}, status_code=204)


from routers import auth as auth_routes

app.include_router(auth_routes.router)


@app.on_event("startup")
def on_startup():
    load_tasks()
    try:
        ensure_seed_assets()
    except Exception as exc:
        log.warning("seed assets init failed: %s", exc)
    log.info("workbench startup, version=%s, tasks=%d, users=%d", APP_VERSION, len(_tasks), len(auth.list_users()))
    try:
        threading.Thread(target=_preload_whisper_if_needed, daemon=True, name="whisper-preload").start()
    except Exception as exc:
        log.warning("whisper preload thread failed: %s", exc)
