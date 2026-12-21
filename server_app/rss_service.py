#!/usr/bin/env python3
"""RSS / Atom / news article adapter for the AI workbench (phase 2)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests

import content_service as content

MAX_FEED_BYTES = 3 * 1024 * 1024
MAX_ARTICLES = 5


def _fetch_feed_bytes(url: str) -> tuple[str, bytes, str]:
    current = content.validate_public_url(url)
    headers = {
        "User-Agent": content.BROWSER_UA,
        "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml,text/html,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    for _ in range(content.MAX_REDIRECTS + 1):
        try:
            resp = requests.get(current, headers=headers, timeout=(8, 25), allow_redirects=False, stream=True)
        except requests.RequestException as exc:
            raise ValueError(f"读取订阅源失败：{exc}") from exc
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                if not loc:
                    raise ValueError("订阅源重定向缺少目标地址")
                current = content.validate_public_url(urljoin(current, loc))
                continue
            if resp.status_code >= 400:
                raise ValueError(f"订阅源返回 HTTP {resp.status_code}，可能不存在或拒绝访问")
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_FEED_BYTES:
                    raise ValueError("订阅源超过 3MB 上限")
                chunks.append(chunk)
            return current, b"".join(chunks), (resp.headers.get("Content-Type") or "")
        finally:
            resp.close()
    raise ValueError("订阅源重定向次数过多")


def _parse_feed_xml(raw: bytes) -> list[dict[str, Any]]:
    """Fallback RSS / Atom parser using stdlib when feedparser is unavailable."""
    import xml.etree.ElementTree as ET

    entries: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(raw)
    except Exception:
        return entries

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    def text_of(node: ET.Element, names: tuple[str, ...]) -> str:
        for ch in list(node):
            if local(ch.tag) in names and (ch.text or "").strip():
                return re.sub(r"\s+", " ", ch.text or "").strip()
        return ""

    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        title = text_of(node, ("title",))
        link = text_of(node, ("link",))
        if not link:
            for ch in list(node):
                if local(ch.tag) == "link":
                    link = ch.attrib.get("href") or (ch.text or "").strip()
                    if link:
                        break
        pub = text_of(node, ("pubdate", "published", "updated", "date"))
        summary = text_of(node, ("description", "summary", "content", "encoded"))
        if title or link:
            entries.append({"title": title or (link or "未命名文章"), "link": link, "published": pub, "summary": summary})
    return entries


def _parse_feed(raw: bytes) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    feed_title = ""
    feed_link = ""
    try:
        import feedparser  # type: ignore

        fp = feedparser.parse(raw)
        feed_title = str((fp.get("feed") or {}).get("title") or "").strip()
        feed_link = str((fp.get("feed") or {}).get("link") or "").strip()
        for e in fp.get("entries") or []:
            entries.append({
                "title": re.sub(r"\s+", " ", str(e.get("title") or "未命名文章")).strip()[:180],
                "link": str(e.get("link") or "").strip(),
                "published": str(e.get("published") or e.get("updated") or "").strip()[:60],
                "summary": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(e.get("summary") or e.get("description") or ""))).strip()[:500],
            })
    except Exception:
        entries = _parse_feed_xml(raw)
    if not entries:
        entries = _parse_feed_xml(raw)
    return {"feedTitle": feed_title, "feedLink": feed_link, "entries": entries}


def _resolve_link(base: str, link: str) -> str:
    return urljoin(base, (link or "").strip())


def preflight_rss(url: str) -> dict[str, Any]:
    final_url, raw, ctype = _fetch_feed_bytes(url)
    parsed = _parse_feed(raw)
    entries = parsed["entries"]
    if entries:
        clean: list[dict[str, Any]] = []
        for i, e in enumerate(entries[:30]):
            link = _resolve_link(final_url, e.get("link") or "")
            if not link:
                continue
            clean.append({
                "index": i,
                "title": e.get("title") or "未命名文章",
                "url": link,
                "published": e.get("published") or "",
                "summary": (e.get("summary") or "")[:180],
            })
        if clean:
            host = urlparse(final_url).hostname or ""
            title = parsed.get("feedTitle") or f"{host} 订阅源"
            return {
                "ok": True,
                "kind": "feed",
                "url": final_url,
                "feedTitle": title,
                "site": host,
                "count": len(clean),
                "entries": clean,
                "contentType": ctype[:80],
                "risk": "low",
                "recommendation": "订阅源解析成功，可选择 1–5 篇文章生成资讯笔记",
            }
    # Not a feed: try treating the URL as a single news article.
    art = content.extract_article(url)
    return {
        "ok": True,
        "kind": "article",
        "url": art["url"],
        "feedTitle": art["title"],
        "title": art["title"],
        "site": art.get("site") or "",
        "author": art.get("author") or "",
        "publishDate": art.get("publish_date") or "",
        "count": 1,
        "entries": [{
            "index": 0, "title": art["title"], "url": art["url"],
            "published": art.get("publish_date") or "", "summary": (art.get("excerpt") or "")[:180],
        }],
        "wordCount": art.get("word_count") or 0,
        "risk": "low",
        "recommendation": "识别为单篇新闻 / 文章，可直接生成资讯笔记",
    }


def _summary_article(entry: dict[str, Any]) -> dict[str, Any]:
    title = entry.get("title") or "未命名文章"
    url = entry.get("url") or ""
    summary = re.sub(r"\s+", " ", entry.get("summary") or "").strip()
    paras = [p.strip() for p in re.split(r"(?<=[。！？!?；;])\s*", summary) if p.strip()] or [summary or title]
    blocks = [{"type": "paragraph", "text": p} for p in paras]
    content_md = f"# {title}\n\n" + "\n\n".join(paras)
    return {
        "title": title, "url": url, "site": urlparse(url).hostname or "",
        "author": "", "publish_date": entry.get("published") or "",
        "description": summary[:300], "excerpt": summary[:300],
        "blocks": blocks, "content_md": content_md,
        "content_chars": len(re.sub(r"\s+", "", summary)),
        "word_count": len(re.sub(r"\s+", "", summary)), "image_count": 0,
        "estimated_minutes": max(1, round(len(summary) / 450)),
        "is_wechat": "mp.weixin.qq.com" in url, "note": "仅使用 RSS 摘要（原文抓取失败）",
    }


def fetch_rss_articles(url: str, limit: int = 3, indices: list[int] | None = None, log_fn: Callable[[str], None] | None = None) -> dict[str, Any]:
    pre = preflight_rss(url)
    if pre.get("kind") == "article":
        art = content.extract_article(url)
        return {"kind": "article", "feedTitle": pre.get("feedTitle") or art.get("title") or "新闻资讯", "site": pre.get("site") or art.get("site") or "", "articles": [art]}

    entries = pre.get("entries") or []
    chosen: list[dict[str, Any]] = []
    if indices:
        wanted = []
        for x in indices:
            try:
                wanted.append(int(x))
            except Exception:
                pass
        chosen = [e for e in entries if int(e.get("index", -1)) in set(wanted)]
    if not chosen:
        chosen = entries[: max(1, min(MAX_ARTICLES, int(limit or 3)))]
    chosen = chosen[:MAX_ARTICLES]

    articles: list[dict[str, Any]] = []
    for i, entry in enumerate(chosen, 1):
        link = entry.get("url") or ""
        if log_fn:
            log_fn(f"抓取文章 {i}/{len(chosen)}：{entry.get('title')}")
        try:
            art = content.extract_article(link)
            art["feed_title"] = entry.get("title") or art.get("title") or ""
            if not art.get("publish_date") and entry.get("published"):
                art["publish_date"] = entry.get("published") or ""
        except Exception as exc:
            if log_fn:
                log_fn(f"原文抓取失败，使用 RSS 摘要兜底：{str(exc)[:100]}")
            art = _summary_article(entry)
        articles.append(art)
    if not articles:
        raise RuntimeError("没有可处理的文章条目")
    return {"kind": "feed", "feedTitle": pre.get("feedTitle") or "新闻资讯", "site": pre.get("site") or "", "articles": articles}


def write_rss_archive(archive_dir: Path, feed: dict[str, Any]) -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    articles: list[dict[str, Any]] = feed.get("articles") or []
    feed_title = str(feed.get("feedTitle") or "新闻资讯").strip()
    if len(articles) == 1:
        title = f"{articles[0].get('title') or feed_title} · 资讯笔记"
    else:
        title = f"{feed_title} · 资讯笔记（{len(articles)} 篇）"
    title = title[:120]
    blocks: list[dict[str, Any]] = []
    content_parts: list[str] = [f"# {title}"]
    source_lines: list[str] = [
        f"# {title}", "",
        f"- 来源：RSS / 新闻资讯",
        f"- 订阅源：{feed_title}",
        f"- 文章数量：{len(articles)} 篇",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", "",
    ]
    total_chars = 0
    for i, art in enumerate(articles, 1):
        atitle = art.get("title") or f"文章 {i}"
        aurl = art.get("url") or ""
        pub = art.get("publish_date") or ""
        site = art.get("site") or ""
        content_parts.append(f"\n## 文章 {i}：{atitle}\n\n- 来源：{site or '—'} · 发布时间：{pub or '—'} · 链接：{aurl}\n")
        content_parts.append(art.get("content_md") or "")

        raw_blocks = content.build_article_evidence(art) if art.get("blocks") else []
        if not raw_blocks:
            summary = art.get("description") or art.get("excerpt") or ""
            for para in content.split_long_text(summary, 520) or [summary]:
                if para.strip():
                    raw_blocks.append({"type": "article_paragraph", "section": atitle, "text": para})
        if not raw_blocks:
            raw_blocks.append({"type": "article_paragraph", "section": atitle, "text": atitle})
        for rb in raw_blocks:
            text = str(rb.get("text") or "").strip()
            if not text:
                continue
            blocks.append({
                "evidence_id": f"RSS-E{len(blocks)+1:03d}",
                "type": "rss_paragraph",
                "article_index": i,
                "article_title": atitle,
                "url": aurl,
                "published": pub,
                "section": rb.get("section") or atitle,
                "text": text,
            })
            total_chars += len(re.sub(r"\s+", "", text))
        source_lines.append(f"{i}. [{atitle}]({aurl}) · {site or '—'} · {pub or '—'}" + (f"（{art.get('note')}）" if art.get("note") else ""))

    if not blocks:
        raise RuntimeError("未能从文章条目中提取到正文内容")
    content_md = "\n\n".join(x for x in content_parts if x).strip() + "\n"
    (archive_dir / "source.md").write_text("\n".join(source_lines) + "\n", encoding="utf-8")
    (archive_dir / "content.md").write_text(content_md, encoding="utf-8")
    content._write_evidence(archive_dir, blocks)
    meta = {
        "data": {
            "title": title,
            "owner": {"name": f"RSS / 新闻资讯 · {feed_title}"},
            "source_type": "rss",
            "url": (articles[0].get("url") if len(articles) == 1 else ""),
            "site": feed.get("site") or "",
            "article_count": len(articles),
            "articles": [{"title": a.get("title") or "", "url": a.get("url") or "", "published": a.get("publish_date") or ""} for a in articles],
            "desc": f"汇总 {len(articles)} 篇资讯文章，共 {len(blocks)} 条证据块。",
        },
        "source_type": "rss",
    }
    content._write_json(archive_dir / "metadata" / "metadata.json", meta)
    budget = content.build_budget(title, total_chars, len(blocks), source_type="rss")
    content._write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title,
        "blocks": len(blocks),
        "chars": total_chars,
        "budget": budget,
        "owner": f"RSS / 新闻资讯 · {feed_title}",
        "content_md": content_md,
        "article_count": len(articles),
        "first_url": articles[0].get("url") if len(articles) == 1 else "",
    }