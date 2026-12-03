"""파이프라인(radar/pipeline.py)·다이제스트(radar/digest.py)·사후 점검(radar/calibrate.py) 검증.

표준 라이브러리 unittest, 오프라인(임시 sqlite, 실제 config/*.json, 가짜 notifier). 네트워크·키체인·실제 data/ 를 건드리지 않는다.

실행: cd ~/market-radar && /usr/bin/python3 -B -m unittest discover -s tests -p 'test_pipeline.py' -v

점수를 정확히 통제해야 하는 시험은 Scorer.score 만 바꿔 끼운다(self.forced: 제목 → Impact 목록).
ingest → build_context(분류·루머·부인 판정) → decide → dispatch 는 실제 코드를 그대로 탄다.
'실제 점수' 시험(RealScorer*)은 Scorer 도 그대로 둔다.

expectedFailure + 'FIXED(2026-12-02):' 주석이 붙은 시험은 '코드가 고쳐져야 통과하는' 결함 기록이다.
(고쳐지면 unexpected success 로 실패하니 그때 데코레이터를 떼면 된다.)
'회귀:' 주석이 붙은 시험은 이 검증 도중 고쳐진 결함을 다시 깨지지 않게 붙잡아 두는 것이다.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import (  # noqa: E402
    NOON, FakeNotifier, RadarTestCase, alert_for, alert_rows, cycle, insert_series, make_impact, news,
)
from radar import calibrate as CAL  # noqa: E402
from radar import digest as DG  # noqa: E402
from radar import pipeline as PL  # noqa: E402
from radar import timeutil as TU  # noqa: E402
from radar.collectors.base import Collector  # noqa: E402
from radar.models import (  # noqa: E402
    KIND_INSIDER, KIND_MARKET, TIER_MAJOR, TIER_OFFICIAL, Impact, Item, from_iso, to_iso,
)
from radar.pipeline import TIER_DIGEST, TIER_INSTANT, Pipeline  # noqa: E402

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
_REAL_IN_QUIET_HOURS = TU.in_quiet_hours


# --------------------------------------------------------------------------- 공용 도구
class Clock:
    """radar.* 의 now_utc 를 대신하는 움직일 수 있는 시계."""

    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> datetime:
        self.now = self.now + timedelta(**kw)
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
    """실수로라도 네트워크·SMTP·외부 프로세스(키체인·osascript·LLM CLI)를 부르면 실패하게 한다.

    발송 경로는 `except Exception` 으로 채널·스토리 실패를 격리하므로, 예외만 던지면 삼켜질 수 있다.
    그래서 시도 자체를 기록해 두고 시험이 끝날 때 한 번 더 확인한다.
    """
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
    case.addCleanup(lambda: case.assertEqual(hits, [], "외부 호출 시도가 있었다"))


def et(y: int, mo: int, d: int, h: int, mi: int = 0) -> datetime:
    """미국 동부 현지 시각 → UTC."""
    return datetime(y, mo, d, h, mi, tzinfo=ET).astimezone(UTC)


class DigestNotifier(FakeNotifier):
    """send_instant + send_digest 를 흉내 낸다(실제 채널 없음)."""

    def __init__(self, channels: Sequence[str] = ("email",), digest_channels: Sequence[str] = ("email",)):
        super().__init__(channels)
        self.digest_channels = list(digest_channels)
        self.digests: List[Dict[str, Any]] = []

    def send_digest(self, title: str, alerts: Sequence[Any], snapshot: Sequence[Any] = (), notes: Sequence[str] = (),
                    extra_html: str = "") -> List[str]:
        self.digests.append({"title": title, "alerts": list(alerts), "snapshot": list(snapshot), "notes": list(notes),
                             "extra_html": extra_html})
        return list(self.digest_channels)


class PipeCase(RadarTestCase):
    """임시 저장소 + 고정 시계 + 조용한 시간 끔(기본) + 점수 주입."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = install_clock(self, NOON)
        block_outside_world(self)
        qp = mock.patch.object(PL, "in_quiet_hours", return_value=False)
        self.quiet = qp.start()
        self.addCleanup(qp.stop)
        self.pipe = Pipeline(self.cfg, self.store)
        self.forced: Dict[str, List[Impact]] = {}
        real_score = self.pipe.scorer.score

        def score(ctx: Any) -> List[Impact]:
            for needle, ims in self.forced.items():
                if needle in ctx.title:
                    return sorted((copy.deepcopy(im) for im in ims), key=lambda im: -im.score)
            return real_score(ctx)

        self.pipe.scorer.score = score  # type: ignore[assignment]
        self.notifier = DigestNotifier()

    # ---- 조립 ----
    def item(self, title: str, publisher: str = "Reuters", minutes_ago: float = 10.0, **kw: Any) -> Item:
        kw.setdefault("at", self.clock.now - timedelta(minutes=minutes_ago))
        return news(title, publisher, **kw)

    def story(self, title: str, scores: Dict[str, Any], publisher: str = "Reuters", minutes_ago: float = 10.0,
              notifier: Any = None, seeding: bool = False, **kw: Any) -> Tuple[int, Dict[str, Any]]:
        """제목 하나짜리 스토리를 넣고(또는 같은 제목의 다른 매체를 보태고) 주어진 점수로 한 바퀴 돌린다."""
        ims = [v if isinstance(v, Impact) else make_impact(a, float(v)) for a, v in scores.items()]
        self.forced[title] = ims
        kw.setdefault("hints", [im.asset for im in ims][:1])
        out = cycle(self.pipe, [self.item(title, publisher, minutes_ago, **kw)], notifier, seeding=seeding)
        self.assertEqual(len(out["touched"]), 1, "스토리 하나만 건드려야 한다: %r" % (out["touched"],))
        return next(iter(out["touched"])), out

    def state(self, sid: int) -> Dict[str, Tuple[str, str]]:
        return {r["asset"]: (r["tier"], r["status"]) for r in alert_rows(self.store, sid)}

    def n_items(self) -> int:
        return int(self.store.db.execute("SELECT COUNT(*) c FROM items").fetchone()["c"])

    def n_stories(self) -> int:
        return int(self.store.db.execute("SELECT COUNT(*) c FROM stories").fetchone()["c"])


# =========================================================================== ingest
class IngestTests(PipeCase):
    def test_irrelevant_news_is_dropped_before_storage(self) -> None:
        touched = self.pipe.ingest([
            self.item("Local bakery wins regional bread award"),
            self.item("지역 축제에 관광객 10만 명 몰려", "연합뉴스"),
        ])
        self.assertEqual(touched, set())
        self.assertEqual(self.n_items(), 0)
        self.assertEqual(self.n_stories(), 0)

    def test_relevant_news_is_stored_once_per_story(self) -> None:
        touched = self.pipe.ingest([
            self.item("Nvidia unveils new data center GPU lineup"),
            self.item("Local bakery wins regional bread award"),
            self.item("SK하이닉스, HBM4 양산 개시", "연합뉴스"),
        ])
        self.assertEqual(len(touched), 2)
        self.assertEqual(self.n_items(), 2)

    def test_asset_hint_alone_makes_news_relevant(self) -> None:
        self.assertEqual(len(self.pipe.ingest([self.item("Chipmaker earnings preview", hints=["NVDA"])])), 1)
        self.assertEqual(len(self.pipe.ingest([self.item("Another unrelated preview", hints=["NOT_AN_ASSET"])])), 0)

    def test_non_news_kinds_bypass_the_relevance_filter(self) -> None:
        it = Item(source="quotes", kind=KIND_MARKET, title="Something with no entity at all", url="", uid="m-1",
                  published_at=self.clock.now - timedelta(minutes=5), tier=TIER_OFFICIAL)
        self.assertEqual(len(self.pipe.ingest([it])), 1)
        self.assertEqual(self.n_items(), 1)

    def test_old_news_dropped_but_old_filing_kept(self) -> None:
        self.assertEqual(float(self.cfg.get("ingest.max_age_days")), 3.0)
        old = self.clock.now - timedelta(days=3, minutes=1)
        fresh = self.clock.now - timedelta(days=2, hours=23)
        self.assertEqual(self.pipe.ingest([self.item("Nvidia aardvark", at=old)]), set())
        self.assertEqual(len(self.pipe.ingest([self.item("Nvidia blizzard", at=fresh)])), 1)
        filing = Item(source="sec_form4", kind=KIND_INSIDER, title="NVDA insider filing", url="", uid="f-old", published_at=old,
                      tier=TIER_OFFICIAL, assets_hint=["NVDA"], event_hint="insider_buy")
        self.assertEqual(len(self.pipe.ingest([filing])), 1)

    def test_future_timestamp_is_clamped_to_now(self) -> None:
        it = self.item("Nvidia aardvark", at=self.clock.now + timedelta(hours=5))
        (sid,) = self.pipe.ingest([it])
        self.assertEqual(self.store.get_story(sid)["published_at"], to_iso(self.clock.now))
        # 10분 이내의 시계 오차는 그대로 둔다
        it2 = self.item("AMD blizzard", at=self.clock.now + timedelta(minutes=9))
        (sid2,) = self.pipe.ingest([it2])
        self.assertEqual(self.store.get_story(sid2)["published_at"], to_iso(self.clock.now + timedelta(minutes=9)))

    def test_html_is_stripped_and_empty_titles_dropped(self) -> None:
        got = self.pipe.ingest([
            self.item("<b>Nvidia</b>   &amp;  AMD\n rally", summary="<p>" + "x" * 5000 + "</p>"),
            self.item("<i> </i>", hints=["NVDA"]),
        ])
        self.assertEqual(len(got), 1)
        row = self.store.db.execute("SELECT title, summary FROM items").fetchone()
        self.assertEqual(row["title"], "Nvidia & AMD rally")
        self.assertEqual(len(row["summary"]), 1200)
        self.assertNotIn("\n", row["title"])

    def test_reingesting_the_same_items_touches_nothing(self) -> None:
        items = [self.item("Nvidia aardvark"), self.item("AMD blizzard", "Bloomberg")]
        first = self.pipe.ingest(copy.deepcopy(items))
        again = self.pipe.ingest(copy.deepcopy(items))
        self.assertEqual(len(first), 2)
        self.assertEqual(again, set())
        self.assertEqual(self.n_items(), 2)
        self.assertEqual(self.n_stories(), 2)

    def test_tracking_parameters_do_not_defeat_dedup(self) -> None:
        a = self.item("Nvidia aardvark", url="https://example.com/a/1?utm_source=x")
        b = self.item("Nvidia aardvark", url="https://www.example.com/a/1/#frag")
        self.pipe.ingest([a])
        self.assertEqual(self.pipe.ingest([b]), set())
        self.assertEqual(self.n_items(), 1)

    def test_same_title_from_other_publishers_joins_the_story(self) -> None:
        (sid,) = self.pipe.ingest([self.item("Nvidia aardvark", "Reuters")])
        got = self.pipe.ingest([self.item("Nvidia aardvark", "Bloomberg"), self.item("Nvidia aardvark", "CNBC")])
        self.assertEqual(got, {sid})
        st = self.store.get_story(sid)
        self.assertEqual((st["n_items"], st["n_publishers"]), (3, 3))

    def test_different_companies_same_template_headline_stay_separate_stories(self) -> None:
        # 회귀: 주체(회사)가 다른 기사가 제목 틀이 같다는 이유로 한 스토리로 묶이던 결함(radar/analyze/cluster.py assign).
        # 'Nvidia raises ... guidance' 와 'Micron raises ... guidance' 가 같은 스토리가 되어, 알림은 첫 제목으로 한 번만 나가고
        # 매체 수(교차확인)가 부풀며 두 회사가 모두 '직접 언급'이 됐다(최근 스토리 18건으로 IDF 를 데워도 재현됐음).
        warm = [
            "Nvidia unveils new Rubin GPU platform at developer conference", "Micron breaks ground on Idaho memory fab",
            "AMD signs cloud deal with Oracle for AI accelerators", "TSMC October sales climb on AI demand",
            "Apple plans foldable iPhone launch next year", "Tesla recalls Cybertruck over lighting defect",
            "Microsoft expands Copilot to more Office apps", "Amazon to invest in Anthropic data centers",
            "Meta faces EU antitrust fine over marketplace", "Alphabet's Waymo expands robotaxi service to Miami",
            "Broadcom announces quarterly dividend increase", "ASML books record EUV orders from Asia",
            "Nvidia shares slip as investors rotate out of chip stocks", "Micron stock jumps after analyst upgrade",
            "Nvidia chief Huang visits Taiwan suppliers", "Micron launches new SSD for data centers",
            "Samsung Electronics wins Tesla chip order", "SK hynix begins mass production of HBM4",
        ]
        self.assertEqual(len(self.pipe.ingest([self.item(t, minutes_ago=120) for t in warm])), len(warm))
        a = self.pipe.ingest([self.item("Nvidia raises full-year revenue guidance on AI chip demand", "Reuters", 20)])
        b = self.pipe.ingest([self.item("Micron raises full-year revenue guidance on memory demand", "Bloomberg", 10)])
        c = self.pipe.ingest([self.item("AMD raises full-year revenue forecast on data center demand", "CNBC", 5)])
        self.assertEqual([len(a), len(b), len(c)], [1, 1, 1])
        self.assertEqual(len(a | b | c), 3)
        for sid in a | b | c:
            self.assertEqual(self.store.get_story(sid)["n_publishers"], 1)
        # 같은 회사의 같은 기사를 다른 매체가 받아 쓰면 여전히 한 스토리로 묶인다
        d = self.pipe.ingest([self.item("Micron raises full-year revenue guidance on memory demand", "WSJ", 3)])
        self.assertEqual(d, b)
        self.assertEqual(self.store.get_story(next(iter(b)))["n_publishers"], 2)


