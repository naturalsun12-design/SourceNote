#!/usr/bin/env python3
"""Render a Markdown note into a long PNG image using HTML + headless Chrome CDP."""
from __future__ import annotations

import base64
import html as html_lib
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import os

CDP_BASE = os.environ.get("WORKBENCH_CDP_BASE", "http://127.0.0.1:9222")


def esc(s: str) -> str:
    return html_lib.escape(str(s or ""), quote=True)


def _safe_link(m):
    label, url = m.group(1), html_lib.unescape(m.group(2)).strip()
    if not re.match(r"^https?://", url, flags=re.I):
        return label
    return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'


def inline_md(s: str) -> str:
    s = esc(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _safe_link, s)
    s = re.sub(r"\[(\d+)\]", r'<sup class="ref">[\1]</sup>', s)
    return s


def md_to_html(md: str) -> tuple[str, list[tuple[str, str]]]:
    """Return (body_html, headings) where headings is [(tag, text)]."""
    lines = str(md or "").replace("\r", "").split("\n")
    out: list[str] = []
    headings: list[tuple[str, str]] = []
    para: list[str] = []
    list_type: str | None = None
    in_code = False
    code_buf: list[str] = []

    def flush_para():
        nonlocal para
        if para:
            out.append(f"<p>{inline_md(' '.join(para))}</p>")
            para = []

    def close_list():
        nonlocal list_type
        if list_type:
            out.append(f"</{list_type}>")
            list_type = None

    for raw in lines:
        line = raw.strip()
        if line.startswith("```"):
            flush_para(); close_list()
            if in_code:
                out.append("<pre><code>" + esc("\n".join(code_buf)) + "</code></pre>")
                code_buf = []; in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue
        if not line:
            flush_para(); close_list(); continue
        if re.match(r"^\[\d+\]:\s", line):
            continue
        m = re.match(r"^(#{1,3})\s+(.*)$", line)
        if m:
            flush_para(); close_list()
            level = len(m.group(1))
            text = m.group(2).strip()
            headings.append((f"h{level}", text))
            if level == 1:
                continue  # title rendered in hero
            out.append(f"<h{level}>{inline_md(text)}</h{level}>")
            continue
        if line.startswith("---"):
            flush_para(); close_list(); out.append("<hr>"); continue
        ul = re.match(r"^[-*]\s+(.*)$", line)
        ol = re.match(r"^\d+\.\s+(.*)$", line)
        if ul or ol:
            flush_para()
            want = "ul" if ul else "ol"
            if list_type != want:
                close_list(); list_type = want; out.append(f"<{want}>")
            out.append(f"<li>{inline_md((ul or ol).group(1))}</li>")
            continue
        if line.startswith("> "):
            flush_para(); close_list()
            out.append(f"<blockquote>{inline_md(line[2:])}</blockquote>")
            continue
        flush_para(); para.append(line)
    flush_para(); close_list()
    if in_code and code_buf:
        out.append("<pre><code>" + esc("\n".join(code_buf)) + "</code></pre>")
    return "\n".join(out), headings


