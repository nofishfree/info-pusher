"""信息分级：p0（PushPlus + ntfy 双发）/ high（PushPlus 即时）/ normal（进早晚报）。"""
from __future__ import annotations

import re


def matched_keyword(title: str, keywords: list[str]) -> str | None:
    """关键词匹配：纯文本为不区分大小写的子串；`re:` 开头按正则（忽略大小写）。"""
    haystack = title.lower()
    for kw in keywords or []:
        if not kw:
            continue
        kw = str(kw)
        if kw.startswith("re:"):
            try:
                if re.search(kw[3:], title, re.IGNORECASE):
                    return kw
            except re.error:
                continue
        elif kw.lower() in haystack:
            return kw
    return None


def classify(title: str, source: dict, p0_keywords: list[str], high_keywords: list[str]) -> tuple[str, str]:
    """返回 (level, reason)。顺序：P0 词 → P1 词（全局+本源）→ 来源默认高 → normal。"""
    kw = matched_keyword(title, p0_keywords)
    if kw:
        return "p0", kw
    kw = matched_keyword(title, list(high_keywords or []) + list(source.get("high_keywords") or []))
    if kw:
        return "high", kw
    if source.get("default_level", "normal") == "high":
        return "high", "来源默认高优先级"
    return "normal", ""