# =========================================================================== decide
class DecideTests(PipeCase):
    def test_tiers_by_score(self) -> None:
        sid, out = self.story("Nvidia aardvark", {"NVDA": 65.0, "TSM": 64.9, "AMD": 30.0, "MU": 29.9})
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.state(sid), {
            "NVDA": (TIER_INSTANT, "pending"), "TSM": (TIER_DIGEST, "queued"), "AMD": (TIER_DIGEST, "queued"),
        })

    def test_rows_are_keyed_per_story_and_asset(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70, "AMD": 40})
        rows = alert_rows(self.store, sid)
        self.assertEqual(sorted(r["dedup_key"] for r in rows), sorted("%d:%s" % (sid, a) for a in ("NVDA", "TSM", "AMD")))
        nv = alert_for(self.store, sid, "NVDA")
        self.assertEqual((nv["score"], nv["direction"], nv["expected_move_pct"]), (80.0, 1.0, 2.0))
        self.assertEqual(nv["title"], "Nvidia aardvark")
        self.assertEqual(nv["body"], "직접 언급")
        self.assertEqual(nv["created_at"], to_iso(self.clock.now))
        self.assertIsNone(nv["sent_at"])

    def test_low_confidence_needs_official_source_for_instant(self) -> None:
        low = make_impact("NVDA", 80, conf=0.49)
        sid, out = self.story("Nvidia aardvark", {"NVDA": low})
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        sid2, out2 = self.story("AMD blizzard", {"AMD": make_impact("AMD", 80, conf=0.5)})
        self.assertEqual(out2["instant"], [sid2])
        sid3, out3 = self.story("Micron cactus", {"MU": make_impact("MU", 80, conf=0.1)}, tier=TIER_OFFICIAL)
        self.assertEqual(out3["instant"], [sid3])

    def test_stale_story_is_digest_only(self) -> None:
        self.assertEqual(float(self.cfg.get("alerts.instant_max_age_hours")), 8.0)
        sid, out = self.story("Nvidia aardvark", {"NVDA": 90}, minutes_ago=8 * 60 + 1)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        sid2, out2 = self.story("AMD blizzard", {"AMD": 90}, minutes_ago=8 * 60 - 1)
        self.assertEqual(out2["instant"], [sid2])

    def test_denied_report_never_goes_instant_even_at_95(self) -> None:
        sid, out = self.story("Nvidia denies report of takeover talks", {"NVDA": make_impact("NVDA", 95, conf=0.95, reaction_z=3.5)},
                              tier=TIER_OFFICIAL, notifier=self.notifier)
        ctx = out["analyzed"][sid][0]
        self.assertTrue(ctx.denied)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        self.assertEqual(self.notifier.sent, [])

    def test_korean_denial_markers_block_instant(self) -> None:
        for i, t in enumerate(("삼성전자 \"인수 추진 사실무근\"", "SK하이닉스, 매각 보도 부인", "한미반도체 해명 공시")):
            sid, out = self.story(t, {"005930": 95}, publisher="연합뉴스%d" % i, hints=["005930"])
            self.assertTrue(out["analyzed"][sid][0].denied, t)
            self.assertEqual(out["instant"], [], t)

    def test_denial_joining_a_queued_story_blocks_later_promotion(self) -> None:
        url = "https://example.com/tesla-deal"
        sid, _ = self.story("Tesla zebra", {"TSLA": 50}, url=url)
        self.assertEqual(self.state(sid)["TSLA"], (TIER_DIGEST, "queued"))
        # 같은 URL 의 기사가 제목을 '부인'으로 바꿔 다시 들어온다 → 같은 스토리, denied
        self.forced["Tesla"] = [make_impact("TSLA", 95)]
        out = cycle(self.pipe, [self.item("Tesla denies zebra", "AP", url=url)], self.notifier)
        self.assertEqual(out["touched"], {sid})
        self.assertTrue(out["analyzed"][sid][0].denied)
        self.assertEqual(self.state(sid)["TSLA"], (TIER_DIGEST, "queued"))
        self.assertEqual(self.notifier.sent, [])
    def test_held_instant_alert_is_withdrawn_when_the_story_is_denied(self) -> None:
        # FIXED(2026-12-02): radar/pipeline.py decide() — 이미 즉시 등급(pending/held)인 행은 다시 평가하지 않는다. 조용한 시간에 보류된 보도가
        # 그 사이 당사자 부인으로 뒤집혀도(점수도 80 → 24) 아침에 '즉시 알림'으로 나간다. README: "부인된 보도는 즉시 알림 불가".
        url = "https://example.com/tesla-deal"
        self.quiet.return_value = True
        sid, _ = self.story("Tesla zebra", {"TSLA": 80}, url=url, notifier=self.notifier)
        self.assertEqual(self.state(sid)["TSLA"], (TIER_INSTANT, "held"))
        self.forced["Tesla zebra"] = [make_impact("TSLA", 24)]
        out = cycle(self.pipe, [self.item("Tesla denies zebra", "AP", url=url)], self.notifier)
        self.assertEqual(out["touched"], {sid})
        self.assertTrue(out["analyzed"][sid][0].denied)
        self.quiet.return_value = False
        self.clock.advance(hours=6)
        self.pipe.dispatch_instant(self.notifier)
        self.assertEqual(self.notifier.sent, [])

    def test_unconfirmed_rumor_needs_two_sigma_reaction(self) -> None:
        title = "Nvidia in talks to buy startup, sources say"
        sid, out = self.story(title, {"NVDA": make_impact("NVDA", 80, reaction_z=0.0)})
        self.assertTrue(out["analyzed"][sid][0].rumor)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        # 1.99σ 로는 부족
        _, out = self.story(title, {"NVDA": make_impact("NVDA", 80, reaction_z=1.99)}, publisher="Bloomberg")
        self.assertEqual(out["instant"], [])
        # 정확히 2σ 면 통과(승격), 음의 반응도 절댓값으로 본다
        _, out = self.story(title, {"NVDA": make_impact("NVDA", 80, reaction_z=-2.0)}, publisher="CNBC")
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "pending"))

    def test_rumor_wording_in_official_document_is_not_a_rumor(self) -> None:
        sid, out = self.story("Nvidia in talks to buy startup, sources say", {"NVDA": make_impact("NVDA", 80, reaction_z=0.0)},
                              tier=TIER_OFFICIAL, publisher="Nvidia Newsroom")
        self.assertFalse(out["analyzed"][sid][0].rumor)
        self.assertEqual(out["instant"], [sid])

    def test_min_tier_floor_only_from_15_points_and_high_relevance(self) -> None:
        self.assertEqual(self.cfg.event_types["insider_buy"].get("min_tier"), "digest")
        self.assertFalse(self.cfg.event_types["insider_sell"].get("min_tier"))
        cases = [
            # (제목, 이벤트, 점수, 관련도, 알림 행이 생기는가)
            ("Nvidia aardvark", "insider_buy", 15.0, 0.9, True),
            ("AMD blizzard", "insider_buy", 14.9, 1.0, False),
            ("Micron cactus", "insider_buy", 25.0, 0.89, False),
            ("Tesla dolphin", "insider_sell", 25.0, 1.0, False),     # 바닥 규칙이 없는 유형
            ("Apple eagle", "insider_plan", 20.0, 1.0, True),
            ("Meta falcon", "disclosure", 29.9, 0.95, True),
            ("Amazon glacier", "general", 29.9, 1.0, False),
        ]
        assets = {"Nvidia aardvark": "NVDA", "AMD blizzard": "AMD", "Micron cactus": "MU", "Tesla dolphin": "TSLA",
                  "Apple eagle": "AAPL", "Meta falcon": "META", "Amazon glacier": "AMZN"}
        for title, etype, score, rel, expect_row in cases:
            a = assets[title]
            sid, out = self.story(title, {a: make_impact(a, score, relevance=rel)}, event_hint=etype)
            self.assertEqual(out["analyzed"][sid][0].event_type, etype)
            row = alert_for(self.store, sid, a)
            if expect_row:
                self.assertIsNotNone(row, title)
                self.assertEqual((row["tier"], row["status"]), (TIER_DIGEST, "queued"), title)
            else:
                self.assertIsNone(row, title)
            self.assertEqual(out["instant"], [])

    def test_existing_row_keeps_max_score_and_updates_direction(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": make_impact("NVDA", 50, direction=1.0, move=3.0)})
        self.story("Nvidia aardvark", {"NVDA": make_impact("NVDA", 40, direction=-0.5, move=-1.0)}, publisher="Bloomberg")
        r = alert_for(self.store, sid, "NVDA")
        self.assertEqual((r["score"], r["direction"], r["expected_move_pct"]), (50.0, -0.5, -1.0))
        self.assertEqual(len(alert_rows(self.store, sid)), 1)

    def test_promotion_from_queued_to_instant(self) -> None:
        sid, out = self.story("Nvidia aardvark", {"NVDA": 50}, notifier=self.notifier)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.notifier.sent, [])
        _, out = self.story("Nvidia aardvark", {"NVDA": 72}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "sent"))
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(alert_for(self.store, sid, "NVDA")["score"], 72.0)

    def test_pending_instant_row_is_demoted_when_score_drops(self) -> None:
        # 아직 보내지 않은 즉시 알림이 더는 즉시 기준에 맞지 않으면 요약으로 내려간다(2026-12-02 변경).
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80})
        _, out = self.story("Nvidia aardvark", {"NVDA": 35}, publisher="Bloomberg")
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        self.assertEqual(alert_for(self.store, sid, "NVDA")["score"], 35.0)

    def test_sent_story_touched_again_is_not_resent(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80}, notifier=self.notifier)
        for pub in ("Bloomberg", "CNBC", "WSJ"):
            _, out = self.story("Nvidia aardvark", {"NVDA": 95}, publisher=pub, notifier=self.notifier)
            self.assertEqual(out["instant"], [])
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "sent"))

    def test_digested_row_is_promoted_only_when_score_rises_by_escalate_delta(self) -> None:
        # 이미 요약에 실린('digested') 스토리는 즉시 기준을 넘는 것만으로는 부족하고, 실렸던 점수보다 escalate_delta(15) 이상 올라야 승격된다.
        self.assertEqual(float(self.cfg.get("alerts.escalate_delta")), 15.0)
        a, _ = self.story("Nvidia aardvark", {"NVDA": 60}, notifier=self.notifier)
        b, _ = self.story("AMD blizzard", {"AMD": 51}, notifier=self.notifier)
        self.clock.advance(minutes=5)
        DG.send_digest(self.pipe, self.notifier)
        self.assertEqual(self.state(a)["NVDA"], (TIER_DIGEST, "digested"))
        self.assertEqual(self.state(b)["AMD"], (TIER_DIGEST, "digested"))
        _, out = self.story("Nvidia aardvark", {"NVDA": 74.9}, publisher="Bloomberg", notifier=self.notifier)     # 60+15 미만
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(a)["NVDA"], (TIER_DIGEST, "digested"))
        _, out = self.story("AMD blizzard", {"AMD": 66}, publisher="Bloomberg", notifier=self.notifier)           # 51+15, 즉시 기준 이상
        self.assertEqual(out["instant"], [b])
        self.assertEqual(self.state(b)["AMD"], (TIER_INSTANT, "sent"))
        self.assertEqual(self.notifier.titles, ["AMD blizzard"])

    def test_digested_row_below_instant_threshold_is_never_promoted(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 31}, notifier=self.notifier)
        self.clock.advance(minutes=5)
        DG.send_digest(self.pipe, self.notifier)
        _, out = self.story("Nvidia aardvark", {"NVDA": 64.9}, publisher="Bloomberg", notifier=self.notifier)     # +33.9 이지만 즉시 기준 미만
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "digested"))
        self.assertEqual(self.notifier.sent, [])
    def test_escalation_is_measured_from_the_digested_score_not_the_running_max(self) -> None:
        # FIXED(2026-12-02): radar/pipeline.py decide() — 승격 조건이 `im.score >= existing["score"] + escalate_delta` 인데, 같은 함수가
        # 건드릴 때마다 행 점수를 max(새 점수, 기존 점수)로 올려 둔다. 그래서 요약에 50점으로 실린 스토리가 64 → 78 → 92 처럼
        # 15점 미만씩 여러 번에 걸쳐 오르면(매체가 하나씩 붙는 흔한 경우) 기준이 계속 따라 올라가 끝내 즉시로 승격되지 않는다.
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 50}, notifier=self.notifier)
        self.clock.advance(minutes=5)
        DG.send_digest(self.pipe, self.notifier)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "digested"))
        self.story("Nvidia aardvark", {"NVDA": 64}, publisher="Bloomberg", notifier=self.notifier)      # 아직 즉시 기준 미만
        _, out = self.story("Nvidia aardvark", {"NVDA": 78}, publisher="CNBC", notifier=self.notifier)  # 요약 때보다 +28, 즉시 기준 이상
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])

    def test_seeded_rows_escalation(self) -> None:
        # 기준선으로만 저장된('seeded') 요약 등급 행은 점수가 escalate_delta 이상 오르고 즉시 기준을 넘으면 알림이 된다.
        lo, _ = self.story("Nvidia aardvark", {"NVDA": 45}, seeding=True)
        hi, _ = self.story("AMD blizzard", {"AMD": 85}, seeding=True)
        self.assertEqual(self.state(lo)["NVDA"], (TIER_DIGEST, "seeded"))
        self.assertEqual(self.state(hi)["AMD"], (TIER_DIGEST, "seeded"))
        _, out = self.story("Nvidia aardvark", {"NVDA": 59.9}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(out["instant"], [])
        _, out = self.story("Nvidia aardvark", {"NVDA": 75}, publisher="CNBC", notifier=self.notifier)
        self.assertEqual(out["instant"], [lo])
        self.assertEqual(self.state(lo)["NVDA"], (TIER_INSTANT, "sent"))
        # 기준선 때 점수가 높았던 행도 요약 등급으로 저장되므로, 그 점수에서 escalate_delta 이상 오르면 승격된다(2026-12-02 변경).
        _, out = self.story("AMD blizzard", {"AMD": 100}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(out["instant"], [hi])
        self.assertEqual(self.state(hi)["AMD"], (TIER_INSTANT, "sent"))
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark", "AMD blizzard"])

    def test_story_already_sent_is_not_sent_again_when_another_asset_crosses(self) -> None:
        # 회귀: '같은 스토리는 한 번만'을 행(자산) 단위로만 보던 결함(radar/pipeline.py decide). 같은 스토리의 다른 자산이
        # 나중에 즉시 기준을 넘으면(매체 추가·시장 반응 변화) 같은 스토리가 한 번 더 발송됐다.
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 55}, notifier=self.notifier)
        self.assertEqual(len(self.notifier.sent), 1)
        _, out = self.story("Nvidia aardvark", {"NVDA": 82, "TSM": 68}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(out["instant"], [])
        self.assertEqual([sa.story_id for sa in self.notifier.sent], [sid])
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_DIGEST, "queued")})
        self.assertEqual(alert_for(self.store, sid, "TSM")["score"], 68.0)

    def test_story_already_sent_is_not_sent_again_when_a_new_asset_appears(self) -> None:
        # 회귀: 위와 같은 결함의 다른 경로 — 이미 보낸 스토리에 새 자산 행이 즉시 등급으로 '새로' 생겨도 다시 발송됐다.
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80}, notifier=self.notifier)
        _, out = self.story("Nvidia aardvark", {"NVDA": 80, "000660": 70}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(out["instant"], [])
        self.assertEqual([sa.story_id for sa in self.notifier.sent], [sid])
        self.assertEqual(self.state(sid)["000660"], (TIER_DIGEST, "queued"))      # 새 자산은 요약으로만

    def test_unsent_story_can_still_gain_instant_rows(self) -> None:
        # 발송에 실패해 아직 나가지 않은 스토리는 '보낸 스토리'가 아니다 → 새 자산도 즉시 행이 되고, 재시도 때 한 통으로 나간다.
        dead = DigestNotifier(channels=())
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 55}, notifier=dead)
        self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70}, publisher="Bloomberg", notifier=self.notifier)
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_INSTANT, "sent")})
        self.assertEqual(len(self.notifier.sent), 1)