def build_html(md: str, meta: dict[str, Any] | None = None) -> str:
    meta = meta or {}
    body, headings = md_to_html(md)
    title = ""
    for tag, text in headings:
        if tag == "h1":
            title = text
            break
    if not title:
        title = "学习笔记"
    meta_bits = []
    if meta.get("up"):
        meta_bits.append(f"UP：{meta['up']}")
    if meta.get("byline"):
        meta_bits.append(str(meta["byline"]))
    if meta.get("source"):
        meta_bits.append(f"原文：{meta['source']}")
    if meta.get("bvid"):
        meta_bits.append(f"视频链接：https://b23.tv/{meta['bvid']}")
    if meta.get("duration"):
        meta_bits.append(f"时长 {meta['duration']}")
    if meta.get("published"):
        meta_bits.append(meta["published"])
    if meta.get("generated_at"):
        meta_bits.append(f"生成时间 {meta['generated_at']}")
    meta_line = " · ".join(str(x) for x in meta_bits if x)
    stats = []
    if meta.get("views"):
        stats.append(f"播放 {meta['views']:,}")
    if meta.get("likes"):
        stats.append(f"点赞 {meta['likes']:,}")
    if meta.get("evidence_count"):
        stats.append(f"证据块 {meta['evidence_count']}")
    if meta.get("note_chars"):
        stats.append(f"笔记字数 {meta['note_chars']}")
    stats_html = "".join(f'<span class="stat">{esc(s)}</span>' for s in stats)

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=892, initial-scale=1">
<style>
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;background:#eef1f5;}}
body{{font-family:"Noto Sans CJK SC","Noto Sans SC","Source Han Sans SC","PingFang SC","Microsoft YaHei",sans-serif;color:#1f2937;-webkit-font-smoothing:antialiased;}}
.page{{width:892px;margin:0 auto;background:#fff;}}
.hero{{padding:52px 56px 24px;border-bottom:1px solid #e8edf3;}}
.hero h1{{font-size:38px;line-height:1.25;font-weight:900;margin:0 0 14px;color:#0f172a;letter-spacing:-0.5px;}}
.meta{{font-size:13px;color:#7c8798;line-height:1.7;margin-bottom:8px;}}
.stats{{display:flex;gap:10px;flex-wrap:wrap;margin-top:6px;}}
.stat{{font-size:12px;color:#64748b;background:#f5f7fa;border:1px solid #e6ebf2;border-radius:999px;padding:4px 12px;}}
.content{{padding:8px 56px 42px;}}
h2{{font-size:25px;font-weight:900;line-height:1.35;margin:36px 0 16px;padding-bottom:12px;border-bottom:1px solid #e8edf3;color:#0f172a;letter-spacing:-0.2px;}}
h3{{font-size:18px;font-weight:800;margin:24px 0 10px;color:#162033;}}
p{{font-size:16px;line-height:1.9;margin:0 0 14px;color:#273244;}}
ul,ol{{margin:0 0 16px;padding-left:26px;}}
li{{font-size:16px;line-height:1.85;margin:8px 0;color:#273244;}}
li::marker{{color:#4f7cff;font-weight:700;}}
blockquote{{margin:14px 0;padding:14px 18px;background:#f5f7fb;border-left:4px solid #4f7cff;border-radius:8px;color:#42526b;font-size:14px;line-height:1.75;}}
blockquote p{{margin:0;font-size:14px;color:#42526b;}}
hr{{border:0;border-top:1px solid #e8edf3;margin:24px 0;}}
code{{font-family:"JetBrains Mono","SFMono-Regular",Consolas,monospace;font-size:13.5px;background:#f1f5f9;padding:2px 5px;border-radius:4px;color:#0f172a;}}
pre{{background:#0f172a;color:#e2e8f0;padding:16px 18px;border-radius:10px;overflow:hidden;white-space:pre-wrap;word-break:break-word;}}
pre code{{background:transparent;color:inherit;padding:0;}}
sup.ref{{color:#e5484d;font-size:10.5px;font-weight:800;margin-left:2px;vertical-align:super;}}
a{{color:#2f6fed;text-decoration:none;}}
strong{{font-weight:800;color:#111827;}}
.footer{{padding:18px 56px 26px;border-top:1px solid #e8edf3;color:#94a3b8;font-size:12px;line-height:1.7;background:#fbfcfe;}}
</style></head>
<body><div class="page">
  <header class="hero">
    <h1>{esc(title)}</h1>
    {f'<div class="meta">{esc(meta_line)}</div>' if meta_line else ''}
    {f'<div class="stats">{stats_html}</div>' if stats_html else ''}
  </header>
  <main class="content">{body}</main>
  <footer class="footer">由 AI 能力工作台 · bili-note 服务器后端自动整理生成 · 证据可回到原始归档回查</footer>
</div></body></html>"""


def http_json(url: str, method: str = "GET", timeout: float = 10.0):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def close_tab(tab_id: str) -> None:
    try:
        urllib.request.urlopen(f"{CDP_BASE}/json/close/{tab_id}", timeout=5).read()
    except Exception:
        pass


def capture_with_cdp(html_path: Path, out_png: Path) -> tuple[int, int]:
    import websocket  # type: ignore

    target = http_json(f"{CDP_BASE}/json/new?about:blank", method="PUT")
    tab_id = target.get("id")
    ws_url = target.get("webSocketDebuggerUrl")
    if not tab_id or not ws_url:
        raise RuntimeError("CDP 没有返回有效的页面 WebSocket 地址")
    ws = websocket.create_connection(ws_url, timeout=45, suppress_origin=True)
    seq = 0

    def call(method: str, params: dict[str, Any] | None = None, timeout: float = 45.0) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        cid = seq
        ws.settimeout(timeout)
        ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            raw = ws.recv()
            if not raw:
                raise RuntimeError("CDP WebSocket 提前关闭")
            msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if msg.get("id") != cid:
                continue
            if msg.get("error"):
                raise RuntimeError(f"CDP {method} 失败：{msg['error']}")
            return msg.get("result") or {}

    try:
        call("Emulation.setDeviceMetricsOverride", {"width": 892, "height": 1200, "deviceScaleFactor": 2, "mobile": False})
        file_url = html_path.resolve().as_uri()
        call("Page.navigate", {"url": file_url})
        # wait for load and fonts
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                res = call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})
                if res.get("result", {}).get("value") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.35)
        call("Runtime.evaluate", {"expression": "document.fonts && document.fonts.ready ? document.fonts.ready.then(()=>true) : true", "awaitPromise": True, "returnByValue": True})
        time.sleep(0.4)
        res = call("Runtime.evaluate", {"expression": "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight, 400)", "returnByValue": True})
        height_css = int(res.get("result", {}).get("value") or 1200)
        # keep output under ~32000 px tall; scale down slightly for very long notes
        if height_css * 2 > 32000:
            scale = max(1.0, 32000 / height_css) / 2
            call("Emulation.setDeviceMetricsOverride", {"width": 892, "height": 1200, "deviceScaleFactor": round(scale, 2), "mobile": False})
            time.sleep(0.2)
        shot = call("Page.captureScreenshot", {
            "format": "png",
            "captureBeyondViewport": True,
            "fromSurface": True,
            "clip": {"x": 0, "y": 0, "width": 892, "height": height_css, "scale": 1},
        }, timeout=90)
        data = base64.b64decode(shot.get("data") or "")
        if not data:
            raise RuntimeError("CDP 截图返回为空")
        out_png.parent.mkdir(parents=True, exist_ok=True)
        out_png.write_bytes(data)
    finally:
        try:
            ws.close()
        except Exception:
            pass
        close_tab(tab_id)
    try:
        from PIL import Image
        with Image.open(out_png) as im:
            return im.width, im.height
    except Exception:
        return 0, 0


def render_long_image(md: str, out_png: Path, meta: dict[str, Any] | None = None, html_path: Path | None = None) -> dict[str, Any]:
    out_png = Path(out_png)
    html_path = Path(html_path) if html_path else out_png.with_suffix(".html")
    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(build_html(md, meta), encoding="utf-8")
    width, height = capture_with_cdp(html_path, out_png)
    return {"png": str(out_png), "html": str(html_path), "width": width, "height": height}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--note", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--meta", help="JSON string metadata")
    args = ap.parse_args()
    md_text = Path(args.note).read_text(encoding="utf-8")
    meta = json.loads(args.meta) if args.meta else {}
    print(json.dumps(render_long_image(md_text, Path(args.out), meta), ensure_ascii=False, indent=2))