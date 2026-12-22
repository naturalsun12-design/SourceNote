#!/usr/bin/env python3
"""Rebuild server_index.html from server_template.html using self-contained data.

The sample note/subtitle/score/preflight data is embedded in the committed
server_index.html itself (no machine-specific external paths required), so a
fresh clone can rebuild the server frontend without author-local files.
"""
import copy
import json
import pathlib
import re

from preview_samples import PREVIEW_SAMPLES

ROOT = pathlib.Path(__file__).resolve().parent
BUILT = ROOT / "server_index.html"


def j(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def grab(old: str, pattern: str, label: str) -> str:
    m = re.search(pattern, old, flags=re.M)
    if not m:
        raise SystemExit(f"cannot find embedded {label} in {BUILT.name}; restore server_index.html from git first")
    return m.group(1)


def main():
    template = (ROOT / "server_template.html").read_text(encoding="utf-8")
    old = BUILT.read_text(encoding="utf-8") if BUILT.exists() else ""

    replacements = {
        "__NOTE_MD_JSON__": grab(old, r"^let NOTE_MD = (.*);\r?$", "NOTE_MD"),
        "__SUBTITLE_TXT_JSON__": grab(old, r"^let SUBTITLE_TXT = (.*);\r?$", "SUBTITLE_TXT"),
        "__SCORE_JSON__": grab(old, r"^let SAMPLE_SCORE = (.*);\r?$", "SAMPLE_SCORE"),
        "__PREFLIGHT_JSON__": grab(old, r"^let SAMPLE_PREFLIGHT = (.*);\r?$", "SAMPLE_PREFLIGHT"),
        "__LONG_IMAGE_URL__": grab(old, r"^let LONG_IMAGE_URL = (.*);\r?$", "LONG_IMAGE_URL"),
        "__ENV_DATA_JSON__": grab(old, r"^let ENV_DATA = (.*);\r?$", "ENV_DATA"),
    }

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
    replacements["__BUILTIN_PLUGINS_JSON__"] = j(plugins)

    raw_url = replacements["__LONG_IMAGE_URL__"].strip().strip('"')
    escaped_url = raw_url.replace("&", "&amp;").replace('"', "&quot;")
    template = template.replace('src="__LONG_IMAGE_URL__"', f'src="{escaped_url}"')
    for key, value in replacements.items():
        template = template.replace(key, value)

    preview_script = f"<script>window.__PREVIEW_SAMPLES__ = {j(PREVIEW_SAMPLES)};</script>\n<script>\n/* ================= 内嵌数据"
    anchor = "<script>\n/* ================= 内嵌数据"
    if anchor not in template:
        raise SystemExit("main script anchor not found")
    if "__PREVIEW_SAMPLES__" not in template:
        template = template.replace(anchor, preview_script, 1)

    BUILT.write_text(template, encoding="utf-8")
    print(f"wrote {BUILT} ({BUILT.stat().st_size} bytes), {len(plugins)} plugins")


if __name__ == "__main__":
    main()