# =========================================================================== dispatch
class DispatchTests(PipeCase):
    def test_one_message_per_story_even_with_several_asset_rows(self) -> None:
        sid, out = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70, "AMD": 40, "MU": 12}, notifier=self.notifier)
        self.assertEqual(out["dispatch"], {"sent": 1, "held": 0, "downgraded": 0, "failed": 0})
        self.assertEqual(len(self.notifier.sent), 1)
        sa = self.notifier.sent[0]
        self.assertEqual((sa.story_id, sa.tier, sa.title), (sid, TIER_INSTANT, "Nvidia aardvark"))
        # 메시지 하나에 영향 자산이 모두 들어간다(표시 하한 20점 미만인 MU 는 빠진다)
        self.assertEqual([im.asset for im in sa.impacts], ["NVDA", "TSM", "AMD"])
        self.assertEqual(sa.top.asset, "NVDA")
        self.assertEqual(self.state(sid), {
            "NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_INSTANT, "sent"), "AMD": (TIER_DIGEST, "queued"),
        })
        for a in ("NVDA", "TSM"):
            r = alert_for(self.store, sid, a)
            self.assertEqual(r["channels"], "email")
            self.assertEqual(r["sent_at"], to_iso(self.clock.now))
        # 다시 돌려도 더 나가지 않는다
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 0)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_channels_are_recorded_joined(self) -> None:
        n = DigestNotifier(channels=("email", "telegram", "kakao"))
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80}, notifier=n)
        self.assertEqual(alert_for(self.store, sid, "NVDA")["channels"], "email,telegram,kakao")

    def test_reingest_of_same_items_creates_no_second_alert(self) -> None:
        items = [self.item("Nvidia aardvark", p) for p in ("Reuters", "Bloomberg")]
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 80), make_impact("AMD", 45)]
        cycle(self.pipe, copy.deepcopy(items), self.notifier)
        before = alert_rows(self.store)
        for _ in range(3):
            out = cycle(self.pipe, copy.deepcopy(items), self.notifier)
            self.assertEqual(out["touched"], set())
            self.assertEqual(out["dispatch"]["sent"], 0)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(alert_rows(self.store), before)

    def test_failed_send_leaves_rows_pending_and_is_retried(self) -> None:
        dead = DigestNotifier(channels=())
        sid, out = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70}, notifier=dead)
        self.assertEqual(out["dispatch"], {"sent": 0, "held": 0, "downgraded": 0, "failed": 1})
        self.assertEqual(len(dead.sent), 1)                      # 시도는 했다
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "pending"), "TSM": (TIER_INSTANT, "pending")})
        self.assertIsNone(alert_for(self.store, sid, "NVDA")["sent_at"])
        # 다음 실행(10분 뒤)에서 다시 시도해 성공
        self.clock.advance(minutes=10)
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual(res["sent"], 1)
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_INSTANT, "sent")})
        self.assertEqual([sa.story_id for sa in self.notifier.sent], [sid])

    def test_failed_story_does_not_block_other_stories(self) -> None:
        class Picky(DigestNotifier):
            def send_instant(self, sa: Any) -> List[str]:
                self.sent.append(sa)
                return [] if "aardvark" in sa.title else ["email"]

        n = Picky()
        a, _ = self.story("Nvidia aardvark", {"NVDA": 85})
        b, _ = self.story("AMD blizzard", {"AMD": 70})
        res = self.pipe.dispatch_instant(n)
        self.assertEqual((res["sent"], res["failed"]), (1, 1))
        self.assertEqual(self.state(a)["NVDA"], (TIER_INSTANT, "pending"))
        self.assertEqual(self.state(b)["AMD"], (TIER_INSTANT, "sent"))

    def test_exception_in_one_story_does_not_block_the_rest(self) -> None:
        class Boom(DigestNotifier):
            def send_instant(self, sa: Any) -> List[str]:
                if "aardvark" in sa.title:
                    raise RuntimeError("renderer exploded")
                return super().send_instant(sa)

        n = Boom()
        a, _ = self.story("Nvidia aardvark", {"NVDA": 85})
        b, _ = self.story("AMD blizzard", {"AMD": 70})
        with self.assertLogs("radar", level="ERROR") as logs:
            res = self.pipe.dispatch_instant(n)
        self.assertEqual((res["sent"], res["failed"]), (1, 1))
        self.assertIn("renderer exploded", "\n".join(logs.output))
        self.assertEqual(self.state(a)["NVDA"], (TIER_INSTANT, "pending"))
        self.assertEqual(self.state(b)["AMD"], (TIER_INSTANT, "sent"))
        # 다음 실행에서 정상 notifier 로 재시도
        self.clock.advance(minutes=10)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 1)
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])

    def test_highest_score_story_is_sent_first(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 70})
        self.story("AMD blizzard", {"AMD": 88})
        self.story("Micron cactus", {"MU": 79})
        self.pipe.dispatch_instant(self.notifier)
        self.assertEqual(self.notifier.titles, ["AMD blizzard", "Micron cactus", "Nvidia aardvark"])

    def test_dry_run_previews_without_sending_or_marking(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80})
        res = self.pipe.dispatch_instant(None, dry_run=True)
        self.assertEqual([sa.title for sa in res["preview"]], ["Nvidia aardvark"])
        self.assertEqual(res["sent"], 0)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "pending"))

    # ---- 조용한 시간 ----
    def test_quiet_hours_hold_then_release(self) -> None:
        self.quiet.return_value = True
        sid, out = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70}, notifier=self.notifier)
        self.assertEqual(out["dispatch"], {"sent": 0, "held": 1, "downgraded": 0, "failed": 0})
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "held"), "TSM": (TIER_INSTANT, "held")})
        self.assertEqual(self.notifier.sent, [])
        # 조용한 시간 동안은 계속 보류
        self.clock.advance(hours=3)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["held"], 1)
        self.assertEqual(self.notifier.sent, [])
        # 조용한 시간이 끝나면 한 번 나간다
        self.quiet.return_value = False
        self.clock.advance(hours=4)
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual((res["sent"], res["held"]), (1, 0))
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_INSTANT, "sent")})
        self.assertEqual(len(self.notifier.sent), 1)

    def test_quiet_override_score_passes_during_quiet_hours(self) -> None:
        self.assertEqual(float(self.cfg.get("alerts.quiet_override_score")), 90.0)
        self.quiet.return_value = True
        hi, _ = self.story("Nvidia aardvark", {"NVDA": 90.0})
        lo, _ = self.story("AMD blizzard", {"AMD": 89.9})
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual((res["sent"], res["held"]), (1, 1))
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])
        self.assertEqual(self.state(hi)["NVDA"], (TIER_INSTANT, "sent"))
        self.assertEqual(self.state(lo)["AMD"], (TIER_INSTANT, "held"))

    def test_quiet_override_uses_the_story_top_row(self) -> None:
        self.quiet.return_value = True
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 93, "TSM": 66}, notifier=self.notifier)
        self.assertEqual(self.state(sid), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_INSTANT, "sent")})

    def test_real_quiet_hours_window_from_settings(self) -> None:
        # monkeypatch 없이 실제 timeutil.in_quiet_hours + settings(23:30~07:00, America/New_York)로 한 번 더 확인
        self.quiet.side_effect = _REAL_IN_QUIET_HOURS
        self.clock.now = et(2026, 11, 18, 4, 0)
        sid, out = self.story("Nvidia aardvark", {"NVDA": 80}, notifier=self.notifier)
        self.assertEqual(out["dispatch"]["held"], 1)
        self.clock.now = et(2026, 11, 18, 6, 59)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["held"], 1)
        self.clock.now = et(2026, 11, 18, 7, 0)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 1)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "sent"))

    def test_in_quiet_hours_boundaries(self) -> None:
        f = _REAL_IN_QUIET_HOURS
        self.assertFalse(f(self.cfg, et(2026, 11, 18, 23, 29)))
        self.assertTrue(f(self.cfg, et(2026, 11, 18, 23, 30)))
        self.assertTrue(f(self.cfg, et(2026, 11, 19, 0, 0)))
        self.assertTrue(f(self.cfg, et(2026, 11, 19, 6, 59)))
        self.assertFalse(f(self.cfg, et(2026, 11, 19, 7, 0)))
        self.assertFalse(f(self.cfg, et(2026, 11, 19, 12, 0)))
        self.set("alerts.quiet_hours.enabled", False)
        self.assertFalse(f(self.cfg, et(2026, 11, 19, 3, 0)))
        self.set("alerts.quiet_hours", {"enabled": True, "start": "01:00", "end": "05:00"})      # 자정을 넘지 않는 창
        self.assertFalse(f(self.cfg, et(2026, 11, 19, 0, 59)))
        self.assertTrue(f(self.cfg, et(2026, 11, 19, 1, 0)))
        self.assertFalse(f(self.cfg, et(2026, 11, 19, 5, 0)))

    # ---- 오래 보류된 알림 ----
    def test_instant_older_than_hold_max_hours_is_downgraded(self) -> None:
        self.assertEqual(float(self.cfg.get("alerts.hold_max_hours")), 14.0)
        self.quiet.return_value = True
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 70}, notifier=self.notifier)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "held"))
        self.quiet.return_value = False
        self.clock.advance(hours=14, minutes=1)
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual(res, {"sent": 0, "held": 0, "downgraded": 1, "failed": 0})
        self.assertEqual(self.state(sid), {"NVDA": (TIER_DIGEST, "queued"), "TSM": (TIER_DIGEST, "queued")})
        self.assertEqual(self.notifier.sent, [])
        # 내려간 행은 다음 요약에 실린다
        self.clock.advance(minutes=1)
        DG.send_digest(self.pipe, self.notifier, hours=24)
        self.assertEqual([sa.story_id for sa in self.notifier.digests[0]["alerts"]], [sid])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "digested"))

    def test_instant_exactly_at_hold_max_is_still_sent(self) -> None:
        dead = DigestNotifier(channels=())
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80}, notifier=dead)
        self.clock.advance(hours=14)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 1)

    def test_override_score_does_not_rescue_a_stale_alert(self) -> None:
        dead = DigestNotifier(channels=())
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 99}, notifier=dead)
        self.clock.advance(hours=15)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["downgraded"], 1)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))

    # ---- 쿨다운 ----
    def test_cooldown_downgrades_second_story_same_asset_and_event(self) -> None:
        self.assertEqual(float(self.cfg.get("alerts.cooldown_hours")), 1.5)
        self.assertEqual(float(self.cfg.get("alerts.escalate_delta")), 15.0)
        a, _ = self.story("Nvidia aardvark", {"NVDA": 70}, notifier=self.notifier, event_hint="earnings")
        self.clock.advance(minutes=89)
        b, out = self.story("Nvidia blizzard", {"NVDA": 84.9, "TSM": 66}, notifier=self.notifier, event_hint="earnings")
        self.assertEqual(out["instant"], [b])
        self.assertEqual(out["dispatch"], {"sent": 0, "held": 0, "downgraded": 1, "failed": 0})
        self.assertEqual(self.state(b), {"NVDA": (TIER_DIGEST, "queued"), "TSM": (TIER_DIGEST, "queued")})
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])

    def test_cooldown_escalation_passes_when_score_rises_by_delta(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 70}, notifier=self.notifier, event_hint="earnings")
        self.clock.advance(minutes=30)
        b, out = self.story("Nvidia blizzard", {"NVDA": 85.0}, notifier=self.notifier, event_hint="earnings")
        self.assertEqual(out["dispatch"]["sent"], 1)
        self.assertEqual(self.state(b)["NVDA"], (TIER_INSTANT, "sent"))

    def test_cooldown_expires(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 70}, notifier=self.notifier, event_hint="earnings")
        self.clock.advance(minutes=91)
        b, out = self.story("Nvidia blizzard", {"NVDA": 66}, notifier=self.notifier, event_hint="earnings")
        self.assertEqual(out["dispatch"]["sent"], 1)

    def test_cooldown_is_per_asset_and_event_type(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 70}, notifier=self.notifier, event_hint="earnings")
        self.clock.advance(minutes=10)
        _, o1 = self.story("Nvidia blizzard", {"NVDA": 66}, notifier=self.notifier, event_hint="guidance")     # 다른 유형
        _, o2 = self.story("AMD cactus", {"AMD": 66}, notifier=self.notifier, event_hint="earnings")            # 다른 자산
        self.assertEqual((o1["dispatch"]["sent"], o2["dispatch"]["sent"]), (1, 1))
        self.assertEqual(len(self.notifier.sent), 3)

    def test_retry_after_failed_send_is_not_caught_by_cooldown(self) -> None:
        # 발송에 실패한 스토리는 '보낸 적 없음'이므로, 재시도가 자기 자신의 쿨다운에 걸리지 않는다.
        dead = DigestNotifier(channels=())
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 70}, notifier=dead, event_hint="earnings")
        self.clock.advance(minutes=10)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 1)

    # ---- 하루 상한 ----
    def test_daily_cap_downgrades_the_rest(self) -> None:
        self.set("alerts.instant_daily_cap", 2)
        a, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 78})     # 행 2개짜리 스토리도 1건으로 센다
        b, _ = self.story("AMD blizzard", {"AMD": 75})
        c, _ = self.story("Micron cactus", {"MU": 70})
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual(res, {"sent": 2, "held": 0, "downgraded": 1, "failed": 0})
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark", "AMD blizzard"])
        self.assertEqual(self.state(c)["MU"], (TIER_DIGEST, "queued"))
        # 상한을 넘겨도 90점 이상은 통과
        d, o = self.story("Tesla dolphin", {"TSLA": 91}, notifier=self.notifier)
        self.assertEqual(o["dispatch"]["sent"], 1)
        e, o = self.story("Apple eagle", {"AAPL": 89}, notifier=self.notifier)
        self.assertEqual(o["dispatch"], {"sent": 0, "held": 0, "downgraded": 1, "failed": 0})
        # 24시간이 지나면 다시 보낼 수 있다
        self.clock.advance(hours=24, minutes=2)
        f, o = self.story("Meta falcon", {"META": 70}, notifier=self.notifier)
        self.assertEqual(o["dispatch"]["sent"], 1)

    def test_default_daily_cap_is_eight(self) -> None:
        self.assertEqual(int(self.cfg.get("alerts.instant_daily_cap")), 8)
        assets = ["NVDA", "AMD", "MU", "TSM", "AVGO", "ASML", "MSFT", "GOOGL", "AMZN", "META"]
        words = ["aardvark", "blizzard", "cactus", "dolphin", "eagle", "falcon", "glacier", "harbor", "igloo", "jungle"]
        for i, (a, w) in enumerate(zip(assets, words)):
            self.story("Wibble " + w, {a: 70 + i})
        res = self.pipe.dispatch_instant(self.notifier)
        self.assertEqual((res["sent"], res["downgraded"]), (8, 2))
        self.assertEqual(len(self.notifier.sent), 8)
        # 점수 낮은 두 건이 요약으로 내려간다
        self.assertEqual(sorted(sa.top.score for sa in self.notifier.sent), [72.0 + i for i in range(8)])

    # ---- 발송 단위 조립 ----
    def test_story_alert_contents(self) -> None:
        url = "https://example.com/nvda"
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 80), make_impact("AMD", 19.9), make_impact("TSM", 20.0)]
        items = [
            self.item("Nvidia aardvark", "Reuters", url=url, summary="요약 본문", event_hint="earnings"),
            self.item("Nvidia aardvark", "Bloomberg"), self.item("Nvidia aardvark", "bloomberg"), self.item("Nvidia aardvark", "CNBC"),
        ]
        out = cycle(self.pipe, items)
        (sid,) = out["touched"]
        sa = self.pipe.story_alert(sid, TIER_INSTANT)
        self.assertEqual([im.asset for im in sa.impacts], ["NVDA", "TSM"])
        self.assertEqual((sa.event_type, sa.event_label), ("earnings", "실적 발표"))
        self.assertEqual(sa.n_publishers, 3)
        self.assertEqual([p.lower() for p, _ in sa.sources], ["reuters", "bloomberg", "cnbc"])
        self.assertEqual((sa.url, sa.summary), (url, "요약 본문"))
        self.assertEqual(sa.published_at, self.clock.now - timedelta(minutes=10))
        self.assertFalse(sa.rumor or sa.denied)
        # 표시 하한을 넘는 자산이 없으면 최고점 하나는 보여 준다
        self.assertEqual([im.asset for im in self.pipe.story_alert(sid, TIER_DIGEST, min_score=99).impacts], ["NVDA"])
        self.assertIsNone(self.pipe.story_alert(987654, TIER_INSTANT))

    def test_story_alert_carries_event_note_and_flags(self) -> None:
        it = Item(source="sec_form4", kind=KIND_INSIDER, title="NVDA insider buy sources say", url="https://www.sec.gov/x", uid="f4-1",
                  published_at=self.clock.now - timedelta(minutes=5), tier=TIER_MAJOR, publisher="SEC", assets_hint=["NVDA"],
                  event_hint="insider_buy", polarity_hint=1.0)
        self.forced["NVDA insider buy"] = [make_impact("NVDA", 40)]
        (sid,) = cycle(self.pipe, [it])["touched"]
        sa = self.pipe.story_alert(sid, TIER_DIGEST)
        self.assertIn("매매 신호가 아니라", sa.note)
        self.assertTrue(sa.rumor)
        self.assertEqual(sa.kind, KIND_INSIDER)


