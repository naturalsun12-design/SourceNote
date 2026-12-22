"""来源适配器注册表。

把「某种来源走哪个执行管线、占用哪种任务队列」从 main.py 的大段
if/elif 中拆出来，新增来源时只需在这里注册一行，避免继续堆积分支。
"""

from __future__ import annotations

from typing import Any

# key -> (pipeline 值, 执行函数名, 队列类型)
# cpu 队列：会跑 Whisper / ffmpeg 等重 CPU、重内存任务，串行执行。
# io  队列：主要等待网络与 LLM，可与 cpu 队列并行（低内存时自动回退串行）。
ADAPTERS: dict[str, dict[str, str]] = {
    "seed": {"pipeline": "", "runner": "run_seed_task", "lane": "io"},
    "audio": {"pipeline": "audio", "runner": "run_audio_task", "lane": "cpu"},
    "article": {"pipeline": "article", "runner": "run_article_task", "lane": "io"},
    "video-source": {"pipeline": "video-source", "runner": "run_video_source_task", "lane": "cpu"},
    "book": {"pipeline": "book", "runner": "run_book_task", "lane": "io"},
    "rss": {"pipeline": "rss", "runner": "run_rss_task", "lane": "io"},
    "community": {"pipeline": "community", "runner": "run_community_task", "lane": "io"},
    "generic": {"pipeline": "", "runner": "run_real_task", "lane": "io"},
}

_BY_PIPELINE = {v["pipeline"]: v for k, v in ADAPTERS.items() if k != "seed" and v["pipeline"]}


def adapter_for(task: dict[str, Any]) -> dict[str, str]:
    """根据任务标记选择适配器；未知来源回退到通用真实任务管线。"""
    if task.get("_seedFastPath"):
        return ADAPTERS["seed"]
    pipeline = str(task.get("_pipeline") or "")
    return _BY_PIPELINE.get(pipeline, ADAPTERS["generic"])


def lane_for(task: dict[str, Any]) -> str:
    return adapter_for(task).get("lane", "io")


def runner_name_for(task: dict[str, Any]) -> str:
    return adapter_for(task).get("runner", "run_real_task")