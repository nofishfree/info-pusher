"""消息渲染与「每条资讯必须附原文地址」发送前校验。

约定：
- kind="news" 的消息，每个条目都必须带 原文：<url>（明文可复制）；
- validate_rendered 会逐一校验：条目数 == "原文：" 出现次数，且每条链接原文出现在正文/HTML 中；
- 校验失败抛 LinkValidationError，由调用方中止发送（fail-closed）。
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .dedupe import dedupe_items
from .fetchers import normalize_article_link

_LEVEL_RANK = {"p0": 2, "high": 1, "normal": 0}
_SHORT_CAT = {"policy": "政策", "tech": "科技", "ai": "AI"}
_SNIPPET_CUT = re.compile(r"(?:相关阅读|查看全文|阅读原文|点击查看|原文链接|责任编辑)[:：]?.*$", re.S)
_BAD_SNIPPET = re.compile(r"^(a hero image|an image|image:|图片|配图)", re.I)


class LinkValidationError(Exception):
    """渲染结果不满足硬性链接规则。"""


@dataclass
class Rendered:
    kind: str  # "news" | "system"
    items: list[dict] = field(default_factory=list)
    title: str = ""
    markdown: str | None = None
    plain: str | None = None
    html: str | None = None


def _parse_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def item_sort_time(item: dict) -> float:
    dt = _parse_dt(item.get("published")) or _parse_dt(item.get("first_seen"))
    return dt.timestamp() if dt else 0.0


def format_time(item: dict, tz: ZoneInfo, now_local: datetime) -> str:
    dt = _parse_dt(item.get("published")) or _parse_dt(item.get("first_seen"))
    if not dt:
        return ""
    local = dt.astimezone(tz)
    if item.get("precision") == "date":
        return local.strftime("%m-%d")
    if local.date() == now_local.date():
        return local.strftime("%H:%M")
    return local.strftime("%m-%d %H:%M")


def _md_text(text: str) -> str:
    s = str(text or "")
    for ch in ("\\", "[", "]", "*", "_"):
        s = s.replace(ch, "\\" + ch)
    return s


def _md_url(url: str) -> str:
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _fit_title(prefix: str, title: str, limit: int = 60) -> str:
    full = prefix + title
    if len(full) <= limit:
        return full
    keep = max(1, limit - len(prefix) - 1)
    return prefix + title[:keep] + "…"


def _snippet(item: dict) -> str:
    s = re.sub(r"\s+", " ", (item.get("summary") or "")).strip()
    if not s:
        return ""
    s = _SNIPPET_CUT.sub("", s).strip()
    if len(s) < 30 or _BAD_SNIPPET.match(s):
        return ""
    m = re.match(r"^(.{20,120}?)([。！？!?]|\.\s)", s)
    if m:
        s = m.group(1) + ("。" if m.group(2) in "。！？!?" else ".")
    elif len(s) > 120:
        s = s[:118].rstrip("，,、 ") + "…"
    return s


def alert_prefix(item: dict, labels: dict) -> str:
    short = _SHORT_CAT.get(item.get("category", ""), labels.get(item.get("category", ""), "资讯"))
    tag = "重要" if item.get("level") == "p0" else "即时"
    return f"【{tag}·{short}】"


# --------------------------------------------------------------------------
# 校验（硬性规则 §6.0）
# --------------------------------------------------------------------------

def validate_rendered(rendered: Rendered) -> None:
    if rendered.kind != "news":
        return
    if not rendered.items:
        raise LinkValidationError("资讯消息没有条目")
    for it in rendered.items:
        link = (it.get("link") or "").strip()
        if not normalize_article_link(link):
            raise LinkValidationError(f"条目缺少有效原文链接：{it.get('title', '')}")

    for field_name in ("markdown", "plain", "html"):
        text = getattr(rendered, field_name)
        if not text:
            continue
        check = html_lib.unescape(text) if field_name == "html" else text
        count = check.count("原文：")
        if count != len(rendered.items):
            raise LinkValidationError(
                f"{field_name}: 原文地址行数 {count} 与条目数 {len(rendered.items)} 不一致"
            )
        for it in rendered.items:
            if it["link"] not in check:
                raise LinkValidationError(f"{field_name}: 缺少条目原文链接 {it['link']}")


# --------------------------------------------------------------------------
# 即时提醒（P0 / P1）
# --------------------------------------------------------------------------

def render_alert(item: dict, labels: dict, tz: ZoneInfo, now_local: datetime | None = None) -> Rendered:
    now_local = now_local or datetime.now(tz)
    prefix = alert_prefix(item, labels)
    title = _fit_title(prefix, item.get("title", ""), 60)
    t = format_time(item, tz, now_local)
    p0 = item.get("level") == "p0"
    snip = _snippet(item)
    link = item["link"]

    md_lines = [f"**来源** {item.get('source', '')}", f"**时间** {t}"]
    plain_lines = [f"来源：{item.get('source', '')} ｜ 时间：{t}"]
    if item.get("reason"):
        reason_txt = str(item["reason"]).replace("`", "'")
        md_lines.append(f"**触发** `{reason_txt}`")
        plain_lines.append(f"触发：{item['reason']}")
    if p0:
        md_lines.append("**级别** 最高优先级（P0）")
        plain_lines.append("级别：最高优先级（P0）")
    md = "\n".join(md_lines)
    if snip:
        md += f"\n\n摘要：{snip}"
        plain_lines.append(f"摘要：{snip}")
    md += f"\n\n[查看原文]({_md_url(link)})  \n原文：{link}"
    plain_lines.append(f"原文：{link}")

    rendered = Rendered(
        kind="news",
        items=[item],
        title=title,
        markdown=md,
        plain="\n".join(plain_lines),
    )
    validate_rendered(rendered)
    return rendered


def render_email_fallback(rendered: Rendered, note: str = "PushPlus / ntfy 推送失败，改由邮件兜底送达。") -> Rendered:
    plain = (rendered.plain or rendered.markdown or "") + f"\n\n（{note}）"
    html = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'PingFang SC\','
        "'Microsoft YaHei',Arial,sans-serif;font-size:14px;line-height:1.7;color:#101828;\">"
        f'<pre style="white-space:pre-wrap;word-break:break-word;margin:0;font-family:inherit;">'
        f"{html_lib.escape(plain)}</pre></div>"
    )
    out = Rendered(kind="news", items=list(rendered.items), title=rendered.title, plain=plain, html=html)
    validate_rendered(out)
    return out


# --------------------------------------------------------------------------
# 简报条目选择（微信与邮箱共用同一份数据）
# --------------------------------------------------------------------------

def _sort_for_digest(items: list[dict]) -> list[dict]:
    ordered = sorted(
        items,
        key=lambda it: (
            _LEVEL_RANK.get(it.get("level"), 0),
            item_sort_time(it),
            it.get("first_seen", ""),
        ),
        reverse=True,
    )
    deduped, _ = dedupe_items(ordered)
    return deduped


def select_digest_items(pending: list[dict], labels: dict, max_items: int, per_category: int) -> list[dict]:
    ordered = _sort_for_digest(pending)
    sections: list[tuple[str, list[dict]]] = []
    for cat_key in labels:
        rows = [it for it in ordered if it.get("category") == cat_key][:per_category]
        if rows:
            sections.append((labels[cat_key], rows))
    others = [it for it in ordered if it.get("category") not in labels][:per_category]
    if others:
        sections.append(("其他", others))

    chosen: list[dict] = []
    idx = 0
    while len(chosen) < max_items:
        added = False
        for _, rows in sections:
            if idx < len(rows) and len(chosen) < max_items:
                chosen.append(rows[idx])
                added = True
        if not added:
            break
        idx += 1
    # 稳定排序为按分类分组（分类内保持重要度/时间顺序），作为微信与邮箱共同的展示顺序
    cat_index = {key: i for i, key in enumerate(labels.keys())}
    chosen.sort(key=lambda it: cat_index.get(it.get("category"), len(cat_index)))
    return chosen


def _group_flat(items: list[dict], labels: dict) -> list[tuple[str, dict]]:
    """把条目按 分类顺序 排成 (分类显示名, item) 扁平列表。"""
    out: list[tuple[str, dict]] = []
    for cat_key, cat_label in labels.items():
        for it in items:
            if it.get("category") == cat_key:
                out.append((cat_label, it))
    for it in items:
        if it.get("category") not in labels:
            out.append(("其他", it))
    return out


def _slot_meta(slot: str, now_local: datetime) -> tuple[str, str]:
    kind = "早报" if slot.endswith("morning") else "晚报"
    base = f"【{kind}】{now_local.month}月{now_local.day}日 政策·科技·AI 精选"
    return kind, base


# --------------------------------------------------------------------------
# 微信早晚报（PushPlus Markdown，完整 18 条；超长按条拆多条）
# --------------------------------------------------------------------------

def _render_wechat_digest(
    flat: list[tuple[str, dict]],
    labels: dict,
    tz: ZoneInfo,
    slot: str,
    now_local: datetime,
    overview: str | None,
    part_no: int,
    total_parts: int,
    total_items: int,
) -> Rendered:
    _, base_title = _slot_meta(slot, now_local)
    if total_parts == 1:
        title = f"{base_title}（{total_items} 条）"
        header = f"共 {total_items} 条 · {now_local.strftime('%H:%M')} 更新"
    else:
        title = f"{base_title}（{part_no}/{total_parts}）"
        header = f"第 {part_no}/{total_parts} 部分 · 共 {total_items} 条 · {now_local.strftime('%H:%M')} 更新"

    lines: list[str] = [header]
    if overview and part_no == 1:
        lines.append("")
        lines.append(f"> {overview.replace(chr(10), ' ')}")

    cat_order = list(labels.values()) + ["其他"]
    for cat_label in cat_order:
        rows = [it for lbl, it in flat if lbl == cat_label]
        if not rows:
            continue
        lines.append("")
        lines.append(f"### {cat_label}")
        for i, it in enumerate(rows, 1):
            star = "**重要**｜" if it.get("level") in ("p0", "high") else ""
            meta = " · ".join(x for x in (it.get("source", ""), format_time(it, tz, now_local)) if x)
            lines.append(f"{i}. {star}[{_md_text(it.get('title', ''))}]({_md_url(it['link'])})  ")
            lines.append(f"   {meta}  ")
            lines.append(f"   原文：{it['link']}")

    rendered = Rendered(
        kind="news",
        items=[it for _, it in flat],
        title=title,
        markdown="\n".join(lines).strip(),
    )
    validate_rendered(rendered)
    return rendered


def render_wechat_digest_parts(
    items: list[dict],
    labels: dict,
    tz: ZoneInfo,
    slot: str,
    now_local: datetime,
    overview: str | None = None,
    max_chars: int = 5000,
) -> list[Rendered]:
    if not items:
        return []
    flat = _group_flat(items, labels)
    # 先按 max_chars 拆分为若干条（每条通知多个条目），不得删条、不得省链接
    chunks: list[list[tuple[str, dict]]] = []
    cur: list[tuple[str, dict]] = []
    i = 0
    while i < len(flat):
        trial = cur + [flat[i]]
        probe = _render_wechat_digest(trial, labels, tz, slot, now_local, overview, 1, 1, len(items))
        if cur and len(probe.markdown or "") > max_chars:
            chunks.append(cur)
            cur = []
            continue
        cur = trial
        i += 1
    if cur:
        chunks.append(cur)

    total_parts = len(chunks)
    parts: list[Rendered] = []
    for idx, chunk in enumerate(chunks, 1):
        parts.append(
            _render_wechat_digest(chunk, labels, tz, slot, now_local, overview, idx, total_parts, len(items))
        )
    return parts


# --------------------------------------------------------------------------
# 邮箱早晚报（HTML 单列分类版 + 纯文本备选）
# --------------------------------------------------------------------------

def _email_html(
    flat: list[tuple[str, dict]],
    tz: ZoneInfo,
    slot: str,
    now_local: datetime,
    overview: str | None,
    total_items: int,
    subject: str,
) -> str:
    kind, _ = _slot_meta(slot, now_local)
    hhmm = now_local.strftime("%H:%M")
    date_cn = f"{now_local.year}年{now_local.month}月{now_local.day}日"

    cat_counts: list[str] = []
    cat_order = list(dict.fromkeys(lbl for lbl, _ in flat))
    for lbl in cat_order:
        cat_counts.append(f"{lbl} {sum(1 for x, _ in flat if x == lbl)} 条")
    counts_line = " · ".join(cat_counts) + f"（共 {total_items} 条）"
    preheader = f"{kind}｜{counts_line} · {hhmm} 更新"

    font = "-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',Arial,sans-serif"
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
        f"<title>{html_lib.escape(subject)}</title>",
        "</head>",
        '<body style="margin:0;padding:0;background-color:#f2f4f7;">',
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{html_lib.escape(preheader)}</div>',
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f2f4f7;">',
        '<tr><td align="center" style="padding:20px 10px;">',
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;max-width:600px;background-color:#ffffff;border:1px solid #e4e7ec;border-radius:10px;">',
        f'<tr><td style="padding:26px 28px 8px 28px;font-family:{font};">',
        f'<div style="font-size:13px;letter-spacing:1px;color:#667085;">{kind} · {date_cn}</div>',
        f'<h1 style="margin:8px 0 8px 0;font-size:24px;line-height:1.35;font-weight:700;color:#101828;">{kind}｜{now_local.month}月{now_local.day}日 政策·科技·AI 精选</h1>',
        f'<div style="font-size:13px;line-height:1.7;color:#475467;">{html_lib.escape(counts_line)} · {hhmm} 更新</div>',
    ]
    if overview:
        parts.append(
            '<div style="margin:14px 0 0 0;padding:10px 12px;background-color:#f8fafc;'
            'border-left:3px solid #175cd3;font-size:14px;line-height:1.7;color:#344054;">'
            f"{html_lib.escape(overview)}</div>"
        )
    parts.append("</td></tr>")
    parts.append(f'<tr><td style="padding:8px 28px 6px 28px;font-family:{font};">')

    for lbl in cat_order:
        rows = [it for x, it in flat if x == lbl]
        parts.append(
            '<div style="margin:18px 0 2px 0;padding-bottom:6px;border-bottom:1px solid #eaecf0;'
            'font-size:16px;line-height:1.5;font-weight:700;color:#101828;">'
            f'{html_lib.escape(lbl)} <span style="font-size:12px;font-weight:400;color:#667085;">{len(rows)} 条</span></div>'
        )
        for it in rows:
            link = html_lib.escape(it["link"], quote=True)
            title = html_lib.escape(it.get("title", ""))
            source = html_lib.escape(it.get("source", ""))
            t = html_lib.escape(format_time(it, tz, now_local))
            badge = ""
            if it.get("level") in ("p0", "high"):
                badge = (
                    '<span style="display:inline-block;padding:1px 6px;margin-right:6px;font-size:12px;'
                    "line-height:1.6;font-weight:600;color:#b42318;background-color:#fee4e2;"
                    'border-radius:4px;vertical-align:1px;">重要</span>'
                )
            parts.append('<div style="padding:12px 0 10px 0;border-bottom:1px solid #f2f4f7;">')
            parts.append(
                '<div style="font-size:15px;line-height:1.65;font-weight:600;color:#101828;">'
                f'{badge}<a href="{link}" style="color:#175cd3;text-decoration:none;">{title}</a></div>'
            )
            parts.append(f'<div style="margin-top:4px;font-size:12px;color:#667085;">{source} · {t}</div>')
            parts.append(
                '<div style="margin-top:4px;font-size:12px;line-height:1.6;color:#475467;word-break:break-all;">'
                f'原文：<a href="{link}" style="color:#475467;text-decoration:underline;">{link}</a></div>'
            )
            snip = _snippet(it)
            if snip:
                parts.append(
                    '<div style="margin-top:6px;font-size:13px;line-height:1.65;color:#475467;">'
                    f"{html_lib.escape(snip)}</div>"
                )
            parts.append("</div>")

    parts.append("</td></tr>")
    parts.append(
        f'<tr><td style="padding:10px 28px 24px 28px;font-family:{font};font-size:12px;line-height:1.7;color:#98a2b3;">'
        f"本期由自动程序生成 · 共 {total_items} 条 · 每条均附原文地址 · 更新时间 {hhmm}</td></tr>"
    )
    parts.append("</table>")
    parts.append("</td></tr>")
    parts.append("</table>")
    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)


def render_email_digest(
    items: list[dict],
    labels: dict,
    tz: ZoneInfo,
    slot: str,
    now_local: datetime,
    overview: str | None = None,
) -> Rendered:
    kind, base_title = _slot_meta(slot, now_local)
    total = len(items)
    subject = f"{base_title}（{total} 条）"
    hhmm = now_local.strftime("%H:%M")
    flat = _group_flat(items, labels)

    plain_parts: list[str] = [subject, f"共 {total} 条 · {hhmm} 更新"]
    if overview:
        plain_parts += ["", overview]
    cat_order = list(dict.fromkeys(lbl for lbl, _ in flat))
    for lbl in cat_order:
        rows = [it for _, it in flat if _ == lbl]
        plain_parts += ["", f"== {lbl}（{len(rows)} 条）=="]
        for i, it in enumerate(rows, 1):
            star = "[重要] " if it.get("level") in ("p0", "high") else ""
            meta = " · ".join(x for x in (it.get("source", ""), format_time(it, tz, now_local)) if x)
            plain_parts.append(f"{i}. {star}{it.get('title', '')}")
            plain_parts.append(f"   {meta}")
            plain_parts.append(f"   原文：{it['link']}")
            snip = _snippet(it)
            if snip:
                plain_parts.append(f"   摘要：{snip}")
    plain_parts += ["", f"{kind}由自动程序生成 · 共 {total} 条 · 每条均附原文地址 · 更新时间 {hhmm}"]

    html = _email_html(flat, tz, slot, now_local, overview, total, subject)
    rendered = Rendered(kind="news", items=list(items), title=subject, html=html, plain="\n".join(plain_parts))
    validate_rendered(rendered)
    return rendered


# --------------------------------------------------------------------------
# 系统通知（非资讯条目，不适用原文地址规则）
# --------------------------------------------------------------------------

def render_system(title: str, body: str) -> Rendered:
    safe = html_lib.escape(body).replace("\n", "<br>")
    html = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'PingFang SC\','
        "'Microsoft YaHei',Arial,sans-serif;font-size:14px;line-height:1.75;color:#101828;\">"
        f"{safe}</div>"
    )
    return Rendered(kind="system", items=[], title=title, markdown=body, plain=body, html=html)