# =========================================================================== 실제 점수로 끝에서 끝까지
class RealScorerEndToEndTests(PipeCase):
    """Scorer 를 바꿔 끼우지 않고(self.forced 비움) 실제 config 의 계수로 흐름을 확인한다."""

    GUIDE = "Micron raises full-year revenue guidance on memory demand"

    def test_single_wire_report_is_digest_then_promoted_when_more_publishers_join(self) -> None:
        out = cycle(self.pipe, [self.item(self.GUIDE, "Reuters")], self.notifier)
        (sid,) = out["touched"]
        ctx, impacts = out["analyzed"][sid]
        self.assertEqual(ctx.event_type, "guidance")
        mu = [im for im in impacts if im.asset == "MU"][0]
        self.assertTrue(30 <= mu.score < 65, mu.score)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.state(sid)["MU"], (TIER_DIGEST, "queued"))
        self.assertEqual(self.notifier.sent, [])
        # 10분 뒤 매체 3곳이 더 보도 → 교차확인 배수가 올라 즉시 기준(65)을 넘는다
        self.clock.advance(minutes=10)
        out = cycle(self.pipe, [self.item(self.GUIDE, p, 1) for p in ("Bloomberg", "CNBC", "WSJ")], self.notifier)
        self.assertEqual(out["touched"], {sid})
        ctx, impacts = out["analyzed"][sid]
        self.assertEqual(ctx.n_publishers, 4)
        mu2 = [im for im in impacts if im.asset == "MU"][0]
        self.assertGreaterEqual(mu2.score, 65.0)
        self.assertGreater(mu2.components["corroboration"], mu.components["corroboration"])
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.state(sid)["MU"], (TIER_INSTANT, "sent"))
        self.assertEqual(len(self.notifier.sent), 1)
        sa = self.notifier.sent[0]
        self.assertEqual(sa.top.asset, "MU")
        self.assertGreater(sa.top.direction, 0)
        # 동종(메모리) 종목도 같은 메시지 안에 들어 있다 — 메시지는 하나
        self.assertIn("000660", [im.asset for im in sa.impacts])
        # 같은 기사들을 다시 수집해도 추가 발송 없음
        out = cycle(self.pipe, [self.item(self.GUIDE, p, 1) for p in ("Reuters", "Bloomberg", "CNBC", "WSJ")], self.notifier)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_rumor_goes_instant_only_with_market_reaction(self) -> None:
        title = "US weighs new export controls on Nvidia AI chips to China, sources say"
        pubs = ("Reuters", "Bloomberg", "CNBC", "WSJ", "AP", "FT")
        out = cycle(self.pipe, [self.item(title, p) for p in pubs[:5]], self.notifier)
        (sid,) = out["touched"]
        ctx, impacts = out["analyzed"][sid]
        self.assertTrue(ctx.rumor)
        self.assertEqual(ctx.event_type, "export_control")
        self.assertLess(impacts[0].direction, 0)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.notifier.sent, [])
        # 시세 반응(엔비디아 -2.4σ)이 확인된 뒤 한 매체가 더 보도 → 즉시
        out = cycle(self.pipe, [self.item(title, pubs[5])], self.notifier, reactions={"NVDA": -2.4})
        nv = [im for im in out["analyzed"][sid][1] if im.asset == "NVDA"][0]
        self.assertEqual(nv.components["reaction_z"], -2.4)
        self.assertGreaterEqual(nv.score, 65.0)
        self.assertEqual(out["instant"], [sid])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_INSTANT, "sent"))
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertTrue(self.notifier.sent[0].rumor)

    def test_denied_rumor_stays_below_instant_with_real_scores(self) -> None:
        title = "AMD denies report it is in takeover talks with rival"
        out = cycle(self.pipe, [self.item(title, p) for p in ("Reuters", "Bloomberg", "CNBC", "WSJ", "AP")], self.notifier,
                    reactions={"AMD": 3.2})
        (sid,) = out["touched"]
        ctx, impacts = out["analyzed"][sid]
        self.assertTrue(ctx.denied)
        self.assertEqual(impacts[0].components["corroboration"], 0.4)
        self.assertEqual(out["instant"], [])
        self.assertEqual(self.notifier.sent, [])
        self.assertTrue(all(t == TIER_DIGEST for t, _ in self.state(sid).values()))

    def test_insider_floor_with_real_scores(self) -> None:
        def form4(asset: str, etype: str, mag: float, uid: str) -> Item:
            return Item(source="sec_form4", kind=KIND_INSIDER, title="%s insider transaction %s" % (asset, uid), url="https://www.sec.gov/" + uid,
                        published_at=self.clock.now - timedelta(minutes=20), tier=TIER_OFFICIAL, publisher="SEC", assets_hint=[asset],
                        event_hint=etype, polarity_hint=1.0 if etype == "insider_buy" else -1.0, magnitude_hint=mag, uid=uid)

        out = cycle(self.pipe, [form4("NVDA", "insider_buy", 0.20, "a"), form4("MU", "insider_buy", 0.12, "b"),
                                form4("AMD", "insider_sell", 0.20, "c"), form4("TSM", "insider_buy", 0.77, "d")], self.notifier)
        by_asset = {ims[0].asset: (sid, ims[0]) for sid, (_, ims) in out["analyzed"].items()}
        self.assertAlmostEqual(by_asset["NVDA"][1].score, 20.0, places=1)
        self.assertAlmostEqual(by_asset["MU"][1].score, 12.0, places=1)
        self.assertAlmostEqual(by_asset["AMD"][1].score, 20.0, places=1)
        # 20점 매수: 요약 기준(30) 미만이지만 '기록' 바닥 규칙으로 요약에 실린다
        self.assertEqual(self.state(by_asset["NVDA"][0]), {"NVDA": (TIER_DIGEST, "queued")})
        # 12점 매수: 15점 미만이라 바닥 규칙도 적용되지 않는다
        self.assertEqual(self.state(by_asset["MU"][0]), {})
        # 20점 매도: 바닥 규칙이 없는 유형
        self.assertEqual(self.state(by_asset["AMD"][0]), {})
        # 77점 매수(공식 출처): 즉시
        self.assertEqual(self.state(by_asset["TSM"][0])["TSM"], (TIER_INSTANT, "sent"))
        self.assertEqual(len(self.notifier.sent), 1)

    def test_same_story_is_not_mailed_twice_with_real_scores(self) -> None:
        # 회귀: 실제 점수로 재현했던 중복 발송. SK하이닉스 가이던스 상향(4개 매체)으로 즉시 발송된 뒤, 매체 한 곳이 더 붙고
        # 마이크론 시세 반응(+1.5σ)이 잡히면 마이크론 행이 승격되어 같은 스토리가 다시 발송됐다.
        title = "SK하이닉스, 연간 매출 가이던스 상향…HBM 수요 급증"
        out = cycle(self.pipe, [self.item(title, p) for p in ("연합뉴스", "한국경제", "매일경제", "이데일리")], self.notifier)
        (sid,) = out["touched"]
        self.assertEqual(self.state(sid)["000660"], (TIER_INSTANT, "sent"))
        self.assertEqual(self.state(sid)["MU"], (TIER_DIGEST, "queued"))
        self.assertEqual(len(self.notifier.sent), 1)
        self.clock.advance(minutes=10)
        out = cycle(self.pipe, [self.item(title, "서울경제", 1)], self.notifier, reactions={"MU": 1.5})
        mu = [im for im in out["analyzed"][sid][1] if im.asset == "MU"][0]
        self.assertGreaterEqual(mu.score, 65.0)                       # 마이크론도 이제 즉시 기준을 넘지만
        self.assertEqual(len(self.notifier.sent), 1)                  # 같은 스토리는 다시 보내지 않는다
        self.assertEqual(self.state(sid)["MU"], (TIER_DIGEST, "queued"))


# =========================================================================== run (수집 포함 전체 실행)
class _FakeCollector(Collector):
    def __init__(self, name: str, items: Optional[Iterable[Item]] = None, exc: Optional[Exception] = None, interval: int = 10):
        self.name = name
        self.interval_min = interval
        self.items = list(items or [])
        self.exc = exc
        self.calls = 0

    def collect(self, ctx: Any) -> List[Item]:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return copy.deepcopy(self.items)


