#!/usr/bin/env python3
"""E-book / document adapter for the AI workbench (phase 2).

Supports EPUB, text-layer PDF, TXT and Markdown. Produces chapter-level
BOOK-E evidence blocks, budget, and feeds the unified note pipeline.
"""
from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from bs4 import BeautifulSoup

import content_service as content

ALLOWED_BOOK_EXTS = {".epub", ".pdf", ".txt", ".md"}
MAX_BOOK_BYTES = 50 * 1024 * 1024
MAX_PDF_PAGES = 1000
MAX_BOOK_CHARS = 1_200_000
MAX_CHAPTERS = 300


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\xa0", " ")).strip()


def validate_book_file(path: Path, orig_name: str) -> str:
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_BOOK_EXTS:
        raise ValueError("仅支持 EPUB / PDF（文字版）/ TXT / Markdown 电子书文件")
    if not path.is_file():
        raise ValueError("找不到上传的电子书文件")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("上传的文件为空")
    if size > MAX_BOOK_BYTES:
        raise ValueError("电子书文件超过 50MB 上限")
    with path.open("rb") as f:
        head = f.read(16)
    if ext == ".pdf":
        if not head.startswith(b"%PDF"):
            raise ValueError("文件内容不是有效的 PDF")
    elif ext == ".epub":
        if not head.startswith(b"PK"):
            raise ValueError("文件内容不是有效的 EPUB（ZIP）")
        try:
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
                if "META-INF/container.xml" not in names and not any(n.lower().endswith(".opf") for n in names):
                    raise ValueError("EPUB 缺少容器 / OPF 元数据文件")
        except zipfile.BadZipFile as exc:
            raise ValueError("EPUB 文件损坏，无法解析") from exc
    else:
        try:
            head.decode("utf-8")
        except Exception:
            try:
                head.decode("gb18030")
            except Exception as exc:
                raise ValueError("文本文件编码无法识别") from exc
    return ext


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_text_chapters(text: str, default_title: str = "正文") -> list[dict[str, Any]]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = text.split("\n")
    chapters: list[dict[str, Any]] = []
    cur_title = default_title
    cur_lines: list[str] = []

    def flush() -> None:
        nonlocal cur_lines, cur_title
        body = "\n".join(cur_lines).strip()
        if body:
            chapters.append({"title": cur_title[:90] or default_title, "text": body, "location": ""})
        cur_lines = []

    heading_re = re.compile(r"^(#{1,3}\s+.+|第[一二三四五六七八九十百零\d]{1,6}[章卷篇部节][^\n]{0,40})$")
    for ln in lines:
        if heading_re.match(ln.strip()) and len(ln.strip()) <= 70:
            if cur_lines and len("\n".join(cur_lines).strip()) > 80:
                flush()
            cur_title = re.sub(r"^#{1,6}\s*", "", ln.strip())
            continue
        cur_lines.append(ln)
    flush()
    if not chapters:
        chapters = []
        # No headings: split by ~6000 chars on paragraph boundaries.
        chunks = re.split(r"\n\s*\n", text.strip())
        cur = []
        cur_len = 0
        idx = 1
        for p in chunks:
            if not p.strip():
                continue
            if cur and cur_len + len(p) > 6000:
                chapters.append({"title": f"第 {idx} 节", "text": "\n\n".join(cur), "location": ""})
                idx += 1
                cur, cur_len = [], 0
            cur.append(p.strip())
            cur_len += len(p)
        if cur:
            chapters.append({"title": f"第 {idx} 节", "text": "\n\n".join(cur), "location": ""})
    return chapters


