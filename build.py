#!/usr/bin/env python3
"""Build the single-file workbench (index.html) from template.html and local data."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent
PROJECT = ROOT.parent
ARCHIVE = PROJECT / "原始材料/BV13UxXzDE6q_13年程序员总结"
NOTE = PROJECT / "13年程序员总结：让你少走10年弯路.md"
SUBTITLE_DIR = ARCHIVE / "subtitles/txt"
LONG_IMAGE_URL = "https://media.doubao.com/space/api/box/stream/download/all_by_mount_point/KLi9beCklo3FBlxtSszcyp4EnRh"


def j(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def main():
    template = (ROOT / "template.html").read_text(encoding="utf-8")
    note_md = NOTE.read_text(encoding="utf-8")
    subtitle_file = next(SUBTITLE_DIR.glob("*.txt"))
    subtitle_txt = subtitle_file.read_text(encoding="utf-8")
    score = json.loads((ARCHIVE / "metadata/note_score.json").read_text(encoding="utf-8"))

    plugin_paths = sorted((ROOT / "plugins").glob("*/plugin.json"))
    plugins = [json.loads(p.read_text(encoding="utf-8")) for p in plugin_paths]

    preflight = {
        "bvid": "BV13UxXzDE6q",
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
        "subtitleSource": "网页 AI 字幕（ai-zh）",
        "subtitleLines": 295,
        "subtitleChars": 2786,
        "density": 322.7,
        "evidenceBlocks": 22,
        "risk": "low",
        "recommendation": "关闭关键帧视觉理解",
        "reason": "字幕密度 322.7 字/分钟、证据分块完整，未发现明显画面依赖风险。",
    }

    env_data = {
        "timestamp": "2026-12-20 14:41:08",
        "summary": "核心流程、字幕、浏览器 CDP、本地转写模型与测试套件全部通过（check_environment.py --json）。",
        "items": [
            {"icon": "⚙️", "name": "核心流程", "status": "ok", "detail": "元数据解析、归档、预算与评分脚本正常。", "hint": "bili-note core · Python 3.12"},
            {"icon": "📥", "name": "公开字幕 / 图文 / 评论 / 归档", "status": "ok", "detail": "公开接口可用，已补 buvid Cookie 以规避 412 风控。", "hint": "extract_bilibili / archive_bili_materials"},
            {"icon": "🌐", "name": "浏览器 AI 字幕（B站登录态）", "status": "ok", "detail": "云电脑浏览器已登录 B站，可获取 ai-zh 字幕。", "hint": "Chrome CDP · 重启实例后需重新扫码"},
            {"icon": "🧭", "name": "浏览器 CDP", "status": "ok", "detail": "127.0.0.1:9222 可连接，页面操控与截图正常。", "hint": "Chrome/146 · /runtime/aio/app-data/browser"},
            {"icon": "🧠", "name": "Qwen3-ASR（0.6B）", "status": "ok", "detail": "CPU bfloat16 模式转写通过（166 秒音频约 1.5 分钟）。", "hint": "模型缓存 1.88 GB · 串行执行防 OOM"},
            {"icon": "🎙️", "name": "faster-whisper", "status": "ok", "detail": "base / small 模型已就绪，用作外语与备用转写。", "hint": "av 16.1.0 · 约 605 MB 缓存"},
            {"icon": "🖼️", "name": "关键帧视觉抽取", "status": "ok", "detail": "ffmpeg 可抽帧，最多 12 帧生成 4×3 联系图。", "hint": "extract_video_keyframes.py"},
            {"icon": "✅", "name": "测试套件", "status": "ok", "detail": "技能自带 pytest 用例全部通过。", "hint": "49 passed · 2026-12-20"},
        ],
    }

    replacements = {
        "__NOTE_MD_JSON__": j(note_md),
        "__SUBTITLE_TXT_JSON__": j(subtitle_txt),
        "__SCORE_JSON__": j(score),
        "__PREFLIGHT_JSON__": j(preflight),
        "__LONG_IMAGE_URL__": j(LONG_IMAGE_URL),
        "__BUILTIN_PLUGINS_JSON__": j(plugins),
        "__ENV_DATA_JSON__": j(env_data),
    }
    for key, value in replacements.items():
        template = template.replace(key, value)

    out = ROOT / "index.html"
    out.write_text(template, encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes), {len(plugins)} plugins")


if __name__ == "__main__":
    main()