class RunTests(PipeCase):
    def run_with(self, items: Sequence[Item], notifier: Any = None, **kw: Any) -> Dict[str, Any]:
        with mock.patch.object(self.pipe, "collect", return_value=(copy.deepcopy(list(items)), {"fake": len(items)})):
            return self.pipe.run(notifier=notifier, **kw)

    def test_first_run_seeds_without_sending(self) -> None:
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85), make_impact("TSM", 70)]
        self.forced["AMD blizzard"] = [make_impact("AMD", 40)]
        items = [self.item("Nvidia aardvark"), self.item("AMD blizzard"), self.item("Local bakery wins award")]
        self.assertIsNone(self.store.kv_get("seeded"))
        s = self.run_with(items, self.notifier)
        self.assertTrue(s["seeding"])
        self.assertEqual((s["collected"], s["stories_touched"], s["instant_candidates"]), (3, 2, 0))
        self.assertEqual(s["dispatch"], {"sent": 0, "held": 0, "downgraded": 0, "failed": 0})
        self.assertEqual(self.notifier.sent, [])
        rows = alert_rows(self.store)
        self.assertEqual(sorted((r["asset"], r["tier"], r["status"]) for r in rows), [
            ("AMD", TIER_DIGEST, "seeded"), ("NVDA", TIER_DIGEST, "seeded"), ("TSM", TIER_DIGEST, "seeded"),
        ])
        self.assertEqual(self.store.kv_get("seeded"), to_iso(self.clock.now))

        # 두 번째 실행: 같은 기사 → 아무 일도 없다
        self.clock.advance(minutes=10)
        s2 = self.run_with(items, self.notifier)
        self.assertFalse(s2["seeding"])
        self.assertEqual(s2["stories_touched"], 0)
        self.assertEqual(self.notifier.sent, [])

        # 기준선으로 저장된 스토리는 매체가 더 붙어도 알림이 나가지 않는다
        s3 = self.run_with([self.item("Nvidia aardvark", "Bloomberg"), self.item("AMD blizzard", "Bloomberg")], self.notifier)
        self.assertEqual(s3["stories_touched"], 2)
        self.assertEqual(self.notifier.sent, [])
        self.assertEqual(sorted(set(r["status"] for r in alert_rows(self.store))), ["seeded"])

        # 새 스토리는 정상적으로 나간다
        self.forced["Micron cactus"] = [make_impact("MU", 85)]
        s4 = self.run_with([self.item("Micron cactus")], self.notifier)
        self.assertEqual(s4["dispatch"]["sent"], 1)
        self.assertEqual(self.notifier.titles, ["Micron cactus"])

    def test_seeding_run_ignores_quiet_hours_and_never_holds(self) -> None:
        self.quiet.return_value = True
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 99)]
        s = self.run_with([self.item("Nvidia aardvark")], self.notifier)
        self.assertEqual(s["dispatch"]["held"], 0)
        self.assertEqual([r["status"] for r in alert_rows(self.store)], ["seeded"])

    def test_only_run_does_not_establish_the_global_baseline(self) -> None:
        # 회귀: 첫 실행이 `--only quotes` 같은 부분 실행이면 그것만으로 '기준선 완료'가 찍혀, 다음 전체 실행에서 이미 있던
        # 기사들이 새 알림으로 쏟아질 수 있었다. 이제 부분 실행은 전역 기준선으로 치지 않는다.
        s = self.run_with([], self.notifier, only={"quotes"})
        self.assertFalse(s["seeding"])
        self.assertIsNone(self.store.kv_get("seeded"))
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        s2 = self.run_with([self.item("Nvidia aardvark", minutes_ago=300)], self.notifier)       # 첫 전체 실행 = 기준선
        self.assertTrue(s2["seeding"])
        self.assertEqual(self.notifier.sent, [])
        self.assertEqual([r["status"] for r in alert_rows(self.store)], ["seeded"])
        self.assertIsNotNone(self.store.kv_get("seeded"))

    # ---- 수집기별 기준선(실제 collect + 가짜 수집기) ----
    def collectors(self, *cs: Any) -> Any:
        return mock.patch.object(PL, "load_collectors", return_value=list(cs))

    def test_first_batch_of_a_new_collector_is_baseline_only(self) -> None:
        self.store.kv_set("seeded", "x")                      # 전역 기준선은 이미 있다(운영 중 새 수집기가 추가된 상황)
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        self.forced["AMD blizzard"] = [make_impact("AMD", 85)]
        c = _FakeCollector("fake_new", [self.item("Nvidia aardvark")])
        with self.collectors(c):
            s = self.pipe.run(notifier=self.notifier)
            self.assertFalse(s["seeding"])
            self.assertEqual((s["collected"], s["baseline_only_stories"], s["instant_candidates"]), (1, 1, 0))
            self.assertEqual(self.notifier.sent, [])
            self.assertEqual([(r["asset"], r["tier"], r["status"]) for r in alert_rows(self.store)], [("NVDA", TIER_DIGEST, "seeded")])
            # 두 번째 수집분부터는 정상 알림
            c.items = [self.item("Nvidia aardvark"), self.item("AMD blizzard")]
            s = self.pipe.run(notifier=self.notifier, force=True)
            self.assertEqual((s["baseline_only_stories"], s["instant_candidates"]), (0, 1))
            self.assertEqual(self.notifier.titles, ["AMD blizzard"])

    def test_collector_that_failed_on_the_first_run_is_baselined_when_it_first_succeeds(self) -> None:
        # 회귀: 첫 실행에서 수집기가 실패해 아무것도 못 모았는데도 '기준선 완료'가 찍혀, 다음 실행에서 이미 있던 기사들이
        # 새 알림으로 나갈 수 있었다. 이제 수집기별로 '첫 성공 수집분'은 기준선으로만 저장한다.
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        c = _FakeCollector("fake_flaky", exc=RuntimeError("down"))
        with self.collectors(c):
            with self.assertLogs("radar", level="ERROR"):
                s1 = self.pipe.run(notifier=self.notifier)
            self.assertTrue(s1["seeding"])
            self.assertEqual(s1["collected"], 0)
            self.assertIsNotNone(self.store.kv_get("seeded"))
            c.exc, c.items = None, [self.item("Nvidia aardvark", minutes_ago=300)]
            s2 = self.pipe.run(notifier=self.notifier, force=True)
            self.assertFalse(s2["seeding"])
            self.assertEqual(s2["baseline_only_stories"], 1)
            self.assertEqual(self.notifier.sent, [])
            self.assertEqual([r["status"] for r in alert_rows(self.store)], ["seeded"])

    def test_story_also_seen_by_an_established_collector_is_alerted_normally(self) -> None:
        self.store.kv_set("seeded", "x")
        self.store.kv_set("last_ok:fake_old", "2026-11-18T14:00:00Z")          # 이미 돌던 수집기
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        self.forced["AMD blizzard"] = [make_impact("AMD", 85)]
        old = _FakeCollector("fake_old", [self.item("Nvidia aardvark", "Reuters")])
        new = _FakeCollector("fake_new", [self.item("Nvidia aardvark", "Bloomberg"), self.item("AMD blizzard", "Bloomberg")])
        with self.collectors(new, old):
            s = self.pipe.run(notifier=self.notifier)
        self.assertEqual(s["baseline_only_stories"], 1)                       # AMD 스토리만 새 수집기 단독
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])
        by_asset = {r["asset"]: r["status"] for r in alert_rows(self.store)}
        self.assertEqual(by_asset, {"NVDA": "sent", "AMD": "seeded"})

    def test_stories_left_unscored_by_an_interrupted_run_are_recovered(self) -> None:
        self.store.kv_set("seeded", "x")
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        self.pipe.ingest([self.item("Nvidia aardvark")])                      # 수집·적재 직후 실행이 중단된 상황(분석 전)
        self.assertEqual(alert_rows(self.store), [])
        s = self.run_with([], self.notifier)
        self.assertEqual((s["stories_touched"], s["recovered_unscored"]), (0, 1))
        self.assertEqual(self.notifier.titles, ["Nvidia aardvark"])
        s2 = self.run_with([], self.notifier)                                  # 한 번 채점되면 다시 잡히지 않는다
        self.assertEqual(s2["recovered_unscored"], 0)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_alert_rows_record_reference_prices_when_quotes_are_fresh(self) -> None:
        now = self.clock.now
        self.store.kv_set("quotes", {
            "NVDA": {"price": 140.5, "change_pct": 0.1, "ts": to_iso(now - timedelta(minutes=30))},
            "SMH": {"price": 301.0, "change_pct": 0.1, "ts": to_iso(now - timedelta(minutes=2))},
            "AMD": {"price": 120.0, "change_pct": 0.1, "ts": to_iso(now - timedelta(minutes=31))},      # 30분 넘은 시세는 쓰지 않는다
            "MSFT": {"price": 410.0, "change_pct": 0.1, "ts": to_iso(now - timedelta(minutes=1))},      # 벤치마크(QQQ) 시세 없음
        })
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 80, "AMD": 50, "MSFT": 45, "memory": 40})
        ref = {r["asset"]: (r["ref_price"], r["ref_bench"]) for r in alert_rows(self.store, sid)}
        self.assertEqual(ref, {"NVDA": (140.5, 301.0), "AMD": (None, None), "MSFT": (410.0, None), "memory": (None, None)})
        # 이미 있는 행의 기준가는 나중에 다시 쓰지 않는다
        self.store.kv_set("quotes", {"NVDA": {"price": 150.0, "change_pct": 5.0, "ts": to_iso(now)}})
        self.story("Nvidia aardvark", {"NVDA": 82}, publisher="Bloomberg")
        self.assertEqual(alert_for(self.store, sid, "NVDA")["ref_price"], 140.5)

    def test_run_without_notifier_leaves_pending_for_the_next_run(self) -> None:
        self.store.kv_set("seeded", "x")
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        s = self.run_with([self.item("Nvidia aardvark")], None)
        self.assertNotIn("dispatch", s)
        self.assertEqual(s["instant_candidates"], 1)
        self.assertEqual([r["status"] for r in alert_rows(self.store)], ["pending"])
        s2 = self.run_with([], self.notifier)
        self.assertEqual(s2["dispatch"]["sent"], 1)
        self.assertEqual([r["status"] for r in alert_rows(self.store)], ["sent"])

    def test_dry_run_previews_titles_only(self) -> None:
        self.store.kv_set("seeded", "x")
        self.forced["Nvidia aardvark"] = [make_impact("NVDA", 85)]
        s = self.run_with([self.item("Nvidia aardvark")], None, dry_run=True)
        self.assertEqual(s["dispatch"]["preview"], ["Nvidia aardvark"])
        self.assertEqual(s["dispatch"]["sent"], 0)
        self.assertEqual([r["status"] for r in alert_rows(self.store)], ["pending"])

    def test_run_is_recorded(self) -> None:
        self.run_with([], None)
        r = self.store.db.execute("SELECT * FROM runs").fetchall()
        self.assertEqual(len(r), 1)
        self.assertIsNotNone(r[0]["finished_at"])
        self.assertEqual(json.loads(r[0]["summary"])["collected"], 0)

    def test_run_uses_quotes_for_market_reaction(self) -> None:
        # kv 'quotes' → current_reactions → 분석에 반영(실제 Scorer): 같은 기사라도 시세 반응이 있으면 점수가 오른다
        self.store.kv_set("seeded", "x")
        self.store.kv_set("quotes", {
            "MU": {"price": 100.0, "change_pct": 6.0, "ts": to_iso(self.clock.now - timedelta(minutes=3))},
            "SMH": {"price": 300.0, "change_pct": 1.0, "ts": to_iso(self.clock.now - timedelta(minutes=3))},
        })
        s = self.run_with([self.item(RealScorerEndToEndTests.GUIDE, "Reuters")], self.notifier)
        (sid,) = [r["story_id"] for r in alert_rows(self.store) if r["asset"] == "MU"]
        mu = [im for im in self.store.story_impacts(sid) if im.asset == "MU"][0]
        self.assertEqual(mu.components["reaction_z"], 2.0)            # (6-1)/2.5σ
        self.assertEqual(mu.components["market_conf"], 1.3)
        self.assertEqual(mu.components["pending"], 0.0)
        self.assertEqual(s["dispatch"]["sent"], 1)                    # 단독 보도지만 시장 반응 확인으로 즉시

    # ---- collect ----
    def test_collect_isolates_failures_and_respects_intervals(self) -> None:
        ok = _FakeCollector("fake_ok", [self.item("Nvidia aardvark")])
        bad = _FakeCollector("fake_bad", exc=RuntimeError("boom"))
        off = _FakeCollector("fake_off", [self.item("AMD blizzard")])
        none = _FakeCollector("fake_none")
        none.collect = lambda ctx: None  # type: ignore[assignment]
        self.set("collectors.fake_off.enabled", False)
        self.set("collectors.fake_ok.interval_min", 30)
        from radar.collectors.base import RunContext

        with mock.patch.object(PL, "load_collectors", return_value=[bad, ok, off, none]):
            with self.assertLogs("radar", level="ERROR"):
                items, stats = self.pipe.collect(RunContext(self.cfg, self.store, now=self.clock.now))
            self.assertEqual([i.title for i in items], ["Nvidia aardvark"])
            self.assertEqual(stats["fake_ok"], 1)
            self.assertEqual(stats["fake_off"], "disabled")
            self.assertEqual(stats["fake_none"], 0)
            self.assertTrue(stats["fake_bad"].startswith("error: boom"))
            self.assertEqual(self.store.kv_get("last_ok:fake_ok"), to_iso(self.clock.now))
            self.assertEqual(self.store.kv_get("last_error:fake_ok"), "")
            self.assertIn("boom", self.store.kv_get("last_error:fake_bad"))
            self.assertIsNone(self.store.kv_get("last_ok:fake_bad"))
            self.assertEqual(off.calls, 0)

            # 주기 전에는 건너뛴다(fake_ok 30분, fake_bad 10분)
            self.clock.advance(minutes=10)
            with self.assertLogs("radar", level="ERROR"):
                items, stats = self.pipe.collect(RunContext(self.cfg, self.store, now=self.clock.now))
            self.assertEqual((ok.calls, bad.calls), (1, 2))
            self.assertNotIn("fake_ok", stats)
            # 주기가 지나면 다시
            self.clock.advance(minutes=20)
            with self.assertLogs("radar", level="ERROR"):
                self.pipe.collect(RunContext(self.cfg, self.store, now=self.clock.now))
            self.assertEqual(ok.calls, 2)
            # only / force 는 주기를 무시한다
            items, stats = self.pipe.collect(RunContext(self.cfg, self.store, now=self.clock.now), only={"fake_ok"})
            self.assertEqual((ok.calls, bad.calls, list(stats)), (3, 3, ["fake_ok"]))
            with self.assertLogs("radar", level="ERROR"):
                self.pipe.collect(RunContext(self.cfg, self.store, now=self.clock.now), force=True)
            self.assertEqual((ok.calls, bad.calls), (4, 4))