def parse_epub(path: Path) -> dict[str, Any]:
    import xml.etree.ElementTree as ET

    chapters: list[dict[str, Any]] = []
    title = path.stem
    author = ""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            container = zf.read("META-INF/container.xml").decode("utf-8", errors="replace")
            crop = ET.fromstring(container)
            rootfile = ""
            for el in crop.iter():
                if el.tag.rsplit("}", 1)[-1] == "rootfile":
                    rootfile = el.attrib.get("full-path") or ""
                    break
            if not rootfile:
                rootfile = next((n for n in names if n.lower().endswith(".opf")), "")
            if not rootfile or rootfile not in names:
                raise ValueError("EPUB 缺少 OPF 文件")
            base_dir = rootfile.rsplit("/", 1)[0] if "/" in rootfile else ""
            opf_raw = zf.read(rootfile)
            opf = ET.fromstring(opf_raw)
            manifest: dict[str, dict[str, str]] = {}
            spine_ids: list[str] = []
            for el in opf.iter():
                tag = el.tag.rsplit("}", 1)[-1]
                if tag == "title" and (el.text or "").strip() and title == path.stem:
                    title = (el.text or "").strip()
                elif tag == "creator" and (el.text or "").strip() and not author:
                    author = (el.text or "").strip()
                elif tag == "item":
                    iid = el.attrib.get("id") or ""
                    href = el.attrib.get("href") or ""
                    if iid and href:
                        manifest[iid] = {"href": href, "media-type": el.attrib.get("media-type") or ""}
                elif tag == "itemref":
                    idref = el.attrib.get("idref") or ""
                    if idref:
                        spine_ids.append(idref)
            order = [(iid, manifest.get(iid)) for iid in spine_ids] or list(manifest.items())
            for iid, item in order:
                if not item:
                    continue
                href = unquote(item["href"])
                mtype = item.get("media-type") or ""
                if mtype and "html" not in mtype and "xml" not in mtype:
                    continue
                full = f"{base_dir}/{href}" if base_dir else href
                full = re.sub(r"^\./", "", full)
                if full not in names:
                    cand = [n for n in names if n.endswith("/" + href) or n == href]
                    if not cand:
                        continue
                    full = cand[0]
                try:
                    raw = zf.read(full)
                except Exception:
                    continue
                soup = BeautifulSoup(raw, "html.parser")
                for bad in soup(["script", "style", "nav", "header", "footer"]):
                    bad.decompose()
                ch_title = ""
                h = soup.find(["h1", "h2", "h3", "title"])
                if h:
                    ch_title = _norm(h.get_text(" "))
                body = soup.body or soup
                paras = [_norm(p.get_text(" ")) for p in body.find_all(["p", "li", "blockquote", "h1", "h2", "h3", "h4"])]
                paras = [p for p in paras if p]
                text = "\n".join(paras) if paras else _norm(body.get_text("\n"))
                if len(re.sub(r"\s+", "", text)) < 30:
                    continue
                if not ch_title:
                    ch_title = f"第 {len(chapters)+1} 章"
                chapters.append({"title": ch_title[:90], "text": text, "location": full})
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"EPUB 解析失败：{str(exc)[:160]}") from exc
    if not chapters:
        raise ValueError("EPUB 中没有读取到可用的正文章节")
    return {"title": title, "author": author, "format": "EPUB", "chapters": chapters, "pages": 0}


def parse_pdf(path: Path) -> dict[str, Any]:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:
        raise RuntimeError("服务器未安装 PDF 解析组件（pypdf）") from exc
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise ValueError("PDF 文件损坏或已加密，无法解析") from exc
    try:
        if reader.is_encrypted:
            try:
                if reader.decrypt("") == 0:
                    raise ValueError("PDF 已加密，无法读取，请上传未加密的文件")
            except ValueError:
                raise
            except Exception:
                raise ValueError("PDF 已加密，无法读取，请上传未加密的文件")
    except ValueError:
        raise
    pages = list(reader.pages)
    page_count = len(pages)
    if page_count == 0:
        raise ValueError("PDF 没有页面内容")
    if page_count > MAX_PDF_PAGES:
        raise ValueError(f"PDF 页数 {page_count} 超过 1000 页上限，请拆分后上传")
    meta = reader.metadata or {}
    title = _norm(str(meta.get("/Title") or "")) or path.stem
    author = _norm(str(meta.get("/Author") or ""))
    page_texts: list[str] = []
    total_raw = 0
    for i, pg in enumerate(pages, 1):
        try:
            t = pg.extract_text() or ""
        except Exception:
            t = ""
        t = t.replace("\x00", " ").strip()
        total_raw += len(re.sub(r"\s+", "", t))
        page_texts.append(t)
    if total_raw < 150:
        raise ValueError("PDF 未检测到文字层（可能是扫描版或纯图片），本期暂不支持 OCR，请上传文字版 PDF / EPUB / TXT / Markdown")
    chapters: list[dict[str, Any]] = []
    cur_texts: list[str] = []
    start_page = 1
    chunk_pages = 8
    for i, t in enumerate(page_texts, 1):
        cur_texts.append(t)
        if len(cur_texts) >= chunk_pages or i == page_count:
            body = "\n\n".join(x for x in cur_texts if x.strip()).strip()
            if body:
                end_page = i
                label = f"第 {start_page}–{end_page} 页" if end_page > start_page else f"第 {start_page} 页"
                chapters.append({
                    "title": label, "text": body, "location": f"p.{start_page}-{end_page}" if end_page > start_page else f"p.{start_page}",
                    "page_start": start_page, "page_end": end_page,
                })
            cur_texts = []
            start_page = i + 1
    return {"title": title, "author": author, "format": "PDF", "chapters": chapters, "pages": page_count}


