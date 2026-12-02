"""카카오톡 '나에게 보내기'.

주의(카카오 정책): 나에게 보내기 메시지는 '메모' 용도라 푸시 알림·소리·배지가 없다.
즉 카카오톡은 '조용한 기록 채널'이고, 실제로 울리는 알림은 이메일(또는 텔레그램)이 맡는다.

토큰: 액세스 토큰 6시간, 리프레시 토큰 약 2개월(만료 1개월 전부터 갱신 시 새 리프레시 토큰이 함께 온다).
토큰은 data/kakao_tokens.json (chmod 600)에 저장하고, 발송 직전에 필요하면 갱신한다.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import urllib.parse
from typing import Any, Dict, Optional

from .. import net, secrets

AUTH_HOST = "https://kauth.kakao.com"
API_HOST = "https://kapi.kakao.com"
SEND_URL = API_HOST + "/v2/api/talk/memo/default/send"
DEFAULT_REDIRECT = "http://localhost:8765/oauth/kakao"
TEXT_LIMIT = 200


class KakaoError(Exception):
    def __init__(self, message: str, code: Any = None, needs_login: bool = False):
        super().__init__(message)
        self.code = code
        self.needs_login = needs_login


def _err_json(e: net.FetchError) -> Dict[str, Any]:
    try:
        return json.loads(e.message)
    except ValueError:
        return {"msg": e.message}


class KakaoSender:
    name = "kakao"

    def __init__(self, cfg: Any):
        self.cfg = cfg
        self.token_path = os.path.join(cfg.data_dir, "kakao_tokens.json")
        self.redirect_uri = cfg.get("kakao.redirect_uri", DEFAULT_REDIRECT)
        self.fallback_link = cfg.get("kakao.fallback_link", "") or ""

    # ---- 설정 상태 ----
    def rest_key(self) -> Optional[str]:
        return secrets.get("kakao_rest_key")

    def client_secret(self) -> Optional[str]:
        return secrets.get("kakao_client_secret")

    def _bootstrap_from_env(self) -> None:
        """클라우드 첫 실행용: 토큰 파일이 없고 RADAR_KAKAO_TOKENS_JSON 이 있으면 그걸로 만든다."""
        if os.path.exists(self.token_path):
            return
        raw = os.environ.get("RADAR_KAKAO_TOKENS_JSON", "").strip()
        if raw:
            try:
                self._save(json.loads(raw))
            except (ValueError, OSError):
                pass

    def configured(self) -> bool:
        self._bootstrap_from_env()
        return bool(self.cfg.get("kakao.enabled", True) and self.rest_key() and os.path.exists(self.token_path))

    def why_not(self) -> str:
        if not self.cfg.get("kakao.enabled", True):
            return "kakao.enabled=false"
        if not self.rest_key():
            return "카카오 REST API 키가 저장되지 않음 (python3 -m radar setup-kakao)"
        if not os.path.exists(self.token_path):
            return "카카오 로그인이 아직 안 됨 (python3 -m radar setup-kakao)"
        return ""

    # ---- 토큰 ----
    def _load(self) -> Dict[str, Any]:
        with open(self.token_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save(self, tok: Dict[str, Any]) -> None:
        tmp = self.token_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(tok, f)
        os.replace(tmp, self.token_path)
        os.chmod(self.token_path, 0o600)

    def authorize_url(self, state: str) -> str:
        q = urllib.parse.urlencode({
            "client_id": self.rest_key() or "", "redirect_uri": self.redirect_uri, "response_type": "code",
            "scope": "talk_message", "state": state,
        })
        return AUTH_HOST + "/oauth/authorize?" + q

    def _token_request(self, fields: Dict[str, str]) -> Dict[str, Any]:
        fields = dict(fields)
        fields["client_id"] = self.rest_key() or ""
        cs = self.client_secret()
        if cs:
            fields["client_secret"] = cs
        try:
            return net.post_form(AUTH_HOST + "/oauth/token", fields, retries=1).json()
        except net.FetchError as e:
            j = _err_json(e)
            code = j.get("error_code") or j.get("error")
            raise KakaoError(
                "카카오 토큰 요청 실패: %s %s" % (code, j.get("error_description", j.get("msg", ""))),
                code=code, needs_login=(j.get("error") == "invalid_grant" or code in ("KOE322", "KOE319")),
            )

    def exchange_code(self, code: str) -> Dict[str, Any]:
        j = self._token_request({"grant_type": "authorization_code", "redirect_uri": self.redirect_uri, "code": code})
        now = int(time.time())
        tok = {
            "access_token": j["access_token"],
            "access_expires_at": now + int(j.get("expires_in", 21600)),
            "refresh_token": j.get("refresh_token", ""),
            "refresh_expires_at": now + int(j.get("refresh_token_expires_in", 5184000)),
        }
        self._save(tok)
        return tok

    def _access_token(self, force_refresh: bool = False) -> str:
        """유효한 액세스 토큰. 만료 10분 전이면 갱신한다(동시 실행 대비 파일 잠금)."""
        lock_path = self.token_path + ".lock"
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                tok = self._load()
                now = int(time.time())
                if not force_refresh and now < int(tok.get("access_expires_at", 0)) - 600:
                    return tok["access_token"]
                if not tok.get("refresh_token"):
                    raise KakaoError("리프레시 토큰이 없음 — 다시 로그인 필요", needs_login=True)
                j = self._token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
                tok["access_token"] = j["access_token"]
                tok["access_expires_at"] = now + int(j.get("expires_in", 21600))
                if j.get("refresh_token"):
                    tok["refresh_token"] = j["refresh_token"]
                    tok["refresh_expires_at"] = now + int(j.get("refresh_token_expires_in", 5184000))
                self._save(tok)
                return tok["access_token"]
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def refresh_days_left(self) -> Optional[float]:
        try:
            tok = self._load()
        except (OSError, ValueError):
            return None
        return (int(tok.get("refresh_expires_at", 0)) - time.time()) / 86400.0

    # ---- 발송 ----
    def _post(self, access: str, text: str, link: str, button: str) -> None:
        tpl: Dict[str, Any] = {
            "object_type": "text",
            "text": text[:TEXT_LIMIT],
            "link": {"web_url": link, "mobile_web_url": link},
        }
        if button:
            tpl["button_title"] = button
        data = urllib.parse.urlencode({"template_object": json.dumps(tpl, ensure_ascii=False)}).encode("utf-8")
        net.fetch(
            SEND_URL, data=data, method="POST", retries=1,
            headers={
                "Authorization": "Bearer " + access,
                "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
            },
        )

    def send(self, text: str, link: str = "", button: str = "자세히") -> None:
        link = link or self.fallback_link or "https://finance.yahoo.com"
        access = self._access_token()
        try:
            self._post(access, text, link, button)
            return
        except net.FetchError as e:
            j = _err_json(e)
            code = j.get("code")
            if e.status == 401 or code == -401:
                access = self._access_token(force_refresh=True)
                try:
                    self._post(access, text, link, button)
                    return
                except net.FetchError as e2:
                    raise KakaoError("카카오 발송 실패(재시도 후): %s" % _err_json(e2).get("msg", e2.message), code=_err_json(e2).get("code"))
            if e.status == 403 or code == -402:
                raise KakaoError("카카오톡 메시지 전송 동의가 필요함 — 다시 로그인 필요", code=code, needs_login=True)
            # 링크 도메인 미등록 등으로 400 이 나면 등록된 기본 링크로 한 번 더 시도한다.
            if e.status == 400 and self.fallback_link and link != self.fallback_link:
                try:
                    self._post(access, text, self.fallback_link, button)
                    return
                except net.FetchError as e3:
                    raise KakaoError("카카오 발송 실패: %s" % _err_json(e3).get("msg", e3.message), code=_err_json(e3).get("code"))
            raise KakaoError("카카오 발송 실패: %s" % j.get("msg", e.message), code=code)
