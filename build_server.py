#!/usr/bin/env python3
"""Build the server-mode workbench (static/index.html) from server_template.html and local seed data."""
import copy
import json
import pathlib

from preview_samples import PREVIEW_SAMPLES

ROOT = pathlib.Path(__file__).resolve().parent
PROJECT = ROOT.parent
ARCHIVE = PROJECT / "原始材料/BV13UxXzDE6q_13年程序员总结"
NOTE = PROJECT / "13年程序员总结：让你少走10年弯路.md"
SUBTITLE_DIR = ARCHIVE / "subtitles/txt"
LONG_IMAGE_URL = "/api/tasks/T-20261220-001/longimage.png"


def j(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def main():
    template = (ROOT / "server_template.html").read_text(encoding="utf-8")
    note_md = NOTE.read_text(encoding="utf-8")
    subtitle_file = next(SUBTITLE_DIR.glob("*.txt"))
    subtitle_txt = subtitle_file.read_text(encoding="utf-8")
    score = json.loads((ARCHIVE / "metadata/note_score.json").read_text(encoding="utf-8"))

    plugin_paths = sorted((ROOT / "plugins").glob("*/plugin.json"))
    plugins = []
    for p in plugin_paths:
        m = json.loads(p.read_text(encoding="utf-8"))
        if m.get("id") == "bilibili-extract":
            m = copy.deepcopy(m)
            props = m.get("inputSchema", {}).get("properties", {})
            if "longimage" in props:
                props["longimage"]["default"] = True
                props["longimage"]["description"] = "复用 HTML 模板 + 无头 Chrome 渲染高清 PNG 长图"
            if "url" in props:
                props["url"]["placeholder"] = "粘贴 B站视频链接、b23.tv 短链、/opus/ 图文或 BV 号"
        plugins.append(m)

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
        "timestamp": "等待服务器自检",
        "summary": "启动后自动检测服务器能力。",
        "items": [
            {"icon": "⚙️", "name": "核心流程", "status": "ok", "detail": "加载中…", "hint": "bili-note core"},
            {"icon": "🧭", "name": "浏览器 CDP", "status": "ok", "detail": "加载中…", "hint": "Chrome CDP"},
            {"icon": "🌐", "name": "B站登录态", "status": "ok", "detail": "加载中…", "hint": "扫码登录服务器浏览器"},
            {"icon": "🎙️", "name": "本地语音转写", "status": "ok", "detail": "加载中…", "hint": "faster-whisper"},
        ],
    }

    replacements = {
        "__NOTE_MD_JSON__": j(note_md),
        "__SUBTITLE_TXT_JSON__": j(subtitle_txt),
        "__SCORE_JSON__": j(score),
        "__PREFLIGHT_JSON__": j(preflight),
        "__LONG_IMAGE_URL_JSON__": j(LONG_IMAGE_URL),
        "__LONG_IMAGE_URL__": j(LONG_IMAGE_URL),
        "__BUILTIN_PLUGINS_JSON__": j(plugins),
        "__ENV_DATA_JSON__": j(env_data),
    }
    # The placeholder is used both in an HTML src attribute and as a JS string
    # literal; substitute the attribute context with a raw URL first.
    raw_url = LONG_IMAGE_URL.replace('&', '&amp;').replace('"', '&quot;')
    template = template.replace('src="__LONG_IMAGE_URL__"', f'src="{raw_url}"')
    for key, value in replacements.items():
        template = template.replace(key, value)

    # Inject the phase-2 demo payload used by the four "界面预览" plugins.
    preview_script = f"<script>window.__PREVIEW_SAMPLES__ = {j(PREVIEW_SAMPLES)};</script>\n<script>\n/* ================= 内嵌数据"
    if "<script>\n/* ================= 内嵌数据" not in template:
        raise SystemExit("main script anchor not found")
    template = template.replace("<script>\n/* ================= 内嵌数据", preview_script, 1)

    out = ROOT / "server_index.html"
    out.write_text(template, encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes), {len(plugins)} plugins")


if __name__ == "__main__":
    main()