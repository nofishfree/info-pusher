"""状态持久化：已见条目、待汇总队列、近期提醒标题、未完成简报批次、失败重试队列。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_PENDING = 400
MAX_RETRY_ALERTS = 50
MAX_RECENT_TITLES = 500


def default_state() -> dict:
    return {
        "seeded": False,
        "seen": {},            # item id -> ISO UTC (first seen)
        "pending": [],         # 待汇总条目（保留原链接）
        "recent_titles": {},   # 规范化标题 -> ISO UTC（近期已即时提醒）
        "digest": None,        # 未完成简报批次
        "last_digest_slot": "",
        "retry_alerts": [],    # 即时发送失败待重试
    }


def load_state(path: str | Path) -> dict:
    path = Path(path)
    state = default_state()
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception:  # noqa: BLE001
            state = default_state()
    state.setdefault("seen", {})
    state.setdefault("pending", [])
    state.setdefault("recent_titles", {})
    state.setdefault("retry_alerts", [])
    return state


def save_state(path: str | Path, state: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _within(ts: str, cutoff: datetime) -> bool:
    try:
        return datetime.fromisoformat(ts) >= cutoff
    except Exception:  # noqa: BLE001
        return False


def prune(state: dict, retention_days: int, recent_title_days: int = 3, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=int(retention_days))

    seen = state.get("seen", {})
    for item_id, ts in list(seen.items()):
        if not _within(ts, cutoff):
            del seen[item_id]

    title_cutoff = now - timedelta(days=int(recent_title_days))
    recent = state.get("recent_titles", {})
    for key, ts in list(recent.items()):
        if not _within(ts, title_cutoff):
            del recent[key]
    if len(recent) > MAX_RECENT_TITLES:
        ordered = sorted(recent.items(), key=lambda kv: kv[1], reverse=True)[:MAX_RECENT_TITLES]
        state["recent_titles"] = dict(ordered)

    pending = state.get("pending", [])
    if len(pending) > MAX_PENDING:
        pending.sort(key=lambda it: it.get("first_seen", ""), reverse=True)
        state["pending"] = pending[:MAX_PENDING]

    if len(state.get("retry_alerts", [])) > MAX_RETRY_ALERTS:
        state["retry_alerts"] = state["retry_alerts"][-MAX_RETRY_ALERTS:]
