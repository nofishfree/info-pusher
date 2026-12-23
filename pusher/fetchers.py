"""信息源抓取：RSS/Atom 与政府网静态 JSON。

硬性规则第一道闸门：仅接受带有效 http(s) 原文链接的条目；
无链接 / 非 http(s) / 仅指向站点首页的条目在入库前丢弃并计数。
"""
from __future__ import annotations

import calendar
import hashlib
import html
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests

log = logging.getLogger("fetcher")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 InfoPusher/2.0"
)
TAG_RE = re.compile(r"<[^>]+>")
TRACKING_KEYS = {"spm", "from", "share_token", "share_source", "fbclid", "gclid"}


@dataclass
class FetchResult:
    items: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    skipped_no_link: int = 0

    @property
    def ok_sources(self) -> int:
        return sum(1 for v in self.counts.values() if v >= 0)


def clean_text(text: str | None, limit: int = 300) -> str:
    if not text:
        return ""
    s = html.unescape(TAG_RE.sub(" ", str(text)))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def normalize_article_link(raw: str | None, base_url: str | None = None) -> str:
    """校验并返回可展示的原文链接（绝对地址）。无效返回空字符串。

    - 仅允许 http / https；
    - 相对地址按 base_url 补全；
    - 仅指向站点首页（path 为空或 "/" 且无 query）视为无效；
    - 保留原始 query（展示原地址），不做改写。
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("javascript:", "mailto:", "tel:", "#")):
        return ""
    try:
        link = urljoin(base_url, raw) if base_url else raw
        parts = urlsplit(link)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    if parts.path in ("", "/") and not parts.query:
        return ""
    if any(ch.isspace() for ch in link):
        link = link.replace(" ", "%20")
    return link


def canonical_url(link: str) -> str:
    """仅用于去重哈希：去掉锚点与跟踪参数，规范主机名大小写。"""
    parts = urlsplit(link.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_KEYS
    ]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), ""))


def make_id(link: str, title: str, source_name: str) -> str:
    key = canonical_url(link) if link else f"{source_name}|{title}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _struct_to_iso(struct_time) -> str | None:
    try:
        return _iso_utc(datetime.fromtimestamp(calendar.timegm(struct_time), tz=timezone.utc))
    except Exception:  # noqa: BLE001
        return None


def _get(url: str, timeout: int, accept: str) -> requests.Response:
    resp = requests.get(
        url,
        headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp


def _raw_entries_rss(source: dict, timeout: int) -> tuple[list[dict], int]:
    resp = _get(
        source["url"],
        timeout,
        "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.8",
    )
    parsed = feedparser.parse(resp.content)
    entries = parsed.get("entries") or []
    if not entries:
        raise RuntimeError(f"未解析到条目（bozo={bool(parsed.get('bozo'))}）")

    raw: list[dict] = []
    skipped = 0
    for e in entries[: int(source.get("max_items", 15))]:
        title = clean_text(e.get("title"), 200)
        if not title:
            continue
        link_raw = e.get("link") or ""
        if not link_raw:
            guid = e.get("id") or ""
            if isinstance(guid, str) and guid.lower().startswith(("http://", "https://")):
                link_raw = guid
        link = normalize_article_link(link_raw, source["url"])
        if not link:
            skipped += 1
            continue
        summary = clean_text(e.get("summary") or e.get("description") or "", 260)
        published = _struct_to_iso(e.get("published_parsed") or e.get("updated_parsed"))
        raw.append(
            {
                "title": title,
                "link": link,
                "summary": summary,
                "published": published,
                "precision": "datetime" if published else None,
            }
        )
    return raw, skipped


def _raw_entries_gov_json(source: dict, timeout: int, tz_name: str) -> tuple[list[dict], int]:
    resp = _get(source["url"], timeout, "application/json, */*;q=0.8")
    data = json.loads(resp.content.decode("utf-8", errors="replace").lstrip("\ufeff"))
    if not isinstance(data, list):
        raise RuntimeError("JSON 格式不是列表")

    tz = ZoneInfo(tz_name)
    raw: list[dict] = []
    skipped = 0
    for row in data[: int(source.get("max_items", 20))]:
        title = clean_text(row.get("TITLE"), 200)
        if not title:
            continue
        link = normalize_article_link(row.get("URL"), source["url"])
        if not link:
            skipped += 1
            continue
        date_str = (row.get("DOCRELPUBTIME") or "").strip()
        published = None
        precision = None
        if len(date_str) >= 10:
            try:
                d = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=tz)
                published = _iso_utc(d)
                precision = "date"
            except ValueError:
                pass
        raw.append(
            {
                "title": title,
                "link": link,
                "summary": clean_text(row.get("SUB_TITLE"), 200),
                "published": published,
                "precision": precision,
            }
        )
    return raw, skipped


def fetch_source(source: dict, timeout: int, tz_name: str) -> tuple[list[dict], int]:
    stype = source.get("type", "rss")
    if stype == "rss":
        raw, skipped = _raw_entries_rss(source, timeout)
    elif stype == "gov_json":
        raw, skipped = _raw_entries_gov_json(source, timeout, tz_name)
    else:
        raise ValueError(f"不支持的 type: {stype}")

    items = []
    for r in raw:
        item = dict(r)
        item["source"] = source["name"]
        item["category"] = source["category"]
        item["id"] = make_id(item["link"], item["title"], source["name"])
        items.append(item)
    return items, skipped


def fetch_all(cfg: dict) -> FetchResult:
    """并发抓取所有启用的信息源；单个源失败不影响其它源。"""
    timeout = int(cfg.get("fetch_timeout", 15))
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    sources = [s for s in cfg.get("sources", []) if s.get("enabled", True)]

    result = FetchResult()
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(sources)))) as pool:
        futures = {pool.submit(fetch_source, s, timeout, tz_name): s for s in sources}
        for fut in as_completed(futures):
            src = futures[fut]
            try:
                got, skipped = fut.result()
                result.counts[src["name"]] = len(got)
                result.skipped_no_link += skipped
                result.items.extend(got)
                if skipped:
                    log.info("来源 [%s] 丢弃无有效原文链接条目 %s 条", src["name"], skipped)
            except Exception as exc:  # noqa: BLE001
                result.failures.append({"source": src["name"], "error": f"{type(exc).__name__}: {exc}"})
                result.counts[src["name"]] = -1
                log.warning("抓取失败 [%s]: %s", src["name"], exc)

    order = {s["name"]: i for i, s in enumerate(sources)}
    result.items.sort(key=lambda it: order.get(it["source"], 999))
    return result
