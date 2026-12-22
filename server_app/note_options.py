#!/usr/bin/env python3
"""Note personalization options, presets and prompt guidance for SourceNote.

This module is intentionally pure/standard-library only so it can be used by
backend services, tests and scripts without FastAPI or model dependencies.
"""
from __future__ import annotations

import copy
import re
from typing import Any

SOURCE_TYPES = ("audio", "article", "video", "book", "rss", "community")

PURPOSES = [
    ("quick", "快速了解"),
    ("study", "系统学习"),
    ("exam", "考试复习"),
    ("lecture", "教学讲义"),
    ("report", "工作汇报"),
    ("action", "行动指南"),
    ("research", "深度研究"),
]

STYLES = [
    ("academic", "学术严谨"),
    ("plain", "通俗口语"),
    ("minimal", "极简要点"),
    ("mentor", "导师讲解"),
    ("checklist", "清单体"),
    ("qa", "问答体"),
]

DEPTHS = [
    ("summary", "摘要"),
    ("standard", "标准"),
    ("deep", "深度拆解"),
]

LENGTHS = [
    ("short", "短（约 350–800 字）"),
    ("medium", "中（约 850–1800 字）"),
    ("long", "长（约 1700–3300 字）"),
    ("custom", "自定义字数"),
]

AUDIENCES = [
    ("general", "普通读者"),
    ("student", "学生"),
    ("exam", "备考者"),
    ("professional", "职场人"),
    ("teacher", "教师 / 讲师"),
    ("researcher", "研究者"),
    ("beginner", "新手"),
]

LANGUAGES = [
    ("zh", "简体中文"),
    ("en", "English"),
    ("bilingual", "中文为主 + 英文术语"),
]

EVIDENCE_MODES = [
    ("strong", "严格证据：关键论断逐句标注"),
    ("compact", "精简标注：关键结论标注即可"),
]

PURPOSE_LABEL = dict(PURPOSES)
STYLE_LABEL = dict(STYLES)
DEPTH_LABEL = dict(DEPTHS)
LENGTH_LABEL = dict(LENGTHS)
AUDIENCE_LABEL = dict(AUDIENCES)
LANGUAGE_LABEL = dict(LANGUAGES)
EVIDENCE_LABEL = dict(EVIDENCE_MODES)

LENGTH_RANGES = {
    "short": (350, 800),
    "medium": (850, 1800),
    "long": (1700, 3300),
}
LENGTH_TARGETS = {"short": 600, "medium": 1300, "long": 2400}

CUSTOM_TARGET_MIN = 200
CUSTOM_TARGET_MAX = 8000

SECTIONS: list[dict[str, Any]] = [
    {"id": "overview", "icon": "🎯", "label": "内容概览", "heading": "## 🎯 内容概览", "desc": "主题、核心问题与结论"},
    {"id": "key_points", "icon": "🧠", "label": "核心观点", "heading": "## 🧠 核心观点", "desc": "提炼后的主要结论与方法"},
    {"id": "outline", "icon": "🗺️", "label": "内容脉络", "heading": "## 🗺️ 内容脉络", "desc": "时间线 / 章节 / 论证结构"},
    {"id": "details", "icon": "🔍", "label": "关键细节", "heading": "## 🔍 关键细节", "desc": "数据、步骤与推理链"},
    {"id": "cases", "icon": "📎", "label": "案例与例证", "heading": "## 📎 案例与例证", "desc": "具体案例及其支撑的观点"},
    {"id": "quotes", "icon": "💬", "label": "原话金句", "heading": "## 💬 原话金句", "desc": "材料中的原话摘录"},
    {"id": "actions", "icon": "🛠️", "label": "可执行清单", "heading": "## 🛠️ 可执行清单", "desc": "具体可落地的动作"},
    {"id": "quiz", "icon": "❓", "label": "自测题", "heading": "## ❓ 自测题", "desc": "检验理解的问题与答案要点"},
    {"id": "terms", "icon": "📖", "label": "术语表", "heading": "## 📖 术语表", "desc": "关键概念解释"},
    {"id": "critique", "icon": "🧐", "label": "争议与局限", "heading": "## 🧐 争议与局限", "desc": "适用边界、争议与不足"},
    {"id": "coverage", "icon": "📌", "label": "覆盖与来源", "heading": "## 📌 覆盖与来源", "desc": "证据覆盖与误差提示"},
]
SECTION_IDS = [s["id"] for s in SECTIONS]
SECTION_BY_ID = {s["id"]: s for s in SECTIONS}

