"""核心单元测试（仅依赖标准库 unittest，可用 python -m unittest discover -s tests -v 运行）。"""
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pusher.classifier import classify
from pusher.dedupe import dedupe_items, is_duplicate_title, normalize_title
from pusher.engine import (
    digest_slot,
    process_digests,
    process_new_items,
    retry_pending_alerts,
)
from pusher.fetchers import canonical_url, make_id, normalize_article_link
from pusher.render import (
    LinkValidationError,
    Rendered,
    render_alert,
    render_email_digest,
    render_wechat_digest_parts,
    select_digest_items,
    validate_rendered,
)
from pusher.state import default_state, prune

TZ = ZoneInfo("Asia/Shanghai")
LABELS = {"policy": "政策", "tech": "科技与大厂", "ai": "AI 前沿"}
NOW_LOCAL = datetime(2026, 12, 22, 8, 0, tzinfo=TZ)
NOW_ISO = NOW_LOCAL.astimezone(timezone.utc).isoformat(timespec="seconds")

TOPICS = [
    "保障性住房建设", "义务教育课改", "医保支付调整", "新能源汽车下乡", "养老服务扩容",
    "就业见习计划", "粮食安全保障", "专利保护强化", "信用体系建设", "绿色低碳转型",
    "折叠屏续航", "光刻机进展", "固态电池产线", "人形机器人量产", "开源数据库升级",
    "云服务降价", "智能驾驶法规", "低空经济试点", "卫星互联网组网", "量子计算原型",
    "多模态大模型", "具身智能数据", "推理芯片能效", "编程助手评测", "语音合成架构",
    "蛋白质结构预测", "智能体安全评测", "长文本检索方法", "视频生成一致性", "强化学习环境",
]


