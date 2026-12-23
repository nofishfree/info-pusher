"""核心业务：新条目处理、即时推送与重试/兜底、简报批次跨通道重试。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .classifier import classify
from .dedupe import is_duplicate_title, normalize_title
from .fetchers import normalize_article_link
from .render import (
    Rendered,
    item_sort_time,
    render_alert,
    render_email_digest,
    render_email_fallback,
    render_wechat_digest_parts,
    select_digest_items,
    validate_rendered,
)
from .summarize import build_overview

log = logging.getLogger("engine")

MAX_ALERT_ATTEMPTS = 3
MAX_DIGEST_ATTEMPTS = 8

_PENDING_FIELDS = (
    "id",
    "title",
    "link",
    "source",
    "category",
    "summary",
    "published",
    "precision",
    "level",
    "reason",
)


# --------------------------------------------------------------------------
# 时间与记录辅助
# --------------------------------------------------------------------------

def parse_hhmm(value: str) -> tuple[int, int]:
    hh, mm = value.strip().split(":")
    return int(hh), int(mm)


def digest_slot(now_local: datetime, cfg: dict) -> str | None:
    """当前是否落在某期简报窗口内；是则返回唯一批次标识（按开始日期）。"""
    d = cfg["digest"]
    window = timedelta(hours=float(d.get("window_hours", 4)))
    for name in ("morning", "evening"):
        hh, mm = parse_hhmm(d[name])
        start = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start <= now_local < start + window:
            return f"{start.date().isoformat()}:{name}"
    return None


def pending_record(item: dict, now_iso: str) -> dict:
    rec = {k: item.get(k) for k in _PENDING_FIELDS}
    rec["first_seen"] = item.get("first_seen") or now_iso
    return rec


def _valid_link(item: dict) -> bool:
    return bool(normalize_article_link(item.get("link")))


def _recent_norms(state: dict) -> list[str]:
    return list((state.get("recent_titles") or {}).keys())


def _mark_recent(state: dict, title: str, now_iso: str) -> None:
    state.setdefault("recent_titles", {})[normalize_title(title)] = now_iso


def _enqueue_retry(state: dict, item: dict, targets: list[str], now_iso: str) -> None:
    if not targets:
        return
    entry = {
        "item": pending_record(item, now_iso),
        "targets": list(targets),
        "attempts": 1,
        "queued_at": now_iso,
    }
    state.setdefault("retry_alerts", []).append(entry)
    log.warning("即时消息进入重试队列：%s → %s", item.get("title", ""), ",".join(targets))


# --------------------------------------------------------------------------
# 即时提醒
# --------------------------------------------------------------------------

def _try_alert_targets(
    rendered: Rendered, item: dict, targets: list[str], notifier
) -> tuple[list[str], list[str]]:
    """按目标通道发送，返回 (成功通道, 失败通道)。"""
    ok_list: list[str] = []
    fail_list: list[str] = []
    for target in targets:
        if target == "pushplus":
            ok, detail = notifier.send_pushplus(rendered.title, rendered.markdown or "")
        elif target == "ntfy":
            ok, detail = notifier.send_ntfy(
                rendered.title, rendered.plain or "", priority=5, click=item.get("link")
            )
        else:
            ok, detail = False, f"未知通道 {target}"
        log.info("即时推送 [%s] %s | %s | %s", target, "成功" if ok else "失败", rendered.title, detail)
        (ok_list if ok else fail_list).append(target)
    return ok_list, fail_list


def deliver_alert(
    state: dict,
    item: dict,
    cfg: dict,
    notifier,
    labels: dict,
    tz: ZoneInfo,
    now_local: datetime,
    now_iso: str,
) -> str:
    """处理一条新即时条目：去重 → 目标通道 → 失败兜底/重试。返回状态字符串。"""
    norm = normalize_title(item.get("title", ""))
    if is_duplicate_title(norm, _recent_norms(state)):
        log.info("跳过近期重复即时提醒：%s", item.get("title", ""))
        return "duplicate"

    rendered = render_alert(item, labels, tz, now_local)
    level = item.get("level")
    if level == "p0":
        targets = notifier.p0_targets()
    else:
        targets = ["pushplus"] if notifier.available("pushplus") else []

    ok_list, fail_list = _try_alert_targets(rendered, item, targets, notifier)
    delivered = bool(ok_list)
    fallback_used = False

    # 所有目标通道失败，或根本没有可用目标通道：先尝试邮件兜底
    if (not targets) or (fail_list and len(fail_list) == len(targets)):
        if notifier.available("email"):
            fb = render_email_fallback(rendered)
            validate_rendered(fb)
            ok, detail = notifier.send_email(fb.title, fb.html, fb.plain or "")
            log.info("即时兜底邮件 %s | %s | %s", "成功" if ok else "失败", fb.title, detail)
            if ok:
                fallback_used = True
                delivered = True
            else:
                _enqueue_retry(state, item, fail_list or targets, now_iso)
        else:
            _enqueue_retry(state, item, fail_list or targets, now_iso)
    elif fail_list:
        # 部分通道失败：只重试失败通道，避免重复打扰已送达通道
        _enqueue_retry(state, item, fail_list, now_iso)

    if not targets and not fallback_used:
        log.error("即时消息没有任何可用通道：%s", item.get("title", ""))

    if delivered:
        _mark_recent(state, item.get("title", ""), now_iso)

    if not fail_list and targets:
        return "sent"
    if fallback_used:
        return "fallback_email"
    if delivered:
        return "partial_retry"
    return "failed_retry"


def retry_pending_alerts(
    state: dict, cfg: dict, notifier, labels: dict, tz: ZoneInfo, now_local: datetime, now_iso: str
) -> int:
    queue = state.get("retry_alerts") or []
    if not queue:
        return 0
    remaining: list[dict] = []
    resolved = 0
    for entry in queue:
        item = entry.get("item") or {}
        targets = [t for t in (entry.get("targets") or []) if t]
        if not item or not targets or not _valid_link(item):
            log.warning("丢弃无效重试条目：%s", item.get("title", ""))
            continue
        try:
            rendered = render_alert(item, labels, tz, now_local)
        except Exception as exc:  # noqa: BLE001
            log.exception("重试条目渲染或链接校验失败，已丢弃：%s | %s", item.get("title", ""), exc)
            continue
        ok_list, fail_list = _try_alert_targets(rendered, item, targets, notifier)
        if ok_list:
            _mark_recent(state, item.get("title", ""), now_iso)
        if not fail_list:
            resolved += 1
            continue
        entry["targets"] = fail_list
        entry["attempts"] = int(entry.get("attempts", 1)) + 1
        if entry["attempts"] >= MAX_ALERT_ATTEMPTS:
            log.error("即时消息重试 %s 次仍失败，放弃：%s", entry["attempts"], item.get("title", ""))
            continue
        remaining.append(entry)
    state["retry_alerts"] = remaining
    return resolved


# --------------------------------------------------------------------------
# 新条目处理
# --------------------------------------------------------------------------

def process_new_items(
    state: dict,
    cfg: dict,
    notifier,
    labels: dict,
    tz: ZoneInfo,
    now_local: datetime,
    now_iso: str,
    items: list[dict],
) -> dict:
    counts = {
        "new": 0, "p0": 0, "high": 0, "pending": 0, "sent": 0, "partial_retry": 0,
        "fallback_email": 0, "failed_retry": 0, "duplicate": 0, "skipped_invalid": 0, "ignored": 0,
    }
    seen = state.setdefault("seen", {})
    new_items = [it for it in items if it.get("id") not in seen]
    for it in new_items:
        seen[it["id"]] = now_iso
    counts["new"] = len(new_items)
    if not new_items:
        return counts

    sources = {s["name"]: s for s in cfg.get("sources", []) if s.get("enabled", True)}
    alerts: list[dict] = []
    for it in sorted(new_items, key=item_sort_time):
        src = sources.get(it.get("source", ""), {})
        level, reason = classify(it.get("title", ""), src, cfg.get("p0_keywords", []), cfg.get("high_keywords", []))
        rec = dict(it)
        rec["level"] = level
        rec["reason"] = reason
        rec["first_seen"] = now_iso
        if not _valid_link(rec):
            counts["skipped_invalid"] += 1
            log.warning("丢弃无有效原文链接条目：%s", rec.get("title", ""))
            continue
        if level in ("p0", "high"):
            alerts.append(rec)
            counts[level] += 1
        else:
            if src.get("normal_to_digest", True) is False:
                counts["ignored"] += 1
                continue
            state.setdefault("pending", []).append(pending_record(rec, now_iso))
            counts["pending"] += 1

    # P0 优先，其次按时间新的在前
    alerts.sort(key=lambda x: (0 if x["level"] == "p0" else 1, -item_sort_time(x)))
    for it in alerts:
        try:
            status = deliver_alert(state, it, cfg, notifier, labels, tz, now_local, now_iso)
        except Exception as exc:  # noqa: BLE001
            # fail-closed：渲染/链接校验异常时绝不发送，仅记录并跳过
            log.exception("即时消息渲染或校验失败，已中止该条：%s | %s", it.get("title", ""), exc)
            status = "failed_retry"
        if status in counts:
            counts[status] += 1
    return counts


# --------------------------------------------------------------------------
# 简报批次
# --------------------------------------------------------------------------

def _clean_pending(state: dict) -> None:
    pending = state.get("pending") or []
    valid = [it for it in pending if _valid_link(it)]
    if len(valid) != len(pending):
        log.warning("待汇总队列中丢弃无有效原文链接条目 %s 条", len(pending) - len(valid))
        state["pending"] = valid


def _create_digest_batch(
    state: dict, cfg: dict, labels: dict, tz: ZoneInfo, now_local: datetime, slot: str, now_iso: str
) -> None:
    d = cfg["digest"]
    chosen = select_digest_items(
        state.get("pending") or [], labels, int(d.get("max_items", 18)), int(d.get("per_category", 7))
    )
    overview = None
    if cfg.get("llm", {}).get("enabled"):
        overview = build_overview(chosen, labels, cfg["llm"])
    state["digest"] = {
        "slot": slot,
        "items": [pending_record(it, it.get("first_seen") or now_iso) for it in chosen],
        "overview": overview,
        "render_now": now_local.isoformat(),
        "delivered": {"email": False, "pushplus": False},
        "pushplus_parts": 0,
        "attempts": 0,
    }
    # 已入选的 18 条进入批次；其余待汇总条目按“已归档略过”处理
    state["pending"] = []
    log.info("生成简报批次 %s：入选 %s 条", slot, len(chosen))


def deliver_digest_batch(state: dict, cfg: dict, notifier, labels: dict, tz: ZoneInfo) -> bool:
    """尝试完成当前未完成简报批次；返回是否已完成。"""
    batch = state.get("digest")
    if not batch:
        return True
    items = batch.get("items") or []
    if not items:
        state["digest"] = None
        state["last_digest_slot"] = batch.get("slot", "")
        return True
    slot = batch.get("slot", "")
    render_now = datetime.fromisoformat(batch["render_now"])
    overview = batch.get("overview")
    delivered = batch.setdefault("delivered", {"email": False, "pushplus": False})
    targets = notifier.digest_targets()

    try:
        email_r = render_email_digest(items, labels, tz, slot, render_now, overview)
        parts = render_wechat_digest_parts(
            items,
            labels,
            tz,
            slot,
            render_now,
            overview,
            max_chars=int(cfg["digest"].get("max_wechat_chars", 5000)),
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("简报渲染/链接校验失败，放弃本批次：%s", exc)
        state["digest"] = None
        state["last_digest_slot"] = slot
        return False

    batch["attempts"] = int(batch.get("attempts", 0)) + 1

    for target in targets:
        if delivered.get(target):
            continue
        if target == "email":
            ok, detail = notifier.send_email(email_r.title, email_r.html, email_r.plain or "")
            log.info("简报邮件 %s | %s | %s", "成功" if ok else "失败", email_r.title, detail)
            if ok:
                delivered["email"] = True
        elif target == "pushplus":
            start = int(batch.get("pushplus_parts", 0))
            for idx in range(start, len(parts)):
                part = parts[idx]
                ok, detail = notifier.send_pushplus(part.title, part.markdown or "")
                log.info(
                    "简报微信 [PushPlus %s/%s] %s | %s | %s",
                    idx + 1, len(parts), "成功" if ok else "失败", part.title, detail,
                )
                if not ok:
                    break
                batch["pushplus_parts"] = idx + 1
            if int(batch.get("pushplus_parts", 0)) >= len(parts):
                delivered["pushplus"] = True

    all_done = all(delivered.get(t) for t in targets) if targets else False
    if all_done:
        state["last_digest_slot"] = slot
        state["digest"] = None
        log.info(
            "简报批次完成 %s（邮件=%s，微信=%s，分 %s 条）",
            slot, delivered.get("email"), delivered.get("pushplus"), len(parts),
        )
        return True

    if batch["attempts"] >= MAX_DIGEST_ATTEMPTS or not targets:
        log.error("简报批次 %s 重试 %s 次仍未完成，放弃并标记该期已处理", slot, batch["attempts"])
        state["last_digest_slot"] = slot
        state["digest"] = None
        return False

    log.warning(
        "简报批次 %s 部分通道未完成（attempts=%s），下次运行继续只补发失败通道",
        slot, batch["attempts"],
    )
    return False


def process_digests(
    state: dict,
    cfg: dict,
    notifier,
    labels: dict,
    tz: ZoneInfo,
    now_local: datetime,
    now_iso: str,
) -> str:
    _clean_pending(state)

    # 先续传未完成批次
    completed_existing = False
    if state.get("digest"):
        done = deliver_digest_batch(state, cfg, notifier, labels, tz)
        if not done and state.get("digest"):
            return "batch_pending"
        completed_existing = done

    slot = digest_slot(now_local, cfg)
    if completed_existing and state.get("last_digest_slot"):
        return "sent"
    if not slot:
        return "no_window"
    if state.get("last_digest_slot") == slot:
        return "already_done"
    if not state.get("pending"):
        state["last_digest_slot"] = slot
        return "empty"

    _create_digest_batch(state, cfg, labels, tz, now_local, slot, now_iso)
    done = deliver_digest_batch(state, cfg, notifier, labels, tz)
    return "sent" if done else "batch_pending"


def retry_incomplete_digest_on_any_run(
    state: dict, cfg: dict, notifier, labels: dict, tz: ZoneInfo
) -> bool:
    """即使不在窗口内，只要存在未完成批次就补发失败通道。返回是否仍有未完成批次。"""
    if not state.get("digest"):
        return False
    deliver_digest_batch(state, cfg, notifier, labels, tz)
    return bool(state.get("digest"))
