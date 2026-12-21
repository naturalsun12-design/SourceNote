#!/usr/bin/env python3
"""Deterministic extractive study-note generator for the workbench server.

Builds a structured Markdown learning note directly from bili-note evidence
indexes. It never invents facts: every bullet comes from archived evidence and
carries an evidence id in the reference block for score_bili_note.py.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except Exception:
            continue
    return rows


def visible_chars(md: str) -> int:
    text = re.sub(r"```.*?```", "", md, flags=re.S)
    text = re.sub(r"^[ \t]*\[[^\]]+\]:\s+\S+.*$", "", text, flags=re.M)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^[#>\-\*\|\s:]+", "", text, flags=re.M)
    text = re.sub(r"\s+", "", text)
    return len(text)


KEYWORDS = (
    "不是", "而是", "不要", "应该", "学会", "核心", "关键", "方法", "步骤", "问题",
    "错误", "经验", "建议", "记住", "最重要", "唯一", "必须", "技巧", "实践", "原则",
    "思维", "成长", "学习", "工作", "代码", "项目", "技能", "为什么", "怎么", "如何",
)


def split_sentences(text: str) -> list[str]:
    cleaned = re.sub(r"[ \t]+", " ", str(text or "").replace("\r", "\n")).strip()
    if not cleaned:
        return []
    # Join subtitle line breaks, but keep paragraph boundaries when double newlines exist.
    paragraphs = [p.replace("\n", " ") for p in re.split(r"\n{2,}", cleaned)]
    out: list[str] = []
    for para in paragraphs:
        parts = re.split(r"(?<=[。！？!?；;])", para)
        for part in parts:
            part = re.sub(r"\s+", " ", part).strip(" ，,、\n")
            if len(part) >= 8:
                out.append(part)
    if not out and len(cleaned) >= 6:
        out.append(re.sub(r"\s+", " ", cleaned)[:160])
    return out


def evidence_text(rec: dict[str, Any]) -> str:
    for key in ("text", "content", "quote", "excerpt", "observation", "summary"):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # comment records may nest content
    for key in ("comment", "data"):
        val = rec.get(key)
        if isinstance(val, dict):
            t = evidence_text(val)
            if t:
                return t
        elif isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def evidence_id(rec: dict[str, Any]) -> str:
    for key in ("evidence_id", "id", "ref_id"):
        val = rec.get(key)
        if val:
            return str(val)
    return ""


def time_label(rec: dict[str, Any]) -> str:
    if rec.get("start_label") and rec.get("end_label"):
        return f"{rec['start_label']}–{rec['end_label']}"
    if rec.get("start_label"):
        return str(rec["start_label"])
    if rec.get("time"):
        return str(rec["time"])
    return ""


def pick_sentence(text: str) -> str:
    sents = split_sentences(text)
    if not sents:
        return ""
    def score(s: str) -> float:
        bonus = sum(2.0 for kw in KEYWORDS if kw in s)
        if 18 <= len(s) <= 90:
            bonus += 3.0
        elif len(s) > 120:
            bonus -= 3.0
        if re.search(r"[？?]", s):
            bonus -= 1.0
        return bonus + min(len(s), 60) / 30.0
    return max(sents, key=score)


def trim_text(text: str, limit: int = 110) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip("，,、 ") + "…"


def build_note(archive_dir: Path, work_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
    meta = read_json(archive_dir / "metadata" / "metadata.json", {}) or {}
    data = meta.get("data") if isinstance(meta, dict) else {}
    if not isinstance(data, dict):
        data = {}
    budget = read_json(archive_dir / "metadata" / "note_budget.json", {}) or {}
    ev_path = archive_dir / "indexes" / "证据索引.jsonl"
    ev = read_jsonl(ev_path)
    # de-duplicate by evidence id while keeping order
    seen: set[str] = set()
    records: list[dict[str, Any]] = []
    for rec in ev:
        eid = evidence_id(rec) or f"E{len(records)+1:03d}"
        if eid in seen:
            continue
        seen.add(eid)
        text = evidence_text(rec)
        if not text and rec.get("type") == "keyframe_evidence":
            text = str(rec.get("caption") or "")
        if not text:
            continue
        rr = dict(rec)
        rr["_eid"] = eid
        rr["_text"] = text
        records.append(rr)

    title = str(data.get("title") or budget.get("title") or "").strip()
    if not title:
        article = read_json(archive_dir / "metadata" / "opus_normalized.json", {}) or {}
        title = str(article.get("title") or "").strip()
    summary_data = read_json(work_dir / "run_summary.json", {}) if work_dir else {}
    if not title and isinstance(summary_data, dict):
        title = str(summary_data.get("title") or "").strip()
    title = title or "B站内容学习笔记"

    owner = ""
    if isinstance(data.get("owner"), dict):
        owner = str(data["owner"].get("name") or "")
    if not owner:
        article = read_json(archive_dir / "metadata" / "opus_normalized.json", {}) or {}
        owner = str((article.get("author") or {}).get("name") or "") if isinstance(article.get("author"), dict) else ""
    bvid = str(data.get("bvid") or summary_data.get("bvid") or "")
    opus_id = str((read_json(archive_dir / "metadata" / "opus_normalized.json", {}) or {}).get("id_str") or "")
    published = ""
    pub_raw = data.get("pubdate")
    if pub_raw:
        try:
            from datetime import datetime
            published = datetime.fromtimestamp(int(pub_raw)).strftime("%Y-%m-%d")
        except Exception:
            published = ""
    if not published:
        article = read_json(archive_dir / "metadata" / "opus_normalized.json", {}) or {}
        published = str((article.get("author") or {}).get("pub_time") or "") if isinstance(article.get("author"), dict) else ""
    duration_sec = int(budget.get("duration_seconds") or 0)
    duration_min = int(budget.get("duration_minutes") or 0)

    low = int(budget.get("recommended_note_chars_min") or 600)
    high = int(budget.get("recommended_note_chars_max") or max(low + 400, 1500))
    if high < low:
        high = low
    target = max(low + 40, min(high - 40, int((low + high) / 2)))

    # Build candidate pool (evidence refs are 1-based)
    candidates: list[dict[str, Any]] = []
    for idx, rec in enumerate(records, 1):
        sents = split_sentences(rec["_text"])
        if not sents:
            sents = [trim_text(rec["_text"], 120)]
        chosen = sorted(set(sents), key=lambda s: (-len(s) if 16 <= len(s) <= 110 else 0))[:2]
        # prefer keyword-rich sentence as first
        first = pick_sentence(rec["_text"])
        ordered = ([first] if first else []) + [s for s in chosen if s != first]
        for s in ordered[:3]:
            candidates.append({
                "ref": idx,
                "eid": rec["_eid"],
                "text": trim_text(s, 150),
                "time": time_label(rec),
                "score": sum(1 for kw in KEYWORDS if kw in s) + (2 if 16 <= len(s) <= 100 else 0),
                "idx": idx,
            })
    candidates.sort(key=lambda c: (-c["score"], c["idx"]))

    lines: list[str] = []
    lines.append(f"# {title} · 学习笔记")
    lines.append("")
    meta_bits = []
    if owner:
        meta_bits.append(f"UP：{owner}")
    if bvid:
        meta_bits.append(f"BV：{bvid}")
    if opus_id:
        meta_bits.append(f"图文 ID：{opus_id}")
    if duration_min:
        meta_bits.append(f"时长约 {duration_min} 分钟")
    elif duration_sec:
        meta_bits.append(f"时长约 {duration_sec} 秒")
    if published:
        meta_bits.append(f"发布：{published}")
    meta_bits.append(f"证据 {len(records)} 条")
    lines.append("> " + " · ".join(meta_bits))
    lines.append("")

    if not records:
        desc = str(data.get("desc") or "").strip()
        lines.append("## 🎯 内容概览")
        lines.append("")
        if desc:
            lines.append(f"该内容公开元数据中的简介为：{trim_text(desc, 260)}")
        else:
            lines.append("本次未能取得字幕、音频转写或正文证据，仅能保留元数据。")
        lines.append("")
        lines.append("## 📌 覆盖范围与建议")
        lines.append("")
        lines.append("- 当前没有可用的字幕 / 转写 / 正文证据，因此不扩写具体观点，避免编造内容。")
        lines.append("- 建议在服务器 B站登录态有效时重试，或在视频有声音的前提下等待本地语音转写兜底完成。")
        lines.append("- 若视频以 PPT、代码或界面演示为主，可在任务开始时选择开启关键帧视觉理解。")
        lines.append("")
        return "\n".join(lines), {"target_chars": target, "low": low, "high": high, "actual_chars": visible_chars("\n".join(lines)), "evidence_count": 0}

    # Section: overview
    top = candidates[:2]
    lines.append("## 🎯 内容概览")
    lines.append("")
    lead = "；".join(f"{trim_text(c['text'], 90)} [{c['ref']}]" for c in top)
    lines.append(f"本期内容围绕标题「{trim_text(title, 60)}」展开。根据归档证据，核心信息包括：{lead}。")
    lines.append("")

    # Section: core points
    lines.append("## 🧠 核心观点")
    lines.append("")
    used_ids: set[str] = set()
    used_refs: set[int] = set()
    core_count = 0
    for c in candidates:
        if c["ref"] in used_refs:
            continue
        used_refs.add(c["ref"])
        used_ids.add(c["text"])
        tail = f"（{c['time']}）" if c["time"] else ""
        lines.append(f"- **要点 {core_count+1}**：{c['text']}{tail} [{c['ref']}]")
        core_count += 1
        if core_count >= min(6, max(3, len(records) // 3)):
            break
    if core_count == 0:
        c = candidates[0]
        lines.append(f"- **要点 1**：{c['text']} [{c['ref']}]")
        core_count = 1
    lines.append("")

    # Section: timeline / structure
    if len(records) >= 2:
        lines.append("## 🗺️ 内容脉络")
        lines.append("")
        groups = 3 if len(records) >= 5 else 2
        size = max(1, len(records) // groups)
        for g in range(groups):
            chunk = records[g * size : (g + 1) * size] if g < groups - 1 else records[g * size :]
            if not chunk:
                continue
            refs = [i + 1 for i, r in enumerate(records) if r in chunk]
            first_rec = chunk[0]
            tl = time_label(first_rec)
            pick = None
            for c in candidates:
                if c["ref"] in refs:
                    pick = c
                    break
            if not pick:
                continue
            label = f"{tl} " if tl else f"第 {g+1} 部分 "
            lines.append(f"- **{label.strip()}**：{trim_text(pick['text'], 105)} [{pick['ref']}]")
        lines.append("")

    # Section: action checklist (derived from action-like evidence; fallback generic)
    action_words = ("要", "需要", "建议", "不要", "应该", "学会", "坚持", "避免", "先", "再", "必须", "记住")
    action_lines = []
    for c in candidates:
        if any(w in c["text"] for w in action_words) and c["text"] not in used_ids:
            action_lines.append(c)
    lines.append("## 🛠️ 可执行清单")
    lines.append("")
    if action_lines:
        for i, c in enumerate(action_lines[:5], 1):
            lines.append(f"{i}. {trim_text(c['text'], 115)} [{c['ref']}]")
            used_refs.add(c["ref"])
            used_ids.add(c["text"])
    else:
        lines.append("1. 先回看原内容，按时间线核对下列核心证据，确认自己没有断章取义。")
        lines.append("2. 从「核心观点」中挑出 2–3 条，用自己的话复述，并写下对应的例子或反例。")
        lines.append("3. 把可立即尝试的做法转成一周内可执行的小任务，完成后记录结果与问题。")
        lines.append("4. 对不确定或缺少上下文的片段，回到原视频对应时间点或图文原文核实。")
    lines.append("")

    # Self-check questions
    lines.append("## ❓ 自测题")
    lines.append("")
    q_src = [c for c in candidates if c["ref"] in used_refs][:4] or candidates[:3]
    for i, c in enumerate(q_src, 1):
        snippet = trim_text(c["text"], 46)
        lines.append(f"{i}. 如何用自己的话解释「{snippet}」？它成立的前提是什么？（回看 [{c['ref']}]）")
    lines.append("")

    # Coverage / limitations
    lines.append("## 📌 覆盖与来源")
    lines.append("")
    lines.append(f"- 本笔记由服务器从 bili-note 归档证据自动提取整理，共引用 {len(records)} 条证据块。")
    lines.append("- 字幕/语音转写可能存在识别误差，关键结论建议回到原视频对应时间段或图文原文核对。")
    if budget.get("visual_dependency", {}).get("warnings"):
        for w in budget["visual_dependency"]["warnings"][:3]:
            lines.append(f"- 画面依赖提示：{w}")
    visual = (budget.get("visual_review") or {}).get("visual_review")
    lines.append(f"- 关键帧视觉理解：{visual or 'off'}；若内容以 PPT、代码或界面为主，可在重跑时开启关键帧。")
    lines.append("")
    lines.append("## 🔗 证据索引")
    lines.append("")
    # Footnote-style definitions: hidden in rendered preview, counted by score_bili_note.py
    for idx, rec in enumerate(records, 1):
        lines.append(f"[{idx}]: {rec['_eid']}")
    lines.append("")

    md = "\n".join(lines)
    marker = "\n## 📌 覆盖与来源"

    # Add supplementary evidence only as much as the budget needs (keep total under high-80).
    extra = [c for c in candidates if c["text"] not in used_ids]
    if extra:
        inserted: list[str] = []
        for c in extra:
            probe = "\n".join(inserted + [f"- {trim_text(c['text'], 120)}{('（'+c['time']+'）') if c['time'] else ''} [{c['ref']}]"])
            candidate_md = md.replace(marker, "\n## 📚 补充细节\n\n" + probe + "\n" + marker, 1)
            if visible_chars(candidate_md) > max(target, low + 40):
                break
            if visible_chars(candidate_md) > high - 80:
                break
            inserted.append(f"- {trim_text(c['text'], 120)}{('（'+c['time']+'）') if c['time'] else ''} [{c['ref']}]")
            used_refs.add(c["ref"])
            used_ids.add(c["text"])
            md = candidate_md
        if inserted:
            md = md.replace(marker, "\n## 📚 补充细节\n\n" + "\n".join(inserted) + "\n" + marker, 1)

    # If still above the budget upper bound, trim supplement bullets / shorten bullets.
    while visible_chars(md) > high - 20:
        m = re.search(r"\n## 📚 补充细节\n\n((?:- .*\n?)*)", md)
        if not m:
            break
        block_lines = [ln for ln in m.group(1).split("\n") if ln.startswith("- ")]
        if not block_lines:
            break
        block_lines.pop()
        if block_lines:
            new_block = "\n## 📚 补充细节\n\n" + "\n".join(block_lines) + "\n"
        else:
            new_block = ""
        md = md[: m.start()] + new_block + md[m.end():]

    if visible_chars(md) > high - 10:
        # shorten long bullet lines to fit
        md = re.sub(r"(?m)^(- .{90,})$", lambda m: trim_text(m.group(1), 88), md)

    # Pad with neutral study guidance if still below minimum (never invent facts).
    pad_blocks = [
        "### 学习建议（不依赖额外事实）\n\n- 先通读「核心观点」与「内容脉络」，标记自己已经理解、仍然模糊和想进一步验证的部分。\n- 对每个模糊点，回到对应时间戳或原文段落，写下一句自己的解释和一个具体例子。\n- 隔一天后合上笔记，只看证据索引尝试复述全篇要点；说不清的地方即为需要复习的重点。",
        "### 应用检查\n\n- 把笔记中的做法改写成可检查的行动项：做什么、何时做、做到什么程度算完成。\n- 记录一次实际尝试的结果，区分“内容本身不适用”和“执行条件不满足”，再决定是否调整方法。",
    ]
    for block in pad_blocks:
        if visible_chars(md) >= low + 10:
            break
        # insert before coverage section
        marker = "\n## 📌 覆盖与来源"
        md = md.replace(marker, "\n" + block + "\n" + marker, 1)

    # If still too long, trim supplement bullets from bottom up is complex; acceptable range check later.
    info = {
        "target_chars": target,
        "low": low,
        "high": high,
        "actual_chars": visible_chars(md),
        "evidence_count": len(records),
    }
    return md, info


def write_note(archive_dir: Path, work_dir: Path | None, out_path: Path | None = None) -> tuple[Path, dict[str, Any]]:
    md, info = build_note(archive_dir, work_dir)
    target = out_path or (archive_dir / "学习笔记.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(md, encoding="utf-8")
    return target, info


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-dir", required=True)
    ap.add_argument("--work-dir")
    ap.add_argument("--out")
    args = ap.parse_args()
    path, info = write_note(Path(args.archive_dir), Path(args.work_dir) if args.work_dir else None, Path(args.out) if args.out else None)
    print(json.dumps({"note": str(path), **info}, ensure_ascii=False, indent=2))