def make_item(i: int, category: str = "tech", level: str = "normal", title: str | None = None, link: str | None = None) -> dict:
    return {
        "id": f"id-{i}",
        "title": title or f"{TOPICS[i % len(TOPICS)]}动态{i:03d}",
        "link": link if link is not None else f"https://example.com/news/{i}.html",
        "source": {"policy": "中国政府网·要闻", "tech": "IT之家", "ai": "量子位"}[category],
        "category": category,
        "summary": "",
        "published": (NOW_LOCAL - timedelta(minutes=i)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        "precision": "datetime",
        "level": level,
        "reason": "测试关键词" if level != "normal" else "",
        "first_seen": NOW_ISO,
    }


def make_cfg() -> dict:
    return {
        "timezone": "Asia/Shanghai",
        "state_file": "state/state.json",
        "retention_days": 30,
        "recent_title_days": 3,
        "fetch_timeout": 5,
        "categories": dict(LABELS),
        "channels": {"email": True, "pushplus": True, "ntfy_p0": True},
        "digest": {
            "morning": "08:00",
            "evening": "20:00",
            "window_hours": 4,
            "max_items": 18,
            "per_category": 7,
            "max_wechat_chars": 5000,
        },
        "llm": {"enabled": False},
        "p0_keywords": ["关税", "re:GPT-?[5-9]"],
        "high_keywords": ["医保局", "re:Gemini\\s?[3456]"],
        "sources": [
            {"name": "中国政府网·要闻", "category": "policy", "default_level": "normal", "high_keywords": [], "normal_to_digest": True},
            {"name": "IT之家", "category": "tech", "default_level": "normal", "high_keywords": ["官宣"], "normal_to_digest": True},
            {"name": "量子位", "category": "ai", "default_level": "normal", "high_keywords": [], "normal_to_digest": True},
            {"name": "中新网·即时新闻", "category": "policy", "default_level": "normal", "high_keywords": ["医保局"], "normal_to_digest": False},
        ],
    }


class FakeNotifier:
    def __init__(self, available=None, fail=None):
        self._available = dict(available or {"email": True, "pushplus": True, "ntfy_p0": True})
        self.fail = set(fail or [])
        self.calls: list[tuple] = []

    def available(self, key: str) -> bool:
        return bool(self._available.get(key))

    def p0_targets(self) -> list[str]:
        targets = []
        if self.available("pushplus"):
            targets.append("pushplus")
        if self.available("ntfy_p0"):
            targets.append("ntfy")
        return targets

    def digest_targets(self) -> list[str]:
        return [t for t in ("email", "pushplus") if self.available(t)]

    def send_pushplus(self, title, content):
        self.calls.append(("pushplus", title, content))
        return ("pushplus" not in self.fail, "test")

    def send_email(self, subject, html, plain):
        self.calls.append(("email", subject, plain))
        return ("email" not in self.fail, "test")

    def send_ntfy(self, title, message, priority=5, click=None, topic=None):
        self.calls.append(("ntfy", title, message))
        return ("ntfy" not in self.fail, "test")


def _digest_pool():
    items = []
    for i in range(1, 11):
        items.append(make_item(i, "policy"))
    for i in range(20, 30):
        items.append(make_item(i, "tech"))
    for i in range(40, 50):
        items.append(make_item(i, "ai"))
    return items


class LinkAndDedupeTests(unittest.TestCase):
    def test_link_normalization_and_validation(self):
        self.assertEqual(normalize_article_link("https://www.gov.cn/a/b.htm"), "https://www.gov.cn/a/b.htm")
        self.assertEqual(normalize_article_link("/content_1.htm", "https://www.gov.cn/zhengce/"), "https://www.gov.cn/content_1.htm")
        self.assertEqual(normalize_article_link("http://example.com/?p=1"), "http://example.com/?p=1")
        for bad in ("", "javascript:void(0)", "mailto:a@b.com", "https://example.com/", "https://example.com"):
            self.assertEqual(normalize_article_link(bad), "", bad)

    def test_display_link_keeps_original_query_but_dedupe_canonical_strips_tracking(self):
        link = "https://www.infoq.cn/article/abc?utm_source=rss&utm_medium=article&id=7#top"
        self.assertEqual(normalize_article_link(link), link)  # 展示原链接不改写
        self.assertEqual(canonical_url(link), "https://www.infoq.cn/article/abc?id=7")
        self.assertEqual(make_id(link, "t", "s"), make_id("https://www.infoq.cn/article/abc?id=7", "t", "s"))

    def test_classifier_p0_p1_normal_order(self):
        src = {"default_level": "normal", "high_keywords": []}
        self.assertEqual(classify("国务院关税税则委员会发布公告", src, ["关税"], []), ("p0", "关税"))
        self.assertEqual(classify("OpenAI releases GPT-6 preview", src, ["re:GPT-?[5-9]"], []), ("p0", "re:GPT-?[5-9]"))
        self.assertEqual(classify("国家医保局发布新通知", src, ["关税"], ["医保局"]), ("high", "医保局"))
        self.assertEqual(classify("普通文章标题", {"default_level": "high"}, ["关税"], ["医保局"]), ("high", "来源默认高优先级"))
        self.assertEqual(classify("普通文章标题", src, ["关税"], ["医保局"]), ("normal", ""))

    def test_dedupe_title_and_items(self):
        a = normalize_title("【视频】中央军委主席习近平签署命令 发布《中外联合军事训练条例》")
        b = normalize_title("中央军委主席习近平签署命令 发布《中外联合军事训练条例》")
        self.assertEqual(a, b)
        base = "国务院办公厅关于深入推进基础教育高质量发展的意见"
        near = "国务院办公厅关于深入推进基础教育高质量发展的意见（全文）"
        self.assertTrue(is_duplicate_title(normalize_title(near), [normalize_title(base)]))
        kept, merged = dedupe_items([{"title": base}, {"title": near}, {"title": "完全不同的一条科技新闻标题"}])
        self.assertEqual((len(kept), merged), (2, 1))


class RenderAndHardRuleTests(unittest.TestCase):
    def test_alert_render_p1_and_p0_standard_card(self):
        item = make_item(1, "policy", "high", title="生产安全事故隐患排查治理条例")
        r = render_alert(item, LABELS, TZ, NOW_LOCAL)
        self.assertEqual(r.title, "【即时·政策】生产安全事故隐患排查治理条例")
        self.assertIn("原文：https://example.com/news/1.html", r.markdown)
        self.assertIn("**触发** `测试关键词`", r.markdown)
        self.assertEqual(r.plain.count("原文："), 1)
        self.assertIn(item["link"], r.plain)
        validate_rendered(r)

        p0_item = make_item(2, "ai", "p0", title="OpenAI 发布 GPT-6")
        r0 = render_alert(p0_item, LABELS, TZ, NOW_LOCAL)
        self.assertTrue(r0.title.startswith("【重要·AI】"))
        self.assertIn("**级别** 最高优先级（P0）", r0.markdown)
        self.assertIn("级别：最高优先级（P0）", r0.plain)
        validate_rendered(r0)

    def test_alert_validation_fails_closed_when_link_missing_or_stripped(self):
        item = make_item(3, "tech", "high")
        r = render_alert(item, LABELS, TZ, NOW_LOCAL)
        stripped = Rendered(kind="news", items=[item], title=r.title, markdown=r.markdown.replace(f"原文：{item['link']}", ""))
        with self.assertRaises(LinkValidationError):
            validate_rendered(stripped)
        bad = Rendered(kind="news", items=[{**item, "link": ""}], title=r.title, markdown="原文：")
        with self.assertRaises(LinkValidationError):
            validate_rendered(bad)

    def test_select_digest_items_limit_and_order(self):
        chosen = select_digest_items(_digest_pool(), LABELS, max_items=18, per_category=7)
        self.assertEqual(len(chosen), 18)
        by_cat = {}
        for it in chosen:
            by_cat[it["category"]] = by_cat.get(it["category"], 0) + 1
        self.assertTrue(all(v <= 7 for v in by_cat.values()))
        self.assertEqual(sum(by_cat.values()), 18)
        self.assertEqual(len({it["id"] for it in chosen}), 18)
        self.assertTrue(all(it["link"] for it in chosen))

    def test_wechat_and_email_digest_full_18_with_all_links(self):
        chosen = select_digest_items(_digest_pool(), LABELS, 18, 7)
        slot = "2026-12-22:morning"
        parts = render_wechat_digest_parts(chosen, LABELS, TZ, slot, NOW_LOCAL)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0].title.startswith("【早报】") and "（18 条）" in parts[0].title)
        self.assertEqual(parts[0].markdown.count("原文："), 18)
        for it in chosen:
            self.assertIn(f"原文：{it['link']}", parts[0].markdown)
        validate_rendered(parts[0])

        email_r = render_email_digest(chosen, LABELS, TZ, slot, NOW_LOCAL)
        self.assertEqual(email_r.title, "【早报】12月22日 政策·科技·AI 精选（18 条）")
        self.assertEqual(email_r.plain.count("原文："), 18)
        self.assertEqual(email_r.html.count("原文："), 18)
        for it in chosen:
            self.assertIn(it["link"], email_r.plain)
        validate_rendered(email_r)
        self.assertEqual([it["id"] for it in parts[0].items], [it["id"] for it in chosen])
        self.assertEqual([it["id"] for it in email_r.items], [it["id"] for it in chosen])

    def test_wechat_digest_splits_into_multiple_parts_without_losing_links(self):
        chosen = select_digest_items(_digest_pool(), LABELS, 18, 7)
        parts = render_wechat_digest_parts(chosen, LABELS, TZ, "2026-12-22:evening", NOW_LOCAL, max_chars=900)
        self.assertGreater(len(parts), 1)
        seen_ids = []
        for idx, part in enumerate(parts, 1):
            validate_rendered(part)
            self.assertIn(f"（{idx}/{len(parts)}）", part.title)
            self.assertEqual(part.markdown.count("原文："), len(part.items))
            seen_ids.extend(it["id"] for it in part.items)
        self.assertEqual(seen_ids, [it["id"] for it in chosen])
        for it in chosen:
            self.assertTrue(any(it["link"] in (p.markdown or "") for p in parts))

    def test_render_refuses_item_without_valid_link(self):
        chosen = select_digest_items(_digest_pool(), LABELS, 18, 7)[:3]
        chosen[1] = {**chosen[1], "link": ""}
        with self.assertRaises(LinkValidationError):
            render_email_digest(chosen, LABELS, TZ, "2026-12-22:morning", NOW_LOCAL)
        with self.assertRaises(LinkValidationError):
            render_wechat_digest_parts(chosen, LABELS, TZ, "2026-12-22:morning", NOW_LOCAL)