SOURCE_DEFAULT_SECTIONS = {
    "book": ["overview", "key_points", "outline", "quotes", "actions", "critique", "quiz", "coverage"],
    "rss": ["overview", "key_points", "outline", "actions", "quiz", "coverage"],
    "community": ["overview", "key_points", "outline", "critique", "actions", "quiz", "coverage"],
    "video": ["overview", "key_points", "outline", "details", "actions", "quiz", "coverage"],
    "audio": ["overview", "key_points", "outline", "details", "actions", "quiz", "coverage"],
    "article": ["overview", "key_points", "outline", "details", "actions", "quiz", "coverage"],
}

SECTION_MATCHERS = {
    "overview": r"内容概览|内容速览|资讯速览|讨论概览|全书定位|概览|速览",
    "key_points": r"核心观点|核心要点|核心命题|核心信息",
    "outline": r"内容脉络|章节脉络|逐篇要点|论证结构|内容结构|讨论脉络|脉络",
    "details": r"关键细节|补充细节|细节",
    "cases": r"案例|例证|实例",
    "quotes": r"原话金句|金句|原话",
    "actions": r"可执行清单|行动清单|行动建议|行动指南|可借鉴的做法|可借鉴做法",
    "quiz": r"自测题|延伸思考|思考题|自测",
    "terms": r"术语表|术语|概念表|关键概念",
    "critique": r"争议与局限|争议|局限|批判性审视|批判|共识与分歧|风险与边界",
    "coverage": r"覆盖与来源|覆盖范围|覆盖与局限|来源说明",
}

PRESETS: dict[str, dict[str, Any]] = {
    "quick": {
        "id": "quick", "name": "快速了解", "icon": "⚡",
        "desc": "3 分钟看懂主题、关键结论和下一步",
        "purpose": "quick", "style": "minimal", "depth": "summary", "length": "short",
        "audience": "general", "language": "zh", "evidence_mode": "compact",
        "focus": "", "must_include": [], "must_exclude": [], "custom_prompt": "",
        "sections": ["overview", "key_points", "actions"],
    },
    "study": {
        "id": "study", "name": "学习笔记（默认）", "icon": "📚",
        "desc": "结构完整、有脉络、有细节与自测题",
        "purpose": "study", "style": "mentor", "depth": "standard", "length": "medium",
        "audience": "student", "language": "zh", "evidence_mode": "strong",
        "focus": "", "must_include": [], "must_exclude": [], "custom_prompt": "",
        "sections": ["overview", "key_points", "outline", "details", "actions", "quiz", "coverage"],
    },
    "exam": {
        "id": "exam", "name": "考试复习", "icon": "🎯",
        "desc": "高频考点、术语、脉络与自测题",
        "purpose": "exam", "style": "academic", "depth": "deep", "length": "medium",
        "audience": "exam", "language": "zh", "evidence_mode": "strong",
        "focus": "考点、定义、易错点与记忆线索", "must_include": [], "must_exclude": [], "custom_prompt": "",
        "sections": ["overview", "key_points", "outline", "details", "terms", "quiz", "coverage"],
    },
    "action": {
        "id": "action", "name": "行动指南", "icon": "🛠️",
        "desc": "直接告诉你怎么做：动作、条件、完成标准",
        "purpose": "action", "style": "checklist", "depth": "standard", "length": "medium",
        "audience": "professional", "language": "zh", "evidence_mode": "strong",
        "focus": "可执行方法、步骤、条件与避坑", "must_include": [], "must_exclude": [], "custom_prompt": "",
        "sections": ["overview", "key_points", "actions", "cases", "critique", "coverage"],
    },
    "deep": {
        "id": "deep", "name": "深度拆解", "icon": "🔬",
        "desc": "完整论证、细节、案例、争议与局限",
        "purpose": "research", "style": "academic", "depth": "deep", "length": "long",
        "audience": "researcher", "language": "zh", "evidence_mode": "strong",
        "focus": "", "must_include": [], "must_exclude": [], "custom_prompt": "",
        "sections": ["overview", "key_points", "outline", "details", "cases", "quotes", "terms", "critique", "actions", "quiz", "coverage"],
    },
}

DEFAULT_PRESET = "study"