# =========================================================================== current_reactions
class ReactionTests(PipeCase):
    def q(self, change: Optional[float], age_min: float = 5.0, **kw: Any) -> Dict[str, Any]:
        d: Dict[str, Any] = {"price": 100.0, "change_pct": change, "ts": to_iso(self.clock.now - timedelta(minutes=age_min))}
        d.update(kw)
        return d

    def test_no_quotes_means_no_reactions(self) -> None:
        self.assertEqual(self.pipe.current_reactions(), {})
        self.store.kv_set("quotes", {})
        self.assertEqual(self.pipe.current_reactions(), {})

    def test_abnormal_return_over_sigma(self) -> None:
        self.store.kv_set("quotes", {
            "NVDA": self.q(5.0), "SMH": self.q(1.0),                 # (5-1)/2.5 = 1.6σ
            "MSFT": self.q(-2.0), "QQQ": self.q(0.5),                # (-2-0.5)/2.5 = -1.0σ
            "000660.KS": self.q(3.0), "091160.KS": self.q(-2.0),     # (3+2)/2.5 = 2.0σ
            "AMD": self.q(None),                                     # 등락률 없음 → 제외
            "TSM": self.q(4.0, age_min=91),                          # 오래된 시세(90분 초과) → 제외
            "MU": {"price": 1.0, "change_pct": 4.0},                 # ts 없음 → 제외
            "AVGO": {"price": 1.0, "change_pct": 4.0, "ts": "어제"},  # ts 형식 오류 → 제외
            "INTC": self.q(9.0),                                     # 관심 종목 아님(watch=false) → 제외
        })
        r = self.pipe.current_reactions()
        self.assertEqual(sorted(r), ["000660", "MSFT", "NVDA"])
        self.assertAlmostEqual(r["NVDA"], 1.6)
        self.assertAlmostEqual(r["MSFT"], -1.0)
        self.assertAlmostEqual(r["000660"], 2.0)

    def test_quote_exactly_at_max_age_is_used(self) -> None:
        self.store.kv_set("quotes", {"NVDA": self.q(2.5, age_min=90)})
        self.assertAlmostEqual(self.pipe.current_reactions()["NVDA"], 1.0)

    def test_missing_benchmark_quote_counts_as_flat(self) -> None:
        self.store.kv_set("quotes", {"NVDA": self.q(5.0), "QQQ": self.q(3.0)})        # SMH 없음
        self.assertAlmostEqual(self.pipe.current_reactions()["NVDA"], 2.0)
        self.store.kv_set("quotes", {"NVDA": self.q(5.0), "SMH": self.q(None)})       # SMH 등락률 없음
        self.assertAlmostEqual(self.pipe.current_reactions()["NVDA"], 2.0)

    def test_sigma_comes_from_price_history_when_available(self) -> None:
        from tests.helpers import business_days, closes_from_returns

        rets = [3.0, -3.0] * 40                                       # 일간 표준편차 ≈ 3%
        insert_series(self.store, "NVDA", business_days(len(rets) + 1), closes_from_returns(rets))
        pipe = Pipeline(self.cfg, self.store)
        sig = pipe.scorer.sigma("NVDA")
        self.assertTrue(2.8 < sig < 3.3, sig)
        self.store.kv_set("quotes", {"NVDA": self.q(7.0), "SMH": self.q(1.0)})
        self.assertAlmostEqual(pipe.current_reactions()["NVDA"], 6.0 / sig)


# =========================================================================== digest: 예약 시각
class DueSlotTests(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.default_late = float(self.cfg.get("digest.max_late_hours"))
        self.set("digest.max_late_hours", 6)      # 아래 표들은 6시간 기준으로 쓰였다(기본값은 test_settings·test_default 에서 확인)

    def test_default_sends_a_missed_slot_whenever_the_machine_wakes(self) -> None:
        self.set("digest.max_late_hours", self.default_late)
        self.sent_at(et(2026, 11, 18, 7, 2))                   # 아침 요약 뒤 17:57부터 잠듦
        self.assertEqual(self.due(et(2026, 11, 19, 0, 0)), "17:30")     # 자정에 깨어남(6.5시간 늦음) → 보낸다
        self.assertEqual(self.due(et(2026, 11, 19, 6, 59)), "17:30")    # 다음 슬롯 직전까지 유효
        self.assertEqual(self.due(et(2026, 11, 19, 7, 0)), "07:00")     # 그 뒤로는 새 슬롯
        self.sent_at(et(2026, 11, 19, 7, 0))
        self.assertIsNone(self.due(et(2026, 11, 19, 12, 0)))

    def due(self, now: datetime) -> Optional[str]:
        return DG.due_slot(self.cfg, self.store, now)

    def sent_at(self, when: datetime) -> None:
        self.store.kv_set("last_digest_at", to_iso(when))

    def test_settings(self) -> None:
        self.assertEqual(self.cfg.get("digest.times"), ["07:00", "17:30"])
        self.assertEqual(self.default_late, 14.0)
        self.assertEqual(self.cfg.get("timezone"), "America/New_York")

    def test_first_run_with_no_last_digest(self) -> None:
        table = [
            ((6, 59), None),          # 직전 슬롯은 전날 17:30 → 13시간 넘게 지남
            ((7, 0), "07:00"),
            ((7, 5), "07:00"),
            ((10, 0), "07:00"),
            ((13, 0), "07:00"),       # 정확히 6시간 지연까지 허용
            ((13, 1), None),          # 6시간 초과 → 다음 슬롯에서
            ((17, 29), None),
            ((17, 30), "17:30"),
            ((23, 30), "17:30"),
            ((23, 31), None),
        ]
        for (h, m), want in table:
            self.assertEqual(self.due(et(2026, 11, 18, h, m)), want, "%02d:%02d ET" % (h, m))

    def test_before_and_after_each_slot_once_sent(self) -> None:
        self.sent_at(et(2026, 11, 17, 17, 31))                 # 어제 저녁 요약 발송됨
        self.assertIsNone(self.due(et(2026, 11, 17, 23, 0)))
        self.assertIsNone(self.due(et(2026, 11, 18, 6, 59)))
        self.assertEqual(self.due(et(2026, 11, 18, 7, 0)), "07:00")
        self.assertEqual(self.due(et(2026, 11, 18, 7, 9)), "07:00")
        self.sent_at(et(2026, 11, 18, 7, 9))                   # 아침 요약 발송
        for h, m in ((7, 9), (7, 10), (7, 20), (12, 0), (17, 29)):
            self.assertIsNone(self.due(et(2026, 11, 18, h, m)), (h, m))
        self.assertEqual(self.due(et(2026, 11, 18, 17, 30)), "17:30")
        self.sent_at(et(2026, 11, 18, 17, 30))                 # 슬롯 시각 정각에 발송
        for h, m in ((17, 30), (17, 40), (23, 59)):
            self.assertIsNone(self.due(et(2026, 11, 18, h, m)), (h, m))
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 1)))
        self.assertEqual(self.due(et(2026, 11, 19, 7, 0)), "07:00")

    def test_never_twice_for_the_same_slot_across_ten_minute_runs(self) -> None:
        sent: List[Tuple[datetime, str]] = []
        t = et(2026, 11, 18, 5, 3)
        end = et(2026, 11, 20, 5, 3)
        while t < end:                                         # 10분 간격 실행 이틀치
            slot = self.due(t)
            if slot:
                sent.append((t, slot))
                self.sent_at(t)
            t += timedelta(minutes=10)
        self.assertEqual([s for _, s in sent], ["07:00", "17:30", "07:00", "17:30"])
        self.assertEqual([w.astimezone(ET).strftime("%d %H:%M") for w, _ in sent], ["18 07:03", "18 17:33", "19 07:03", "19 17:33"])

    def test_wake_after_long_sleep_skips_stale_slot(self) -> None:
        self.sent_at(et(2026, 11, 15, 17, 31))                 # 사흘 전 발송 뒤 계속 잠듦
        self.assertEqual(self.due(et(2026, 11, 18, 9, 0)), "07:00")       # 2시간 늦음 → 보낸다
        self.assertEqual(self.due(et(2026, 11, 18, 13, 0)), "07:00")
        self.assertIsNone(self.due(et(2026, 11, 18, 13, 30)))            # 6.5시간 늦음 → 건너뜀
        self.assertIsNone(self.due(et(2026, 11, 18, 16, 0)))
        self.assertEqual(self.due(et(2026, 11, 18, 17, 30)), "17:30")    # 다음 슬롯에서 한꺼번에
        self.set("digest.max_late_hours", 12)
        self.assertEqual(self.due(et(2026, 11, 18, 16, 0)), "07:00")

    def test_around_midnight(self) -> None:
        # 기본(6시간)에서는 자정 무렵에 보낼 것이 없다
        self.assertIsNone(self.due(et(2026, 11, 18, 23, 59)))
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 0)))
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 10)))
        # 지연 허용을 8시간으로 늘리면 자정을 넘겨도 '어제 17:30' 슬롯으로 인식한다
        self.set("digest.max_late_hours", 8)
        self.assertEqual(self.due(et(2026, 11, 18, 23, 59)), "17:30")
        self.assertEqual(self.due(et(2026, 11, 19, 0, 10)), "17:30")
        self.assertEqual(self.due(et(2026, 11, 19, 1, 30)), "17:30")
        self.assertIsNone(self.due(et(2026, 11, 19, 1, 31)))
        # 어제 저녁에 이미 보냈으면 자정 뒤에 다시 보내지 않는다
        self.sent_at(et(2026, 11, 18, 18, 0))
        self.assertIsNone(self.due(et(2026, 11, 18, 23, 59)))
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 10)))
        # 어제 아침에만 보냈으면 자정 뒤에도 어제 저녁분이 남아 있다
        self.sent_at(et(2026, 11, 18, 7, 5))
        self.assertEqual(self.due(et(2026, 11, 19, 0, 10)), "17:30")

    def test_slot_just_after_midnight(self) -> None:
        self.set("digest.times", ["00:05", "17:30"])
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 4)))              # 17:30 은 6시간 34분 전
        self.assertEqual(self.due(et(2026, 11, 19, 0, 5)), "00:05")
        self.sent_at(et(2026, 11, 19, 0, 5))
        self.assertIsNone(self.due(et(2026, 11, 19, 0, 15)))
        self.assertEqual(self.due(et(2026, 11, 19, 17, 30)), "17:30")

    def test_times_order_and_single_slot(self) -> None:
        self.set("digest.times", ["17:30", "07:00"])
        self.assertEqual(self.due(et(2026, 11, 18, 8, 0)), "07:00")
        self.assertEqual(self.due(et(2026, 11, 18, 18, 0)), "17:30")
        self.set("digest.times", ["12:00"])
        self.assertIsNone(self.due(et(2026, 11, 18, 11, 59)))
        self.assertEqual(self.due(et(2026, 11, 18, 12, 0)), "12:00")
        self.set("digest.times", [])
        self.assertIsNone(self.due(et(2026, 11, 18, 12, 0)))

    def test_daylight_saving_transitions(self) -> None:
        # 2026-11-01 02:00 서머타임 종료(가을), 2027-03-14 02:00 시작(봄): 슬롯은 현지 벽시계 기준
        self.sent_at(et(2026, 10, 31, 17, 31))
        self.assertIsNone(self.due(et(2026, 11, 1, 6, 59)))
        self.assertEqual(self.due(et(2026, 11, 1, 7, 0)), "07:00")
        self.sent_at(et(2026, 11, 1, 7, 0))
        self.assertIsNone(self.due(et(2026, 11, 1, 17, 29)))
        self.assertEqual(self.due(et(2026, 11, 1, 17, 30)), "17:30")
        self.sent_at(et(2027, 3, 13, 17, 31))
        self.assertIsNone(self.due(et(2027, 3, 14, 6, 59)))
        self.assertEqual(self.due(et(2027, 3, 14, 7, 0)), "07:00")

    def test_other_timezone(self) -> None:
        self.set("timezone", "Asia/Seoul")
        kst = ZoneInfo("Asia/Seoul")
        self.assertIsNone(self.due(datetime(2026, 11, 19, 0, 0, tzinfo=kst)))
        self.assertEqual(self.due(datetime(2026, 11, 19, 7, 0, tzinfo=kst)), "07:00")
        self.assertEqual(self.due(datetime(2026, 11, 19, 17, 45, tzinfo=kst)), "17:30")

    def test_now_defaults_to_clock(self) -> None:
        install_clock(self, et(2026, 11, 18, 7, 2))
        self.assertEqual(DG.due_slot(self.cfg, self.store), "07:00")


# =========================================================================== digest: 발송
WORDS = ["aardvark", "blizzard", "cactus", "dolphin", "eagle", "falcon", "glacier", "harbor", "igloo", "jungle",
         "kettle", "lantern", "meadow", "nectar", "orchid", "pebble"]


