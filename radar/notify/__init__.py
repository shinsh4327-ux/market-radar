"""알림 발송기: 채널별 실패를 격리하고, 성공한 채널 목록을 돌려준다."""
from __future__ import annotations

import logging
import subprocess
from typing import Any, Dict, List, Optional, Sequence

from . import render
from .email import EmailError, EmailSender
from .kakao import KakaoError, KakaoSender
from .telegram import TelegramError, TelegramSender

log = logging.getLogger("radar")


class Notifier:
    def __init__(self, cfg: Any, store: Any = None):
        self.cfg = cfg
        self.store = store
        self.email = EmailSender(cfg)
        self.kakao = KakaoSender(cfg)
        self.telegram = TelegramSender(cfg)
        self.errors: List[str] = []

    # ---- 상태 ----
    def status(self) -> Dict[str, str]:
        out = {}
        for ch in (self.email, self.kakao, self.telegram):
            out[ch.name] = "준비됨" if ch.configured() else "미설정: " + ch.why_not()
        return out

    def _channels(self, kind: str) -> List[str]:
        default = {"instant": ["email", "kakao", "telegram"], "digest": ["email", "kakao"]}[kind]
        return list(self.cfg.get("alerts.channels.%s" % kind, default))

    def _ok(self, channel: str) -> None:
        if self.store is not None:
            if self.store.kv_get("notify_error:" + channel):
                self.store.kv_set("notify_error:" + channel, "")
            if channel == "kakao" and self.store.kv_get("kakao_needs_login"):
                self.store.kv_set("kakao_needs_login", False)

    def _fail(self, channel: str, e: Exception) -> None:
        msg = "%s 발송 실패: %s" % (channel, e)
        log.error(msg)
        self.errors.append(msg)
        if self.store is not None:
            self.store.kv_set("notify_error:" + channel, msg[:300])
        if getattr(e, "needs_login", False) and self.store is not None:
            self.store.kv_set("kakao_needs_login", True)

    def _banner(self, title: str, body: str) -> None:
        if not self.cfg.get("macos_banner.enabled", False):
            return
        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')[:200]
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", 'display notification "%s" with title "%s" sound name "Glass"' % (esc(body), esc(title))],
                capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    # ---- 즉시 알림 ----
    def send_instant(self, sa: Any) -> List[str]:
        ok: List[str] = []
        chans = self._channels("instant")
        short = render.kakao_text(self.cfg, sa)
        if "email" in chans and self.email.configured():
            try:
                subject, html, text = render.instant_email(self.cfg, sa)
                self.email.send(subject, html, text, urgent=True)
                ok.append("email")
                self._ok("email")
            except Exception as e:  # EmailError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("email", e)
        if "telegram" in chans and self.telegram.configured():
            try:
                self.telegram.send(render.telegram_story_html(self.cfg, sa), is_html=True)
                ok.append("telegram")
                self._ok("telegram")
            except Exception as e:  # TelegramError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("telegram", e)
        if "kakao" in chans and self.kakao.configured():
            try:
                self.kakao.send(short, link=sa.url, button="원문 보기")
                ok.append("kakao")
                self._ok("kakao")
            except Exception as e:  # KakaoError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("kakao", e)
        self._banner("마켓 레이더", short.replace("\n", " · "))
        return ok

    # ---- 다이제스트 ----
    def send_digest(self, title: str, alerts: Sequence[Any], snapshot: Sequence[Dict[str, Any]] = (), notes: Sequence[str] = (), extra_html: str = "") -> List[str]:
        ok: List[str] = []
        chans = self._channels("digest")
        if "email" in chans and self.email.configured():
            try:
                subject, html, text = render.digest_email(self.cfg, title, alerts, snapshot, notes, extra_html)
                self.email.send(subject, html, text)
                ok.append("email")
                self._ok("email")
            except Exception as e:  # EmailError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("email", e)
        if "telegram" in chans and self.telegram.configured():
            try:
                self.telegram.send(render.telegram_digest_html(self.cfg, title, alerts, snapshot), silent=True, is_html=True)
                ok.append("telegram")
                self._ok("telegram")
            except Exception as e:  # TelegramError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("telegram", e)
        if "kakao" in chans and self.kakao.configured() and alerts:
            try:
                self.kakao.send(render.digest_kakao(self.cfg, title, alerts), link=alerts[0].url, button="1위 원문")
                ok.append("kakao")
                self._ok("kakao")
            except Exception as e:  # KakaoError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("kakao", e)
        return ok

    # ---- 시험 발송·시스템 알림 ----
    def send_plain(self, subject: str, body: str, channels: Optional[Sequence[str]] = None) -> List[str]:
        ok: List[str] = []
        chans = list(channels) if channels else ["email", "kakao", "telegram"]
        if "email" in chans and self.email.configured():
            try:
                html = "<div style=\"font-family:-apple-system,sans-serif;font-size:14px;white-space:pre-wrap;\">%s</div>" % (
                    body.replace("&", "&amp;").replace("<", "&lt;")
                )
                self.email.send(subject, html, body)
                ok.append("email")
                self._ok("email")
            except Exception as e:  # EmailError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("email", e)
        if "telegram" in chans and self.telegram.configured():
            try:
                self.telegram.send(subject + "\n" + body)
                ok.append("telegram")
                self._ok("telegram")
            except Exception as e:  # TelegramError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("telegram", e)
        if "kakao" in chans and self.kakao.configured():
            try:
                self.kakao.send((subject + "\n" + body)[:200])
                ok.append("kakao")
                self._ok("kakao")
            except Exception as e:  # KakaoError 포함 — 한 채널의 어떤 실패도 다른 채널을 막지 않는다
                self._fail("kakao", e)
        return ok