def _as_list(value: Any, limit: int = 8, item_limit: int = 60) -> list[str]:
    if isinstance(value, str):
        raw = re.split(r"[\n,，;；、]+", value)
    elif isinstance(value, (list, tuple)):
        raw = [str(x) for x in value]
    else:
        raw = []
    out: list[str] = []
    for item in raw:
        t = re.sub(r"\s+", " ", str(item or "")).strip()
        if t and t not in out:
            out.append(t[:item_limit])
        if len(out) >= limit:
            break
    return out


def default_sections_for(source_type: str) -> list[str]:
    return list(SOURCE_DEFAULT_SECTIONS.get(str(source_type or "article"), SOURCE_DEFAULT_SECTIONS["article"]))


def _valid_choice(value: Any, valid: dict[str, Any] | tuple[list[tuple[str, str]], dict[str, str]], fallback: str) -> str:
    v = str(value or "").strip()
    if v in valid:
        return v
    return fallback


def _clean_sections(value: Any, fallback: list[str]) -> list[str]:
    if isinstance(value, str):
        raw = re.split(r"[\s,，;；]+", value)
    elif isinstance(value, (list, tuple)):
        raw = [str(x) for x in value]
    else:
        raw = []
    out: list[str] = []
    for x in raw:
        x = str(x or "").strip()
        if x in SECTION_BY_ID and x not in out:
            out.append(x)
    # keep catalog order for stable prompts/UI
    ordered = [sid for sid in SECTION_IDS if sid in out]
    return ordered or list(fallback)


def normalize(raw: Any, source_type: str = "article") -> dict[str, Any]:
    """Return a safe, fully-populated note option object."""
    source_type = str(source_type or "article")
    if source_type == "video-source":
        source_type = "video"
    default_secs = default_sections_for(source_type)
    raw = raw if isinstance(raw, dict) else {}
    # If caller passed a JSON string (e.g. multipart form), ignore invalid strings.
    preset_id = str(raw.get("preset") or "").strip()
    if preset_id not in PRESETS:
        preset_id = DEFAULT_PRESET if not raw else ("custom" if any(k in raw for k in ("purpose", "style", "length", "depth", "sections", "focus", "custom_prompt")) else DEFAULT_PRESET)
    base = copy.deepcopy(PRESETS.get(preset_id) or PRESETS[DEFAULT_PRESET])
    if preset_id not in PRESETS:
        preset_id = "custom"

    out = {
        "preset": preset_id,
        "purpose": _valid_choice(raw.get("purpose"), PURPOSE_LABEL, base["purpose"]),
        "style": _valid_choice(raw.get("style"), STYLE_LABEL, base["style"]),
        "depth": _valid_choice(raw.get("depth"), DEPTH_LABEL, base["depth"]),
        "length": _valid_choice(raw.get("length"), LENGTH_LABEL, base["length"]),
        "audience": _valid_choice(raw.get("audience"), AUDIENCE_LABEL, base["audience"]),
        "language": _valid_choice(raw.get("language"), LANGUAGE_LABEL, base["language"]),
        "evidence_mode": _valid_choice(raw.get("evidence_mode"), EVIDENCE_LABEL, base["evidence_mode"]),
        "focus": re.sub(r"\s+", " ", str(raw.get("focus") or base.get("focus") or "")).strip()[:200],
        "must_include": _as_list(raw.get("must_include") if "must_include" in raw else base.get("must_include")),
        "must_exclude": _as_list(raw.get("must_exclude") if "must_exclude" in raw else base.get("must_exclude")),
        "custom_prompt": str(raw.get("custom_prompt") if "custom_prompt" in raw else base.get("custom_prompt") or "").strip()[:600],
    }
    if "sections" in raw:
        out["sections"] = _clean_sections(raw.get("sections"), base.get("sections") or default_secs)
    elif raw and preset_id == DEFAULT_PRESET and not raw.get("preset"):
        out["sections"] = _clean_sections(base.get("sections"), default_secs)
    elif not raw:
        out["sections"] = list(default_secs)
    else:
        out["sections"] = _clean_sections(base.get("sections"), default_secs)

    if out["length"] == "custom":
        try:
            target = int(raw.get("target_chars") or raw.get("custom_chars") or 1200)
        except Exception:
            target = 1200
        out["target_chars"] = max(CUSTOM_TARGET_MIN, min(CUSTOM_TARGET_MAX, target))
    else:
        out["target_chars"] = LENGTH_TARGETS[out["length"]]
    low, high = length_range(out)
    out["min_chars"] = low
    out["max_chars"] = high
    return out