class SendDigestTests(PipeCase):
    def test_queued_rows_become_digested_and_instant_rows_are_listed(self) -> None:
        a, _ = self.story("Nvidia aardvark", {"NVDA": 80, "TSM": 45}, notifier=self.notifier)      # 즉시 발송 + 요약 행
        b, _ = self.story("AMD blizzard", {"AMD": 50}, notifier=self.notifier)                     # 요약만
        self.quiet.return_value = True
        c, _ = self.story("Micron cactus", {"MU": 70}, notifier=self.notifier)                     # 보류 중(held)
        self.quiet.return_value = False
        self.clock.advance(minutes=30)
        res = DG.send_digest(self.pipe, self.notifier)
        self.assertEqual(res["channels"], ["email"])
        self.assertEqual(res["stories"], 3)
        self.assertEqual(res["title"], "마켓 레이더 아침 요약 (11/18)")
        self.assertEqual(len(self.notifier.digests), 1)
        d = self.notifier.digests[0]
        self.assertEqual([(sa.title, sa.tier) for sa in d["alerts"]], [
            ("Nvidia aardvark", TIER_INSTANT), ("Micron cactus", TIER_DIGEST), ("AMD blizzard", TIER_DIGEST),
        ])
        self.assertEqual(self.state(a), {"NVDA": (TIER_INSTANT, "sent"), "TSM": (TIER_DIGEST, "digested")})
        self.assertEqual(self.state(b), {"AMD": (TIER_DIGEST, "digested")})
        self.assertEqual(self.state(c), {"MU": (TIER_INSTANT, "held")})          # 보류분은 요약에 실리되 상태는 그대로
        self.assertEqual(self.store.kv_get("last_digest_at"), to_iso(self.clock.now))
        # 보류분은 조용한 시간이 끝나면 즉시 알림으로도 나간다(요약과 중복 — 실제 동작 기록)
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 1)

    def test_second_digest_does_not_repeat_items(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 50})
        self.clock.advance(minutes=30)
        DG.send_digest(self.pipe, self.notifier)
        self.clock.advance(hours=10)
        self.story("AMD blizzard", {"AMD": 55})
        self.clock.advance(minutes=30)
        res = DG.send_digest(self.pipe, self.notifier)
        self.assertEqual([sa.title for sa in self.notifier.digests[1]["alerts"]], ["AMD blizzard"])
        self.assertEqual(res["title"], "마켓 레이더 저녁 요약 (11/18)")
        self.assertEqual(res["since"], to_iso(self.clock.now - timedelta(hours=10, minutes=30)))

    def test_empty_period_still_sends_one_digest(self) -> None:
        # 실제 동작 기록: 기준을 넘은 항목이 없어도 요약은 한 통 나간다(notifier.send_digest 가 빈 목록으로 호출된다).
        self.clock.advance(minutes=1)
        res = DG.send_digest(self.pipe, self.notifier)
        self.assertEqual(res["stories"], 0)
        self.assertEqual(res["channels"], ["email"])
        self.assertEqual(len(self.notifier.digests), 1)
        self.assertEqual(self.notifier.digests[0]["alerts"], [])
        self.assertEqual(self.store.kv_get("last_digest_at"), to_iso(self.clock.now))
        self.assertIsNone(DG.due_slot(self.cfg, self.store, self.clock.now + timedelta(minutes=10)))

    def test_failed_digest_is_not_marked_and_is_retried(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 50})
        self.clock.advance(minutes=30)
        dead = DigestNotifier(digest_channels=())
        res = DG.send_digest(self.pipe, dead)
        self.assertEqual(res["channels"], [])
        self.assertIsNone(self.store.kv_get("last_digest_at"))
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))
        self.assertEqual(DG.due_slot(self.cfg, self.store, self.clock.now), "07:00")
        self.clock.advance(minutes=10)
        DG.send_digest(self.pipe, self.notifier)
        self.assertEqual([sa.title for sa in self.notifier.digests[0]["alerts"]], ["Nvidia aardvark"])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "digested"))

    def test_per_asset_cap(self) -> None:
        self.assertEqual(int(self.cfg.get("alerts.digest_max_per_asset")), 3)
        sids = []
        for i, w in enumerate(WORDS[:5]):
            sid, _ = self.story("Nvidia " + w, {"NVDA": 40 + 3 * i, "AMD": 31})
            sids.append(sid)
        other, _ = self.story("Tesla zebra", {"TSLA": 35})
        self.clock.advance(minutes=5)
        DG.send_digest(self.pipe, self.notifier)
        got = [sa.title for sa in self.notifier.digests[0]["alerts"]]
        self.assertEqual(got, ["Nvidia eagle", "Nvidia dolphin", "Nvidia cactus", "Tesla zebra"])
        # 실제 동작 기록: 상한에 걸려 실리지 않은 두 건도 'digested' 로 표시되어 다음 요약에 다시 나오지 않는다
        self.assertEqual(sorted(set(r["status"] for r in alert_rows(self.store))), ["digested"])

    def test_max_items(self) -> None:
        self.assertEqual(int(self.cfg.get("alerts.digest_max_items")), 12)
        assets = ["NVDA", "AMD", "MU", "TSM", "AVGO", "ASML", "MSFT", "GOOGL", "AMZN", "META", "AAPL", "TSLA", "005930", "000660"]
        for i, (a, w) in enumerate(zip(assets, WORDS)):
            self.story("Wibble " + w, {a: 40 + i})
        self.assertEqual(self.n_stories(), 14)
        self.clock.advance(minutes=5)
        res = DG.send_digest(self.pipe, self.notifier)
        alerts = self.notifier.digests[0]["alerts"]
        self.assertEqual(res["stories"], 12)
        self.assertEqual([sa.top.score for sa in alerts], [53.0 - i for i in range(12)])
        self.assertEqual(sorted(set(r["status"] for r in alert_rows(self.store))), ["digested"])

    def test_ranking_discounts_older_stories_by_half_life(self) -> None:
        # 일반 뉴스 반감기 24시간: 20시간 전의 60점(→ 약 33.6)은 방금 나온 40점보다 아래
        old, _ = self.story("Nvidia aardvark", {"NVDA": 60}, minutes_ago=20 * 60)
        new, _ = self.story("AMD blizzard", {"AMD": 40}, minutes_ago=5)
        self.clock.advance(minutes=1)
        DG.send_digest(self.pipe, self.notifier)
        self.assertEqual([sa.title for sa in self.notifier.digests[0]["alerts"]], ["AMD blizzard", "Nvidia aardvark"])

    def test_window_without_previous_digest_is_24_hours(self) -> None:
        self.story("Nvidia aardvark", {"NVDA": 50})
        self.clock.advance(hours=25)
        self.story("AMD blizzard", {"AMD": 50})
        self.clock.advance(minutes=1)
        res = DG.send_digest(self.pipe, self.notifier)
        self.assertEqual(res["since"], to_iso(self.clock.now - timedelta(hours=24)))
        self.assertEqual([sa.title for sa in self.notifier.digests[0]["alerts"]], ["AMD blizzard"])
        # 창 밖의 오래된 대기 행도 함께 'digested' 로 정리된다(실제 동작 기록)
        self.assertEqual(sorted(set(r["status"] for r in alert_rows(self.store))), ["digested"])

    def test_window_is_capped_at_36_hours_and_hours_argument_overrides(self) -> None:
        self.store.kv_set("last_digest_at", to_iso(self.clock.now - timedelta(days=5)))
        self.story("Nvidia aardvark", {"NVDA": 50})
        self.clock.advance(minutes=1)
        res = DG.send_digest(self.pipe, None, dry_run=True)
        self.assertEqual(res["since"], to_iso(self.clock.now - timedelta(hours=36)))
        res = DG.send_digest(self.pipe, None, dry_run=True, hours=2)
        self.assertEqual(res["since"], to_iso(self.clock.now - timedelta(hours=2)))

    def test_seeded_rows_appear_in_first_digest(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 85}, seeding=True)
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "seeded"))
        self.clock.advance(minutes=5)
        DG.send_digest(self.pipe, self.notifier)
        self.assertEqual([(sa.title, sa.tier) for sa in self.notifier.digests[0]["alerts"]], [("Nvidia aardvark", TIER_DIGEST)])
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "digested"))
        self.assertEqual(self.pipe.dispatch_instant(self.notifier)["sent"], 0)

    def test_dry_run_renders_but_changes_nothing(self) -> None:
        sid, _ = self.story("Nvidia aardvark", {"NVDA": 50, "TSM": 35})
        self.clock.advance(minutes=5)
        res = DG.send_digest(self.pipe, None, dry_run=True, title="시험 <요약>")
        self.assertEqual(res["stories"], 1)
        self.assertIn("시험 <요약>", res["subject"])
        self.assertIn("시험 &lt;요약&gt;", res["html"])
        self.assertIn("Nvidia aardvark", res["html"])
        self.assertIn("엔비디아(NVDA)", res["html"])
        self.assertIn("TSMC(TSM)", res["html"])
        self.assertIn("Nvidia aardvark", res["text"])
        self.assertNotIn("channels", res)
        self.assertIsNone(self.store.kv_get("last_digest_at"))
        self.assertEqual(self.state(sid)["NVDA"], (TIER_DIGEST, "queued"))

    def test_snapshot_notes_and_upcoming_are_passed_through(self) -> None:
        now = self.clock.now
        self.store.kv_set("quotes", {"NVDA": {"price": 123.456, "change_pct": 1.5, "ts": to_iso(now)},
                                     "^TNX": {"price": 4.25, "change_pct": -0.4, "ts": to_iso(now)}})
        self.store.kv_set("last_error:rss", "2026-11-18T14:00:00Z timeout <b>")
        self.store.kv_set("last_error:quotes", "")
        self.store.kv_set("kakao_needs_login", True)
        self.store.kv_set("macro_upcoming", [
            {"when_utc": to_iso(now + timedelta(hours=3)), "label": "CPI <YoY>", "consensus": "3.1%", "previous": None},
            {"when_utc": to_iso(now + timedelta(hours=41)), "label": "너무 먼 일정"},
            {"when_utc": to_iso(now - timedelta(hours=2)), "label": "지난 일정"},
            {"label": "시각 없음"},
        ])
        self.clock.advance(minutes=1)
        DG.send_digest(self.pipe, self.notifier)
        d = self.notifier.digests[0]
        names = [q["name"] for q in d["snapshot"]]
        self.assertIn("엔비디아", names)
        self.assertIn("미 10년물 금리", names)
        tnx = [q for q in d["snapshot"] if q["name"] == "미 10년물 금리"][0]
        self.assertEqual((tnx["price_s"], tnx["change_s"]), ("4.250%", "-0.40%"))
        self.assertEqual(len(d["notes"]), 2)
        self.assertTrue(any(n.startswith("rss 오류: ") for n in d["notes"]))
        self.assertTrue(any("카카오 재로그인" in n for n in d["notes"]))
        self.assertIn("CPI &lt;YoY&gt;", d["extra_html"])
        self.assertIn("예상 3.1% · 이전 -", d["extra_html"])
        self.assertNotIn("너무 먼 일정", d["extra_html"])
        self.assertNotIn("지난 일정", d["extra_html"])
        self.assertNotIn("시각 없음", d["extra_html"])