class ScheduleAndStateTests(unittest.TestCase):
    def test_digest_slot_windows(self):
        cfg = make_cfg()
        self.assertIsNone(digest_slot(datetime(2026, 12, 22, 7, 59, tzinfo=TZ), cfg))
        self.assertEqual(digest_slot(datetime(2026, 12, 22, 8, 0, tzinfo=TZ), cfg), "2026-12-22:morning")
        self.assertEqual(digest_slot(datetime(2026, 12, 22, 11, 59, tzinfo=TZ), cfg), "2026-12-22:morning")
        self.assertIsNone(digest_slot(datetime(2026, 12, 22, 12, 0, tzinfo=TZ), cfg))
        self.assertIsNone(digest_slot(datetime(2026, 12, 22, 19, 59, tzinfo=TZ), cfg))
        self.assertEqual(digest_slot(datetime(2026, 12, 22, 20, 0, tzinfo=TZ), cfg), "2026-12-22:evening")
        self.assertEqual(digest_slot(datetime(2026, 12, 22, 23, 59, tzinfo=TZ), cfg), "2026-12-22:evening")
        self.assertIsNone(digest_slot(datetime(2026, 12, 23, 0, 0, tzinfo=TZ), cfg))

    def test_state_prune(self):
        now = datetime.now(timezone.utc)
        state = default_state()
        state["seen"]["old"] = (now - timedelta(days=40)).isoformat()
        state["seen"]["new"] = now.isoformat()
        state["recent_titles"]["old-title"] = (now - timedelta(days=5)).isoformat()
        state["recent_titles"]["new-title"] = now.isoformat()
        prune(state, retention_days=30, recent_title_days=3, now=now)
        self.assertNotIn("old", state["seen"])
        self.assertIn("new", state["seen"])
        self.assertNotIn("old-title", state["recent_titles"])
        self.assertIn("new-title", state["recent_titles"])