def parse_book(path: Path, orig_name: str) -> dict[str, Any]:
    ext = validate_book_file(path, orig_name)
    if ext == ".epub":
        book = parse_epub(path)
    elif ext == ".pdf":
        book = parse_pdf(path)
    else:
        raw = path.read_bytes()
        text = _decode_text(raw)
        fmt = "Markdown" if ext == ".md" else "TXT"
        title = Path(orig_name).stem if orig_name else path.stem
        m = re.search(r"(?m)^#\s+(.+)$", text)
        if m:
            title = _norm(m.group(1))
        chapters = _split_text_chapters(text, default_title="正文")
        book = {"title": title, "author": "", "format": fmt, "chapters": chapters, "pages": 0}
    book["format"] = book.get("format") or ext.lstrip(".").upper()
    book["filename"] = orig_name
    # Normalize whitespace and enforce total char cap / chapter cap.
    total_chars = 0
    chapters_out: list[dict[str, Any]] = []
    for i, ch in enumerate(book["chapters"][:MAX_CHAPTERS], 1):
        text = "\n".join(_norm(ln) for ln in str(ch.get("text") or "").splitlines() if _norm(ln))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if not text:
            continue
        if total_chars + len(text) > MAX_BOOK_CHARS:
            remaining = MAX_BOOK_CHARS - total_chars
            if remaining > 200:
                text = text[:remaining]
            else:
                break
        total_chars += len(text)
        chapters_out.append({
            "index": len(chapters_out) + 1,
            "title": ch.get("title") or f"第 {len(chapters_out)+1} 章",
            "location": ch.get("location") or "",
            "page_start": ch.get("page_start"),
            "page_end": ch.get("page_end"),
            "text": text,
        })
    if not chapters_out:
        raise ValueError("电子书中没有读取到可用正文")
    book["chapters"] = chapters_out
    book["char_count"] = sum(len(re.sub(r"\s+", "", ch["text"])) for ch in chapters_out)
    book["chapter_count"] = len(chapters_out)
    return book


def build_book_evidence(chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for ch in chapters:
        text = ch["text"]
        pieces = content.split_long_text(text, 480) or [text]
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            loc = ch.get("location") or ""
            blocks.append({
                "evidence_id": f"BOOK-E{len(blocks)+1:03d}",
                "type": "book_chapter",
                "chapter_index": ch.get("index"),
                "chapter_title": ch.get("title") or "",
                "location": loc,
                "page_start": ch.get("page_start"),
                "page_end": ch.get("page_end"),
                "text": piece,
            })
    return blocks


def write_book_archive(archive_dir: Path, book: dict[str, Any], *, mode: str = "完整拆解", filename: str = "") -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    title = str(book.get("title") or "电子书").strip()[:120]
    author = str(book.get("author") or "").strip()
    chapters = book["chapters"]
    blocks = build_book_evidence(chapters)
    if not blocks:
        raise RuntimeError("电子书正文切分后没有可用证据块")
    total_chars = int(book.get("char_count") or 0)
    created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    owner = author or "电子书"
    meta = {
        "data": {
            "title": title,
            "owner": {"name": owner},
            "source_type": "book",
            "filename": filename or book.get("filename") or "",
            "format": book.get("format") or "",
            "author": author,
            "chapter_count": len(chapters),
            "pages": book.get("pages") or 0,
            "char_count": total_chars,
            "mode": mode,
            "desc": f"电子书《{title}》，{book.get('format') or ''} 格式，{len(chapters)} 章，约 {total_chars} 字。",
        },
        "source_type": "book",
    }
    content._write_json(archive_dir / "metadata" / "metadata.json", meta)
    source_md = (
        f"# {title}\n\n- 来源：上传电子书\n- 文件名：{filename or book.get('filename') or '—'}\n"
        f"- 格式：{book.get('format') or '—'}\n- 作者：{author or '—'}\n"
        f"- 章节：{len(chapters)} 章\n" + (f"- 页数：{book.get('pages')} 页\n" if book.get("pages") else "") +
        f"- 字数：约 {total_chars} 字\n- 拆解档位：{mode}\n- 生成时间：{created}\n\n## 章节目录\n\n" +
        "\n".join(f"{i}. {ch['title']}" + (f"（{ch['location']}）" if ch.get("location") else "") for i, ch in enumerate(chapters, 1)) + "\n"
    )
    (archive_dir / "source.md").write_text(source_md, encoding="utf-8")
    md_parts = [f"# {title}"]
    for i, ch in enumerate(chapters, 1):
        md_parts.append(f"\n## 第 {i} 章 · {ch['title']}" + (f"（{ch['location']}）" if ch.get("location") else ""))
        md_parts.append(ch["text"])
    content_md = "\n\n".join(md_parts).strip() + "\n"
    (archive_dir / "content.md").write_text(content_md, encoding="utf-8")
    content._write_evidence(archive_dir, blocks)
    budget = content.build_budget(title, total_chars, len(blocks), source_type="book")
    if mode == "精简笔记":
        low = max(400, int(int(budget.get("recommended_note_chars_min") or 600) * 0.45))
        high = min(1800, max(low + 350, int(total_chars * 0.012) + 450))
    else:
        low = max(700, min(1600, int(total_chars * 0.018) + 350))
        high = min(4800, max(low + 500, int(total_chars * 0.045) + 650))
    budget.update({
        "recommended_note_chars_min": int(low),
        "recommended_note_chars_max": int(high),
        "base_note_chars_min": int(low),
        "base_note_chars_max": int(high),
        "granularity": "book_chapters",
        "writing_guidance": "按章节证据整理，概念解释配原话金句，所有观点附 [编号] 引用，保留章节 / 页码信息。",
    })
    content._write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title,
        "blocks": len(blocks),
        "chars": total_chars,
        "budget": budget,
        "owner": owner,
        "content_md": content_md,
        "chapter_count": len(chapters),
        "format": book.get("format") or "",
        "pages": book.get("pages") or 0,
        "author": author,
    }