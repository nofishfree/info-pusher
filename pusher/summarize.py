"""可选：调用 OpenAI 兼容接口生成简报开头的一句话总览；默认关闭，失败自动降级。"""
from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger("summary")

SYSTEM_PROMPT = (
    "你是一名严谨的中文时政科技编辑。根据给定的今日要闻标题清单，写一段 2~3 句、"
    "不超过 120 字的中文总览，点出最值得关注的趋势或事件。只依据清单内容，不编造细节，"
    "不使用列表、标题或表情符号，直接输出正文。"
)


def build_overview(items: list[dict], labels: dict, llm_cfg: dict, timeout: int = 45) -> str | None:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not (llm_cfg.get("enabled") and api_key and items):
        return None
    base_url = (os.getenv("LLM_BASE_URL") or llm_cfg.get("base_url") or "").rstrip("/")
    model = os.getenv("LLM_MODEL") or llm_cfg.get("model")
    if not base_url or not model:
        return None

    lines = []
    for i, it in enumerate(items, 1):
        cat = labels.get(it.get("category", ""), it.get("category", ""))
        lines.append(f"{i}. [{cat}] {it.get('title', '')}（{it.get('source', '')}）")
    user_prompt = "今日要闻清单：\n" + "\n".join(lines)
    try:
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "max_tokens": int(llm_cfg.get("max_tokens", 300)),
                "stream": False,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
        return text[:400] or None
    except Exception as exc:  # noqa: BLE001
        log.warning("AI 总览生成失败，已降级为无总览简报：%s", exc)
        return None