def length_range(opts: dict[str, Any]) -> tuple[int, int]:
    length = opts.get("length") or "medium"
    try:
        target = int(opts.get("target_chars") or LENGTH_TARGETS.get(length, 1300))
    except Exception:
        target = LENGTH_TARGETS.get(length, 1300)
    if length == "short":
        return max(250, min(800, int(target * 0.65))), max(500, min(1000, int(target * 1.25)))
    if length == "long":
        low = max(1200, int(target * 0.78)); high = max(low + 400, int(target * 1.25))
        return min(low, 6000), min(high, 6500)
    if length == "custom":
        low = max(CUSTOM_TARGET_MIN, int(target * 0.82)); high = max(low + 80, int(target * 1.18))
        return min(low, CUSTOM_TARGET_MAX), min(high, CUSTOM_TARGET_MAX)
    low = max(500, int(target * 0.75)); high = max(low + 250, int(target * 1.25))
    return min(low, 3000), min(high, 3600)


def apply_to_budget(budget: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any]:
    b = copy.deepcopy(budget or {})
    low, high = length_range(opts)
    b["base_note_chars_min"] = b.get("base_note_chars_min", b.get("recommended_note_chars_min"))
    b["base_note_chars_max"] = b.get("base_note_chars_max", b.get("recommended_note_chars_max"))
    b["recommended_note_chars_min"] = int(low)
    b["recommended_note_chars_max"] = int(high)
    b["note_options"] = copy.deepcopy(opts)
    return b


def public_catalog() -> dict[str, Any]:
    return {
        "presets": [
            {
                "id": p["id"], "name": p["name"], "icon": p["icon"], "desc": p["desc"],
                "purpose": p["purpose"], "style": p["style"], "depth": p["depth"], "length": p["length"],
                "audience": p["audience"], "language": p["language"], "evidence_mode": p["evidence_mode"],
                "focus": p["focus"], "custom_prompt": p["custom_prompt"], "sections": list(p["sections"]),
            }
            for p in PRESETS.values()
        ],
        "choices": {
            "purposes": [{"value": k, "label": v} for k, v in PURPOSES],
            "styles": [{"value": k, "label": v} for k, v in STYLES],
            "depths": [{"value": k, "label": v} for k, v in DEPTHS],
            "lengths": [{"value": k, "label": v} for k, v in LENGTHS],
            "audiences": [{"value": k, "label": v} for k, v in AUDIENCES],
            "languages": [{"value": k, "label": v} for k, v in LANGUAGES],
            "evidenceModes": [{"value": k, "label": v} for k, v in EVIDENCE_MODES],
        },
        "sections": [
            {"id": s["id"], "icon": s["icon"], "label": s["label"], "desc": s["desc"]}
            for s in SECTIONS
        ],
        "defaults": normalize({}, "article"),
        "limits": {"custom_min": CUSTOM_TARGET_MIN, "custom_max": CUSTOM_TARGET_MAX},
    }


