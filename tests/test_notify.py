"""알림 채널(radar/notify/*)과 비밀값(radar/secrets.py) 검증.

표준 라이브러리 unittest, 오프라인. 실제 발송은 절대 하지 않는다:
- SMTP 는 smtplib.SMTP / SMTP_SSL 을 기록용 가짜로 바꿔 끼운다.
- 카카오·텔레그램은 radar.net.fetch / radar.net.post_form 을 가짜로 바꿔 끼운다.
- 비밀값은 RadarTestCase 의 FakeSecrets(딕셔너리)만 본다. secrets.get 자체를 시험할 때는 _from_keychain 을 가짜로 바꾼다.
- 그 밖의 네트워크·외부 프로세스 호출은 setUp 에서 막아 두어, 실수로 부르면 바로 실패한다.

실행: cd ~/market-radar && /usr/bin/python3 -B -m unittest discover -s tests -p 'test_notify.py' -v

expectedFailure + 'FIXED(2026-12-02):' 주석이 붙은 시험은 '코드가 고쳐져야 통과하는' 결함 기록이다.
'회귀:' 주석이 붙은 시험은 이 검증 도중 고쳐진 결함을 다시 깨지지 않게 붙잡아 두는 것이다.
"""
from __future__ import annotations

import email as email_pkg
import json
import os
import shutil
import smtplib
import stat
import sys
import tempfile
import types
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import (  # noqa: E402
    NOON, RadarTestCase, alert_rows, cycle, make_impact, make_story_alert, news,
)
from radar import net  # noqa: E402
from radar import secrets as S  # noqa: E402
from radar.notify import Notifier, render  # noqa: E402
from radar.notify import kakao as K  # noqa: E402
from radar.notify.email import EmailError, EmailSender  # noqa: E402
from radar.notify.kakao import KakaoError, KakaoSender  # noqa: E402
from radar.notify.telegram import TelegramError, TelegramSender  # noqa: E402
from radar.pipeline import Pipeline  # noqa: E402

UTC = timezone.utc
_REAL_SECRETS_GET = S.get          # RadarTestCase 가 바꿔 끼우기 전의 진짜 함수
_REAL_FETCH = net.fetch            # block_outside_world 가 막기 전의 진짜 함수(urlopen 을 가짜로 바꾼 시험에서만 쓴다)

XSS = "<script>alert(1)</script>"
FAKE_BOT_TOKEN = "123456789:TEST-ONLY-not-a-real-token"
T0 = 1_800_000_000                 # 카카오 토큰 시험용 고정 epoch


# --------------------------------------------------------------------------- 공용 도구
class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def install_clock(case: unittest.TestCase, start: datetime = NOON) -> Clock:
    clock = Clock(start)
    for name, mod in list(sys.modules.items()):
        if mod is None or not (name == "radar" or name.startswith("radar.")):
            continue
        if "now_utc" in getattr(mod, "__dict__", {}):
            p = mock.patch.object(mod, "now_utc", clock)
            p.start()
            case.addCleanup(p.stop)
    return clock


def block_outside_world(case: unittest.TestCase) -> None:
    """네트워크·SMTP·외부 프로세스 호출을 막는다. Notifier 는 채널 실패를 `except Exception` 으로 격리하므로
    예외만 던지면 삼켜질 수 있다 → 시도 자체를 기록해 두고 시험이 끝날 때 한 번 더 확인한다."""
    hits: List[str] = []

    def blocker(target: str) -> Any:
        def _blocked(*a: Any, **kw: Any) -> Any:
            hits.append(target)
            raise AssertionError("테스트에서 외부 호출 금지: " + target)
        return _blocked

    for target in ("urllib.request.urlopen", "subprocess.run", "smtplib.SMTP", "smtplib.SMTP_SSL"):
        p = mock.patch(target, side_effect=blocker(target))
        p.start()
        case.addCleanup(p.stop)
    for name in ("fetch", "post_form"):
        p2 = mock.patch.object(net, name, side_effect=blocker("net." + name))
        p2.start()
        case.addCleanup(p2.stop)
    case.addCleanup(lambda: case.assertEqual(hits, [], "외부 호출 시도가 있었다"))


class SMTPRecorder:
    """smtplib.SMTP / SMTP_SSL 대역. 세션별 호출 순서와 보낸 원문을 기록한다."""

    def __init__(self, fail_connect: Optional[Exception] = None, fail_login: Optional[Exception] = None,
                 fail_send: Optional[Exception] = None):
        self.fail_connect = fail_connect
        self.fail_login = fail_login
        self.fail_send = fail_send
        self.sessions: List["_SMTPSession"] = []

    def __call__(self, host: str, port: int, timeout: Any = None, **kw: Any) -> "_SMTPSession":
        if self.fail_connect is not None:
            raise self.fail_connect
        s = _SMTPSession(self, host, port, timeout, kw)
        self.sessions.append(s)
        return s

    @property
    def last(self) -> "_SMTPSession":
        return self.sessions[-1]


class _SMTPSession:
    def __init__(self, owner: SMTPRecorder, host: str, port: int, timeout: Any, kw: Dict[str, Any]):
        self.owner = owner
        self.host, self.port, self.timeout, self.kw = host, port, timeout, kw
        self.calls: List[str] = []
        self.login_args: Optional[Tuple[str, str]] = None
        self.mail: Optional[Tuple[str, List[str], str]] = None

    def __enter__(self) -> "_SMTPSession":
        return self

    def __exit__(self, *a: Any) -> bool:
        self.calls.append("quit")
        return False

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def starttls(self, context: Any = None) -> None:
        self.calls.append("starttls")
        self.tls_context = context

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")
        self.login_args = (user, password)
        if self.owner.fail_login is not None:
            raise self.owner.fail_login

    def sendmail(self, sender: str, to: Sequence[str], msg: str) -> None:
        self.calls.append("sendmail")
        if self.owner.fail_send is not None:
            raise self.owner.fail_send
        self.mail = (sender, list(to), msg)


def header_block(raw: str) -> str:
    return raw.split("\n\n", 1)[0]


def decoded(value: str) -> str:
    return str(make_header(decode_header(value)))


class FakeNet:
    """radar.net.fetch / post_form 대역. 미리 넣어 둔 결과(Response 본문 dict 또는 예외)를 순서대로 돌려준다."""

    def __init__(self) -> None:
        self.posts: List[Tuple[str, Dict[str, str], Dict[str, Any]]] = []
        self.fetches: List[Tuple[str, Dict[str, Any]]] = []
        self.post_results: List[Any] = []
        self.fetch_results: List[Any] = []

    @staticmethod
    def _resp(url: str, body: Any) -> net.Response:
        return net.Response(url, 200, {"content-type": "application/json"}, json.dumps(body).encode("utf-8"))

    def post_form(self, url: str, fields: Dict[str, str], **kw: Any) -> net.Response:
        self.posts.append((url, dict(fields), kw))
        r = self.post_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return self._resp(url, r)

    def fetch(self, url: str, **kw: Any) -> net.Response:
        self.fetches.append((url, kw))
        r = self.fetch_results.pop(0) if self.fetch_results else {"result_code": 0, "ok": True, "result": {}}
        if isinstance(r, Exception):
            raise r
        return self._resp(url, r)

    def install(self, case: unittest.TestCase) -> "FakeNet":
        for name in ("fetch", "post_form"):
            p = mock.patch.object(net, name, getattr(self, name))
            p.start()
            case.addCleanup(p.stop)
        return self

    # ---- 카카오 발송 요청 해석 ----
    def template(self, i: int = -1) -> Dict[str, Any]:
        url, kw = self.fetches[i]
        q = urllib.parse.parse_qs(kw["data"].decode("utf-8"))
        return json.loads(q["template_object"][0])

    def bearer(self, i: int = -1) -> str:
        return self.fetches[i][1]["headers"]["Authorization"]


