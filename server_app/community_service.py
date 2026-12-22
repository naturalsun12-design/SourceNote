#!/usr/bin/env python3
"""Community / forum adapter for the AI workbench (phase 2).

Supports Zhihu, Weibo, Xiaohongshu, WeChat Official Accounts and generic
public pages. All users share the administrator-configured Cookie (stored in
the settings table, never returned to ordinary users).
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import auth_db as auth
import content_service as content

MAX_HTML_BYTES = 6 * 1024 * 1024
COOKIE_SETTING_KEY = "community_shared_cookie"
PLATFORM_KEYS = ["zhihu", "weibo", "xiaohongshu", "wechat"]
PLATFORM_LABELS = {"zhihu": "知乎", "weibo": "微博", "xiaohongshu": "小红书", "wechat": "微信公众号", "generic": "其他公开网页", "auto": "自动识别"}
PLATFORM_ALIASES = {
    "自动识别": "auto", "auto": "auto", "": "auto",
    "知乎": "zhihu", "zhihu": "zhihu",
    "微博": "weibo", "微博视频": "weibo", "weibo": "weibo",
    "小红书": "xiaohongshu", "xiaohongshu": "xiaohongshu",
    "微信公众号": "wechat", "公众号": "wechat", "wechat": "wechat",
    "其他公开网页": "generic", "公开网页": "generic", "generic": "generic",
}
# Shared admin cookies may ONLY ever be attached to the platform's own domains.
# Never trust the client-supplied platform field for cookie selection.
PLATFORM_COOKIE_DOMAINS: dict[str, tuple[str, ...]] = {
    "zhihu": ("zhihu.com",),
    "weibo": ("weibo.com", "weibo.cn"),
    "xiaohongshu": ("xiaohongshu.com", "xhslink.com"),
    "wechat": ("mp.weixin.qq.com",),
}


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    host = (host or "").lower().strip(".")
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def _cookie_platform_for_host(host: str) -> str:
    for platform, domains in PLATFORM_COOKIE_DOMAINS.items():
        if _host_matches(host, domains):
            return platform
    return ""


def normalize_platform(platform: str, url: str) -> str:
    key = PLATFORM_ALIASES.get((platform or "auto").strip(), detect_platform(url))
    if key in ("auto", ""):
        key = detect_platform(url)
    if key not in PLATFORM_LABELS:
        key = detect_platform(url)
    return key


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "zhihu.com" in host:
        return "zhihu"
    if "weibo.com" in host or "weibo.cn" in host:
        return "weibo"
    if "xiaohongshu.com" in host or "xhslink.com" in host:
        return "xiaohongshu"
    if "mp.weixin.qq.com" in host:
        return "wechat"
    return "generic"


def _load_cookie_raw() -> dict[str, Any]:
    try:
        raw = auth.get_setting(COOKIE_SETTING_KEY, "")
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _load_cookie_map() -> dict[str, str]:
    data = _load_cookie_raw()
    return {str(k): str(v) for k, v in data.items() if v and not str(k).startswith("_")}


def get_shared_cookie(platform: str) -> str:
    data = _load_cookie_map()
    val = data.get(platform) or data.get("default") or ""
    val = val.strip()
    if val.lower().startswith("cookie:"):
        val = val[7:].strip()
    return val


def mask_cookie(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 8:
        return "••••"
    return "••••" + val[-4:]


def cookie_status() -> dict[str, Any]:
    raw = _load_cookie_raw()
    data = _load_cookie_map()
    meta = raw.get("_meta") if isinstance(raw.get("_meta"), dict) else {}
    labels = {"default": "通用 Cookie", "zhihu": "知乎", "weibo": "微博", "xiaohongshu": "小红书", "wechat": "微信公众号"}
    out = {}
    for key, label in labels.items():
        val = data.get(key) or ""
        item_meta = meta.get(key) if isinstance(meta.get(key), dict) else {}
        updated_at = item_meta.get("updated_at") or (raw.get("_updated_at") if val else "") or ""
        updated_by = item_meta.get("updated_by") or (raw.get("_updated_by") if val else "") or ""
        out[key] = {
            "label": label, "configured": bool(val), "masked": mask_cookie(val), "length": len(val),
            "updated_at": str(updated_at or ""), "updated_by": str(updated_by or ""),
            "mode": str(item_meta.get("mode") or ("manual" if val else "")),
        }
    return {"platforms": out, "any_configured": any(v["configured"] for v in out.values()), "shared_by_all_users": True}


def set_shared_cookie(platform: str, cookie_value: str, updated_by: str = "admin", mode: str = "manual") -> dict[str, Any]:
    key = (platform or "default").strip()
    if key not in ("default", "zhihu", "weibo", "xiaohongshu", "wechat"):
        raise ValueError("不支持的平台 Cookie 类型")
    data = _load_cookie_map()
    raw = _load_cookie_raw()
    meta = raw.get("_meta") if isinstance(raw.get("_meta"), dict) else {}
    meta = dict(meta) if isinstance(meta, dict) else {}
    val = (cookie_value or "").strip()
    if val.lower().startswith("cookie:"):
        val = val[7:].strip()
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if val:
        data[key] = val
        meta[key] = {"updated_at": now_text, "updated_by": updated_by, "mode": mode or "manual"}
    else:
        data.pop(key, None)
        meta.pop(key, None)
    data["_updated_at"] = now_text
    data["_updated_by"] = updated_by
    if meta:
        data["_meta"] = meta
    else:
        data.pop("_meta", None)
    auth.set_setting(COOKIE_SETTING_KEY, json.dumps(data, ensure_ascii=False))
    return cookie_status()


def _meta(soup: BeautifulSoup, *keys: str) -> str:
    for k in keys:
        tag = soup.find("meta", attrs={"property": k}) or soup.find("meta", attrs={"name": k})
        if tag and tag.get("content"):
            v = str(tag.get("content")).strip()
            if v:
                return v
    return ""


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\xa0", " ")).strip()


def _fetch_page(url: str, platform: str) -> tuple[str, str]:
    current = content.validate_public_url(url)
    base_headers = {
        "User-Agent": content.BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Referer": "https://www.baidu.com/",
    }
    session = requests.Session()
    for _ in range(content.MAX_REDIRECTS + 1):
        # Security: derive the cookie platform strictly from the current URL host,
        # never from the client-supplied platform parameter. Redirect hops are
        # re-checked every iteration, so a cross-domain redirect can never carry
        # the shared admin Cookie to another domain.
        current_host = (urlparse(current).hostname or "").lower()
        cookie_platform = _cookie_platform_for_host(current_host)
        req_headers = dict(base_headers)
        if cookie_platform:
            cookie = get_shared_cookie(cookie_platform) or get_shared_cookie("default")
            if cookie:
                req_headers["Cookie"] = cookie
        try:
            resp = session.get(current, headers=req_headers, timeout=(8, 25), allow_redirects=False, stream=True)
        except requests.RequestException as exc:
            raise ValueError(f"页面访问失败：{exc}") from exc
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location") or ""
            resp.close()
            if not loc:
                raise ValueError("页面重定向缺少目标地址")
            current = content.validate_public_url(urljoin(current, loc))
            continue
        try:
            if resp.status_code in (401, 403):
                raise ValueError(f"平台返回 HTTP {resp.status_code}，可能需要有效登录 Cookie 或触发访问限制；可使用「粘贴正文」继续")
            if resp.status_code == 404:
                raise ValueError("页面不存在（HTTP 404），请确认链接是否公开有效")
            if resp.status_code >= 400:
                raise ValueError(f"页面返回 HTTP {resp.status_code}，无法读取")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_HTML_BYTES:
                    raise ValueError("页面超过 6MB 上限，无法完整读取；可使用「粘贴正文」继续")
                chunks.append(chunk)
            raw = b"".join(chunks)
            enc = resp.encoding or resp.apparent_encoding or "utf-8"
            try:
                html = raw.decode(enc, errors="replace")
            except Exception:
                html = raw.decode("utf-8", errors="replace")
            return current, html
        finally:
            resp.close()
    raise ValueError("页面重定向次数过多")


def _looks_blocked(html: str, final_url: str, title: str, text: str) -> str:
    low_url = final_url.lower()
    if any(k in low_url for k in ("passport.", "login", "signin", "captcha", "verify", "security")):
        if "zhihu" in low_url or "weibo" in low_url or "xiaohongshu" in low_url:
            return "页面跳转到登录 / 验证页"
    blob = (title + " " + html[:4000]).lower()
    if len(re.sub(r"\s+", "", text)) < 120:
        for kw in ("请登录", "登录后查看", "登录后继续", "安全验证", "完成验证", "captcha", "访问验证", "环境异常"):
            if kw.lower() in blob:
                return f"页面提示「{kw}」，需要登录态或触发平台验证"
    return ""


def _collect_paragraphs(node: Any) -> list[str]:
    if node is None:
        return []
    paras = [_norm(p.get_text(" ")) for p in node.find_all(["p", "li", "blockquote", "h1", "h2", "h3", "h4"])]
    paras = [p for p in paras if len(p) >= 2]
    if not paras:
        txt = _norm(node.get_text("\n"))
        paras = [x.strip() for x in txt.split("\n") if len(x.strip()) >= 2]
    return paras


def _extract_comments(soup: BeautifulSoup, platform: str, limit: int = 30) -> list[dict[str, str]]:
    selectors = {
        "zhihu": [".CommentContent", ".CommentItemV2-content", ".CommentItem-content", ".RichContent-inner"],
        "weibo": [".comment-text", ".txt", "[node-type='comment_list'] .text"],
        "xiaohongshu": [".comment-item .content", ".comment-item .note-text", ".comment-content", ".comment-container .content"],
        "generic": [".comment-content", ".comment-body", "[class*='comment'] p"],
    }.get(platform, [".comment-content", ".comment-body"])
    found: list[str] = []
    seen: set[str] = set()
    for sel in selectors:
        try:
            nodes = soup.select(sel)
        except Exception:
            nodes = []
        for n in nodes:
            txt = _norm(n.get_text(" "))
            if len(txt) < 4 or len(txt) > 1200:
                continue
            if txt in seen:
                continue
            # Skip nodes that are just containers duplicating all comments.
            if any(txt in x for x in found if len(x) > len(txt) + 20):
                continue
            seen.add(txt)
            found.append(txt)
            if len(found) >= limit:
                break
        if len(found) >= limit:
            break
    return [{"text": t} for t in found]


def _extract_community_html(html: str, final_url: str, platform: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    for bad in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        bad.decompose()
    title = _meta(soup, "og:title", "twitter:title")
    if not title:
        h1 = soup.find("h1")
        title = _norm(h1.get_text(" ")) if h1 else ""
    if not title and soup.title:
        title = _norm(soup.title.get_text(" "))
    title = re.sub(r"\s*[-_|]\s*(知乎|微博|小红书|微博正文).*$", "", title).strip()[:140] or "社区帖子"

    author = _meta(soup, "author", "article:author", "og:article:author")
    if not author:
        for sel in (".AuthorInfo-name", ".author-wrapper .name", ".username", ".author-name", ".info .name", "[class*='author'] [class*='name']", ".RichContent-EntityLabel"):
            n = soup.select_one(sel)
            if n and _norm(n.get_text(" ")):
                author = _norm(n.get_text(" "))[:60]
                break
    publish = _meta(soup, "article:published_time", "og:article:published_time", "pubdate")
    if not publish:
        t = soup.find("time")
        if t:
            publish = _norm(t.get("datetime") or t.get_text(" "))[:40]
    publish = publish[:40]

    content_selectors = {
        "zhihu": [".RichContent-inner", ".RichContent", ".Post-RichTextContainer", "article"],
        "weibo": ["[node-type='feed_list_content']", ".detail_wbtext", "#articleContent", ".WB_text", ".article"],
        "xiaohongshu": ["#detail-desc", ".note-content", ".note-text", ".content-container", ".desc"],
        "generic": ["article", "main", "[role='main']", "#content", ".content"],
    }.get(platform, ["article", "main", "[role='main']", "#content", ".content"])
    node = None
    for sel in content_selectors:
        try:
            node = soup.select_one(sel)
        except Exception:
            node = None
        if node and len(_norm(node.get_text(" "))) >= 30:
            break
    if node is None:
        node = soup.body or soup
    paras = _collect_paragraphs(node)

    desc = _meta(soup, "og:description", "description")
    if not paras and desc:
        paras = [desc]
    text_all = "\n".join(paras).strip()
    blocked = _looks_blocked(html, final_url, title, text_all)
    if blocked:
        raise ValueError(f"{blocked}；请检查共享 Cookie 是否有效，或使用「粘贴正文」继续")
    if len(re.sub(r"\s+", "", text_all)) < 30:
        # Fallback to meta description if body extraction failed
        if desc and len(re.sub(r"\s+", "", desc)) >= 30:
            paras = [desc]
            text_all = desc
        else:
            raise ValueError("未能从页面提取到正文（可能需要登录态或页面为动态渲染）；可使用「粘贴正文」继续")

    comments = _extract_comments(soup, platform)
    blocks: list[dict[str, Any]] = []
    for p in paras:
        blocks.append({"type": "community_post", "section": "正文", "text": p})
    for c in comments:
        blocks.append({"type": "community_comment", "section": "评论区", "text": c["text"]})

    site = urlparse(final_url).hostname or ""
    content_md = f"# {title}\n\n" + "\n\n".join(paras)
    if comments:
        content_md += "\n\n## 评论区\n\n" + "\n\n".join(f"- {c['text']}" for c in comments)
    return {
        "title": title,
        "url": final_url,
        "platform": PLATFORM_LABELS.get(platform, platform),
        "platform_key": platform,
        "site": site,
        "author": author,
        "publish_date": publish,
        "description": (desc or (paras[0] if paras else ""))[:240],
        "blocks": blocks,
        "paragraph_count": len(paras),
        "comment_count": len(comments),
        "comments": [c["text"] for c in comments],
        "content_md": content_md,
        "content_chars": len(re.sub(r"\s+", "", text_all)) + sum(len(c["text"]) for c in comments),
    }


def extract_community(url: str, platform: str = "auto", log_fn: Callable[[str], None] | None = None) -> dict[str, Any]:
    url = (url or "").strip()
    if not url:
        raise ValueError("请输入帖子 / 文章链接")
    content.validate_public_url(url)
    plat_key = normalize_platform(platform or "auto", url)
    if plat_key == "wechat":
        if log_fn:
            log_fn("正在按微信公众号文章提取正文…")
        art = content.extract_article(url)
        paras = []
        for b in art.get("blocks") or []:
            t = _norm(b.get("text"))
            if t:
                paras.append(t)
        if not paras:
            paras = [x for x in re.split(r"\n+", str(art.get("content_md") or "")) if len(x.strip()) > 2]
        blocks = [{"type": "community_post", "section": "正文", "text": t} for t in paras]
        if not blocks:
            raise ValueError("未能提取到公众号正文；可使用「粘贴正文」继续")
        content_md = f"# {art['title']}\n\n" + "\n\n".join(paras)
        if art.get("note"):
            content_md += f"\n\n> {art['note']}"
        return {
            "title": art["title"], "url": art["url"], "platform": "微信公众号", "platform_key": "wechat",
            "site": art.get("site") or "mp.weixin.qq.com", "author": art.get("author") or "",
            "publish_date": art.get("publish_date") or "", "description": (art.get("excerpt") or (paras[0] if paras else ""))[:240],
            "blocks": blocks, "paragraph_count": len(paras), "comment_count": 0, "comments": [],
            "content_md": content_md, "content_chars": sum(len(re.sub(r"\s+", "", b["text"])) for b in blocks),
            "note": art.get("note") or "",
        }
    if log_fn:
        log_fn(f"正在访问{PLATFORM_LABELS.get(plat_key, '公开页面')}页面（使用服务器共享 Cookie）…")
    final_url, html = _fetch_page(url, plat_key)
    # Re-detect after redirect (e.g. xhslink -> xiaohongshu)
    post = _extract_community_html(html, final_url, plat_key if plat_key != "generic" else detect_platform(final_url))
    post["platform_key"] = plat_key if plat_key != "generic" else detect_platform(final_url)
    post["platform"] = PLATFORM_LABELS.get(post["platform_key"], PLATFORM_LABELS.get(plat_key, "其他公开网页"))
    return post


def preflight_community(url: str, platform: str = "auto") -> dict[str, Any]:
    content.validate_public_url(url)
    plat_key = normalize_platform(platform or "auto", url)
    try:
        post = extract_community(url, plat_key)
        return {
            "ok": True,
            "platform": post["platform"],
            "platform_key": post["platform_key"],
            "title": post["title"],
            "shortTitle": post["title"][:40] + ("…" if len(post["title"]) > 40 else ""),
            "author": post.get("author") or "",
            "publishDate": post.get("publish_date") or "",
            "wordCount": post.get("content_chars") or 0,
            "commentCount": post.get("comment_count") or 0,
            "contentPreview": (post.get("description") or "")[:260],
            "hasCookie": bool(get_shared_cookie(post.get("platform_key") or plat_key) or get_shared_cookie("default")),
            "recommendation": f"识别成功：{post['platform']} · 正文 {post.get('paragraph_count')} 段 · 评论 {post.get('comment_count')} 条",
            "risk": "low",
        }
    except Exception as exc:
        return {
            "ok": False,
            "platform": PLATFORM_LABELS.get(plat_key, "其他公开网页"),
            "platform_key": plat_key,
            "error": str(exc)[:260],
            "hasCookie": bool(get_shared_cookie(plat_key) or get_shared_cookie("default")),
            "recommendation": "自动抓取失败：请检查共享 Cookie，或在任务页粘贴正文后继续",
        }


def write_community_archive(archive_dir: Path, post: dict[str, Any]) -> dict[str, Any]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    title = str(post.get("title") or "社区讨论").strip()[:140]
    blocks_raw = post.get("blocks") or []
    blocks: list[dict[str, Any]] = []
    for b in blocks_raw:
        text = _norm(b.get("text"))
        if len(text) < 2:
            continue
        blocks.append({
            "evidence_id": f"COM-E{len(blocks)+1:03d}",
            "type": "community_post" if b.get("type") != "community_comment" else "community_comment",
            "section": b.get("section") or "正文",
            "text": text,
        })
    if not blocks:
        raise RuntimeError("没有可用的帖子正文或评论")
    # Long paragraphs are split to keep evidence readable
    split_blocks: list[dict[str, Any]] = []
    for b in blocks:
        for part in content.split_long_text(b["text"], 480) or [b["text"]]:
            part = part.strip()
            if len(part) < 2:
                continue
            nb = dict(b)
            nb["evidence_id"] = f"COM-E{len(split_blocks)+1:03d}"
            nb["text"] = part
            split_blocks.append(nb)
    blocks = split_blocks
    chars = sum(len(re.sub(r"\s+", "", b["text"])) for b in blocks)
    platform = post.get("platform") or "社区"
    author = post.get("author") or ""
    url = post.get("url") or ""
    created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    owner = f"{platform} · {author}".strip(" ·")
    meta = {
        "data": {
            "title": title,
            "owner": {"name": owner},
            "source_type": "community",
            "platform": platform,
            "platform_key": post.get("platform_key") or "",
            "author": author,
            "publish_date": post.get("publish_date") or "",
            "url": url,
            "site": post.get("site") or "",
            "comment_count": post.get("comment_count") or 0,
            "desc": f"{platform} 讨论：正文与 {post.get('comment_count') or 0} 条评论，共 {len(blocks)} 条证据块。",
        },
        "source_type": "community",
    }
    content._write_json(archive_dir / "metadata" / "metadata.json", meta)
    source_md = (
        f"# {title}\n\n- 来源：{platform}\n- 作者：{author or '—'}\n- 发布时间：{post.get('publish_date') or '—'}\n"
        f"- 链接：{url or '—'}\n- 评论数：{post.get('comment_count') or 0}\n- 生成时间：{created}\n"
    )
    (archive_dir / "source.md").write_text(source_md, encoding="utf-8")
    (archive_dir / "content.md").write_text(f"# {title}\n\n{post.get('content_md') or ''}\n", encoding="utf-8")
    content._write_evidence(archive_dir, blocks)
    budget = content.build_budget(title, chars, len(blocks), source_type="community")
    budget.update({
        "granularity": "community_thread",
        "writing_guidance": "区分正文作者观点与评论区不同意见，保留高赞/有信息量评论的证据引用，标注平台与来源。",
    })
    content._write_json(archive_dir / "metadata" / "note_budget.json", budget)
    return {
        "title": title, "blocks": len(blocks), "chars": chars, "budget": budget, "owner": owner,
        "content_md": f"# {title}\n\n{post.get('content_md') or ''}\n", "platform": platform,
        "author": author, "publish_date": post.get("publish_date") or "", "url": url,
    }


def build_manual_post(title: str, body: str, url: str = "", platform: str = "auto", comments: str = "") -> dict[str, Any]:
    """Fallback: user pastes post body / comments manually."""
    body = (body or "").strip()
    if len(re.sub(r"\s+", "", body)) < 20:
        raise ValueError("粘贴的正文过短（至少 20 字）")
    plat_key = normalize_platform(platform or "auto", url) if url else PLATFORM_ALIASES.get((platform or "").strip(), "generic")
    if plat_key in ("auto", ""):
        plat_key = "generic"
    title = (title or "").strip() or (body.splitlines()[0][:60] if body.splitlines() else "粘贴的社区内容")
    paras = [x.strip() for x in re.split(r"\n+", body) if len(x.strip()) >= 2]
    blocks: list[dict[str, Any]] = [{"type": "community_post", "section": "正文", "text": p} for p in paras]
    c_list: list[str] = []
    for line in (comments or "").splitlines():
        line = line.strip()
        if len(line) >= 3:
            c_list.append(line)
            blocks.append({"type": "community_comment", "section": "评论区", "text": line})
    content_md = f"# {title}\n\n" + "\n\n".join(paras)
    if c_list:
        content_md += "\n\n## 评论区\n\n" + "\n\n".join(f"- {c}" for c in c_list)
    return {
        "title": title, "url": url, "platform": PLATFORM_LABELS.get(plat_key, "其他公开网页"), "platform_key": plat_key,
        "site": urlparse(url).hostname if url else "", "author": "", "publish_date": "",
        "description": (paras[0] if paras else "")[:240], "blocks": blocks,
        "paragraph_count": len(paras), "comment_count": len(c_list), "comments": c_list,
        "content_md": content_md, "content_chars": sum(len(re.sub(r"\s+", "", b["text"])) for b in blocks),
        "note": "由用户粘贴正文生成",
    }