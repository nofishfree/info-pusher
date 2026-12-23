"""推送通道：PushPlus（微信即时/简报）、SMTP（邮箱 HTML 简报/兜底）、ntfy（P0 第二通道/系统测试）。

凭据全部来自环境变量，不写入仓库。dry_run=True 时不发起任何真实请求，仅记录。
"""
from __future__ import annotations

import html as html_lib
import logging
import os
import smtplib
from email.message import EmailMessage
from email.utils import formatdate

import requests

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, dry_run: bool = False, timeout: int = 20, channels: dict | None = None):
        self.dry_run = dry_run
        self.timeout = timeout
        self.ch_enabled = dict(channels or {"email": True, "pushplus": True, "ntfy_p0": True})
        self.sent_logs: list[dict] = []

        # PushPlus
        self.pushplus_token = os.getenv("PUSHPLUS_TOKEN", "").strip()
        self.pushplus_topic = os.getenv("PUSHPLUS_TOPIC", "").strip()

        # ntfy
        self.ntfy_base = (os.getenv("NTFY_BASE_URL", "").strip() or "https://ntfy.sh").rstrip("/")
        self.ntfy_p0_topic = os.getenv("NTFY_P0_TOPIC", "").strip()
        self.ntfy_token = os.getenv("NTFY_TOKEN", "").strip()

        # SMTP
        self.smtp_host = os.getenv("SMTP_HOST", "").strip()
        try:
            self.smtp_port = int(os.getenv("SMTP_PORT", "465") or 465)
        except ValueError:
            self.smtp_port = 465
        self.smtp_user = os.getenv("SMTP_USER", "").strip()
        self.smtp_pass = os.getenv("SMTP_PASS", "").strip()
        self.smtp_from = os.getenv("SMTP_FROM", "").strip() or self.smtp_user
        to_raw = os.getenv("SMTP_TO", "").strip()
        self.smtp_to = [x.strip() for x in to_raw.split(",") if x.strip()] or ([self.smtp_user] if self.smtp_user else [])
        mode = os.getenv("SMTP_TLS", "").strip().lower()
        if mode not in ("ssl", "starttls", "none"):
            if self.smtp_port == 465:
                mode = "ssl"
            elif self.smtp_port == 587:
                mode = "starttls"
            else:
                mode = "none"
        self.smtp_mode = mode

    # ---- 状态查询 ----
    def _email_ready(self) -> bool:
        return all([self.smtp_host, self.smtp_user, self.smtp_pass, self.smtp_to])

    def configured(self) -> dict:
        return {
            "email": self._email_ready(),
            "pushplus": bool(self.pushplus_token),
            "ntfy_p0": bool(self.ntfy_p0_topic),
        }

    def available(self, key: str) -> bool:
        if not self.ch_enabled.get(key, True):
            return False
        if self.dry_run:
            return True
        return bool(self.configured().get(key))

    def active_channels(self) -> list[str]:
        return [k for k in ("email", "pushplus", "ntfy_p0") if self.available(k)]

    def digest_targets(self) -> list[str]:
        return [t for t in ("email", "pushplus") if self.available(t)]

    def p0_targets(self) -> list[str]:
        # 目标名使用 "ntfy"（对应开关/配置键 ntfy_p0）
        targets: list[str] = []
        if self.available("pushplus"):
            targets.append("pushplus")
        if self.available("ntfy_p0"):
            targets.append("ntfy")
        return targets

    # ---- PushPlus ----
    def send_pushplus(self, title: str, markdown: str) -> tuple[bool, str]:
        if self.dry_run:
            self.sent_logs.append({"channel": "pushplus", "title": title, "content": markdown})
            return True, "dry-run"
        if not self.available("pushplus"):
            return False, "PushPlus 未配置或已关闭"
        payload = {
            "token": self.pushplus_token,
            "title": title[:100],
            "content": markdown,
            "template": "markdown",
        }
        if self.pushplus_topic:
            payload["topic"] = self.pushplus_topic
        try:
            resp = requests.post("https://www.pushplus.plus/send", json=payload, timeout=self.timeout)
            try:
                data = resp.json()
            except ValueError:
                data = {}
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        ok = resp.status_code == 200 and data.get("code") == 200
        return ok, f"http={resp.status_code} code={data.get('code')} msg={data.get('msg')}"

    # ---- Email (SMTP) ----
    def send_email(self, subject: str, html: str | None, plain: str) -> tuple[bool, str]:
        if self.dry_run:
            self.sent_logs.append({"channel": "email", "subject": subject, "plain": plain, "html": html})
            return True, "dry-run"
        if not self.available("email"):
            return False, "SMTP 未配置或已关闭"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.smtp_from
        msg["To"] = ", ".join(self.smtp_to)
        msg["Date"] = formatdate(localtime=True)
        msg.set_content(plain or "")
        if html:
            msg.add_alternative(html, subtype="html")
        try:
            if self.smtp_mode == "ssl":
                with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                    server.login(self.smtp_user, self.smtp_pass)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                    server.ehlo()
                    if self.smtp_mode == "starttls":
                        server.starttls()
                        server.ehlo()
                    server.login(self.smtp_user, self.smtp_pass)
                    server.send_message(msg)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        return True, f"smtp={self.smtp_host}:{self.smtp_port} mode={self.smtp_mode} to={','.join(self.smtp_to)}"

    # ---- ntfy ----
    def send_ntfy(
        self,
        title: str,
        message: str,
        priority: int = 5,
        click: str | None = None,
        topic: str | None = None,
    ) -> tuple[bool, str]:
        topic = (topic or self.ntfy_p0_topic or "").strip()
        if self.dry_run:
            self.sent_logs.append(
                {
                    "channel": "ntfy",
                    "topic": topic,
                    "title": title,
                    "message": message,
                    "priority": priority,
                    "click": click,
                }
            )
            return True, "dry-run"
        if not self.available("ntfy_p0"):
            return False, "ntfy 未配置或已关闭"
        if not topic:
            return False, "NTFY_P0_TOPIC 未配置"
        payload = {
            "topic": topic,
            "title": title[:120],
            "message": message,
            "priority": int(priority),
        }
        if click:
            payload["click"] = click
        headers = {"Content-Type": "application/json"}
        if self.ntfy_token:
            headers["Authorization"] = f"Bearer {self.ntfy_token}"
        try:
            resp = requests.post(self.ntfy_base, json=payload, headers=headers, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        ok = resp.status_code == 200
        return ok, f"http={resp.status_code} base={self.ntfy_base}"

    # ---- 系统消息（控制类，无原文地址要求） ----
    def send_system(self, title: str, markdown: str, plain: str | None = None, html: str | None = None) -> dict:
        plain = plain or markdown
        if html is None:
            html = (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'PingFang SC\','
                "'Microsoft YaHei',Arial,sans-serif;font-size:14px;line-height:1.75;color:#101828;\">"
                f"{html_lib.escape(plain).replace(chr(10), '<br>')}</div>"
            )
        results: dict[str, tuple[bool, str]] = {}
        if self.available("pushplus"):
            results["pushplus"] = self.send_pushplus(title, markdown)
        if self.available("email"):
            results["email"] = self.send_email(title, html, plain)
        if self.available("ntfy_p0"):
            results["ntfy"] = self.send_ntfy(title, plain, priority=3)
        return results