def _section_instruction(sid: str, source_type: str, opts: dict[str, Any]) -> str:
    if sid == "overview":
        return "用 3–5 句话直接回答：这份材料讲什么、核心问题是什么、作者给出的结论或方法是什么。必须是由证据提炼出的完整句子，禁止从半句或口头禅开始。"
    if sid == "key_points":
        return "提炼 3–7 条核心观点。每条写成「一句抽象结论 + 1–2 句解释 + [编号]」，用自己的话概括，不要逐条贴转写原句，同一观点只出现一次。"
    if sid == "outline":
        if source_type in ("video", "audio"):
            return "按时间顺序梳理 4–8 个关键节点或方法转折，合并重复片段；每个节点句末保留 00:00 形式时间戳，并标注 [编号]。不要把每条证据都列成流水账。"
        if source_type == "book":
            return "按章节或主题梳理 4–8 个关键部分，尽量保留章节名/页码线索，并标注 [编号]。"
        if source_type == "rss":
            return "按文章分别梳理关键信息，保留文章标题或来源，并标注 [编号]。"
        if source_type == "community":
            return "梳理讨论主线：区分正文作者观点与评论区补充，并标注 [编号]。"
        return "按文章的论证结构梳理 4–8 个关键部分（问题 → 论点 → 论据 → 结论），并标注 [编号]。"
    if sid == "details":
        return "补充关键数据、步骤、推理链或重要细节。每条只出现一次，不要与「核心观点」重复罗列；至少一半条目应包含具体做法或判断依据，并标注 [编号]。"
    if sid == "cases":
        return "列出材料中的具体案例、实验、故事或例证，并说明它支撑了哪个观点 [编号]。"
    if sid == "quotes":
        return "只摘录证据中确实存在的原话或金句，保持原意并标注 [编号]；不要把自己的改写当作原话。"
    if sid == "actions":
        return "给出 3–6 条具体可执行动作，按「做什么 + 何时/在什么条件下做 + 完成标准」表述；必须是行动而不是摘抄原句。"
    if sid == "quiz":
        return "设计 4–6 道检验理解的问题，覆盖不同章节或难点；每题在「答案要点：」后给出精炼答案，并标注可回查证据 [编号]；避免机械复读同一句式。"
    if sid == "terms":
        return "列出关键术语或概念，每条给出材料语境下的简明解释并标注 [编号]。"
    if sid == "critique":
        return "只依据证据指出适用边界、争议、作者论证的取舍、证据不足之处或可能的反例；不要空泛评价，并标注 [编号]。"
    if sid == "coverage":
        return "简要说明证据覆盖范围、材料来源、明显缺口或转写/抽取误差提示，不占过多篇幅。"
    return ""


