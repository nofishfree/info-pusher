"""配置加载与默认值。"""
from __future__ import annotations

from pathlib import Path

import yaml

DEFAULT_CATEGORIES = {"policy": "政策", "tech": "科技与大厂", "ai": "AI 前沿"}
DEFAULT_CHANNELS = {"email": True, "pushplus": True, "ntfy_p0": True}


def load_config(path: str | Path) -> dict:
    path = Path(path)
    with path.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    cfg.setdefault("timezone", "Asia/Shanghai")
    cfg.setdefault("state_file", "state/state.json")
    cfg.setdefault("retention_days", 30)
    cfg.setdefault("recent_title_days", 3)
    cfg.setdefault("fetch_timeout", 15)
    cfg.setdefault("sources", [])
    cfg.setdefault("p0_keywords", [])
    cfg.setdefault("high_keywords", [])

    categories = dict(DEFAULT_CATEGORIES)
    categories.update(cfg.get("categories") or {})
    cfg["categories"] = categories

    channels = dict(DEFAULT_CHANNELS)
    channels.update(cfg.get("channels") or {})
    cfg["channels"] = {k: bool(v) for k, v in channels.items()}

    digest = cfg.setdefault("digest", {}) or {}
    digest.setdefault("morning", "08:00")
    digest.setdefault("evening", "20:00")
    digest.setdefault("window_hours", 4)
    digest.setdefault("max_items", 18)
    digest.setdefault("per_category", 7)
    digest.setdefault("max_wechat_chars", 5000)
    cfg["digest"] = digest

    llm = cfg.setdefault("llm", {}) or {}
    llm.setdefault("enabled", False)
    llm.setdefault("base_url", "https://api.deepseek.com/v1")
    llm.setdefault("model", "deepseek-chat")
    llm.setdefault("max_tokens", 300)
    cfg["llm"] = llm

    for src in cfg["sources"]:
        src.setdefault("enabled", True)
        src.setdefault("default_level", "normal")
        src.setdefault("max_items", 12)
        src.setdefault("high_keywords", [])
        src.setdefault("type", "rss")
        src.setdefault("normal_to_digest", True)
    return cfg