# =========================================================================== calibrate
class CalibrateTests(RadarTestCase):
    #          0             1             2             3(월)         4             5             6             7             8(월)         9
    DATES = ["2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13",
             "2026-11-16", "2026-11-17"]
    NVDA = [100.0, 100.0, 100.0, 100.0, 104.0, 104.0, 104.0, 104.0, 110.0, 110.0]       # 11/10 에 +4%, 11/16 에 +5.8%
    SMH = [50.0, 50.0, 50.0, 50.0, 50.5, 50.5, 50.5, 50.5, 51.0, 51.0]                  # 11/10 에 +1%

    def setUp(self) -> None:
        super().setUp()
        self.clock = install_clock(self, NOON)
        insert_series(self.store, "NVDA", self.DATES, self.NVDA)
        insert_series(self.store, "SMH", self.DATES, self.SMH)

    def alert(self, asset: str, created: datetime, direction: float = 1.0, event_type: str = "earnings", status: str = "sent",
              tier: str = TIER_INSTANT, score: float = 70.0, **extra: Any) -> int:
        now = self.clock.now
        self.clock.now = created
        try:
            n = int(self.store.db.execute("SELECT COUNT(*) c FROM alerts").fetchone()["c"])
            aid = self.store.add_alert("k%d:%s" % (n, asset), story_id=n + 1, asset=asset, tier=tier, score=score,
                                       direction=direction, expected_move_pct=2.0 * direction, event_type=event_type, status=status,
                                       **extra)
        finally:
            self.clock.now = now
        self.store.commit()
        assert aid is not None
        return aid

    def outcomes(self, aid: int) -> Dict[int, Tuple[Optional[float], Optional[float], Optional[float]]]:
        return {r["horizon_days"]: (r["ret"], r["bench_ret"], r["abn_ret"])
                for r in self.store.db.execute("SELECT * FROM outcomes WHERE alert_id=?", (aid,)).fetchall()}

    def add_outcome(self, aid: int, abn: Optional[float], horizon: int = 1) -> None:
        self.store.db.execute("INSERT INTO outcomes(alert_id,horizon_days,ret,bench_ret,abn_ret,measured_at) VALUES(?,?,?,?,?,?)",
                              (aid, horizon, abn, 0.0, abn, to_iso(self.clock.now)))
        self.store.commit()

    # ---- _ret / measure ----
    def test_ret_helper(self) -> None:
        s = list(zip(self.DATES, self.NVDA))
        # 기준가 없음: 알림 날짜 종가 → 그 뒤 h번째 거래일 종가
        self.assertAlmostEqual(CAL._ret(s, "2026-11-09", 1), 4.0)                      # 11/9 종가 100 → 11/10 종가 104
        self.assertAlmostEqual(CAL._ret(s, "2026-11-09", 5), 10.0)                     # → 11/16 종가 110
        self.assertAlmostEqual(CAL._ret(s, "2026-11-10", 1), 0.0)                      # 11/10 의 +4% 는 포함하지 않는다
        self.assertAlmostEqual(CAL._ret(s, "2026-11-07", 1), 0.0)                      # 토요일 → 금요일 종가 기준, 월요일 종가까지
        self.assertAlmostEqual(CAL._ret(s, "2026-11-08", 5), 4.0)                      # → 11/13
        self.assertIsNone(CAL._ret(s, "2026-11-03", 1))                                # 직전 종가가 없다
        self.assertIsNone(CAL._ret(s, "2026-11-17", 1))                                # 다음 거래일 시세가 아직 없다
        self.assertIsNone(CAL._ret(s, "2026-11-16", 5))
        self.assertIsNone(CAL._ret([], "2026-11-10", 1))
        self.assertIsNone(CAL._ret([("2026-11-09", 0.0), ("2026-11-10", 5.0)], "2026-11-09", 1))
        # 기준가 있음: 알림 시점 시세 → 그 뒤 h번째 거래일 종가
        self.assertAlmostEqual(CAL._ret(s, "2026-11-10", 1, 102.0), (104.0 / 102.0 - 1) * 100)
        self.assertAlmostEqual(CAL._ret(s, "2026-11-10", 5, 100.0), 10.0)              # → 11/17 종가 110
        self.assertAlmostEqual(CAL._ret(s, "2026-11-03", 1, 50.0), 100.0)              # 직전 종가가 없어도 기준가가 있으면 잰다
        self.assertAlmostEqual(CAL._ret(s, "2026-11-09", 1, 0.0), 4.0)                 # 0·음수 기준가는 무시하고 종가로

    def test_measure_one_and_five_day_abnormal_returns(self) -> None:
        aid = self.alert("NVDA", datetime(2026, 11, 9, 15, 0, tzinfo=UTC))            # 11/9 10:00 ET, 기준가 없음
        self.assertEqual(CAL.measure(self.cfg, self.store), 2)
        o = self.outcomes(aid)
        self.assertAlmostEqual(o[1][0], 4.0)
        self.assertAlmostEqual(o[1][1], 1.0)
        self.assertAlmostEqual(o[1][2], 3.0)
        self.assertAlmostEqual(o[5][0], 10.0)
        self.assertAlmostEqual(o[5][1], 2.0)
        self.assertAlmostEqual(o[5][2], 8.0)
        # 멱등: 다시 재도 새로 저장하지 않는다
        self.assertEqual(CAL.measure(self.cfg, self.store), 0)
        self.assertEqual(int(self.store.db.execute("SELECT COUNT(*) c FROM outcomes").fetchone()["c"]), 2)

    def test_measure_uses_reference_prices_recorded_at_alert_time(self) -> None:
        # 11/10 장중(이미 +2% 오른 102 에서) 알림 → 알림 전의 +2% 는 빼고, 알림 뒤 11/11 종가(104)까지만 잰다
        aid = self.alert("NVDA", datetime(2026, 11, 10, 16, 0, tzinfo=UTC), ref_price=102.0, ref_bench=50.25)
        self.assertEqual(CAL.measure(self.cfg, self.store), 2)
        ret, bret, abn = self.outcomes(aid)[1]
        self.assertAlmostEqual(ret, (104.0 / 102.0 - 1) * 100)
        self.assertAlmostEqual(bret, (50.5 / 50.25 - 1) * 100)
        self.assertAlmostEqual(abn, ret - bret)
        ret5, bret5, _ = self.outcomes(aid)[5]
        self.assertAlmostEqual(ret5, (110.0 / 102.0 - 1) * 100)
        self.assertAlmostEqual(bret5, (51.0 / 50.25 - 1) * 100)

    def test_benchmark_reference_is_ignored_without_an_asset_reference(self) -> None:
        aid = self.alert("NVDA", datetime(2026, 11, 9, 15, 0, tzinfo=UTC), ref_price=None, ref_bench=40.0)
        CAL.measure(self.cfg, self.store)
        self.assertAlmostEqual(self.outcomes(aid)[1][1], 1.0)                          # 벤치마크도 종가 기준(창을 맞춘다)

    def test_alert_after_the_close_is_not_credited_with_that_days_move(self) -> None:
        # 회귀: 기준가가 '알림 당일 직전 종가'라서 장 마감 뒤 알림에 그날 이미 일어난 등락(+4%)이 사후 성과로 잡히던 결함.
        aid = self.alert("NVDA", datetime(2026, 11, 10, 21, 30, tzinfo=UTC))           # 11/10 16:30 ET (마감 후)
        CAL.measure(self.cfg, self.store)
        self.assertAlmostEqual(self.outcomes(aid)[1][0], 0.0)                          # 11/10 종가 → 11/11 종가
        self.assertAlmostEqual(self.outcomes(aid)[5][0], (110.0 / 104.0 - 1) * 100)    # → 11/17 종가
    def test_alert_before_the_open_is_measured_over_that_days_session(self) -> None:
        # FIXED(2026-12-02): radar/calibrate.py _ret()/measure() — 기준가(ref_price)가 없으면 '알림 날짜 종가'가 기준이라, 개장 전에 나온 알림
        # (밤사이 뉴스, 조용한 시간이 끝난 07:00 발송분, 한국 종목의 미국 시간대 뉴스 — 이때는 시세가 30분보다 오래돼 ref_price 가
        # 항상 비어 있다)은 뉴스에 실제로 반응한 '그날 장'(여기서는 11/10 의 +4%)을 통째로 건너뛰고 그다음 날(0%)을 1거래일 성과로 잰다.
        aid = self.alert("NVDA", datetime(2026, 11, 10, 12, 0, tzinfo=UTC))            # 11/10 07:00 ET (개장 전)
        CAL.measure(self.cfg, self.store)
        self.assertAlmostEqual(self.outcomes(aid)[1][0], 4.0)                          # 11/9 종가 → 11/10 종가

    def test_measure_skips_recent_unknown_and_priceless_alerts(self) -> None:
        self.alert("NVDA", self.clock.now - timedelta(hours=23))                    # 하루가 안 지남
        self.alert("", datetime(2026, 11, 10, 15, 0, tzinfo=UTC))                   # 자산 없음
        self.alert("memory", datetime(2026, 11, 10, 15, 0, tzinfo=UTC))             # 섹터(시세 없음)
        self.alert("OPENAI", datetime(2026, 11, 10, 15, 0, tzinfo=UTC))             # 비상장
        self.alert("AMD", datetime(2026, 11, 10, 15, 0, tzinfo=UTC))                # 시세 미수집
        self.assertEqual(CAL.measure(self.cfg, self.store), 0)

    def test_five_day_horizon_is_filled_in_later(self) -> None:
        aid = self.alert("NVDA", datetime(2026, 11, 12, 15, 0, tzinfo=UTC))            # 다음 거래일 11/13, 5번째는 11/19
        self.assertEqual(CAL.measure(self.cfg, self.store), 1)
        self.assertEqual(sorted(self.outcomes(aid)), [1])
        insert_series(self.store, "NVDA", ["2026-11-18", "2026-11-19"], [110.0, 114.4])
        insert_series(self.store, "SMH", ["2026-11-18", "2026-11-19"], [51.0, 51.0])
        self.clock.now = self.clock.now + timedelta(days=2)
        self.assertEqual(CAL.measure(self.cfg, self.store), 1)
        o = self.outcomes(aid)
        self.assertAlmostEqual(o[5][0], 10.0)                                       # 104 → 114.4
        self.assertAlmostEqual(o[5][1], 51.0 / 50.5 * 100 - 100)
        self.assertAlmostEqual(o[5][2], 10.0 - (51.0 / 50.5 * 100 - 100))

    def test_missing_benchmark_series_falls_back_to_raw_return(self) -> None:
        self.store.db.execute("DELETE FROM prices WHERE symbol='SMH'")
        aid = self.alert("NVDA", datetime(2026, 11, 9, 15, 0, tzinfo=UTC))
        CAL.measure(self.cfg, self.store)
        ret, bret, abn = self.outcomes(aid)[1]
        self.assertAlmostEqual(ret, 4.0)
        self.assertIsNone(bret)
        self.assertAlmostEqual(abn, 4.0)

    def test_korean_asset_uses_seoul_trading_date(self) -> None:
        insert_series(self.store, "000660.KS", self.DATES, [200.0] * 5 + [210.0] * 5)        # 11/11 에 +5%
        insert_series(self.store, "091160.KS", self.DATES, [30.0] * 10)
        # 11/10 14:00 UTC = 11/10 23:00 KST(마감 후) → 서울 날짜 11/10 종가 기준, 11/11 종가까지 = +5%
        aid = self.alert("000660", datetime(2026, 11, 10, 14, 0, tzinfo=UTC))
        # 11/9 16:00 UTC = 11/10 01:00 KST → 서울 날짜는 11/10 (UTC 날짜 11/9 가 아니다). 개장 전 알림이므로
        # 11/10 장이 반응한 첫 장이다: 11/9 종가 → 11/10 종가 = 0% (2026-12-02 변경).
        aid2 = self.alert("000660", datetime(2026, 11, 9, 16, 0, tzinfo=UTC))
        # 11/9 14:00 UTC = 11/9 23:00 KST → 11/9 종가 기준, 11/10 종가까지 = 0%
        aid3 = self.alert("000660", datetime(2026, 11, 9, 14, 0, tzinfo=UTC))
        CAL.measure(self.cfg, self.store)
        self.assertAlmostEqual(self.outcomes(aid)[1][2], 5.0)
        self.assertAlmostEqual(self.outcomes(aid2)[1][2], 0.0)
        self.assertAlmostEqual(self.outcomes(aid3)[1][2], 0.0)

    def test_weekend_alert_measures_from_friday_close(self) -> None:
        aid = self.alert("NVDA", datetime(2026, 11, 7, 18, 0, tzinfo=UTC))           # 토요일
        CAL.measure(self.cfg, self.store)
        self.assertAlmostEqual(self.outcomes(aid)[1][0], 0.0)                        # 11/6 → 11/9
        self.assertAlmostEqual(self.outcomes(aid)[5][0], 4.0)                        # 11/6 → 11/13

    # ---- wilson / report ----
    def test_wilson_interval(self) -> None:
        self.assertEqual(CAL.wilson(0, 0), (0.0, 1.0))
        lo, hi = CAL.wilson(21, 30)
        self.assertAlmostEqual(lo, 0.5212, places=3)
        self.assertAlmostEqual(hi, 0.8334, places=3)
        lo, hi = CAL.wilson(15, 30)
        self.assertAlmostEqual(lo + hi, 1.0)
        self.assertAlmostEqual(lo, 0.3315, places=3)
        lo, hi = CAL.wilson(0, 10)
        self.assertAlmostEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.2775, places=3)
        lo, hi = CAL.wilson(10, 10)
        self.assertAlmostEqual(hi, 1.0)
        self.assertAlmostEqual(lo, 0.7225, places=3)

    def line(self, report: str, label: str) -> str:
        hits = [ln for ln in report.splitlines() if ln.startswith(label)]
        self.assertEqual(len(hits), 1, report)
        return hits[0]

    def test_report_without_outcomes(self) -> None:
        self.assertIn("사후 측정된 알림이 아직 없습니다", CAL.report(self.cfg, self.store, 1))

    def test_report_hit_rate_arithmetic_small_sample_and_mixed_excluded(self) -> None:
        t = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
        for direction, abn in ((1.0, 2.0), (1.0, -1.0), (-1.0, -3.0), (-0.3, 0.5), (0.1, 5.0), (-0.24, -4.0)):
            self.add_outcome(self.alert("NVDA", t, direction=direction, event_type="earnings"), abn)
        rep = CAL.report(self.cfg, self.store, 1)
        self.assertIn("1거래일", rep.splitlines()[0])
        ln = self.line(rep, "실적 발표")
        # 6건 중 방향이 있는 4건만 적중률에 들어간다: 2/4 = 50%, 윌슨 구간 15%~85%
        lo, hi = CAL.wilson(2, 4)
        self.assertEqual((round(lo * 100), round(hi * 100)), (15, 85))
        self.assertRegex(ln, r"^실적 발표\s+6\s+50%\s+15%~\s*85%\s+2\.58%\s+\(표본 부족\)$")
        # 평균 |초과| 는 혼재 포함 전체 6건: (2+1+3+0.5+5+4)/6 = 2.583

    def test_report_flag_disappears_at_30_directional_samples(self) -> None:
        t = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
        for i in range(30):
            self.add_outcome(self.alert("NVDA", t, direction=1.0, event_type="guidance"), 1.0 if i < 21 else -1.0)
        for i in range(29):
            self.add_outcome(self.alert("NVDA", t, direction=-1.0, event_type="mna"), -2.0 if i < 10 else 2.0)
        for i in range(3):
            self.add_outcome(self.alert("NVDA", t, direction=0.0, event_type="analyst"), 1.5)
        rep = CAL.report(self.cfg, self.store, 1)
        g = self.line(rep, "가이던스·전망")
        self.assertRegex(g, r"\s30\s+70%\s+52%~\s*83%\s+1\.00%$")
        self.assertNotIn("표본 부족", g)
        m = self.line(rep, "인수·합병·지분")
        self.assertRegex(m, r"\s29\s+34%\s+")
        self.assertTrue(m.endswith("(표본 부족)"))
        a = self.line(rep, "애널리스트 의견")
        self.assertRegex(a, r"\s3\s+-\s+-\s+1\.50%\s+\(표본 부족\)$")
        # 건수 많은 유형부터
        body = [ln for ln in rep.splitlines()[2:] if ln.strip() and not ln.startswith("해석")]
        self.assertEqual([ln.split()[0] for ln in body], ["가이던스·전망", "인수·합병·지분", "애널리스트"])

    def test_report_horizon_filter_and_null_outcomes(self) -> None:
        t = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
        self.add_outcome(self.alert("NVDA", t, event_type="earnings"), 2.0, horizon=5)
        self.add_outcome(self.alert("NVDA", t, event_type="earnings"), None, horizon=1)
        self.assertIn("사후 측정된 알림이 아직 없습니다", CAL.report(self.cfg, self.store, 1))
        rep5 = CAL.report(self.cfg, self.store, 5)
        self.assertIn("5거래일", rep5.splitlines()[0])
        self.assertRegex(self.line(rep5, "실적 발표"), r"\s1\s+100%\s+")

    def test_report_unknown_and_empty_event_types(self) -> None:
        t = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
        self.add_outcome(self.alert("NVDA", t, event_type=""), 1.0)
        self.add_outcome(self.alert("NVDA", t, event_type="made_up_type"), -1.0)
        rep = CAL.report(self.cfg, self.store, 1)
        self.line(rep, "일반 뉴스")
        self.assertRegex(self.line(rep, "made_up_type"), r"\s1\s+0%\s+")

    def test_measure_then_report_end_to_end(self) -> None:
        self.alert("NVDA", datetime(2026, 11, 9, 15, 0, tzinfo=UTC), direction=1.0)        # +3.0% 초과 → 적중
        self.alert("NVDA", datetime(2026, 11, 9, 15, 5, tzinfo=UTC), direction=-1.0)       # 부정 예상인데 +3.0% → 빗나감
        self.alert("NVDA", datetime(2026, 11, 11, 15, 0, tzinfo=UTC), direction=-1.0)      # 0% 초과(5일은 아직 시세 없음)
        self.assertEqual(CAL.measure(self.cfg, self.store), 5)
        ln = self.line(CAL.report(self.cfg, self.store, 1), "실적 발표")
        # 실제 동작 기록: 초과수익이 정확히 0 이면 '부정' 예상은 적중으로 센다((0>0) == (dir>0)) → 2/3 = 67%
        self.assertRegex(ln, r"\s3\s+67%\s+")
        self.assertIn("2.00%", ln)


if __name__ == "__main__":
    unittest.main()
