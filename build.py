#!/usr/bin/env python3
"""Rebuild standalone index.html from template.html using self-contained data.

The sample note/subtitle/score/preflight and long-image URL are read from the
committed index.html itself, so a fresh clone can rebuild without the author's
local source materials directory.
"""
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent
BUILT = ROOT / "index.html"


def j(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def grab(old: str, pattern: str, label: str) -> str:
    m = re.search(pattern, old, flags=re.M)
    if not m:
        raise SystemExit(f"cannot find embedded {label} in {BUILT.name}; restore index.html from git first")
    return m.group(1)


def main():
    template = (ROOT / "template.html").read_text(encoding="utf-8")
    old = BUILT.read_text(encoding="utf-8") if BUILT.exists() else ""
    plugin_paths = sorted((ROOT / "plugins").glob("*/plugin.json"))
    plugins = [json.loads(p.read_text(encoding="utf-8")) for p in plugin_paths]
    replacements = {
        "__NOTE_MD_JSON__": grab(old, r"^let NOTE_MD = (.*);\r?$", "NOTE_MD"),
        "__SUBTITLE_TXT_JSON__": grab(old, r"^let SUBTITLE_TXT = (.*);\r?$", "SUBTITLE_TXT"),
        "__SCORE_JSON__": grab(old, r"^let SAMPLE_SCORE = (.*);\r?$", "SAMPLE_SCORE"),
        "__PREFLIGHT_JSON__": grab(old, r"^let SAMPLE_PREFLIGHT = (.*);\r?$", "SAMPLE_PREFLIGHT"),
        "__LONG_IMAGE_URL__": grab(old, r"^let LONG_IMAGE_URL = (.*);\r?$", "LONG_IMAGE_URL"),
        "__ENV_DATA_JSON__": grab(old, r"^let ENV_DATA = (.*);\r?$", "ENV_DATA"),
        "__BUILTIN_PLUGINS_JSON__": j(plugins),
    }
    raw_url = replacements["__LONG_IMAGE_URL__"].strip().strip('"')
    template = template.replace('src="__LONG_IMAGE_URL__"', f'src="{raw_url}"')
    for key, value in replacements.items():
        template = template.replace(key, value)
    BUILT.write_text(template, encoding="utf-8")
    print(f"wrote {BUILT} ({BUILT.stat().st_size} bytes), {len(plugins)} plugins")


if __name__ == "__main__":
    main()