class NotifyCase(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = install_clock(self, NOON)
        block_outside_world(self)

    def sa(self, title: str = "엔비디아, 3분기 매출 사상 최대", impacts: Optional[Sequence[Any]] = None, **kw: Any) -> Any:
        if impacts is None:
            impacts = [make_impact("NVDA", 80), make_impact("TSM", 60, path="엔비디아의 공급사 (선단 공정·CoWoS)"),
                       make_impact("000660", 55, direction=-0.6, move=-1.2), make_impact("memory", 33, direction=0.0, move=0.0)]
        return make_story_alert(title, impacts, **kw)


# =========================================================================== render: 짧은 글
class KakaoTextTests(NotifyCase):
    def test_short_title_keeps_every_piece(self) -> None:
        text = render.kakao_text(self.cfg, self.sa())
        lines = text.split("\n")
        self.assertEqual(lines[0], "🟢 엔비디아(NVDA) 긍정 80점")
        self.assertEqual(lines[1], "엔비디아, 3분기 매출 사상 최대")
        self.assertEqual(lines[2], "실적 발표 · 예상 +2.0% · 신뢰 80%")
        self.assertEqual(lines[3], "연관: TSMC▲60, SK하이닉스▼55, 메모리 반도체◆33")
        self.assertTrue(lines[4].startswith("직접 언급 · 매체 3곳 · "))
        self.assertLessEqual(len(text), 200)

    def test_never_exceeds_200_chars_for_long_korean_titles(self) -> None:
        base = "삼성전자·SK하이닉스, 엔비디아向 6세대 HBM 공급 물량 대폭 확대…내년 설비투자 사상 최대 전망에 반도체주 일제히 급등 "
        for n in list(range(0, 260, 7)) + [300, 500, 1000, 5000]:
            title = (base * 60)[:n] or "가"
            for sa in (
                self.sa(title),
                self.sa(title, rumor=True),
                self.sa(title, [make_impact("000660", 100, direction=-1.0, move=-12.5, conf=0.95)], n_publishers=27),
                self.sa(title, [make_impact("us10y", 61, move=12.3, factor=1.0, observed=1.0, z=3.1, unit_bp=1.0, path="직접 관측")],
                        event_label="교차자산 급변"),
            ):
                text = render.kakao_text(self.cfg, sa)
                self.assertLessEqual(len(text), 200, (n, text))
                self.assertIn(self.cfg.asset_label(sa.top.asset), text)
                self.assertIn("%d점" % round(sa.top.score), text)
                self.assertEqual(text, text.strip())

    def test_long_title_is_ellipsized_and_tail_lines_survive(self) -> None:
        text = render.kakao_text(self.cfg, self.sa("가나다라마바사 " * 60))
        self.assertLessEqual(len(text), 200)
        lines = text.split("\n")
        self.assertTrue(lines[1].endswith("…"))
        self.assertIn("실적 발표 · 예상 +2.0% · 신뢰 80%", lines)
        self.assertTrue(lines[-1].startswith("직접 언급 · 매체 3곳"))

    def test_overlong_fixed_part_is_still_cut_to_limit_with_head_intact(self) -> None:
        ims = [make_impact("NVDA", 91, path="경로 설명 " * 80)] + [make_impact(a, 50) for a in ("TSM", "AMD", "MU", "AVGO")]
        sa = self.sa("제목 " * 100, ims, event_label="아주 긴 이벤트 이름 " * 10)
        text = render.kakao_text(self.cfg, sa)
        self.assertEqual(len(text), 200)
        self.assertTrue(text.startswith("🟢 엔비디아(NVDA) 긍정 91점\n"))
        self.assertTrue(text.endswith("…"))

    def test_custom_limit(self) -> None:
        for limit in (60, 100, 150, 900):
            text = render.kakao_text(self.cfg, self.sa("긴 제목 " * 80), limit=limit)
            self.assertLessEqual(len(text), limit)
            self.assertIn("엔비디아(NVDA)", text)

    def test_rumor_and_direction_markers(self) -> None:
        r = render.kakao_text(self.cfg, self.sa(rumor=True))
        self.assertTrue(r.startswith("⚠️ 엔비디아(NVDA) 긍정 80점"))
        self.assertIn("미확인 · 직접 언급", r)
        neg = render.kakao_text(self.cfg, self.sa(impacts=[make_impact("NVDA", 70, direction=-1.0, move=-3.0)]))
        self.assertTrue(neg.startswith("🔴 엔비디아(NVDA) 부정 70점"))
        self.assertIn("예상 -3.0%", neg)
        mixed = render.kakao_text(self.cfg, self.sa(impacts=[make_impact("GOOGL", 70, direction=0.0, move=0.0, expected_abs=3.5)]))
        self.assertTrue(mixed.startswith("🟡 알파벳(GOOGL) 방향 혼재 70점"))
        self.assertIn("예상 ±3.5%", mixed)
        self.assertNotIn("연관:", mixed)

    def test_sector_and_factor_labels(self) -> None:
        t = render.kakao_text(self.cfg, self.sa(impacts=[make_impact("memory", 44)]))
        self.assertTrue(t.startswith("🟢 메모리 반도체 긍정 44점"))

    def test_digest_kakao_respects_limits(self) -> None:
        alerts = [self.sa("아주 긴 제목 " * 30, [make_impact(a, 90 - i)]) for i, a in enumerate(("NVDA", "AMD", "MU", "TSM", "AVGO", "ASML"))]
        t = render.digest_kakao(self.cfg, "마켓 레이더 아침 요약 (11/18)", alerts)
        self.assertLessEqual(len(t), 200)
        self.assertTrue(t.startswith("📊 마켓 레이더 아침 요약 (11/18) 6건\n▲엔비디아 90 "))
        self.assertEqual(len(t.split("\n")), 6)                      # 머리 + 상위 4건 + 안내
        self.assertNotIn("ASML", t)
        long = render.digest_kakao(self.cfg, "요약 " * 400, alerts, limit=900)
        self.assertLessEqual(len(long), 900)
        self.assertEqual(render.digest_kakao(self.cfg, "요약", []), "📊 요약 0건\n상세는 이메일 확인")


class FmtMoveTests(NotifyCase):
    def test_table(self) -> None:
        cases = [
            # 팩터(관측): 금리는 bp, 그 밖은 %
            (make_impact("us10y", 60, move=12.34, factor=1.0, observed=1.0, z=-2.5, unit_bp=1.0), "+12.34bp (2.5σ, 관측)"),
            (make_impact("sox", 60, direction=-1.0, move=-3.2, factor=1.0, observed=1.0, z=-3.04, unit_bp=0.0), "-3.20% (3.0σ, 관측)"),
            (make_impact("vix", 60, move=18.0, factor=1.0, observed=1.0), "+18.00% (0.0σ, 관측)"),          # z 없음
            # 팩터(예상: 지표 서프라이즈에서 추정)
            (make_impact("usdkrw", 40, move=0.8, factor=1.0, observed=0.0, z=1.2), "+0.80% 예상"),
            (make_impact("us10y", 40, direction=-1.0, move=-5.0, factor=1.0, observed=0.0, unit_bp=1.0), "-5.00bp 예상"),
            # 방향 혼재: 변동폭만
            (make_impact("GOOGL", 70, direction=0.0, move=0.0, expected_abs=3.5), "±3.5%"),
            (make_impact("GOOGL", 70, direction=0.24, move=1.9), "±1.9%"),
            (make_impact("GOOGL", 70, direction=-0.2, move=-0.4, expected_abs=2.04), "±2.0%"),
            (make_impact("GOOGL", 70, direction=0.0, move=0.0, expected_abs=0.0), "-"),
            (make_impact("GOOGL", 70, direction=0.0, move=0.0), "-"),
            # 방향 있음: 부호 포함
            (make_impact("NVDA", 70, direction=0.25, move=4.2), "+4.2%"),
            (make_impact("NVDA", 70, direction=-0.25, move=-4.3), "-4.3%"),
            (make_impact("NVDA", 70, direction=1.0, move=0.04), "+0.0%"),
            # 베타 기반 종목 영향(quant)은 일반 표기
            (make_impact("NVDA", 50, direction=-1.0, move=-1.26, quant=1.0, sigma=2.5), "-1.3%"),
        ]
        for im, want in cases:
            self.assertEqual(render.fmt_move(im), want, im)
            self.assertEqual(render.fmt_move(im, self.cfg), want)

    def test_arrows_words_and_emoji_thresholds(self) -> None:
        self.assertEqual([render.arrow(d) for d in (1, 0.25, 0.249, 0, -0.249, -0.25, -1)], ["▲", "▲", "◆", "◆", "◆", "▼", "▼"])
        self.assertEqual([render.dir_word(d) for d in (0.25, 0.0, -0.25)], ["긍정", "방향 혼재", "부정"])
        for d, e in ((0.3, "🟢"), (-0.3, "🔴"), (0.0, "🟡")):
            self.assertEqual(render.headline_emoji(self.sa(impacts=[make_impact("NVDA", 70, direction=d)])), e)
        self.assertEqual(render.headline_emoji(self.sa(rumor=True)), "⚠️")

    def test_truncate(self) -> None:
        self.assertEqual(render._truncate("  abc  ", 10), "abc")
        self.assertEqual(render._truncate("abcdef", 6), "abcdef")
        self.assertEqual(render._truncate("abcdefg", 6), "abcde…")
        self.assertEqual(render._truncate("abc def", 5), "abc…")
        self.assertEqual(len(render._truncate("가" * 500, 200)), 200)
        self.assertEqual(render._truncate("abc", 0), "…")           # 실제 동작 기록: n=0 이어도 한 글자는 남는다


# =========================================================================== render: 이메일
class EmailRenderTests(NotifyCase):
    def hostile(self) -> Any:
        ims = [make_impact("NVDA", 80, path='경로 <img src=x onerror=alert(1)> "q"'), make_impact("TSM", 60),
               make_impact("000660", 55, direction=-0.6, move=-1.2), make_impact("memory", 33, direction=0.0, move=0.0),
               make_impact("us10y", 31, move=9.5, factor=1.0, observed=1.0, z=2.2, unit_bp=1.0)]
        return self.sa(
            "속보 %s 엔비디아 & <b>AMD</b>" % XSS, ims,
            url='https://example.com/a?x="><script>alert(2)</script>',
            summary="요약 %s" % XSS, commentary="해설 </div>%s" % XSS, note="주의 %s" % XSS,
            event_label="실적 <발표>",
            sources=[('매체 "A" %s' % XSS, 'https://example.com/"onmouseover="alert(3)'), ("", "javascript:alert(4)")],
            denied=True, urgent=True,
        )

    def test_instant_email_structure(self) -> None:
        sa = self.sa()
        subject, html, text = render.instant_email(self.cfg, sa)
        self.assertEqual(subject, "🟢 [80점] 엔비디아 긍정 — 엔비디아, 3분기 매출 사상 최대")
        self.assertTrue(html.startswith("<!doctype html><html><body"))
        self.assertTrue(html.endswith("</div></body></html>"))
        self.assertIn("마켓 레이더 즉시 알림", html)
        for im in sa.impacts:
            self.assertIn(self.cfg.asset_label(im.asset), html)
            self.assertIn(self.cfg.asset_label(im.asset), text)
            self.assertIn("<b>%d</b>" % round(im.score), html)
        self.assertIn(">즉시<", html)
        self.assertIn("실적 발표", html)
        self.assertIn("출처 등급: 통신·경제지", html)
        self.assertIn("보도 매체 3곳", html)
        self.assertIn('<a href="https://example.com/a/1"', html)
        self.assertIn("점수 = 기본강도 0.70 × 관련도 1.00", html)
        self.assertIn("시장 반응 미확인", html)
        self.assertIn(render.DISCLAIMER, html)
        self.assertIn(render.DISCLAIMER, text)
        self.assertIn("[실적 발표] 엔비디아, 3분기 매출 사상 최대", text)
        self.assertIn("▲ 엔비디아(NVDA) 긍정 80점 · 예상 +2.0% · 직접 언급 · 신뢰 80%", text)
        self.assertIn("▼ SK하이닉스(000660) 부정 55점 · 예상 -1.2%", text)
        self.assertIn("◆ 메모리 반도체 방향 혼재 33점 · 예상 -", text)
        self.assertIn("https://example.com/a/1", text)
        # 11/18 09:30 ET = 23:30 KST
        self.assertIn("11/18 09:30 EST (11/18 23:30 KST)", text)

    def test_instant_email_escapes_hostile_fields(self) -> None:
        sa = self.hostile()
        subject, html, text = render.instant_email(self.cfg, sa)
        low = html.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("<img", low)
        self.assertNotIn("<b>amd", low)
        self.assertNotIn('"onmouseover="', low)
        esc = "&lt;script&gt;alert(1)&lt;/script&gt;"
        for where in ("속보 %s 엔비디아" % esc, "요약 %s" % esc, "해설 &lt;/div&gt;%s" % esc, "※ 주의 %s" % esc,
                      "매체 &quot;A&quot; %s" % esc):
            self.assertIn(where, html)
        self.assertIn("실적 &lt;발표&gt;", html)
        self.assertIn("&lt;b&gt;AMD&lt;/b&gt;", html)
        self.assertIn("⚠️ 당사자 부인·해명", html)
        self.assertIn("속보·단독 표시", html)
        # href 값 안의 큰따옴표는 모두 &quot; 로 바뀌어 속성을 빠져나오지 못한다
        self.assertIn('href="https://example.com/a?x=&quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;"', html)
        self.assertIn('href="https://example.com/&quot;onmouseover=&quot;alert(3)"', html)
        for im in sa.impacts:
            self.assertIn(self.cfg.asset_label(im.asset), html)
        self.assertIn("+9.50bp (2.2σ, 관측)", html)
    def test_email_links_only_http_urls(self) -> None:
        # FIXED(2026-12-02): radar/notify/render.py story_block_html() — 제목·출처 링크의 href 에 URL 스킴 검사가 없다. 피드가 준 URL 이
        # 'javascript:'·'data:' 여도 그대로 <a href> 가 된다(따옴표는 이스케이프되므로 속성 탈출은 불가, 메일 클라이언트가 대개 막지만
        # 방어가 한 겹 빠져 있다). 텔레그램 쪽 _tg_link 는 http(s) 만 링크로 만든다 — 같은 규칙을 쓰면 된다.
        sa = self.sa(url="javascript:alert(1)", sources=[("매체", "data:text/html,<script>alert(2)</script>"), ("정상", "https://example.com/ok")])
        _, html, _ = render.instant_email(self.cfg, sa)
        self.assertIn('href="https://example.com/ok"', html)
        self.assertNotIn('href="javascript:', html)
        self.assertNotIn('href="data:', html)

    def test_instant_subject_truncates_long_titles(self) -> None:
        subject, _, _ = render.instant_email(self.cfg, self.sa("가나다라마 " * 40))
        head = "🟢 [80점] 엔비디아 긍정 — "
        self.assertTrue(subject.startswith(head))
        self.assertEqual(len(subject) - len(head), 70)
        self.assertTrue(subject.endswith("…"))

    def test_subject_has_no_newline_for_titles_that_went_through_ingest(self) -> None:
        # 실제 경로: 수집 → ingest(제목 정규화) → story_alert → instant_email. 제목에 줄바꿈이 있어도 제목줄에는 남지 않는다.
        pipe = Pipeline(self.cfg, self.store)
        pipe.scorer.score = lambda ctx: [make_impact("NVDA", 80)]  # type: ignore[assignment]
        it = news("Nvidia beats\r\nBcc: evil@example.com\n\tX-Injected: 1", at=self.clock.now - timedelta(minutes=5),
                  summary="line1\r\nline2")
        out = cycle(pipe, [it])
        (sid,) = out["touched"]
        sa = pipe.story_alert(sid, "instant")
        subject, html, text = render.instant_email(self.cfg, sa)
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        self.assertEqual(subject, "🟢 [80점] 엔비디아 긍정 — Nvidia beats Bcc: evil@example.com X-Injected: 1")
        self.assertNotIn("\n", render.kakao_text(self.cfg, sa).split("\n")[1])

    def test_subject_has_no_newline_even_for_a_raw_title(self) -> None:
        # 회귀: 렌더러가 제목을 제목줄에 넣을 때 줄바꿈을 지우지 않던 결함(radar/notify/render.py instant_email/digest_email).
        subject, _, _ = render.instant_email(self.cfg, self.sa("Nvidia beats\r\nBcc: evil@example.com\x00\tX: 1"))
        self.assertEqual(subject, "🟢 [80점] 엔비디아 긍정 — Nvidia beats Bcc: evil@example.com X: 1")
        dsub, _, _ = render.digest_email(self.cfg, "요약\r\nBcc: evil@example.com", [self.sa("둘째\n줄")])
        self.assertEqual(dsub, "📊 요약 Bcc: evil@example.com — 1건 (즉시 1)")
        for sub in (subject, dsub):
            self.assertFalse(any(ch < " " for ch in sub), repr(sub))

    def test_digest_email_lists_every_asset_and_escapes(self) -> None:
        a1 = self.hostile()
        a2 = self.sa("마이크론 가이던스 상향", [make_impact("MU", 62), make_impact("005930", 41), make_impact("NVDA", 30, direction=-1.0)],
                     tier="digest", story_id=2, url="https://example.com/a/2")
        a3 = self.sa("환율 급등", [make_impact("usdkrw", 58, move=1.4, factor=1.0, observed=1.0, z=2.8)], tier="digest", story_id=3,
                     event_label="교차자산 급변")
        snap = [{"name": "나스닥 <x>", "price_s": "20,123.45", "change_pct": -1.2, "change_s": "-1.20%"},
                {"name": "엔비디아", "price_s": "$140.10", "change_pct": None, "change_s": ""}]
        subject, html, text = render.digest_email(
            self.cfg, "마켓 레이더 아침 요약 (11/18)", [a1, a2, a3], snap, ["rss 오류: <timeout>", "카카오 재로그인 필요"],
            "<div id=\"extra\">다가오는 주요 지표</div>")
        self.assertEqual(subject, "📊 마켓 레이더 아침 요약 (11/18) — 3건 (즉시 1)")
        self.assertNotIn("\n", subject)
        low = html.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("<img", low)
        for sa in (a1, a2, a3):
            for im in sa.impacts:
                self.assertIn(self.cfg.asset_label(im.asset), html)
        # 자산별 요약: 엔비디아는 2건(최고 80점), 방향은 점수 가중 순편향 (80-30)/110 → 긍정
        self.assertIn("내 자산별 요약", html)
        self.assertIn("2건 · 최고 80점", html)
        self.assertIn("1건 · 최고 62점", html)
        self.assertIn("항목별 상세 (영향 점수 순)", html)
        self.assertEqual(html.count(">즉시<"), 1)
        self.assertEqual(html.count(">요약<"), 2)
        self.assertIn("나스닥 &lt;x&gt;", html)
        self.assertIn("20,123.45", html)
        self.assertIn("수집 경고: rss 오류: &lt;timeout&gt; / 카카오 재로그인 필요", html)
        self.assertIn('<div id="extra">다가오는 주요 지표</div>', html)          # extra_html 은 호출자가 만든 HTML 그대로
        self.assertIn("11/18 10:00 EST (11/19 00:00 KST) 기준", html)
        self.assertIn("마이크론 가이던스 상향", text)
        self.assertIn("+1.40% (2.8σ, 관측)", text)
        self.assertTrue(text.rstrip().endswith(render.DISCLAIMER))

    def test_digest_email_empty_period(self) -> None:
        subject, html, text = render.digest_email(self.cfg, "마켓 레이더 저녁 요약 (11/18)", [])
        self.assertEqual(subject, "📊 마켓 레이더 저녁 요약 (11/18) — 0건")
        self.assertIn("이 기간에 기준 점수를 넘은 항목이 없습니다.", html)
        self.assertNotIn("내 자산별 요약", html)
        self.assertNotIn("항목별 상세", html)
        self.assertIn(render.DISCLAIMER, text)

    def test_digest_title_is_escaped(self) -> None:
        subject, html, _ = render.digest_email(self.cfg, "요약 %s" % XSS, [self.sa()])
        self.assertNotIn("<script", html.lower())
        self.assertIn("요약 &lt;script&gt;", html)

    def test_why_line_variants(self) -> None:
        contra = self.sa(impacts=[make_impact("NVDA", 70, contra=1.0, pending=0.0)])
        self.assertIn("현재 시장 반응은 추정 방향과 반대", render.story_block_html(self.cfg, contra))
        quant = self.sa(impacts=[make_impact("NVDA", 50, quant=1.0)])
        self.assertIn("민감도(베타)를 곱한 정량 추정", render.story_block_html(self.cfg, quant))
        confirmed = self.sa(impacts=[make_impact("NVDA", 70, pending=0.0, market_conf=1.3)])
        h = render.story_block_html(self.cfg, confirmed)
        self.assertIn("시장반응 1.30", h)
        self.assertNotIn("시장 반응 미확인", h)

    def test_rumor_flag_and_long_summary(self) -> None:
        h = render.story_block_html(self.cfg, self.sa(rumor=True, summary="요약 " * 300))
        self.assertIn("⚠️ 미확인·루머성", h)
        self.assertNotIn("당사자 부인", h)
        self.assertIn("…", h)
        self.assertLess(len(h), 6000)


# =========================================================================== render: 텔레그램 HTML
_TG_ALLOWED = __import__("re").compile(r'</?(?:b|i)>|</a>|<a href="[^"<>]*">')


class TelegramRenderTests(NotifyCase):
    """Notifier 는 텔레그램에 is_html=True 로 보낸다 → '<' 이스케이프는 render.telegram_*_html 이 책임진다."""

    def hostile(self, **kw: Any) -> Any:
        ims = [make_impact("NVDA", 80, path='경로 <img src=x onerror=alert(1)> "q" & more'), make_impact("TSM", 60),
               make_impact("000660", 55, direction=-0.6, move=-1.2), make_impact("memory", 33, direction=0.0, move=0.0)]
        kw.setdefault("url", 'https://example.com/a?x=1&y="><script>alert(2)</script>')
        return self.sa("속보 %s 엔비디아 & <b>AMD</b> a < b" % XSS, ims, summary="요약 %s" % XSS, commentary="해설 </i>%s" % XSS,
                       note="주의 <u>%s</u>" % XSS, event_label="실적 <발표>", denied=True, urgent=True, **kw)

    def assert_valid_telegram_html(self, text: str) -> None:
        low = text.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("<img", low)
        rest = _TG_ALLOWED.sub("", text)
        self.assertNotIn("<", rest, "허용 태그(b, i, a) 밖의 '<' 가 남아 있다")
        self.assertNotIn(">", rest)
        for tag in ("b", "i"):
            self.assertEqual(text.count("<%s>" % tag), text.count("</%s>" % tag), tag)
        self.assertEqual(text.count("<a href="), text.count("</a>"))
        self.assertLessEqual(len(text), 4000)

    def test_story_html_escapes_every_field(self) -> None:
        sa = self.hostile()
        text = render.telegram_story_html(self.cfg, sa)
        self.assert_valid_telegram_html(text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertIn("a &lt; b", text)
        self.assertIn("실적 &lt;발표&gt;", text)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", text)
        self.assertIn('<a href="https://example.com/a?x=1&amp;y=&quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;">', text)
        for im in sa.impacts:
            self.assertIn(self.cfg.asset_label(im.asset), text)
            self.assertIn("%d점" % round(im.score), text)
        self.assertIn("부인·해명", text)

    def test_story_html_only_links_http_urls(self) -> None:
        for url in ("javascript:alert(1)", "tg://resolve?domain=x", "", "data:text/html,<b>x</b>"):
            text = render.telegram_story_html(self.cfg, self.hostile(url=url))
            self.assertNotIn("<a ", text, url)
            self.assert_valid_telegram_html(text)

    def test_story_html_plain_alert(self) -> None:
        sa = self.sa()
        text = render.telegram_story_html(self.cfg, sa)
        self.assert_valid_telegram_html(text)
        self.assertIn('<a href="https://example.com/a/1">엔비디아, 3분기 매출 사상 최대</a>', text)
        self.assertIn("<b>엔비디아(NVDA)</b> 긍정 80점 · 예상 +2.0%", text)
        self.assertIn("<b>SK하이닉스(000660)</b> 부정 55점 · 예상 -1.2%", text)
        self.assertIn("매체 3곳", text)

    def test_story_html_caps_the_asset_list(self) -> None:
        ims = [make_impact(a, 90 - i) for i, a in enumerate(("NVDA", "TSM", "AMD", "MU", "AVGO", "ASML", "MSFT", "GOOGL", "AMZN"))]
        text = render.telegram_story_html(self.cfg, self.sa("긴 제목 " * 100, ims, commentary="해설 " * 300, note="주의 " * 200))
        self.assert_valid_telegram_html(text)
        self.assertIn("외 3개 자산", text)
        self.assertNotIn("아마존", text)

    def test_digest_html_fits_one_message_and_escapes(self) -> None:
        alerts = [self.hostile(story_id=i) for i in range(40)]
        snap = [{"name": "나스닥 <x>", "price_s": "1", "change_pct": -1.2, "change_s": "-1.20%"},
                {"name": "엔비디아", "price_s": "2", "change_pct": None, "change_s": ""}]
        text = render.telegram_digest_html(self.cfg, "요약 %s" % XSS, alerts, snap)
        self.assert_valid_telegram_html(text)
        self.assertIn("40건", text)
        self.assertIn("나스닥 &lt;x&gt; -1.20%", text)
        self.assertRegex(text, r"… 외 \d+건")
        empty = render.telegram_digest_html(self.cfg, "요약", [])
        self.assert_valid_telegram_html(empty)
        self.assertIn("0건", empty)
        self.assertIn("이 기간에 기준 점수를 넘은 항목이 없습니다.", empty)


# =========================================================================== EmailSender
class EmailTests(NotifyCase):
    def sender(self, **over: Any) -> EmailSender:
        self.set("email.username", over.get("username", "sender@example.com"))
        self.set("email.to", over.get("to", ["rcpt@example.com"]))
        for k in ("smtp_port", "smtp_host", "from", "from_name", "enabled"):
            if k in over:
                self.set("email." + k, over[k])
        if over.get("password", "abcd efgh ijkl mnop") is not None:
            self.secrets.values["smtp_password"] = over.get("password", "abcd efgh ijkl mnop")
        return EmailSender(self.cfg)

    def send(self, es: EmailSender, subject: str, html: str = "<p>본문 &amp; 내용</p>", text: str = "본문 & 내용",
             rec: Optional[SMTPRecorder] = None, **kw: Any) -> SMTPRecorder:
        rec = rec or SMTPRecorder()
        with mock.patch("smtplib.SMTP", rec), mock.patch("smtplib.SMTP_SSL", side_effect=AssertionError("SSL 포트가 아님")):
            es.send(subject, html, text, **kw)
        return rec

    # ---- 설정 상태 ----
    def test_default_config_is_not_configured(self) -> None:
        es = EmailSender(self.cfg)
        self.assertFalse(es.configured())
        self.assertIn("email.username", es.why_not())
        with self.assertRaises(EmailError):
            es.send("제목", "<p>x</p>")          # SMTP 를 건드리기 전에 막힌다(건드리면 AssertionError)

    def test_configured_requires_username_recipient_secret_and_enabled(self) -> None:
        self.assertTrue(self.sender().configured())
        self.assertEqual(self.sender().why_not(), "")
        no_secret = self.sender(password=None)
        self.secrets.values.pop("smtp_password", None)
        self.assertFalse(no_secret.configured())
        self.assertIn("앱 비밀번호", no_secret.why_not())
        self.secrets.values["smtp_password"] = ""
        self.assertFalse(no_secret.configured())
        no_user = self.sender(username="")
        self.assertFalse(no_user.configured())
        self.assertIn("email.username", no_user.why_not())
        no_to = self.sender(to=[])
        self.assertFalse(no_to.configured())
        self.assertIn("email.to", no_to.why_not())
        off = self.sender(enabled=False)
        self.assertFalse(off.configured())
        self.assertEqual(off.why_not(), "email.enabled=false")

    def test_recipient_may_be_a_single_string(self) -> None:
        es = self.sender(to="one@example.com")
        self.assertEqual(es.to, ["one@example.com"])
        self.assertTrue(es.configured())

    # ---- 메시지 조립 ----
    def test_send_builds_multipart_alternative_over_starttls(self) -> None:
        es = self.sender(to=["a@example.com", "b@example.com"])
        subject = "🟢 [80점] 엔비디아 긍정 — 엔비디아, 3분기 매출 사상 최대"
        rec = self.send(es, subject, urgent=True)
        self.assertEqual(len(rec.sessions), 1)
        s = rec.last
        self.assertEqual((s.host, s.port, s.timeout), ("smtp.gmail.com", 587, 30))
        self.assertEqual(s.calls, ["ehlo", "starttls", "ehlo", "login", "sendmail", "quit"])     # 로그인은 TLS 이후
        self.assertIsNotNone(s.tls_context)
        self.assertEqual(s.login_args, ("sender@example.com", "abcdefghijklmnop"))               # 앱 비밀번호의 공백 제거
        sender, to, raw = s.mail
        self.assertEqual((sender, to), ("sender@example.com", ["a@example.com", "b@example.com"]))
        self.assertTrue(all(ord(ch) < 128 for ch in raw), "원문은 7비트 ASCII 여야 한다")
        m = email_pkg.message_from_string(raw)
        self.assertEqual(m.get_content_type(), "multipart/alternative")
        self.assertIn("=?utf-8?", m["Subject"])
        self.assertEqual(decoded(m["Subject"]), subject)
        self.assertEqual(decoded(m["From"]), "마켓 레이더 <sender@example.com>")
        self.assertEqual(m["To"], "a@example.com, b@example.com")
        self.assertEqual((m["X-Priority"], m["Importance"]), ("1", "High"))
        self.assertTrue(m["Message-ID"].endswith("@example.com>"))
        self.assertIsNotNone(m["Date"])
        self.assertIsNone(m["Bcc"])
        parts = m.get_payload()
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html"])
        self.assertEqual([p.get_content_charset() for p in parts], ["utf-8", "utf-8"])
        self.assertEqual(parts[0].get_payload(decode=True).decode("utf-8"), "본문 & 내용")
        self.assertEqual(parts[1].get_payload(decode=True).decode("utf-8"), "<p>본문 &amp; 내용</p>")

    def test_non_urgent_mail_has_no_priority_headers_and_plain_fallback(self) -> None:
        rec = self.send(self.sender(), "📊 요약", text="")
        m = email_pkg.message_from_string(rec.last.mail[2])
        self.assertIsNone(m["X-Priority"])
        self.assertIsNone(m["Importance"])
        self.assertEqual(m.get_payload()[0].get_payload(decode=True).decode("utf-8"), "HTML 메일입니다.")

    def test_custom_from_address_and_name(self) -> None:
        es = self.sender(**{"from": "alerts@other.example", "from_name": "Radar"})
        rec = self.send(es, "제목")
        sender, _, raw = rec.last.mail
        m = email_pkg.message_from_string(raw)
        self.assertEqual(sender, "alerts@other.example")
        self.assertEqual(m["From"], "Radar <alerts@other.example>")
        self.assertTrue(m["Message-ID"].endswith("@other.example>"))
        self.assertEqual(rec.last.login_args[0], "sender@example.com")

    def test_port_465_uses_implicit_tls(self) -> None:
        es = self.sender(smtp_port=465, smtp_host="smtp.example.net")
        rec = SMTPRecorder()
        with mock.patch("smtplib.SMTP_SSL", rec), mock.patch("smtplib.SMTP", side_effect=AssertionError("평문 SMTP 금지")):
            es.send("제목", "<p>x</p>", "x")
        s = rec.last
        self.assertEqual((s.host, s.port, s.timeout), ("smtp.example.net", 465, 30))
        self.assertIn("context", s.kw)
        self.assertEqual(s.calls, ["login", "sendmail", "quit"])

    def test_rendered_instant_alert_round_trips_through_mime(self) -> None:
        sa = self.sa("삼성전자, 엔비디아에 HBM4 공급 개시…내년 물량 2배")
        subject, html, text = render.instant_email(self.cfg, sa)
        rec = self.send(self.sender(), subject, html, text, urgent=True)
        m = email_pkg.message_from_string(rec.last.mail[2])
        self.assertEqual(decoded(m["Subject"]), subject)
        self.assertEqual(m.get_payload()[1].get_payload(decode=True).decode("utf-8"), html)
        self.assertEqual(m.get_payload()[0].get_payload(decode=True).decode("utf-8"), text)

    # ---- 헤더 주입 ----
    def assert_no_injection(self, rec: SMTPRecorder) -> Any:
        sender, to, raw = rec.last.mail
        self.assertEqual(to, ["rcpt@example.com"])
        m = email_pkg.message_from_string(raw)
        self.assertEqual(sorted(k.lower() for k in m.keys()),
                         sorted(["content-type", "mime-version", "subject", "from", "to", "date", "message-id"]))
        self.assertIsNone(m["Bcc"])
        self.assertIsNone(m["X-Injected"])
        for line in header_block(raw).splitlines():
            self.assertFalse(line.lower().startswith(("bcc:", "cc:", "x-injected:")), line)
        return m

    def test_korean_subject_with_crlf_cannot_inject_a_header(self) -> None:
        subject = "🟢 [80점] 엔비디아 긍정 — 제목\r\nBcc: x@y\r\nX-Injected: 1\r\n\r\n본문 주입"
        rec = self.send(self.sender(), subject)
        m = self.assert_no_injection(rec)
        self.assertIn("Bcc: x@y", decoded(m["Subject"]))             # 주입 시도는 제목 '글자'로만 남는다
        self.assertEqual(len(m.get_payload()), 2)                    # 본문 구조도 그대로

    def test_title_with_crlf_bcc_through_renderer_cannot_inject(self) -> None:
        sa = self.sa("Nvidia beats\r\nBcc: x@y\nX-Injected: 1")
        subject, html, text = render.instant_email(self.cfg, sa)
        rec = self.send(self.sender(), subject, html, text, urgent=True)
        sender, to, raw = rec.last.mail
        self.assertEqual(to, ["rcpt@example.com"])
        m = email_pkg.message_from_string(raw)
        self.assertIsNone(m["Bcc"])
        self.assertIsNone(m["X-Injected"])
        for line in header_block(raw).splitlines():
            self.assertFalse(line.lower().startswith(("bcc:", "x-injected:")), line)

    def test_ascii_subject_with_embedded_header_is_flattened(self) -> None:
        # 회귀: 순수 ASCII 제목에 '\r\nBcc: ...' 가 있으면 직렬화 단계에서 HeaderParseError(EmailError 아님)가 났었다.
        # 이제 EmailSender 가 제목의 줄바꿈·제어문자를 공백으로 바꿔 한 줄로 보낸다.
        rec = self.send(self.sender(), "ascii only\r\nBcc: x@y\r\n\r\nbody")
        m = self.assert_no_injection(rec)
        self.assertEqual(m["Subject"], "ascii only Bcc: x@y body")
        self.assertEqual(rec.last.calls, ["ehlo", "starttls", "ehlo", "login", "sendmail", "quit"])

    def test_recipient_list_comes_only_from_config(self) -> None:
        rec = self.send(self.sender(), "제목\nTo: other@example.com")
        self.assertEqual(rec.last.mail[1], ["rcpt@example.com"])
        self.assertEqual(email_pkg.message_from_string(rec.last.mail[2])["To"], "rcpt@example.com")

    # ---- 오류 ----
    def test_smtp_errors_become_email_error_without_leaking_the_password(self) -> None:
        es = self.sender(password="s3cr3t pass word")
        for rec in (
            SMTPRecorder(fail_login=smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")),
            SMTPRecorder(fail_connect=OSError(61, "Connection refused")),
            SMTPRecorder(fail_connect=smtplib.SMTPConnectError(421, b"busy")),
            SMTPRecorder(fail_send=smtplib.SMTPRecipientsRefused({"rcpt@example.com": (550, b"no")})),
            SMTPRecorder(fail_connect=TimeoutError("timed out")),
        ):
            with mock.patch("smtplib.SMTP", rec):
                with self.assertRaises(EmailError) as cm:
                    es.send("제목", "<p>x</p>", "x")
            self.assertIn("SMTP 발송 실패", str(cm.exception))
            self.assertNotIn("s3cr3t", str(cm.exception))
            self.assertNotIn("s3cr3tpassword", str(cm.exception))


# =========================================================================== KakaoSender
class KakaoTests(NotifyCase):
    def setUp(self) -> None:
        super().setUp()
        self.secrets.values["kakao_rest_key"] = "REST-KEY-TEST"
        self.net = FakeNet().install(self)
        self.now = T0
        p = mock.patch.object(K, "time", types.SimpleNamespace(time=lambda: self.now))
        p.start()
        self.addCleanup(p.stop)
        self.path = os.path.join(self.tmp, "kakao_tokens.json")

    def sender(self) -> KakaoSender:
        return KakaoSender(self.cfg)

    def write_tokens(self, access: str = "A1", expires_in: int = 3600, refresh: str = "R1", refresh_in: int = 50 * 86400,
                     mode: int = 0o600) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"access_token": access, "access_expires_at": self.now + expires_in, "refresh_token": refresh,
                       "refresh_expires_at": self.now + refresh_in}, f)
        os.chmod(self.path, mode)

    def tokens(self) -> Dict[str, Any]:
        with open(self.path, "r", encoding="utf-8") as f:
            return json.load(f)

    def mode(self) -> int:
        return stat.S_IMODE(os.stat(self.path).st_mode)

    @staticmethod
    def http_error(status: int, body: Any) -> net.FetchError:
        return net.FetchError(K.SEND_URL, status, json.dumps(body) if not isinstance(body, str) else body)

    # ---- 설정 상태 ----
    def test_uses_temp_data_dir(self) -> None:
        self.assertEqual(self.sender().token_path, self.path)
        self.assertTrue(self.path.startswith(self.tmp))

    def test_configured_needs_key_token_file_and_enabled(self) -> None:
        ks = self.sender()
        self.assertFalse(ks.configured())
        self.assertIn("카카오 로그인이 아직", ks.why_not())
        self.write_tokens()
        self.assertTrue(ks.configured())
        self.assertEqual(ks.why_not(), "")
        self.secrets.values.pop("kakao_rest_key")
        self.assertFalse(ks.configured())
        self.assertIn("REST API 키", ks.why_not())
        self.secrets.values["kakao_rest_key"] = "REST-KEY-TEST"
        self.set("kakao.enabled", False)
        self.assertFalse(ks.configured())
        self.assertEqual(ks.why_not(), "kakao.enabled=false")

    def test_bootstrap_from_env_creates_private_token_file(self) -> None:
        tok = {"access_token": "ENV-A", "access_expires_at": T0 + 100, "refresh_token": "ENV-R", "refresh_expires_at": T0 + 9999}
        with mock.patch.dict(os.environ, {"RADAR_KAKAO_TOKENS_JSON": json.dumps(tok)}):
            self.assertTrue(self.sender().configured())
        self.assertEqual(self.tokens(), tok)
        self.assertEqual(self.mode(), 0o600)
        # 이미 파일이 있으면 환경변수로 덮어쓰지 않는다
        with mock.patch.dict(os.environ, {"RADAR_KAKAO_TOKENS_JSON": json.dumps({"access_token": "OTHER"})}):
            self.sender().configured()
        self.assertEqual(self.tokens()["access_token"], "ENV-A")
        os.remove(self.path)
        with mock.patch.dict(os.environ, {"RADAR_KAKAO_TOKENS_JSON": "{not json"}):
            self.assertFalse(self.sender().configured())
        self.assertFalse(os.path.exists(self.path))

    def test_authorize_url(self) -> None:
        u = urllib.parse.urlsplit(self.sender().authorize_url("st-1"))
        q = urllib.parse.parse_qs(u.query)
        self.assertEqual((u.scheme, u.netloc, u.path), ("https", "kauth.kakao.com", "/oauth/authorize"))
        self.assertEqual(q, {"client_id": ["REST-KEY-TEST"], "redirect_uri": ["http://localhost:8765/oauth/kakao"],
                             "response_type": ["code"], "scope": ["talk_message"], "state": ["st-1"]})

    def test_exchange_code_saves_tokens_with_mode_600(self) -> None:
        self.secrets.values["kakao_client_secret"] = "CS-TEST"
        self.net.post_results.append({"access_token": "A0", "expires_in": 21599, "refresh_token": "R0",
                                      "refresh_token_expires_in": 5183999})
        tok = self.sender().exchange_code("AUTH-CODE")
        url, fields, kw = self.net.posts[0]
        self.assertEqual(url, "https://kauth.kakao.com/oauth/token")
        self.assertEqual(fields, {"grant_type": "authorization_code", "redirect_uri": "http://localhost:8765/oauth/kakao",
                                  "code": "AUTH-CODE", "client_id": "REST-KEY-TEST", "client_secret": "CS-TEST"})
        self.assertEqual(kw.get("retries"), 1)
        self.assertEqual(tok, {"access_token": "A0", "access_expires_at": T0 + 21599, "refresh_token": "R0",
                               "refresh_expires_at": T0 + 5183999})
        self.assertEqual(self.tokens(), tok)
        self.assertEqual(self.mode(), 0o600)
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    # ---- 액세스 토큰 ----
    def test_access_token_is_reused_before_expiry(self) -> None:
        self.write_tokens(expires_in=3600)
        ks = self.sender()
        ks.send("안녕")
        ks.send("또 안녕")
        self.assertEqual(self.net.posts, [])                                    # 갱신 요청 없음
        self.assertEqual([self.net.bearer(0), self.net.bearer(1)], ["Bearer A1", "Bearer A1"])
        self.assertEqual(self.tokens()["access_token"], "A1")

    def test_access_token_refresh_boundary_is_ten_minutes(self) -> None:
        ks = self.sender()
        self.write_tokens(expires_in=601)
        self.assertEqual(ks._access_token(), "A1")
        self.assertEqual(self.net.posts, [])
        self.write_tokens(expires_in=600)                                       # 만료 10분 전부터 갱신
        self.net.post_results.append({"access_token": "A2", "expires_in": 21600})
        self.assertEqual(ks._access_token(), "A2")
        self.assertEqual(len(self.net.posts), 1)

    def test_refresh_within_ten_minutes_of_expiry(self) -> None:
        self.write_tokens(expires_in=599, mode=0o644)
        self.net.post_results.append({"access_token": "A2", "token_type": "bearer", "expires_in": 21600})
        self.sender().send("본문")
        url, fields, kw = self.net.posts[0]
        self.assertEqual(url, "https://kauth.kakao.com/oauth/token")
        self.assertEqual(fields, {"grant_type": "refresh_token", "refresh_token": "R1", "client_id": "REST-KEY-TEST"})
        self.assertEqual(self.net.bearer(), "Bearer A2")
        tok = self.tokens()
        self.assertEqual((tok["access_token"], tok["access_expires_at"]), ("A2", T0 + 21600))
        # 리프레시 토큰이 응답에 없으면 기존 것을 유지한다
        self.assertEqual((tok["refresh_token"], tok["refresh_expires_at"]), ("R1", T0 + 50 * 86400))
        self.assertEqual(self.mode(), 0o600)                                    # 느슨했던 권한도 600 으로 조인다
        # 방금 갱신했으니 다음 발송은 그대로 쓴다
        self.sender().send("본문2")
        self.assertEqual(len(self.net.posts), 1)

    def test_expired_access_token_is_refreshed(self) -> None:
        self.write_tokens(expires_in=-5000)
        self.net.post_results.append({"access_token": "A2", "expires_in": 100})
        self.sender().send("본문")
        self.assertEqual(self.net.bearer(), "Bearer A2")

    def test_rotated_refresh_token_is_persisted(self) -> None:
        self.write_tokens(expires_in=10)
        self.secrets.values["kakao_client_secret"] = "CS-TEST"
        self.net.post_results.append({"access_token": "A2", "expires_in": 21600, "refresh_token": "R2",
                                      "refresh_token_expires_in": 5184000})
        self.sender().send("본문")
        self.assertEqual(self.net.posts[0][1].get("client_secret"), "CS-TEST")
        self.assertEqual(self.tokens(), {"access_token": "A2", "access_expires_at": T0 + 21600, "refresh_token": "R2",
                                         "refresh_expires_at": T0 + 5184000})
        self.assertEqual(self.mode(), 0o600)
        # 다음 갱신은 새 리프레시 토큰으로
        self.now += 21600
        self.net.post_results.append({"access_token": "A3", "expires_in": 21600})
        self.sender().send("본문")
        self.assertEqual(self.net.posts[1][1]["refresh_token"], "R2")
        self.assertAlmostEqual(self.sender().refresh_days_left(), (5184000 - 21600) / 86400.0)

    def test_refresh_failure_marks_needs_login(self) -> None:
        self.write_tokens(expires_in=10)
        for body, needs in (
            ({"error": "invalid_grant", "error_description": "expired_or_invalid_refresh_token", "error_code": "KOE322"}, True),
            ({"error": "invalid_client", "error_description": "Bad client credentials", "error_code": "KOE010"}, False),
        ):
            self.net.post_results.append(net.FetchError("https://kauth.kakao.com/oauth/token", 400, json.dumps(body)))
            with self.assertRaises(KakaoError) as cm:
                self.sender().send("본문")
            self.assertEqual(cm.exception.needs_login, needs, body)
            self.assertIn(body["error_code"], str(cm.exception))
        self.assertEqual(self.net.fetches, [])                                  # 토큰이 없으면 발송을 시도하지 않는다
        self.assertEqual(self.tokens()["access_token"], "A1")

    def test_missing_refresh_token_needs_login(self) -> None:
        self.write_tokens(expires_in=10, refresh="")
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문")
        self.assertTrue(cm.exception.needs_login)
        self.assertEqual(self.net.posts, [])

    def test_refresh_days_left(self) -> None:
        self.assertIsNone(self.sender().refresh_days_left())
        self.write_tokens(refresh_in=3 * 86400)
        self.assertAlmostEqual(self.sender().refresh_days_left(), 3.0)

    # ---- 발송 ----
    def test_send_request_shape(self) -> None:
        self.write_tokens()
        self.sender().send("가" * 500, link="https://example.com/a/1", button="원문 보기")
        url, kw = self.net.fetches[0]
        self.assertEqual(url, "https://kapi.kakao.com/v2/api/talk/memo/default/send")
        self.assertEqual((kw["method"], kw["retries"]), ("POST", 1))
        self.assertEqual(kw["headers"], {"Authorization": "Bearer A1",
                                         "Content-Type": "application/x-www-form-urlencoded;charset=utf-8"})
        tpl = self.net.template()
        self.assertEqual(tpl, {"object_type": "text", "text": "가" * 200,
                               "link": {"web_url": "https://example.com/a/1", "mobile_web_url": "https://example.com/a/1"},
                               "button_title": "원문 보기"})

    def test_default_link_and_optional_button(self) -> None:
        self.write_tokens()
        self.sender().send("본문", button="")
        tpl = self.net.template()
        self.assertEqual(tpl["link"]["web_url"], "https://finance.yahoo.com")
        self.assertNotIn("button_title", tpl)
        self.set("kakao.fallback_link", "https://my.example/radar")
        self.sender().send("본문")
        tpl = self.net.template()
        self.assertEqual(tpl["link"], {"web_url": "https://my.example/radar", "mobile_web_url": "https://my.example/radar"})
        self.assertEqual(tpl["button_title"], "자세히")

    def test_401_forces_refresh_and_retries_once(self) -> None:
        self.write_tokens(expires_in=3600)                                      # 로컬 기준으로는 아직 유효
        self.net.fetch_results += [self.http_error(401, {"msg": "this access token does not exist", "code": -401}), {"result_code": 0}]
        self.net.post_results.append({"access_token": "A2", "expires_in": 21600})
        self.sender().send("본문", link="https://example.com/x")
        self.assertEqual([self.net.bearer(0), self.net.bearer(1)], ["Bearer A1", "Bearer A2"])
        self.assertEqual(len(self.net.posts), 1)
        self.assertEqual(self.net.posts[0][1]["grant_type"], "refresh_token")
        self.assertEqual(self.tokens()["access_token"], "A2")
        self.assertEqual(self.net.template(1)["link"]["web_url"], "https://example.com/x")

    def test_401_twice_gives_up_after_one_retry(self) -> None:
        self.write_tokens()
        self.net.fetch_results += [self.http_error(401, {"msg": "expired", "code": -401}),
                                   self.http_error(401, {"msg": "still bad", "code": -401})]
        self.net.post_results.append({"access_token": "A2", "expires_in": 21600})
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문")
        self.assertIn("재시도 후", str(cm.exception))
        self.assertIn("still bad", str(cm.exception))
        self.assertEqual(cm.exception.code, -401)
        self.assertFalse(cm.exception.needs_login)
        self.assertEqual((len(self.net.fetches), len(self.net.posts)), (2, 1))

    def test_401_then_refresh_rejected_needs_login(self) -> None:
        self.write_tokens()
        self.net.fetch_results.append(self.http_error(401, {"msg": "expired", "code": -401}))
        self.net.post_results.append(net.FetchError("u", 400, json.dumps({"error": "invalid_grant", "error_code": "KOE322"})))
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문")
        self.assertTrue(cm.exception.needs_login)
        self.assertEqual(len(self.net.fetches), 1)

    def test_403_needs_login_without_retry(self) -> None:
        self.write_tokens()
        self.set("kakao.fallback_link", "https://my.example/radar")
        self.net.fetch_results.append(self.http_error(403, {"msg": "insufficient scopes.", "code": -402}))
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문", link="https://example.com/x")
        self.assertTrue(cm.exception.needs_login)
        self.assertEqual(cm.exception.code, -402)
        self.assertEqual((len(self.net.fetches), len(self.net.posts)), (1, 0))

    def test_400_retries_once_with_fallback_link(self) -> None:
        self.write_tokens()
        self.set("kakao.fallback_link", "https://my.example/radar")
        self.net.fetch_results += [self.http_error(400, {"msg": "link domain is not registered", "code": -2}), {"result_code": 0}]
        self.sender().send("본문", link="https://unregistered.example/a", button="원문 보기")
        self.assertEqual(len(self.net.fetches), 2)
        self.assertEqual(self.net.template(0)["link"]["web_url"], "https://unregistered.example/a")
        t1 = self.net.template(1)
        self.assertEqual(t1["link"], {"web_url": "https://my.example/radar", "mobile_web_url": "https://my.example/radar"})
        self.assertEqual((t1["text"], t1["button_title"]), ("본문", "원문 보기"))
        self.assertEqual(self.net.posts, [])

    def test_400_fallback_also_failing_raises(self) -> None:
        self.write_tokens()
        self.set("kakao.fallback_link", "https://my.example/radar")
        self.net.fetch_results += [self.http_error(400, {"msg": "bad link", "code": -2}), self.http_error(400, {"msg": "bad template", "code": -2})]
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문", link="https://unregistered.example/a")
        self.assertIn("bad template", str(cm.exception))
        self.assertEqual(len(self.net.fetches), 2)

    def test_400_without_fallback_or_already_on_fallback_does_not_retry(self) -> None:
        self.write_tokens()
        self.net.fetch_results.append(self.http_error(400, {"msg": "bad link", "code": -2}))
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문", link="https://unregistered.example/a")
        self.assertEqual(cm.exception.code, -2)
        self.assertEqual(len(self.net.fetches), 1)
        self.set("kakao.fallback_link", "https://my.example/radar")
        self.net.fetch_results.append(self.http_error(400, {"msg": "bad link", "code": -2}))
        with self.assertRaises(KakaoError):
            self.sender().send("본문")                                           # link 가 이미 fallback
        self.assertEqual(len(self.net.fetches), 2)

    def test_other_errors_and_non_json_bodies(self) -> None:
        self.write_tokens()
        self.net.fetch_results.append(self.http_error(500, "<html>Bad Gateway</html>"))
        with self.assertRaises(KakaoError) as cm:
            self.sender().send("본문")
        self.assertIn("Bad Gateway", str(cm.exception))
        self.assertFalse(cm.exception.needs_login)
        self.net.fetch_results.append(net.FetchError(K.SEND_URL, None, "URLError('timed out')"))
        with self.assertRaises(KakaoError) as cm2:
            self.sender().send("본문")
        for e in (cm.exception, cm2.exception):
            self.assertNotIn("Bearer", str(e))                       # 오류 문구에 액세스 토큰이 실리지 않는다
            self.assertNotIn("A1", str(e))


# =========================================================================== TelegramSender
class TelegramTests(NotifyCase):
    def setUp(self) -> None:
        super().setUp()
        self.secrets.values.update({"telegram_bot_token": FAKE_BOT_TOKEN, "telegram_chat_id": "424242"})
        self.net = FakeNet().install(self)

    def payload(self, i: int = -1) -> Dict[str, Any]:
        return json.loads(self.net.fetches[i][1]["data"].decode("utf-8"))

    def test_configured(self) -> None:
        ts = TelegramSender(self.cfg)
        self.assertTrue(ts.configured())
        self.secrets.values.pop("telegram_chat_id")
        self.assertFalse(ts.configured())
        self.assertIn("chat_id", ts.why_not())
        self.set("telegram.chat_id", 555)                    # 설정 파일의 chat_id 도 쓸 수 있다
        self.assertTrue(ts.configured())
        self.assertEqual(ts.chat_id(), "555")
        self.secrets.values.pop("telegram_bot_token")
        self.assertFalse(ts.configured())
        self.assertIn("봇 토큰", ts.why_not())
        self.secrets.values["telegram_bot_token"] = FAKE_BOT_TOKEN
        self.set("telegram.enabled", False)
        self.assertFalse(ts.configured())

    def test_send_escapes_html_and_builds_request(self) -> None:
        TelegramSender(self.cfg).send('a < b & c > d "q" <b>굵게</b> <script>alert(1)</script>')
        url, kw = self.net.fetches[0]
        self.assertEqual(url, "https://api.telegram.org/bot%s/sendMessage" % FAKE_BOT_TOKEN)
        self.assertEqual((kw["method"], kw["retries"], kw["headers"]), ("POST", 1, {"Content-Type": "application/json"}))
        p = self.payload()
        self.assertEqual(p["text"], "a &lt; b &amp; c &gt; d &quot;q&quot; &lt;b&gt;굵게&lt;/b&gt; &lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotIn("<", p["text"])
        self.assertEqual(p["chat_id"], "424242")
        self.assertEqual(p["parse_mode"], "HTML")
        self.assertEqual(p["link_preview_options"], {"is_disabled": True})
        self.assertIs(p["disable_notification"], False)

    def test_send_with_link_and_silent(self) -> None:
        TelegramSender(self.cfg).send("제목 <1>", link='https://example.com/a?x=1&y="2"', silent=True)
        p = self.payload()
        self.assertEqual(p["text"], '제목 &lt;1&gt;\n<a href="https://example.com/a?x=1&amp;y=&quot;2&quot;">원문 보기</a>')
        self.assertIs(p["disable_notification"], True)

    def test_is_html_text_is_passed_through_unescaped(self) -> None:
        # is_html=True 는 '이미 이스케이프된' 텔레그램 HTML 이라는 약속이다(이스케이프는 render.telegram_*_html 의 책임).
        TelegramSender(self.cfg).send('<b>굵게</b> a &lt; b', link="https://example.com/?a=1&b=2", is_html=True)
        self.assertEqual(self.payload()["text"], '<b>굵게</b> a &lt; b\n<a href="https://example.com/?a=1&amp;b=2">원문 보기</a>')

    def test_long_text_is_cut_to_4000(self) -> None:
        TelegramSender(self.cfg).send("가" * 6000)
        self.assertEqual(len(self.payload()["text"]), 4000)

    def test_http_error_message_never_contains_the_bot_token(self) -> None:
        ts = TelegramSender(self.cfg)
        url = "https://api.telegram.org/bot%s/sendMessage" % FAKE_BOT_TOKEN
        errors = [
            net.FetchError(url, 401, '{"ok":false,"error_code":401,"description":"Unauthorized"}'),
            net.FetchError(url, 400, '{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}'),
            net.FetchError(url, None, "URLError(TimeoutError('timed out'))"),
            net.FetchError(url, 502, "x" * 5000),
        ]
        for err in errors:
            self.assertIn(FAKE_BOT_TOKEN, str(err))              # net 계층의 예외 문자열에는 URL(토큰)이 들어 있다
            self.net.fetch_results.append(err)
            with self.assertRaises(TelegramError) as cm:
                ts.send("본문")
            msg = str(cm.exception)
            self.assertNotIn(FAKE_BOT_TOKEN, msg)
            self.assertNotIn("TEST-ONLY", msg)
            self.assertNotIn("api.telegram.org", msg)
            self.assertIn("HTTP %s" % err.status, msg)
            self.assertLess(len(msg), 260)

    def test_api_level_error(self) -> None:
        self.net.fetch_results.append({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"})
        with self.assertRaises(TelegramError) as cm:
            TelegramSender(self.cfg).send("본문")
        self.assertIn("bot was blocked", str(cm.exception))
        self.assertNotIn(FAKE_BOT_TOKEN, str(cm.exception))

    def test_notifier_failure_record_and_log_do_not_contain_the_token(self) -> None:
        self.net.fetch_results.append(net.FetchError("https://api.telegram.org/bot%s/sendMessage" % FAKE_BOT_TOKEN, 401, "Unauthorized"))
        n = Notifier(self.cfg, self.store)
        self.assertEqual(n.status()["telegram"], "준비됨")
        with self.assertLogs("radar", level="ERROR") as logs:
            got = n.send_instant(self.sa())
        self.assertEqual(got, [])
        blob = "\n".join(logs.output) + "\n".join(n.errors) + str(self.store.kv_get("notify_error:telegram"))
        self.assertIn("telegram 발송 실패", blob)
        self.assertNotIn(FAKE_BOT_TOKEN, blob)
        self.assertNotIn("TEST-ONLY", blob)

    def test_truncated_http_response_becomes_a_telegram_error(self) -> None:
        # 회귀: radar/net.py fetch() 가 URLError·OSError 계열만 FetchError 로 감싸서, 응답 본문을 읽다 연결이 끊기면
        # http.client.IncompleteRead(HTTPException)가 그대로 올라와 TelegramSender·Notifier 를 통과해 발송 루프를 중단시켰다.
        import http.client

        class Resp:
            status = 200
            headers: Dict[str, str] = {}

            def __enter__(self) -> "Resp":
                return self

            def __exit__(self, *a: Any) -> bool:
                return False

            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"{\"ok\":")

            def geturl(self) -> str:
                return "https://api.telegram.org/"

        opened: List[Any] = []

        def fake_urlopen(req: Any, timeout: Any = None) -> Resp:
            opened.append(req.full_url)
            return Resp()

        with mock.patch.object(net, "fetch", _REAL_FETCH), mock.patch("urllib.request.urlopen", fake_urlopen), \
                mock.patch.object(net, "_throttle", lambda host: None), mock.patch.object(net.time, "sleep", lambda s: None), \
                mock.patch.dict(getattr(net, "_host_failures", {}), {}, clear=True):
            with self.assertRaises(TelegramError) as cm:
                TelegramSender(self.cfg).send("본문")
        self.assertTrue(opened and all(u.startswith("https://api.telegram.org/bot") for u in opened))
        self.assertNotIn(FAKE_BOT_TOKEN, str(cm.exception))
        self.assertIn("IncompleteRead", str(cm.exception))

    def test_find_chat_id_uses_latest_update(self) -> None:
        self.net.fetch_results.append({"ok": True, "result": [
            {"update_id": 1, "message": {"chat": {"id": 111}}},
            {"update_id": 2, "edited_message": {"chat": {"id": 222}}},
            {"update_id": 3, "channel_post": {"chat": {"id": 333}}},
        ]})
        ts = TelegramSender(self.cfg)
        self.assertEqual(ts.find_chat_id(), "222")
        self.assertTrue(self.net.fetches[0][0].endswith("/getUpdates"))
        self.net.fetch_results.append({"ok": True, "result": []})
        self.assertIsNone(ts.find_chat_id())


# =========================================================================== Notifier
class FakeChannel:
    def __init__(self, name: str, exc: Optional[Exception] = None, configured: bool = True):
        self.name = name
        self.exc = exc
        self.is_configured = configured
        self.calls: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []

    def configured(self) -> bool:
        return self.is_configured

    def why_not(self) -> str:
        return "" if self.is_configured else "시험용 미설정"

    def send(self, *a: Any, **kw: Any) -> None:
        self.calls.append((a, kw))
        if self.exc is not None:
            raise self.exc


class NotifierTests(NotifyCase):
    def notifier(self, **chan: Any) -> Notifier:
        n = Notifier(self.cfg, self.store)
        n.email = chan.get("email", FakeChannel("email"))          # type: ignore[assignment]
        n.telegram = chan.get("telegram", FakeChannel("telegram"))  # type: ignore[assignment]
        n.kakao = chan.get("kakao", FakeChannel("kakao"))          # type: ignore[assignment]
        return n

    def test_unconfigured_notifier_sends_nothing(self) -> None:
        n = Notifier(self.cfg, self.store)                          # 비밀값 없음 → 세 채널 모두 미설정
        st = n.status()
        self.assertEqual(sorted(st), ["email", "kakao", "telegram"])
        self.assertTrue(all(v.startswith("미설정: ") for v in st.values()), st)
        self.assertEqual(n.send_instant(self.sa()), [])
        self.assertEqual(n.send_digest("요약", [self.sa()]), [])
        self.assertEqual(n.send_plain("제목", "본문"), [])
        self.assertEqual(n.errors, [])

    def test_send_instant_all_channels(self) -> None:
        n = self.notifier()
        sa = self.sa("가나다라 " * 80, url="https://example.com/story")
        self.assertEqual(n.send_instant(sa), ["email", "telegram", "kakao"])
        (ea, ekw), = n.email.calls
        self.assertEqual(ea, render.instant_email(self.cfg, sa))
        self.assertEqual(ekw, {"urgent": True})
        (ta, tkw), = n.telegram.calls
        self.assertEqual(ta, (render.telegram_story_html(self.cfg, sa),))
        self.assertEqual(tkw, {"is_html": True})
        self.assertLessEqual(len(ta[0]), 4000)
        (ka, kkw), = n.kakao.calls
        self.assertLessEqual(len(ka[0]), 200)
        self.assertIn("엔비디아(NVDA)", ka[0])
        self.assertEqual(kkw, {"link": "https://example.com/story", "button": "원문 보기"})
        self.assertEqual(n.errors, [])

    def test_failing_channel_is_isolated(self) -> None:
        table = [
            ("email", EmailError("SMTP 발송 실패: boom"), ["telegram", "kakao"]),
            ("telegram", TelegramError("텔레그램 호출 실패: HTTP 500"), ["email", "kakao"]),
            ("kakao", KakaoError("카카오 발송 실패: bad"), ["email", "telegram"]),
        ]
        for bad, exc, want in table:
            n = self.notifier(**{bad: FakeChannel(bad, exc=exc)})
            with self.assertLogs("radar", level="ERROR"):
                got = n.send_instant(self.sa())
            self.assertEqual(got, want, bad)
            self.assertEqual(len(n.errors), 1)
            self.assertIn("%s 발송 실패" % bad, n.errors[0])
            self.assertEqual(self.store.kv_get("notify_error:" + bad), n.errors[0])
            for ch in ("email", "telegram", "kakao"):
                self.assertEqual(len(getattr(n, ch).calls), 1, (bad, ch))       # 실패한 채널 뒤의 채널도 시도된다

    def test_all_channels_failing_returns_empty(self) -> None:
        n = self.notifier(email=FakeChannel("email", EmailError("x")), telegram=FakeChannel("telegram", TelegramError("y")),
                          kakao=FakeChannel("kakao", KakaoError("z")))
        with self.assertLogs("radar", level="ERROR"):
            self.assertEqual(n.send_instant(self.sa()), [])
        self.assertEqual(len(n.errors), 3)

    def test_kakao_needs_login_is_recorded(self) -> None:
        n = self.notifier(kakao=FakeChannel("kakao", KakaoError("다시 로그인 필요", needs_login=True)))
        with self.assertLogs("radar", level="ERROR"):
            self.assertEqual(n.send_instant(self.sa()), ["email", "telegram"])
        self.assertIs(self.store.kv_get("kakao_needs_login"), True)
        # store 없이 만든 Notifier 도 죽지 않는다
        n2 = Notifier(self.cfg)
        n2.email, n2.telegram = FakeChannel("email"), FakeChannel("telegram")   # type: ignore[assignment]
        n2.kakao = FakeChannel("kakao", KakaoError("다시 로그인 필요", needs_login=True))  # type: ignore[assignment]
        with self.assertLogs("radar", level="ERROR"):
            self.assertEqual(n2.send_instant(self.sa()), ["email", "telegram"])

    def test_needs_login_flag_is_cleared_after_a_successful_kakao_send(self) -> None:
        # 회귀: kv 'kakao_needs_login' 을 True 로만 쓰고 어디에서도 지우지 않아, 재로그인 뒤에도 요약 메일마다
        # '카카오 재로그인 필요' 경고가 계속 붙던 결함(radar/notify/__init__.py).
        bad = self.notifier(kakao=FakeChannel("kakao", KakaoError("다시 로그인 필요", needs_login=True)))
        with self.assertLogs("radar", level="ERROR"):
            bad.send_instant(self.sa())
        self.assertTrue(self.store.kv_get("kakao_needs_login"))
        self.assertTrue(self.store.kv_get("notify_error:kakao"))
        good = self.notifier()
        self.assertEqual(good.send_instant(self.sa()), ["email", "telegram", "kakao"])
        self.assertFalse(self.store.kv_get("kakao_needs_login"))
        self.assertFalse(self.store.kv_get("notify_error:kakao"))

    def test_success_on_one_channel_does_not_clear_another_channels_error(self) -> None:
        n = self.notifier(kakao=FakeChannel("kakao", KakaoError("다시 로그인 필요", needs_login=True)))
        for _ in range(2):
            with self.assertLogs("radar", level="ERROR"):
                self.assertEqual(n.send_instant(self.sa()), ["email", "telegram"])
        self.assertTrue(self.store.kv_get("kakao_needs_login"))
        self.assertIn("kakao 발송 실패", self.store.kv_get("notify_error:kakao"))
        self.assertFalse(self.store.kv_get("notify_error:email"))

    def test_unexpected_exception_in_one_channel_does_not_abort_the_others(self) -> None:
        # 회귀: 채널별로 자기 예외형(EmailError·TelegramError·KakaoError)만 잡아서, 그 밖의 예외(깨진 토큰 파일의 ValueError,
        # 응답에 access_token 이 없을 때의 KeyError, http.client.IncompleteRead 등)가 발송 전체를 중단시키던 결함.
        for bad, exc, want in (
            ("email", RuntimeError("header exploded"), ["telegram", "kakao"]),
            ("telegram", RuntimeError("IncompleteRead(0 bytes read)"), ["email", "kakao"]),
            ("kakao", KeyError("access_token"), ["email", "telegram"]),
        ):
            n = self.notifier(**{bad: FakeChannel(bad, exc=exc)})
            with self.assertLogs("radar", level="ERROR") as logs:
                self.assertEqual(n.send_instant(self.sa()), want, bad)
            self.assertIn("%s 발송 실패" % bad, "\n".join(logs.output))
            with self.assertLogs("radar", level="ERROR"):
                self.assertEqual(n.send_digest("요약", [self.sa()]), want, bad)
            with self.assertLogs("radar", level="ERROR"):
                self.assertEqual(n.send_plain("제목", "본문"), want, bad)

    def test_corrupt_kakao_token_file_does_not_cause_duplicate_emails(self) -> None:
        # 회귀(위 결함의 실제 재현): 카카오 토큰 파일이 깨져 있으면 KakaoSender.send 가 ValueError 를 던지고 Notifier 가 이를
        # 잡지 못해 dispatch_instant 가 중단됐다. 이메일은 이미 나갔는데 행은 pending → 10분마다 같은 이메일이 다시 나갔다.
        self.secrets.values["kakao_rest_key"] = "REST-KEY-TEST"
        with open(os.path.join(self.tmp, "kakao_tokens.json"), "w") as f:
            f.write("{truncated")
        n = Notifier(self.cfg, self.store)                          # 실제 KakaoSender(임시 data_dir) + 가짜 이메일
        n.email = FakeChannel("email")                              # type: ignore[assignment]
        self.assertTrue(n.kakao.configured())
        pipe = Pipeline(self.cfg, self.store)
        pipe.scorer.score = lambda ctx: [make_impact("NVDA", 80)]   # type: ignore[assignment]
        with mock.patch("radar.pipeline.in_quiet_hours", return_value=False):
            cycle(pipe, [news("Nvidia aardvark", at=self.clock.now - timedelta(minutes=5))])
            with self.assertLogs("radar", level="ERROR") as logs:
                results = [pipe.dispatch_instant(n) for _ in range(3)]          # 10분 간격 실행 세 번
        self.assertEqual([r["sent"] for r in results], [1, 0, 0])
        self.assertEqual(len(n.email.calls), 1)
        self.assertIn("kakao 발송 실패", "\n".join(logs.output))
        self.assertEqual([(r["status"], r["channels"]) for r in alert_rows(self.store)], [("sent", "email")])

    def test_channel_selection_from_settings(self) -> None:
        self.set("alerts.channels.instant", ["telegram"])
        n = self.notifier()
        self.assertEqual(n.send_instant(self.sa()), ["telegram"])
        self.assertEqual((len(n.email.calls), len(n.kakao.calls)), (0, 0))
        self.set("alerts.channels.instant", [])
        self.assertEqual(self.notifier().send_instant(self.sa()), [])

    def test_unconfigured_channels_are_skipped_silently(self) -> None:
        n = self.notifier(email=FakeChannel("email", configured=False), kakao=FakeChannel("kakao", configured=False))
        self.assertEqual(n.send_instant(self.sa()), ["telegram"])
        self.assertEqual(n.email.calls, [])
        self.assertEqual(n.errors, [])
        st = n.status()
        self.assertEqual(st, {"email": "미설정: 시험용 미설정", "kakao": "미설정: 시험용 미설정", "telegram": "준비됨"})

    def test_macos_banner_only_when_enabled_and_is_quoted(self) -> None:
        n = self.notifier()
        n.send_instant(self.sa())                                   # 기본은 꺼짐: subprocess.run 을 부르면 AssertionError
        self.set("macos_banner.enabled", True)
        with mock.patch("subprocess.run") as run:
            n.send_instant(self.sa('제목 "따옴표" \\ 역슬래시'))
        (args, kw), = run.call_args_list
        argv = args[0]
        self.assertEqual(argv[:2], ["/usr/bin/osascript", "-e"])
        script = argv[2]
        self.assertTrue(script.startswith('display notification "'))
        self.assertTrue(script.endswith('" with title "마켓 레이더" sound name "Glass"'))
        self.assertIn('\\"따옴표\\"', script)
        self.assertIn("\\\\ 역슬래시", script)
        self.assertNotIn("\n", script)
        self.assertEqual(kw.get("timeout"), 10)
        # osascript 가 없거나 실패해도 발송 결과에는 영향이 없다
        with mock.patch("subprocess.run", side_effect=OSError("no osascript")):
            self.assertEqual(n.send_instant(self.sa()), ["email", "telegram", "kakao"])

    # ---- 다이제스트 ----
    def test_send_digest_with_alerts(self) -> None:
        n = self.notifier()
        alerts = [self.sa("첫째 기사", url="https://example.com/1"), self.sa("둘째 기사", story_id=2, tier="digest")]
        got = n.send_digest("마켓 레이더 아침 요약 (11/18)", alerts, [], ["경고"], "<div>extra</div>")
        self.assertEqual(got, ["email", "telegram", "kakao"])
        (ea, ekw), = n.email.calls
        self.assertEqual(ea[0], "📊 마켓 레이더 아침 요약 (11/18) — 2건 (즉시 1)")
        self.assertIn("<div>extra</div>", ea[1])
        self.assertEqual(ekw, {})                                    # 요약은 긴급 표시 없음
        (ta, tkw), = n.telegram.calls
        self.assertEqual(ta, (render.telegram_digest_html(self.cfg, "마켓 레이더 아침 요약 (11/18)", alerts, []),))
        self.assertLessEqual(len(ta[0]), 4000)
        self.assertEqual(tkw, {"silent": True, "is_html": True})
        (ka, kkw), = n.kakao.calls
        self.assertLessEqual(len(ka[0]), 200)
        self.assertEqual(kkw, {"link": "https://example.com/1", "button": "1위 원문"})

    def test_send_digest_empty_period_still_mails_but_skips_kakao(self) -> None:
        # 실제 동작 기록: 항목이 0건이어도 이메일·텔레그램 요약은 나간다(카카오만 건너뛴다).
        n = self.notifier()
        got = n.send_digest("마켓 레이더 저녁 요약 (11/18)", [])
        self.assertEqual(got, ["email", "telegram"])
        self.assertEqual(n.email.calls[0][0][0], "📊 마켓 레이더 저녁 요약 (11/18) — 0건")
        self.assertIn("이 기간에 기준 점수를 넘은 항목이 없습니다.", n.email.calls[0][0][1])
        tg = n.telegram.calls[0][0][0]
        self.assertIn("마켓 레이더 저녁 요약 (11/18)", tg)
        self.assertIn("0건", tg)
        self.assertIn("이 기간에 기준 점수를 넘은 항목이 없습니다.", tg)
        self.assertEqual(n.telegram.calls[0][1], {"silent": True, "is_html": True})
        self.assertEqual(n.kakao.calls, [])

    def test_send_digest_isolates_failures_and_honours_channel_list(self) -> None:
        n = self.notifier(email=FakeChannel("email", EmailError("boom")))
        with self.assertLogs("radar", level="ERROR"):
            self.assertEqual(n.send_digest("요약", [self.sa()]), ["telegram", "kakao"])
        self.set("alerts.channels.digest", ["email"])
        n2 = self.notifier()
        self.assertEqual(n2.send_digest("요약", [self.sa()]), ["email"])
        self.assertEqual((n2.telegram.calls, n2.kakao.calls), ([], []))

    # ---- 시험 발송 ----
    def test_send_plain(self) -> None:
        n = self.notifier()
        got = n.send_plain("제목 <b>", "본문 <script>alert(1)</script> & 끝\n둘째 줄 " + "가" * 300)
        self.assertEqual(got, ["email", "telegram", "kakao"])
        subject, html, text = n.email.calls[0][0]
        self.assertEqual(subject, "제목 <b>")
        self.assertNotIn("<script", html)
        self.assertIn("&lt;script>alert(1)&lt;/script> &amp; 끝", html)
        self.assertTrue(text.startswith("본문 <script>"))
        self.assertTrue(n.telegram.calls[0][0][0].startswith("제목 <b>\n본문 "))
        self.assertEqual(len(n.kakao.calls[0][0][0]), 200)
        only = self.notifier()
        self.assertEqual(only.send_plain("제목", "본문", channels=["kakao"]), ["kakao"])
        self.assertEqual((only.email.calls, only.telegram.calls), ([], []))

    # ---- 실제 발송기 + 가짜 전송 계층 ----
    def test_real_senders_end_to_end_over_fake_transports(self) -> None:
        self.set("email.username", "sender@example.com")
        self.set("email.to", ["rcpt@example.com"])
        self.secrets.values.update({"smtp_password": "abcd efgh", "telegram_bot_token": FAKE_BOT_TOKEN, "telegram_chat_id": "424242",
                                    "kakao_rest_key": "REST-KEY-TEST"})
        with open(os.path.join(self.tmp, "kakao_tokens.json"), "w") as f:
            json.dump({"access_token": "A1", "access_expires_at": 4102444800, "refresh_token": "R1", "refresh_expires_at": 4102444800}, f)
        fake = FakeNet().install(self)
        rec = SMTPRecorder()
        n = Notifier(self.cfg, self.store)
        self.assertEqual(n.status(), {"email": "준비됨", "kakao": "준비됨", "telegram": "준비됨"})
        sa = self.sa("엔비디아 <실적> 발표 %s" % XSS, url="https://example.com/story")
        with mock.patch("smtplib.SMTP", rec):
            got = n.send_instant(sa)
        self.assertEqual(got, ["email", "telegram", "kakao"])
        self.assertEqual(n.errors, [])
        # 이메일
        sender, to, raw = rec.last.mail
        self.assertEqual((sender, to), ("sender@example.com", ["rcpt@example.com"]))
        m = email_pkg.message_from_string(raw)
        self.assertEqual(decoded(m["Subject"]), "🟢 [80점] 엔비디아 긍정 — 엔비디아 <실적> 발표 %s" % XSS)
        body = m.get_payload()[1].get_payload(decode=True).decode("utf-8")
        self.assertNotIn("<script", body.lower())
        self.assertIn("SK하이닉스(000660)", body)
        # 텔레그램(첫 fetch), 카카오(둘째 fetch)
        self.assertEqual(len(fake.fetches), 2)
        tg = json.loads(fake.fetches[0][1]["data"].decode("utf-8"))
        self.assertIn("&lt;script&gt;", tg["text"])
        self.assertNotIn("<script", tg["text"])
        self.assertIn("엔비디아(NVDA)", tg["text"])
        self.assertEqual(fake.fetches[1][0], K.SEND_URL)
        tpl = fake.template(1)
        self.assertLessEqual(len(tpl["text"]), 200)
        self.assertEqual(tpl["link"]["web_url"], "https://example.com/story")
        self.assertEqual(fake.posts, [])


# =========================================================================== secrets
class SecretsTests(unittest.TestCase):
    """radar.secrets.get 의 우선순위: 환경변수 RADAR_<NAME> → 키체인 → 파일. 실제 키체인은 절대 건드리지 않는다."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="radar-secrets-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = os.path.join(self.tmp, "secrets.json")
        self.keychain: Dict[str, str] = {}
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("RADAR_")}
        clean_env["RADAR_SECRETS_FILE"] = self.file
        for p in (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.dict(S._cache, {}, clear=True),
            mock.patch("subprocess.run", side_effect=AssertionError("테스트에서 키체인(security) 호출 금지")),
        ):
            p.start()
            self.addCleanup(p.stop)
        kp = mock.patch.object(S, "_from_keychain", side_effect=lambda name: self.keychain.get(name))
        self.kc = kp.start()
        self.addCleanup(kp.stop)
        self.get = _REAL_SECRETS_GET

    def write_file(self, data: Any) -> None:
        with open(self.file, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_real_get_is_under_test(self) -> None:
        self.assertEqual(self.get.__module__, "radar.secrets")
        self.assertEqual(self.get.__name__, "get")

    def test_env_beats_keychain_and_file(self) -> None:
        self.write_file({"smtp_password": "from-file"})
        self.keychain["smtp_password"] = "from-keychain"
        with mock.patch.dict(os.environ, {"RADAR_SMTP_PASSWORD": "from-env"}):
            self.assertEqual(self.get("smtp_password"), "from-env")
        self.kc.assert_not_called()                                  # 환경변수가 있으면 키체인을 열지도 않는다

    def test_keychain_beats_file(self) -> None:
        self.write_file({"smtp_password": "from-file"})
        self.keychain["smtp_password"] = "from-keychain"
        self.assertEqual(self.get("smtp_password"), "from-keychain")
        self.kc.assert_called_once_with("smtp_password")

    def test_file_is_the_last_resort(self) -> None:
        self.write_file({"smtp_password": "from-file", "number": 12345, "empty": ""})
        self.assertEqual(self.get("smtp_password"), "from-file")
        self.assertEqual(self.get("number"), "12345")
        self.assertIsNone(self.get("empty"))
        self.assertIsNone(self.get("missing"))

    def test_nothing_anywhere_is_none(self) -> None:
        self.assertFalse(os.path.exists(self.file))
        self.assertIsNone(self.get("telegram_bot_token"))

    def test_corrupt_file_is_ignored(self) -> None:
        self.write_file("{not json")
        self.assertIsNone(self.get("smtp_password"))

    def test_empty_env_value_falls_through(self) -> None:
        self.keychain["dart_api_key"] = "from-keychain"
        with mock.patch.dict(os.environ, {"RADAR_DART_API_KEY": ""}):
            self.assertEqual(self.get("dart_api_key"), "from-keychain")

    def test_env_name_is_upper_cased(self) -> None:
        with mock.patch.dict(os.environ, {"RADAR_KAKAO_REST_KEY": "env-key", "RADAR_kakao_client_secret": "lower"}):
            self.assertEqual(self.get("kakao_rest_key"), "env-key")
            self.assertIsNone(self.get("kakao_client_secret"))

    def test_env_wins_over_file_without_keychain(self) -> None:
        self.write_file({"telegram_chat_id": "from-file"})
        with mock.patch.dict(os.environ, {"RADAR_TELEGRAM_CHAT_ID": "from-env"}):
            self.assertEqual(self.get("telegram_chat_id"), "from-env")

    def test_results_are_cached_per_process(self) -> None:
        self.keychain["smtp_password"] = "v1"
        self.assertEqual(self.get("smtp_password"), "v1")
        self.keychain["smtp_password"] = "v2"
        with mock.patch.dict(os.environ, {"RADAR_SMTP_PASSWORD": "env-late"}):
            self.assertEqual(self.get("smtp_password"), "v1")        # 실제 동작 기록: 한번 읽은 값은 프로세스 동안 고정
        self.assertEqual(self.kc.call_count, 1)
        self.assertIsNone(self.get("absent"))
        self.keychain["absent"] = "now-present"
        self.assertIsNone(self.get("absent"))                        # 없음(None)도 캐시된다

    def test_put_falls_back_to_private_file_and_invalidates_cache(self) -> None:
        self.assertIsNone(self.get("dart_api_key"))
        with mock.patch.object(S, "_SECURITY", os.path.join(self.tmp, "no-such-security-binary")):
            self.assertEqual(S.put("dart_api_key", "new-value"), "file")
            self.assertEqual(S.put("other", "값"), "file")
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        with open(self.file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"dart_api_key": "new-value", "other": "값"})
        self.assertEqual(self.get("dart_api_key"), "new-value")


if __name__ == "__main__":
    unittest.main()
