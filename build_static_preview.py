#!/usr/bin/env python3
"""Build the static interface preview (index.html) for doubao-html hosting.

The hosted preview is a single self-contained HTML file: it bypasses the auth
gate and shows the phase-1 interface (B站示例 / 录音转笔记 / 网页文章).
Real audio transcription, article fetching and DeepSeek notes require the
FastAPI backend (server_index.html + server_app/).
"""
import json
import pathlib

from preview_samples import PREVIEW_SAMPLES

ROOT = pathlib.Path(__file__).resolve().parent
PROJECT = ROOT.parent
ARCHIVE = PROJECT / "原始材料/BV13UxXzDE6q_13年程序员总结"
NOTE = PROJECT / "13年程序员总结：让你少走10年弯路.md"
SUBTITLE_DIR = ARCHIVE / "subtitles/txt"
LONG_IMAGE_URL = "https://media.doubao.com/space/api/box/stream/download/all_by_mount_point/Z6Btb1SsroVZ1KxUhJicVi6mnhf"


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
        if m.get("id") in ("video-note", "book-note", "rss-news", "community-note"):
            # Static hosted demo keeps the four phase-2 plugins as interface previews.
            m = dict(m)
            m["status"] = "coming_soon"
            m["preview"] = True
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
        "timestamp": "静态界面预览",
        "summary": "当前版本为静态界面预览；B站示例、一期入口与二期四类新来源界面可体验，真实抓取、转写与 DeepSeek 笔记需要服务器后端。",
        "items": [
            {"icon": "⚙️", "name": "核心流程", "status": "ok", "detail": "元数据解析、归档、预算与评分脚本正常。", "hint": "bili-note core · Python 3.12"},
            {"icon": "📥", "name": "公开字幕 / 图文 / 评论 / 归档", "status": "ok", "detail": "示例归档数据已内置，可直接查看。", "hint": "extract_bilibili / archive_bili_materials"},
            {"icon": "🌐", "name": "浏览器 AI 字幕（B站登录态）", "status": "ok", "detail": "示例视频使用内置字幕归档。", "hint": "Chrome CDP"},
            {"icon": "🧭", "name": "浏览器 CDP", "status": "ok", "detail": "示例长图与提取结果已内置。", "hint": "Chrome/146"},
            {"icon": "🎙️", "name": "录音文件转写", "status": "ok", "detail": "界面与上传入口已就绪；真实转写需连接服务器后端。", "hint": "faster-whisper small · ffmpeg"},
            {"icon": "📄", "name": "网页 / 公众号文章提取", "status": "ok", "detail": "预检与生成界面已就绪；真实抓取需连接服务器后端。", "hint": "公网安全抓取 · 正文清洗"},
            {"icon": "🧠", "name": "DeepSeek 证据化笔记", "status": "ok", "detail": "界面与评分展示已就绪；需在服务器端配置 API Key。", "hint": "OpenAI 兼容接口"},
            {"icon": "✅", "name": "示例与长图", "status": "ok", "detail": "示例任务、学习笔记、评分与高清长图可直接查看。", "hint": "内嵌示例数据"},
            {"icon": "📺", "name": "视频 / 播客适配器（界面预览）", "status": "ok", "detail": "输入表单、模拟步骤与示例笔记已就绪；真实提取待接入后端。", "hint": "yt-dlp · faster-whisper"},
            {"icon": "📚", "name": "书籍 / 电子书适配器（界面预览）", "status": "ok", "detail": "拆书交互与章节化示例已就绪；真实解析与 DeepSeek 拆书待接入后端。", "hint": "EPUB · PDF · 章节证据"},
            {"icon": "📰", "name": "新闻资讯 / RSS 适配器（界面预览）", "status": "ok", "detail": "RSS 输入与多篇汇总示例已就绪；真实抓取待接入后端。", "hint": "feedparser · 正文提取"},
            {"icon": "💬", "name": "问答社区 / 论坛适配器（界面预览）", "status": "ok", "detail": "社区链接与评论证据示例已就绪；真实抓取待接入后端。", "hint": "知乎 · 微博 · 小红书"},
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

    # Static hosting has no FastAPI backend: skip login/auth bootstrap and show
    # the workbench in local preview mode.
    old_init = """(async function init(){
  await loadAuthStatus();
  try{
    const me = await apiJSON('/api/auth/me');
    CURRENT_USER = me.user || null;
    hideAuthGate();
  }catch(e){
    CURRENT_USER = null;
    showAuthGate();
    return;
  }
  await bootstrapServer();
  const params = new URLSearchParams(location.search);
  if(params.get('view') === 'sample'){ showSampleResult(); return; }
  render();
})();"""
    new_init = """(async function init(){
  SERVER_MODE = false;
  CURRENT_USER = null;
  LOGGED_IN = false;
  hideAuthGate();
  const params = new URLSearchParams(location.search);
  if(params.get('view') === 'sample'){ showSampleResult(); return; }
  render();
})();"""
    if old_init not in template:
        raise SystemExit("init block not found in server_template.html")
    template = template.replace(old_init, new_init)

    # Inject phase-2 demo payload before the main script block.
    preview_script = f"<script>window.__PREVIEW_SAMPLES__ = {j(PREVIEW_SAMPLES)};</script>\n<script>\n/* ================= 内嵌数据"
    if "<script>\n/* ================= 内嵌数据" not in template:
        raise SystemExit("main script anchor not found")
    template = template.replace("<script>\n/* ================= 内嵌数据", preview_script, 1)

    # Add a clear preview notice on the home view only.
    notice = """  <div class="rec-box" style="margin-bottom:16px"><span class="rec-ic">ℹ️</span><div><b>当前为静态界面预览：</b>B站示例、录音转笔记、网页 / 公众号文章可直接体验；二期新增「视频 / 播客、书籍 / 电子书、新闻 RSS、问答社区」四类功能界面预览与示例笔记，真实抓取、转写和 DeepSeek 笔记需连接服务器后端后运行。</div></div>

  <div class="stats-row">"""
    if "  <div class=\"stats-row\">" not in template:
        raise SystemExit("stats-row anchor not found")
    template = template.replace("  <div class=\"stats-row\">", notice, 1)

    out = ROOT / "index.html"
    out.write_text(template, encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes), {len(plugins)} plugins")


if __name__ == "__main__":
    main()