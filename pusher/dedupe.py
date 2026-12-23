"""标题规范化与近似去重：避免同一事件被多家来源重复推送。"""
from __future__ import annotations

import re

_TAG_PREFIX = re.compile(r"^(【[^】]{1,24}】|\[[^\]]{1,16}\]|（[^）]{1,16}）)")
_NON_WORD = re.compile(r"[^\w\u4e00-\u9fff]+")


def normalize_title(title: str) -> str:
    s = (title or "").strip()
    for _ in range(3):
        s = _TAG_PREFIX.sub("", s).strip()
    s = re.sub(r"\s+", "", s).lower()
    s = _NON_WORD.sub("", s)
    return s


def _bigrams(s: str) -> set[str]:
    return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def is_duplicate_title(norm_title: str, other_norms: list[str]) -> bool:
    """精确相同，或较短标题与另一标题的双字重叠度很高（≥0.72 且共享至少 8 个）。"""
    if not norm_title:
        return False
    if norm_title in other_norms:
        return True
    if len(norm_title) < 8:
        return False
    bn = _bigrams(norm_title)
    for other in other_norms:
        if len(other) < 8 or other == norm_title:
            continue
        bo = _bigrams(other)
        inter = len(bn & bo)
        if inter >= 8 and inter / min(len(bn), len(bo)) >= 0.72:
            return True
    return False


def dedupe_items(items: list[dict]) -> tuple[list[dict], int]:
    """按给定顺序去重，保留先出现的条目；返回 (去重后列表, 合并掉的条数)。"""
    kept: list[dict] = []
    norms: list[str] = []
    for it in items:
        n = normalize_title(it.get("title", ""))
        if is_duplicate_title(n, norms):
            continue
        kept.append(it)
        norms.append(n)
    return kept, len(items) - len(kept)
