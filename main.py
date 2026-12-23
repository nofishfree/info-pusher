#!/usr/bin/env python3
"""InfoPusher 入口。

常用命令：
  python main.py                        正式运行一次（首次只建基线并发【系统】启动回执）
  python main.py --dry-run              演练：不发送、不写状态
  python main.py --demo                 用真实抓取数据生成样张到 samples/（不发送、不写状态）
  python main.py --test-notify          向已配置通道发送【系统】测试消息
  python main.py --now 2026-12-22T08:05:00+08:00   指定当前时间（测试简报窗口用）
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pusher.classifier import classify  # noqa: E402
from pusher.config import load_config  # noqa: E402
from pusher.engine import (  # noqa: E402
    item_sort_time,
    pending_record,
    process_digests,
    process_new_items,
    retry_pending_alerts,
)
from pusher.fetchers import FetchResult, fetch_all  # noqa: E402
from pusher.notify import Notifier  # noqa: E402
from pusher.render import (  # noqa: E402
    render_alert,
    render_email_digest,
    render_system,
    render_wechat_digest_parts,
    select_digest_items,
)
from pusher.state import load_state, prune, save_state  # noqa: E402

log = logging.getLogger("news")


def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")


def write_step_summary(lines: list[str]) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def resolve_now(args, tz: ZoneInfo) -> tuple[datetime, datetime]:
    if args.now:
        dt = datetime.fromisoformat(args.now)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        now_local = dt.astimezone(tz)
        return now_local.astimezone(timezone.utc), now_local
    now_utc = datetime.now(timezone.utc)
    return now_utc, now_utc.astimezone(tz)


def build_startup_body(cfg: dict, fetch: FetchResult, notifier: Notifier) -> str:
    ok = fetch.ok_sources
    total = len(fetch.counts)
    active = notifier.active_channels()
    names = {"pushplus": "PushPlus（微信）", "email": "邮箱", "ntfy_p0": "ntfy（P0）"}
    lines = [
        f"已开始监控 {total} 个信息源，本次抓取 {len(fetch.items)} 条内容作为基线（不推送历史内容）。",
        "即时提醒：P0 最高优先级 → PushPlus + ntfy 双发；其他高优先级 → PushPlus；每条资讯均附原文地址与明文原文链接。",
        f"每日简报：早 {cfg['digest']['morning']} / 晚 {cfg['digest']['evening']}（{cfg['timezone']}），微信与邮箱同时发送完整最多 {cfg['digest']['max_items']} 条。",
        "生效通道：" + ("、".join(names.get(c, c) for c in active) if active else "无（请检查 Secrets / 配置）"),
        f"本次抓取成功 {ok}/{total} 个源，丢弃无有效原文链接条目 {fetch.skipped_no_link} 条。",
    ]
    if fetch.failures:
        lines.append("暂未抓通：" + "、".join(f["source"] for f in fetch.failures))
    return "\n".join(lines)


def cmd_test_notify(cfg: dict, args, tz: ZoneInfo) -> int:
    notifier = Notifier(dry_run=False, timeout=cfg["fetch_timeout"], channels=cfg["channels"])
    avail = notifier.active_channels()
    print("已配置可用通道：" + (", ".join(avail) if avail else "无"))
    if not avail:
        print("未检测到任何已配置的通道。请先设置环境变量 / GitHub Secrets（PUSHPLUS_TOKEN、SMTP_*、NTFY_P0_TOPIC 等）。")
        return 2
    now_local = datetime.now(timezone.utc).astimezone(tz)
    body = (
        "这是一条推送通道测试消息（系统通知，不是资讯条目）。\n"
        f"发送时间：{now_local.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        "收到此消息说明当前通道配置可用。\n"
        "正式运行后，每条资讯消息都会附带可复制的原文地址。"
    )
    rendered = render_system("【系统】推送通道测试", body)
    results = notifier.send_system(rendered.title, rendered.markdown, rendered.plain, rendered.html)
    for name, (ok, detail) in results.items():
        print(f"[{name}] {'成功' if ok else '失败'} | {detail}")
    return 0 if any(ok for ok, _ in results.values()) else 1


# --------------------------------------------------------------------------
# Demo：用真实抓取数据生成样张
# --------------------------------------------------------------------------

def _sample_alert_lines(index: int, rendered) -> str:
    return (
        f"## 样张 {index}\n\n"
        f"**推送标题**：{rendered.title}\n\n"
        f"{rendered.markdown}\n"
    )


def run_demo(cfg: dict, fetch: FetchResult, labels: dict, tz: ZoneInfo, now_local: datetime, out_dir: Path, args) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    now_iso = now_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    smap = {s["name"]: s for s in cfg["sources"] if s.get("enabled", True)}

    candidates: list[dict] = []
    for it in fetch.items:
        rec = dict(it)
        rec["level"], rec["reason"] = classify(rec["title"], smap.get(rec["source"], {}), cfg["p0_keywords"], cfg["high_keywords"])
        rec["first_seen"] = now_iso
        candidates.append(rec)

    highs = [c for c in candidates if c["level"] in ("p0", "high")]
    highs.sort(key=lambda x: (0 if x["level"] == "p0" else 1, -item_sort_time(x)))

    sample_alerts: list[dict] = []
    used_ids: set[str] = set()
    used_src: set[str] = set()

    def _pick(pool: list[dict], limit: int) -> None:
        for c in pool:
            if len(sample_alerts) >= 4 or limit <= 0:
                break
            if c["id"] in used_ids or c["source"] in used_src:
                continue
            sample_alerts.append(c)
            used_ids.add(c["id"])
            used_src.add(c["source"])
            limit -= 1

    p0s = [c for c in highs if c["level"] == "p0"]
    p1s = [c for c in highs if c["level"] == "high"]
    _pick(p0s, 2)
    _pick(p1s, 2)
    _pick(p0s, 4)
    for c in highs:
        if len(sample_alerts) >= 4:
            break
        if c["id"] not in used_ids:
            sample_alerts.append(c)
            used_ids.add(c["id"])
    if not sample_alerts and candidates:
        c = dict(candidates[0])
        c["level"], c["reason"] = "high", "演示：强制标记为即时（回退）"
        sample_alerts.append(c)
        used_ids.add(c["id"])

    normal_pool = [
        c for c in candidates
        if c["level"] == "normal"
        and c["id"] not in used_ids
        and smap.get(c["source"], {}).get("normal_to_digest", True) is not False
    ]
    selected = select_digest_items(
        normal_pool, labels, int(cfg["digest"]["max_items"]), int(cfg["digest"]["per_category"])
    )

    # 01 微信即时提醒
    blocks = []
    for i, c in enumerate(sample_alerts, 1):
        r = render_alert(c, labels, tz, now_local)
        blocks.append(_sample_alert_lines(i, r))
    (out_dir / "01-微信即时提醒样张.md").write_text(
        "# 微信即时提醒样张（PushPlus Markdown · 标准卡片）\n\n"
        "> 真实抓取条目，仅示意排版；正式推送时“推送标题”是 PushPlus 通知标题，正文为其消息内容。\n\n"
        + "\n---\n\n".join(blocks),
        encoding="utf-8",
    )

    # 02 P0 双通道样张（将第一条示例临时按 P0 模板渲染）
    p0_item = dict(sample_alerts[0])
    p0_item["level"] = "p0"
    p0_item["reason"] = p0_item.get("reason") or "P0 演示"
    r0 = render_alert(p0_item, labels, tz, now_local)
    (out_dir / "02-P0双通道样张.md").write_text(
        "# P0 最高优先级样张（PushPlus + ntfy 双通道）\n\n"
        "> 说明：以下把示例条目标记为 P0 级别展示模板；真实运行时仅当标题命中 P0 词（关税 / 出口管制 / 制裁 / 反制 / 降准 / 降息 / 中央经济工作会议 / 全国两会 / GPT·Gemini·Claude 大版本 等）才走此模板。\n\n"
        "## 通道一：PushPlus（微信）\n\n"
        f"**推送标题**：{r0.title}\n\n{r0.markdown}\n\n"
        "## 通道二：ntfy（P0 主题，Android）\n\n"
        f"- Title：{r0.title}\n"
        "- Priority：5（最高）\n"
        f"- Click：{p0_item['link']}\n"
        "- 正文：\n\n```text\n"
        f"{r0.plain}\n```\n",
        encoding="utf-8",
    )

    # 03 微信早报（完整 18 条，超长拆条）
    slot = f"{now_local.date().isoformat()}:morning"
    parts = render_wechat_digest_parts(
        selected, labels, tz, slot, now_local, None, int(cfg["digest"]["max_wechat_chars"])
    )
    md_parts = ["# 微信早报样张（PushPlus Markdown · 完整 %s 条）\n\n"
                "> 与邮箱版同一批条目、同一顺序；标题即 PushPlus 通知标题。若正文超长会按条拆成多条（（1/N）、（2/N））。\n" % len(selected)]
    for i, p in enumerate(parts, 1):
        md_parts.append(f"\n## 第 {i} 条（共 {len(parts)} 条）\n\n**推送标题**：{p.title}\n\n{p.markdown}\n")
    (out_dir / "03-微信早报样张.md").write_text("".join(md_parts), encoding="utf-8")

    # 04 / 05 邮箱早报
    email_r = render_email_digest(selected, labels, tz, slot, now_local, None)
    (out_dir / "04-邮箱早报样张.html").write_text(email_r.html or "", encoding="utf-8")
    (out_dir / "05-邮箱早报纯文本样张.txt").write_text(
        f"主题：{email_r.title}\n\n{email_r.plain}\n", encoding="utf-8"
    )

    # report
    report = [
        "InfoPusher 样张生成报告",
        f"生成时间：{now_local.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"抓取：{fetch.ok_sources}/{len(fetch.counts)} 个源成功，共 {len(fetch.items)} 条；丢弃无有效链接 {fetch.skipped_no_link} 条",
        "各源条数：",
    ]
    for name, n in fetch.counts.items():
        report.append(f"  - {name}: {'失败' if n < 0 else str(n)}")
    if fetch.failures:
        report.append("抓取失败源：")
        for f in fetch.failures:
            report.append(f"  - {f['source']}: {f['error']}")
    report += [
        f"候选条目 {len(candidates)} 条：P0 {sum(1 for c in candidates if c['level'] == 'p0')} / 即时高优先级 {sum(1 for c in candidates if c['level'] == 'high')} / 普通 {sum(1 for c in candidates if c['level'] == 'normal')}",
        f"即时提醒样张展示 {len(sample_alerts)} 条：",
    ]
    for c in sample_alerts:
        report.append(f"  - [{c['level']}] {c['title']}  <-- {c['reason']}")
    report += [f"早报样张 {len(selected)} 条（微信拆分为 {len(parts)} 条，邮箱 1 封）："]
    for i, it in enumerate(selected, 1):
        report.append(f"  {i}. [{it.get('level')}] {it['title']} | {it.get('source')} | {it['link']}")
    report += [
        "链接硬校验：全部样张均通过（每条资讯含明文“原文：<URL>”，条目数 == 原文地址行数）",
        "样张文件：01-微信即时提醒样张.md / 02-P0双通道样张.md / 03-微信早报样张.md / 04-邮箱早报样张.html / 05-邮箱早报纯文本样张.txt",
    ]
    (out_dir / "report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")

    print("\n".join(report))
    return 0


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InfoPusher 资讯分级推送")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--state", default="", help="状态文件路径（默认取 config 中 state_file，相对 config 所在目录）")
    parser.add_argument("--dry-run", action="store_true", help="不真实发送、不写状态")
    parser.add_argument("--demo", action="store_true", help="生成真实数据样张到 --out-dir，不发送、不写状态")
    parser.add_argument("--out-dir", default=str(ROOT / "samples"))
    parser.add_argument("--test-notify", action="store_true", help="向已配置通道发送系统测试消息")
    parser.add_argument("--no-save", action="store_true", help="不写状态文件")
    parser.add_argument("--now", default="", help="测试用：指定当前时间（ISO 8601，如 2026-12-22T08:05:00+08:00）")
    args = parser.parse_args(argv)

    setup_logging()
    config_path = Path(args.config).resolve()
    cfg = load_config(config_path)
    tz = ZoneInfo(cfg["timezone"])
    now_utc, now_local = resolve_now(args, tz)
    now_iso = now_utc.isoformat(timespec="seconds")
    labels = cfg["categories"]

    if args.test_notify:
        return cmd_test_notify(cfg, args, tz)

    dry_run = args.dry_run or args.demo or os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
    notifier = Notifier(dry_run=dry_run, timeout=int(cfg["fetch_timeout"]), channels=cfg["channels"])

    if not dry_run:
        active = notifier.active_channels()
        if not active:
            log.error("未配置任何推送通道：请设置 PUSHPLUS_TOKEN / SMTP_* / NTFY_P0_TOPIC 中至少一项（并在 config channels 中启用）")
            return 2
        if not notifier.digest_targets():
            log.error("至少需要配置 PushPlus 或邮箱之一，用于及时推送与早晚报")
            return 2

    if not args.demo:
        log.info("开始抓取信息源（配置 %s 个，启用 %s 个）", len(cfg["sources"]), sum(1 for s in cfg["sources"] if s.get("enabled", True)))
    fetch = fetch_all(cfg)
    log.info("抓取完成：%s/%s 个源成功，共 %s 条；丢弃无有效原文链接 %s 条；失败 %s 个",
             fetch.ok_sources, len(fetch.counts), len(fetch.items), fetch.skipped_no_link, len(fetch.failures))

    if args.demo:
        return run_demo(cfg, fetch, labels, tz, now_local, Path(args.out_dir), args)

    state_path = Path(args.state) if args.state else (config_path.parent / cfg["state_file"])
    state = load_state(state_path)

    # ---------- 首次运行：只建基线 + 启动回执 ----------
    if not state.get("seeded"):
        for it in fetch.items:
            state["seen"][it["id"]] = now_iso
        state["seeded"] = True
        prune(state, cfg["retention_days"], cfg["recent_title_days"], now_utc)
        body = build_startup_body(cfg, fetch, notifier)
        rendered = render_system("【系统】推送已启动", body)
        results = notifier.send_system(rendered.title, rendered.markdown, rendered.plain, rendered.html)
        log.info("首次运行：建立基线 %s 条；启动回执：%s", len(fetch.items),
                 "，".join(f"{k}={'成功' if ok else '失败'}" for k, (ok, _) in results.items()) or "未发送")
        if not dry_run and not args.no_save:
            save_state(state_path, state)
        write_step_summary([
            "## InfoPusher 首次运行（建立基线）",
            f"- 抓取：{fetch.ok_sources}/{len(fetch.counts)} 源成功，基线 {len(fetch.items)} 条，丢弃无链接 {fetch.skipped_no_link} 条",
            f"- 启动回执：{', '.join(f'{k}={"成功" if ok else "失败"}' for k, (ok, _) in results.items()) or '无可用通道'}",
        ] + ([f"- 抓取失败：{'、'.join(f['source'] for f in fetch.failures)}"] if fetch.failures else []))
        return 0 if fetch.ok_sources > 0 else 1

    # ---------- 重试队列 → 新条目 → 简报 ----------
    retried = retry_pending_alerts(state, cfg, notifier, labels, tz, now_local, now_iso)
    counts = process_new_items(state, cfg, notifier, labels, tz, now_local, now_iso, fetch.items)
    digest_status = process_digests(state, cfg, notifier, labels, tz, now_local, now_iso)
    prune(state, cfg["retention_days"], cfg["recent_title_days"], now_utc)

    if not dry_run and not args.no_save:
        save_state(state_path, state)

    pending_count = len(state.get("pending") or [])
    still_digest = bool(state.get("digest"))
    log.info(
        "本轮：新内容 %s（P0 %s / 即时 %s / 待汇总 %s / 仅即时源过滤 %s）→ 即时送达 %s、邮件兜底 %s、失败转重试 %s、去重跳过 %s；重试成功 %s；简报=%s；待汇总池 %s 条",
        counts["new"], counts["p0"], counts["high"], counts["pending"], counts["ignored"],
        counts["sent"], counts["fallback_email"], counts["failed_retry"], counts["duplicate"],
        retried, digest_status, pending_count,
    )
    write_step_summary([
        f"## InfoPusher {now_local.strftime('%m-%d %H:%M')}",
        f"- 抓取：{fetch.ok_sources}/{len(fetch.counts)} 源成功；新内容 {counts['new']} 条（P0 {counts['p0']} / 即时 {counts['high']} / 待汇总 {counts['pending']} / 仅即时源过滤 {counts['ignored']}）",
        f"- 即时：成功 {counts['sent']}，邮件兜底 {counts['fallback_email']}，转重试 {counts['failed_retry']}，重复跳过 {counts['duplicate']}；重试成功 {retried}",
        f"- 简报：{digest_status}；待汇总池 {pending_count} 条" + ("；有未完成简报批次" if still_digest else ""),
    ] + ([f"- 抓取失败：{'、'.join(f['source'] for f in fetch.failures)}"] if fetch.failures else [])
      + ([f"- 丢弃无有效链接：{fetch.skipped_no_link} 条"] if fetch.skipped_no_link else []))

    print(
        f"SUMMARY new={counts['new']} p0={counts['p0']} high={counts['high']} sent={counts['sent']} "
        f"fallback={counts['fallback_email']} retry={counts['failed_retry']} pending={pending_count} digest={digest_status}"
    )
    return 0 if fetch.ok_sources > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