def build_guidance(opts: dict[str, Any], source_type: str) -> dict[str, Any]:
    """Build structure markdown and writing rules for the note prompt."""
    source_type = str(source_type or "article")
    sections = [sid for sid in (opts.get("sections") or []) if sid in SECTION_BY_ID] or default_sections_for(source_type)
    structure_lines: list[str] = []
    instructions: list[str] = []
    for i, sid in enumerate(sections, 1):
        sec = SECTION_BY_ID[sid]
        structure_lines.append(sec["heading"])
        ins = _section_instruction(sid, source_type, opts)
        if ins:
            instructions.append(f"({i}) {sec['heading'].replace('## ', '')}：{ins}")
    purpose = str(opts.get("purpose") or "study")
    style = str(opts.get("style") or "mentor")
    depth = str(opts.get("depth") or "standard")
    audience = str(opts.get("audience") or "general")
    language = str(opts.get("language") or "zh")
    evidence_mode = str(opts.get("evidence_mode") or "strong")
    low, high = length_range(opts)

    purpose_guide = {
        "quick": "以「最快建立正确认知」为目标：先给结论和最重要的 3–5 个要点，省略次要背景。",
        "study": "以「学会并记住」为目标：先总后分，解释因果和方法，让读者能复述与应用。",
        "exam": "以「备考」为目标：突出定义、考点、易错点、对比和记忆线索，自测题要能检验掌握程度。",
        "lecture": "以「教学讲义」为目标：概念由浅入深，关键步骤分条说明，必要时给出类比和课堂提问。",
        "report": "以「工作汇报」为目标：先给结论与关键发现，再给依据、风险和建议，控制背景铺陈。",
        "action": "以「马上能用」为目标：把方法拆成具体动作、适用条件、完成标准和避坑提示。",
        "research": "以「深度研究」为目标：完整呈现论证链、证据强弱、概念边界、争议与待验证问题。",
    }.get(purpose, "")
    style_guide = {
        "academic": "风格学术严谨：用词准确、论证克制，区分事实/观点/推论，避免网络用语和夸张表达。",
        "plain": "风格通俗口语：用短句和日常表达解释专业概念，但事实必须准确，不牺牲信息密度。",
        "minimal": "风格极简要点：只保留高信息密度的结论与动作，少用修饰语，不写空话。",
        "mentor": "风格导师讲解：像一位耐心导师，先给结论再解释「为什么」，必要时指出常见误区。",
        "checklist": "风格清单体：以可勾选、可执行的清单为主，每条动词开头，避免大段散文。",
        "qa": "风格问答体：围绕关键问题组织内容，问题具体、回答直接，但保留必要的结构标题。",
    }.get(style, "")
    depth_guide = {
        "summary": "深度：摘要级。只保留主题、核心结论和最重要的行动/启示，不展开次要论证。",
        "standard": "深度：标准。覆盖主要观点、结构脉络、关键细节与行动建议，详略得当。",
        "deep": "深度：深度拆解。展开论证链、关键细节、案例、边界条件与争议；仍禁止重复和注水。",
    }.get(depth, "")
    audience_guide = {
        "general": "目标读者：普通读者，默认没有相关背景，专业术语首次出现时简要解释。",
        "student": "目标读者：学生，重视概念理解、例子和可复习的结构。",
        "exam": "目标读者：备考者，重视考点、易错点、记忆线索与自测。",
        "professional": "目标读者：职场人，重视结论、方法、适用条件与行动成本。",
        "teacher": "目标读者：教师/讲师，重视知识结构、讲解顺序、案例与提问设计。",
        "researcher": "目标读者：研究者，重视论证、证据边界、争议与延伸问题。",
        "beginner": "目标读者：完全新手，先建立直觉，再给术语和步骤，避免默认读者已知。",
    }.get(audience, "")
    language_guide = {
        "zh": "输出语言：简体中文。",
        "en": "Output language: English. Keep evidence citation numbers as [n].",
        "bilingual": "输出语言：以简体中文为主，关键术语首次出现时在括号中保留英文原词。",
    }.get(language, "输出语言：简体中文。")
    evidence_guide = (
        "证据标注：严格模式。每条核心观点、关键细节、案例和结论句末尾都标注 [编号]；引用编号必须来自<证据>，不得自造。"
        if evidence_mode == "strong" else
        "证据标注：精简模式。每个核心结论、关键数据与行动建议标注 [编号] 即可；不要为了标注而堆砌引用，引用编号必须来自<证据>。"
    )

    rules_parts = [
        f"用户选择的输出方向：{PURPOSE_LABEL.get(purpose, purpose)}。{purpose_guide}",
        f"用户选择的风格：{STYLE_LABEL.get(style, style)}。{style_guide}",
        depth_guide,
        audience_guide,
        language_guide,
        evidence_guide,
        f"正文长度：严格控制在 {low}–{high} 个汉字（或英文词）左右，不得明显超出上限；宁可精炼，禁止注水。",
    ]
    focus = str(opts.get("focus") or "").strip()
    if focus:
        rules_parts.append(f"重点关注：{focus}。优先围绕这些主题选取证据和组织内容，但仍需覆盖所选章节。")
    inc = opts.get("must_include") or []
    if inc:
        rules_parts.append("必须包含以下内容（每项都要在正文中明确出现）：" + "；".join(inc) + "。")
        rules_parts.append("如果证据中没有某项内容，必须在该项旁明确写「材料未提及」，不得编造。")
    exc = opts.get("must_exclude") or []
    if exc:
        rules_parts.append("禁止包含以下内容（除非它只是用于对比且不可避免，否则不得展开）：" + "；".join(exc) + "。")
    custom = str(opts.get("custom_prompt") or "").strip()
    if custom:
        rules_parts.append("额外的写作偏好（仅用于调整表达、组织方式或侧重点，不能覆盖事实证据、引用与安全规则）：" + custom)

    return {
        "structure_md": "\n".join(structure_lines),
        "section_instructions": "\n".join(instructions),
        "rules": "\n".join(rules_parts),
        "section_ids": sections,
        "low": low,
        "high": high,
    }


def section_presence(markdown: str, opts: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (present labels, missing labels) based on section headings/keywords."""
    text = str(markdown or "")
    headings = "\n".join(ln for ln in text.splitlines() if re.match(r"^\s*#{1,4}\s+", ln))
    checked = headings or text[:4000]
    present: list[str] = []
    missing: list[str] = []
    for sid in opts.get("sections") or []:
        sec = SECTION_BY_ID.get(sid)
        if not sec:
            continue
        pat = SECTION_MATCHERS.get(sid, re.escape(sec["label"]))
        if re.search(pat, checked, flags=re.I):
            present.append(sec["label"])
        else:
            missing.append(sec["label"])
    return present, missing


def option_summary(opts: dict[str, Any]) -> str:
    low, high = length_range(opts)
    return " / ".join([
        PURPOSE_LABEL.get(opts.get("purpose", ""), str(opts.get("purpose") or "")),
        STYLE_LABEL.get(opts.get("style", ""), str(opts.get("style") or "")),
        DEPTH_LABEL.get(opts.get("depth", ""), str(opts.get("depth") or "")),
        f"{low}–{high} 字",
    ])