"""이메일 발송(smtplib). 기본은 Gmail SMTP + 앱 비밀번호."""
from __future__ import annotations

import smtplib
import ssl
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, List, Optional

from .. import secrets


class EmailError(Exception):
    pass


class EmailSender:
    name = "email"

    def __init__(self, cfg: Any):
        self.cfg = cfg
        self.host = cfg.get("email.smtp_host", "smtp.gmail.com")
        self.port = int(cfg.get("email.smtp_port", 587))
        self.username = cfg.get("email.username", "") or ""
        self.sender = cfg.get("email.from", "") or self.username
        to = cfg.get("email.to", [])
        self.to: List[str] = [to] if isinstance(to, str) else list(to or [])
        self.sender_name = cfg.get("email.from_name", "마켓 레이더")

    def configured(self) -> bool:
        return bool(self.cfg.get("email.enabled", True) and self.username and self.to and secrets.get("smtp_password"))

    def why_not(self) -> str:
        if not self.cfg.get("email.enabled", True):
            return "email.enabled=false"
        if not self.username:
            return "보내는 계정(email.username)이 설정되지 않음"
        if not self.to:
            return "받는 주소(email.to)가 설정되지 않음"
        if not secrets.get("smtp_password"):
            return "SMTP 앱 비밀번호가 저장되지 않음 (python3 -m radar setup-email)"
        return ""

    def send(self, subject: str, html: str, text: str = "", urgent: bool = False) -> None:
        password = secrets.get("smtp_password")
        if not (self.username and password and self.to):
            raise EmailError(self.why_not() or "이메일 설정 누락")
        msg = MIMEMultipart("alternative")
        subject = " ".join("".join(ch if ch >= " " else " " for ch in subject).split())   # 줄바꿈으로 헤더를 끼워 넣지 못하게
        msg["Subject"] = str(Header(subject, "utf-8"))
        msg["From"] = formataddr((str(Header(self.sender_name, "utf-8")), self.sender))
        msg["To"] = ", ".join(self.to)
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.sender.split("@")[-1] if "@" in self.sender else None)
        if urgent:
            msg["X-Priority"] = "1"
            msg["Importance"] = "High"
        msg.attach(MIMEText(text or "HTML 메일입니다.", "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
        ctx = ssl.create_default_context()
        try:
            if self.port == 465:
                with smtplib.SMTP_SSL(self.host, self.port, timeout=30, context=ctx) as s:
                    s.login(self.username, password.replace(" ", ""))
                    s.sendmail(self.sender, self.to, msg.as_string())
            else:
                with smtplib.SMTP(self.host, self.port, timeout=30) as s:
                    s.ehlo()
                    s.starttls(context=ctx)
                    s.ehlo()
                    s.login(self.username, password.replace(" ", ""))
                    s.sendmail(self.sender, self.to, msg.as_string())
        except (smtplib.SMTPException, OSError) as e:
            raise EmailError("SMTP 발송 실패: %s" % e)
