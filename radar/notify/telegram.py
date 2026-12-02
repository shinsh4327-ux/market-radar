"""텔레그램 봇 알림(선택). 카카오톡 '나에게 보내기'와 달리 휴대폰이 실제로 울린다."""
from __future__ import annotations

import html
import json
from typing import Any, Optional

from .. import net, secrets


class TelegramError(Exception):
    pass


class TelegramSender:
    name = "telegram"

    def __init__(self, cfg: Any):
        self.cfg = cfg

    def token(self) -> Optional[str]:
        return secrets.get("telegram_bot_token")

    def chat_id(self) -> Optional[str]:
        return secrets.get("telegram_chat_id") or (str(self.cfg.get("telegram.chat_id", "")) or None)

    def configured(self) -> bool:
        return bool(self.cfg.get("telegram.enabled", True) and self.token() and self.chat_id())

    def why_not(self) -> str:
        if not self.cfg.get("telegram.enabled", True):
            return "telegram.enabled=false"
        if not self.token():
            return "텔레그램 봇 토큰이 저장되지 않음 (python3 -m radar setup-telegram)"
        if not self.chat_id():
            return "텔레그램 chat_id 가 없음 (python3 -m radar setup-telegram)"
        return ""

    def _call(self, method: str, payload: dict) -> Any:
        url = "https://api.telegram.org/bot%s/%s" % (self.token(), method)
        try:
            r = net.fetch(
                url, data=json.dumps(payload).encode("utf-8"), method="POST", retries=1,
                headers={"Content-Type": "application/json"},
            )
        except net.FetchError as e:
            # URL 에 토큰이 들어 있으므로 오류 메시지에 URL 을 싣지 않는다.
            raise TelegramError("텔레그램 호출 실패: HTTP %s %s" % (e.status, e.message[:200])) from None
        try:
            j = r.json()
        except ValueError:
            raise TelegramError("텔레그램 응답이 JSON 이 아님") from None
        if not j.get("ok"):
            raise TelegramError("텔레그램 오류: %s" % j.get("description"))
        return j.get("result")

    def find_chat_id(self) -> Optional[str]:
        """봇에게 보낸 가장 최근 메시지의 chat id (사용자가 봇에서 Start 를 누른 뒤)."""
        res = self._call("getUpdates", {"limit": 20})
        for upd in reversed(res or []):
            msg = upd.get("message") or upd.get("edited_message") or {}
            chat = msg.get("chat") or {}
            if chat.get("id") is not None:
                return str(chat["id"])
        return None

    def send(self, text: str, link: str = "", silent: bool = False, is_html: bool = False) -> None:
        """is_html=True 면 text 는 이미 이스케이프된 텔레그램 HTML(<b>, <i>, <a>)이다."""
        body = text if is_html else html.escape(text)
        if link:
            body += '\n<a href="%s">원문 보기</a>' % html.escape(link, quote=True)
        self._call("sendMessage", {
            "chat_id": self.chat_id(), "text": body[:4000], "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True}, "disable_notification": bool(silent),
        })