class DeliveryFlowTests(unittest.TestCase):
    def test_p0_dual_channel_and_duplicate_suppression(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier()
        state["seeded"] = True
        items = [make_item(1, "policy", "p0", title="国务院关税税则委员会发布公告", link="https://example.com/p0.html")]
        counts = process_new_items(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO, items)
        self.assertEqual((counts["p0"], counts["sent"]), (1, 1))
        self.assertEqual([c[0] for c in notifier.calls], ["pushplus", "ntfy"])
        for _, _, content in notifier.calls:
            self.assertIn("原文：https://example.com/p0.html", content)
        self.assertEqual(state["retry_alerts"], [])

        again = [{**items[0], "id": "id-dup", "link": "https://other.example.com/p0-copy.html"}]
        counts2 = process_new_items(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO, again)
        self.assertEqual(counts2["duplicate"], 1)
        self.assertEqual(len(notifier.calls), 2)

    def test_p1_pushplus_failure_falls_back_to_email_and_does_not_requeue(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier(fail={"pushplus"})
        state["seeded"] = True
        items = [make_item(5, "tech", "high", title="国家医保局发布通知", link="https://example.com/high.html")]
        counts = process_new_items(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO, items)
        self.assertEqual(counts["fallback_email"], 1)
        self.assertEqual([c[0] for c in notifier.calls], ["pushplus", "email"])
        self.assertIn("原文：https://example.com/high.html", notifier.calls[1][2])
        self.assertEqual(state["retry_alerts"], [])
        self.assertTrue(state["recent_titles"])

    def test_p0_partial_failure_only_retries_failed_channel(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier(fail={"ntfy"})
        state["seeded"] = True
        items = [make_item(6, "policy", "p0", title="国务院关税税则委员会发布公告", link="https://example.com/ll.html")]
        counts = process_new_items(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO, items)
        self.assertEqual(counts["partial_retry"], 1)
        self.assertEqual(len(state["retry_alerts"]), 1)
        self.assertEqual(state["retry_alerts"][0]["targets"], ["ntfy"])
        self.assertEqual(len(notifier.calls), 2)

        notifier.fail.clear()
        resolved = retry_pending_alerts(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO)
        self.assertEqual(resolved, 1)
        self.assertEqual(state["retry_alerts"], [])
        self.assertEqual(notifier.calls[-1][0], "ntfy")

    def test_normal_to_digest_false_source_is_ignored_but_alerts_still_work(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier()
        state["seeded"] = True
        items = [
            {**make_item(7, "policy", "normal", title="普通滚动新闻一条"), "source": "中新网·即时新闻"},
            {**make_item(8, "policy", "high", title="国家医保局发布新政"), "source": "中新网·即时新闻"},
        ]
        counts = process_new_items(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO, items)
        self.assertEqual(counts["ignored"], 1)
        self.assertEqual(counts["pending"], 0)
        self.assertEqual(counts["high"], 1)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(state["pending"], [])

    def test_digest_full_flow_retries_only_failed_channel_without_duplicates(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier(fail={"email"})
        state["seeded"] = True
        for i in range(6):
            state["pending"].append({**make_item(100 + i, ["policy", "tech", "ai"][i % 3]), "first_seen": NOW_ISO})
        status = process_digests(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO)
        self.assertEqual(status, "batch_pending")
        batch = state["digest"]
        self.assertIsNotNone(batch)
        self.assertEqual(batch["delivered"], {"email": False, "pushplus": True})
        self.assertEqual(state["last_digest_slot"], "")
        pushplus_calls = [c for c in notifier.calls if c[0] == "pushplus"]
        email_calls = [c for c in notifier.calls if c[0] == "email"]
        self.assertEqual((len(pushplus_calls), len(email_calls)), (1, 1))
        self.assertEqual(pushplus_calls[0][2].count("原文："), 6)
        self.assertTrue("（6 条）" in pushplus_calls[0][1])

        notifier.fail.clear()
        status2 = process_digests(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO)
        self.assertEqual(status2, "sent")
        self.assertIsNone(state["digest"])
        self.assertEqual(state["last_digest_slot"], "2026-12-22:morning")
        self.assertEqual(state["pending"], [])
        self.assertEqual(len([c for c in notifier.calls if c[0] == "pushplus"]), 1)
        self.assertEqual(len([c for c in notifier.calls if c[0] == "email"]), 2)

        calls_before = len(notifier.calls)
        self.assertEqual(process_digests(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO), "already_done")
        self.assertEqual(len(notifier.calls), calls_before)

    def test_digest_empty_window_marks_slot_done(self):
        cfg, state, notifier = make_cfg(), default_state(), FakeNotifier()
        state["seeded"] = True
        self.assertEqual(process_digests(state, cfg, notifier, LABELS, TZ, NOW_LOCAL, NOW_ISO), "empty")
        self.assertEqual(state["last_digest_slot"], "2026-12-22:morning")
        self.assertEqual(notifier.calls, [])


if __name__ == "__main__":
    unittest.main()
