"""radar.collectors.trends 오프라인 테스트 (네트워크 없음).

fixtures/trends_*.json 은 실제 응답을 한 번 받아 줄인 것이다(게시글 본문·작성자 필드는 저장하지 않았다).
네이버 응답과 '급증' 상황은 조사 노트(docs/research/prices-trends.json)의 실측 형식에 맞춰 테스트 안에서 만든다.

실행: cd market-radar && /usr/bin/python3 -B -m unittest tests.test_trends -v
"""
from __future__ import annotations

import copy
import json
import os
import unittest
import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from unittest import mock

from tests.helpers import UTC, RadarTestCase, ents, freeze_time, news

from radar import net
from radar.collectors import trends as T
from radar.collectors.base import RunContext
from radar.models import KIND_TREND, Item, to_iso
from radar.pipeline import Pipeline
from radar.timeutil import ET, KST

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

# 2026-11-27(금) 17:30 UTC = 12:30 ET — fixtures 를 받은 시각 근처
NOW = datetime(2026, 11, 27, 17, 30, 0, tzinfo=UTC)

SECRET_BODY = "SECRET-BODY-do-not-store"
SECRET_USER = "SECRET-USER-do-not-store"

SUBS = ["apewisdom", "stocktwits", "yahoo", "hackernews", "coverage", "naver"]


def fx(name: str) -> Any:
    with open(os.path.join(FIX, name), "r", encoding="utf-8") as f:
        return json.load(f)


def msgs(now: datetime, n: int = 30, span_min: float = 58.0, bull: int = 0, bear: int = 0, newest_age_min: float = 1.0) -> List[Dict[str, Any]]:
    """Stocktwits 형식 메시지 n 개(최신이 먼저). 본문·작성자 필드를 일부러 넣어 '읽지 않는다'를 검증한다."""
    out: List[Dict[str, Any]] = []
    newest = now - timedelta(minutes=newest_age_min)
    step = span_min / float(max(1, n - 1))
    for i in range(n):
        if i < bull:
            sent: Any = {"basic": "Bullish"}
        elif i < bull + bear:
            sent = {"basic": "Bearish"}
        else:
            sent = None
        out.append({
            "id": 900000000 - i,
            "created_at": to_iso(newest - timedelta(minutes=step * i)),
            "body": SECRET_BODY,
            "user": {"id": 1, "username": SECRET_USER, "name": SECRET_USER},
            "entities": {"sentiment": sent},
        })
    return out


def quiet(now: datetime) -> List[Dict[str, Any]]:
    return [
        {"id": 3, "created_at": to_iso(now - timedelta(hours=5)), "body": SECRET_BODY, "entities": {"sentiment": None}},
        {"id": 2, "created_at": to_iso(now - timedelta(hours=9)), "body": SECRET_BODY, "entities": {"sentiment": None}},
        {"id": 1, "created_at": to_iso(now - timedelta(hours=30)), "body": SECRET_BODY, "entities": {"sentiment": None}},
    ]


class FakeNet:
    """net.get_json 대역. URL 로 출처를 가려 fixture/테스트가 정한 응답을 돌려주고 호출을 기록한다."""

    def __init__(self) -> None:
        self.now = NOW
        self.calls: List[str] = []
        self.ape: Dict[int, Any] = {1: fx("trends_apewisdom_p1.json"), 2: fx("trends_apewisdom_p2.json")}
        self.st_trending: Any = fx("trends_stocktwits_trending.json")
        self.streams: Dict[str, Any] = {}
        self.yahoo: Any = fx("trends_yahoo_trending.json")
        self.hn_base: Dict[str, int] = {}
        self.hn_count: Dict[str, int] = {}
        self.hn_hot: Dict[str, List[Dict[str, Any]]] = {}
        self.naver_top: List[str] = []
        self.naver_posts: Dict[str, List[str]] = {}
        self.fail: Dict[str, Exception] = {}

    def hosts(self) -> List[str]:
        return [urllib.parse.urlsplit(u).netloc for u in self.calls]

    def count(self, host: str) -> int:
        return self.hosts().count(host)

    def get_json(self, url: str, **kw: Any) -> Any:
        self.calls.append(url)
        p = urllib.parse.urlsplit(url)
        host = p.netloc
        if host in self.fail:
            raise self.fail[host]
        if host == "apewisdom.io":
            v = self.ape[int(p.path.rstrip("/").rsplit("/", 1)[1])]
            if isinstance(v, Exception):
                raise v
            return copy.deepcopy(v)
        if host == "api.stocktwits.com":
            if "trending" in p.path:
                if isinstance(self.st_trending, Exception):
                    raise self.st_trending
                return copy.deepcopy(self.st_trending)
            sym = p.path.rsplit("/", 1)[1][: -len(".json")]
            v = self.streams.get(sym)
            if isinstance(v, Exception):
                raise v
            if isinstance(v, dict):
                return copy.deepcopy(v)
            return {"response": {"status": 200}, "symbol": {"symbol": sym}, "messages": v if v is not None else quiet(self.now)}
        if host == "query1.finance.yahoo.com":
            return copy.deepcopy(self.yahoo)
        if host == "hn.algolia.com":
            q = urllib.parse.parse_qs(p.query)
            kw_ = q["query"][0]
            nf = q["numericFilters"][0]
            assert q["tags"] == ["story"], url
            if "points>=" in nf:
                return {"hits": copy.deepcopy(self.hn_hot.get(kw_, [])), "nbHits": len(self.hn_hot.get(kw_, []))}
            assert q["hitsPerPage"] == ["0"], url     # 건수만 묻는 질의는 본문을 받지 않는다
            if "created_at_i<" in nf:
                return {"hits": [], "nbHits": self.hn_base.get(kw_, 0)}
            return {"hits": [], "nbHits": self.hn_count.get(kw_, 0)}
        if host == "m.stock.naver.com":
            if "searchTop" in p.path:
                return {"stocks": [{"itemCode": c, "stockName": "x"} for c in self.naver_top]}
            code = urllib.parse.parse_qs(p.query)["itemCode"][0]
            return {"result": {"posts": [
                {"id": i, "writtenAt": t, "title": SECRET_BODY, "contentSwReplaced": SECRET_BODY, "nickname": SECRET_USER}
                for i, t in enumerate(self.naver_posts.get(code, []))
            ]}}
        raise AssertionError("예상하지 못한 요청: " + url)


class TrendsCase(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeNet()
        p = mock.patch.object(net, "get_json", self.fake.get_json)
        p.start()
        self.addCleanup(p.stop)
        self.collector = T.TrendsCollector()
        self.notes: List[str] = []

    def only(self, *subs: str) -> None:
        for s in SUBS:
            self.set("collectors.trends." + s, s in subs)

    def run_at(self, now: datetime, save: bool = True) -> List[Item]:
        self.fake.now = now
        ctx = RunContext(self.cfg, self.store, now=now)
        items = self.collector.collect(ctx)
        self.notes.extend(ctx.notes)
        if save:
            for it in items:
                self.assertIsNotNone(self.store.add_item(it), "이미 저장된 uid 가 다시 나옴: %s %s" % (it.source, it.uid))
            self.store.commit()
        return items

    def check_common(self, it: Item) -> None:
        self.assertEqual(it.kind, KIND_TREND)
        self.assertTrue(it.source.startswith("trends:"))
        self.assertEqual(it.event_hint, "trend_spike")
        self.assertIn(it.event_hint, self.cfg.event_types)
        self.assertEqual(it.lang, "ko")
        self.assertTrue(it.uid)
        self.assertTrue(it.title and it.summary and it.publisher)
        self.assertEqual(len(it.assets_hint), 1)
        self.assertIn(it.assets_hint[0], self.cfg.watched_ids())
        self.assertIsNotNone(it.published_at.tzinfo)
        self.assertGreaterEqual(it.magnitude_hint, 0.2)
        self.assertLessEqual(it.magnitude_hint, 0.75 if it.source == "trends:combo" else 0.6)
        self.assertTrue(it.url.startswith("https://"), it.url)
        # 점수기의 '깜짝' 표지('2배'·'3배')와 우연히 겹치지 않는다
        self.assertNotRegex(it.title + " " + it.summary, r"\d배")

    def kv_dump(self) -> str:
        return "\n".join(r["key"] + "=" + r["value"] for r in self.store.db.execute("SELECT key,value FROM kv").fetchall())

    # ---- 보도량 테스트용 DB 채우기 ----
    def add_news(self, aid: str, title: str, publisher: str, at: datetime, weight: float = 1.0, story: Optional[int] = None) -> int:
        it = news(title, publisher=publisher, at=at)
        iid = self.store.add_item(it)
        self.assertIsNotNone(iid)
        sid = story if story is not None else self.store.create_story(it, [])
        self.store.set_item_story(iid, sid)
        self.store.update_story_analysis(sid, "general", 0.0, ents({aid: weight}), 0.0, {})
        return sid

    def add_run(self, at: datetime) -> None:
        self.store.db.execute("INSERT INTO runs(started_at) VALUES(?)", (to_iso(at),))

    def fill_baseline(self, aid: str, now: datetime, days: List[int], per_window: int, runs: bool = True) -> None:
        for d in days:
            for off in (-1, 0, 1):
                we = now - timedelta(days=d) + timedelta(hours=off)
                if runs:
                    self.add_run(we - timedelta(minutes=20))
                for k in range(per_window):
                    self.add_news(aid, "%s 과거 기사 d%d o%d k%d" % (aid, d, off, k), "매체%d" % k, we - timedelta(minutes=30))

    def fill_current(self, aid: str, now: datetime, n: int, weight: float = 1.0) -> None:
        for k in range(n):
            self.add_news(aid, "%s 지금 기사 %d" % (aid, k), "매체%d" % k, now - timedelta(minutes=5 + 5 * k), weight=weight)


# ====================================================================== 순수 함수

class PureFunctionTests(unittest.TestCase):
    def rows(self) -> Dict[str, Dict[str, Any]]:
        out = {}
        for f in ("trends_apewisdom_p1.json", "trends_apewisdom_p2.json"):
            for r in fx(f)["results"]:
                out[r["ticker"]] = r
        return out

    def test_ape_ratio_trigger(self) -> None:
        ev = T.ape_eval([self.rows()["TSLA"]])       # 40건 vs 24시간 전 12건, 37위 → 8위
        self.assertTrue(ev["by_ratio"])
        self.assertEqual(ev["ratio"], 3.33)
        self.assertEqual(ev["level"], 3)             # level = int(ratio)

    def test_ape_rank_trigger_only(self) -> None:
        ev = T.ape_eval([self.rows()["MSFT"]])       # 22건(<30) 이지만 55위 → 17위
        self.assertFalse(ev["by_ratio"])
        self.assertTrue(ev["by_rank"])
        self.assertEqual(ev["level"], 1)

    def test_ape_no_trigger_cases(self) -> None:
        rows = self.rows()
        self.assertEqual(T.ape_eval([rows["NVDA"]])["level"], 0)     # 305 vs 321
        self.assertEqual(T.ape_eval([rows["ASML"]])["level"], 0)     # 117위 → 45위: 20위 밖
        self.assertEqual(T.ape_eval([rows["TSM"]])["level"], 0)      # 순위 하락
        self.assertIsNone(T.ape_eval([]))

    def test_ape_min_mentions_and_floor(self) -> None:
        # 배율은 크지만 언급 29건 → 발화 안 함. 24시간 전 값이 작으면 분모를 10으로 받친다.
        r = {"rank": 30, "ticker": "X", "mentions": 29, "upvotes": 1, "rank_24h_ago": 35, "mentions_24h_ago": 3}
        ev = T.ape_eval([r])
        self.assertEqual(ev["ratio"], 2.9)
        self.assertEqual(ev["level"], 0)
        r["mentions"] = 30
        self.assertEqual(T.ape_eval([r])["level"], 3)
        # 24시간 전 값이 null(순위 밖) 이어도 죽지 않는다
        r2 = {"rank": 15, "ticker": "Y", "mentions": 35, "upvotes": 0, "rank_24h_ago": 0, "mentions_24h_ago": None}
        ev2 = T.ape_eval([r2])
        self.assertEqual(ev2["ratio"], 3.5)
        self.assertFalse(ev2["by_rank"])             # 24시간 전 순위를 모르면 순위 조건은 쓰지 않는다
        self.assertEqual(ev2["level"], 3)

    def test_ape_multi_ticker_sum(self) -> None:
        rows = self.rows()
        ev = T.ape_eval([rows["GOOGL"], rows["GOOG"]])
        self.assertEqual(ev["mentions"], 59)
        self.assertEqual(ev["mentions_24h_ago"], 43)
        self.assertEqual(ev["rank"], 12)
        self.assertEqual(ev["level"], 0)

    def test_stream_stats_real_fixtures(self) -> None:
        busy = T.stream_stats(fx("trends_stocktwits_stream_NVDA.json")["messages"], NOW)
        self.assertEqual(busy["n"], 30)
        self.assertAlmostEqual(busy["velocity"], 29 / busy["span_min"], places=2)    # 29 / (최신-최고참 분)
        self.assertGreater(busy["velocity"], 3.0)
        self.assertEqual((busy["bull"], busy["bear"]), (12, 4))
        self.assertEqual(busy["bull_ratio"], 0.75)
        slow = T.stream_stats(fx("trends_stocktwits_stream_ASML.json")["messages"], NOW)
        self.assertEqual(slow["n"], 30)
        self.assertAlmostEqual(slow["velocity"], 1 / 60.0, places=3)                 # 최근 60분에 1건
        self.assertGreater(slow["span_min"], 60 * 24)

    def test_stream_stats_edge_cases(self) -> None:
        self.assertEqual(T.stream_stats([], NOW)["velocity"], 0.0)
        self.assertIsNone(T.stream_stats([], NOW)["bull_ratio"])
        one = T.stream_stats([{"created_at": to_iso(NOW - timedelta(minutes=3))}], NOW)
        self.assertAlmostEqual(one["velocity"], 1 / 60.0, places=3)
        bad = T.stream_stats([{"created_at": "garbage"}, {"id": 1}], NOW)
        self.assertEqual(bad["n"], 0)
        # 30건이 같은 초에 찍혀도 0 으로 나누지 않는다
        same = T.stream_stats([{"created_at": to_iso(NOW)} for _ in range(30)], NOW)
        self.assertEqual(same["velocity"], 58.0)

    def test_baseline_needs_six_prior_samples_and_clips_spikes(self) -> None:
        base: Dict[str, Any] = {}
        for i in range(6):
            prior, n = T.baseline_update(base, "w12", 0.5)
            self.assertIsNone(prior)
            self.assertEqual(n, i)
        prior, n = T.baseline_update(base, "w12", 6.0)        # 급증 표본
        self.assertAlmostEqual(prior, 0.5, places=4)
        self.assertEqual(n, 6)
        self.assertLessEqual(base["w12"][0], 0.5 + 0.2 * (1.5 - 0.5) + 1e-6)   # 3배까지만 반영
        self.assertNotIn("w13", base)                          # 다른 시간대는 별도
        self.assertEqual(T.baseline_update(base, "w13", 1.0), (None, 0))

    def test_hour_bucket(self) -> None:
        self.assertEqual(T.hour_bucket(NOW, ET), "w12")                                   # 금 12:30 ET
        self.assertEqual(T.hour_bucket(NOW, KST), "e02")                                  # 토 02:30 KST
        self.assertEqual(T.hour_bucket(datetime(2026, 11, 29, 3, 0, tzinfo=UTC), ET), "e22")   # 토 22:00 ET

    def test_hn_keyword(self) -> None:
        self.assertEqual(T.hn_keyword({"id": "NVDA", "name": "Nvidia"}), "nvidia")
        self.assertEqual(T.hn_keyword({"id": "005930", "name": "Samsung Electronics"}), "samsung")
        self.assertEqual(T.hn_keyword({"id": "000660", "name": "SK hynix"}), "sk hynix")
        self.assertEqual(T.hn_keyword({"id": "TSM", "name": "TSMC"}), "tsmc")
        # 표에 없는 종목은 영문명에서 법인 꼬리말을 떼어 만든다
        self.assertEqual(T.hn_keyword({"id": "AVGO", "name": "Broadcom"}), "broadcom")
        self.assertEqual(T.hn_keyword({"id": "042700", "name": "Hanmi Semiconductor"}), "hanmi")
        self.assertEqual(T.hn_keyword({"id": "ZZ", "name": "Foo Bar Holdings Inc."}), "foo bar")
        # 덮어쓰기: 설정 > watchlist 의 hn_keyword > 내장 표
        self.assertEqual(T.hn_keyword({"id": "NVDA", "name": "Nvidia"}, {"NVDA": "GeForce"}), "geforce")
        self.assertEqual(T.hn_keyword({"id": "NVDA", "name": "Nvidia"}, {"NVDA": ""}), "")
        self.assertEqual(T.hn_keyword({"id": "ZZ", "name": "Foo", "hn_keyword": "bar"}), "bar")

    def test_keyword_in_title(self) -> None:
        self.assertTrue(T.keyword_in_title("amd", "AMD unveils new EPYC"))
        self.assertFalse(T.keyword_in_title("amd", "Running amd64 containers on ARM"))
        self.assertFalse(T.keyword_in_title("meta", "Metadata is all you need"))
        self.assertTrue(T.keyword_in_title("sk hynix", "SK  Hynix ships HBM4"))
        self.assertFalse(T.keyword_in_title("", "x"))

    def test_scale_mag_bounds(self) -> None:
        self.assertEqual(T.scale_mag(1.0, 2.0, 8.0), 0.2)
        self.assertEqual(T.scale_mag(2.0, 2.0, 8.0), 0.2)
        self.assertEqual(T.scale_mag(100.0, 2.0, 8.0), 0.6)
        self.assertTrue(0.2 < T.scale_mag(4.0, 2.0, 8.0) < 0.6)
        self.assertEqual(T.scale_mag(4.0, 2.0, 8.0), 0.4)        # 로그 스케일의 중간

    def test_neutral_text(self) -> None:
        self.assertEqual(T.neutral_text("대비 3.3배 (40건), 4.2배, 12배"), "대비 3.3 배 (40건), 4.2 배, 12 배")
        self.assertEqual(T.neutral_text("몇 배"), "몇 배")

    def test_median(self) -> None:
        self.assertEqual(T.median([]), 0.0)
        self.assertEqual(T.median([3, 1, 2]), 2.0)
        self.assertEqual(T.median([1, 2, 3, 10]), 2.5)


# ====================================================================== 1. ApeWisdom

class ApeWisdomTests(TrendsCase):
    def setUp(self) -> None:
        super().setUp()
        self.only("apewisdom")

    def set_tsla(self, mentions: int) -> None:
        for r in self.fake.ape[1]["results"]:
            if r["ticker"] == "TSLA":
                r["mentions"] = mentions

    def test_real_fixture_triggers(self) -> None:
        items = self.run_at(NOW)
        by = {it.assets_hint[0]: it for it in items}
        self.assertEqual(sorted(by), ["MSFT", "TSLA"])
        self.assertEqual(self.fake.count("apewisdom.io"), 2)          # 1~2쪽, 한 번씩
        for it in items:
            self.check_common(it)
            self.assertEqual(it.source, "trends:apewisdom")
            self.assertEqual(it.tier, 5)
            self.assertEqual(it.publisher, "ApeWisdom(Reddit)")
            self.assertIsNone(it.polarity_hint)                       # 관심도는 방향이 아니다
            self.assertLessEqual(it.magnitude_hint, 0.6)
        t = by["TSLA"]
        self.assertEqual(t.title, "테슬라 레딧 언급 급증: 24시간 전 대비 3.3 배 (40건, 순위 8위)")
        self.assertEqual(t.uid, "apewisdom:TSLA:2026-11-27:L3")
        self.assertEqual(t.url, "https://apewisdom.io/stocks/TSLA/")
        self.assertIn("언급 40건(24시간 전 12건)", t.summary)
        self.assertEqual(t.extra["mentions"], 40)
        self.assertEqual(t.extra["ratio"], 3.33)
        m = by["MSFT"]
        self.assertEqual(m.title, "마이크로소프트 레딧 언급 순위 55위 → 17위 (22건, 24시간 전 7건)")
        self.assertEqual(m.uid, "apewisdom:MSFT:2026-11-27:L1")
        self.assertLess(m.magnitude_hint, t.magnitude_hint + 0.2)
        # 원시 통계가 남아 임계값을 점검할 수 있다
        st = self.collector.stats["apewisdom"]
        self.assertEqual(st["NVDA"]["mentions"], 305)
        self.assertEqual(st["GOOGL"]["mentions"], 59)                 # GOOGL+GOOG 합산
        self.assertNotIn("005930", st)                                # 미국 티커만

    def test_second_run_emits_nothing_and_uid_is_stable(self) -> None:
        first = self.run_at(NOW)
        self.assertEqual(len(first), 2)
        self.assertEqual(self.run_at(NOW + timedelta(minutes=30)), [])
        # kv 게이트가 지워져도(예: DB 일부 손실) uid 가 같아서 저장소가 중복을 거른다
        self.store.kv_set("trends:fired", {})
        again = self.run_at(NOW + timedelta(minutes=60), save=False)
        self.assertEqual(sorted(i.uid for i in again), sorted(i.uid for i in first))
        self.assertEqual([i.fingerprint() for i in again], [i.fingerprint() for i in first])
        self.assertEqual([self.store.add_item(i) for i in again], [None, None])

    def test_level_up_refires_level_down_does_not(self) -> None:
        self.assertEqual(len(self.run_at(NOW)), 2)
        self.set_tsla(61)                                             # 61/12 = 5.08 → L5
        up = self.run_at(NOW + timedelta(minutes=30))
        self.assertEqual([i.uid for i in up], ["apewisdom:TSLA:2026-11-27:L5"])
        self.assertIn("5.1 배", up[0].title)
        self.set_tsla(40)                                             # 다시 L3
        self.assertEqual(self.run_at(NOW + timedelta(minutes=60)), [])
        self.set_tsla(61)                                             # 같은 날 같은 단계 재진입
        self.assertEqual(self.run_at(NOW + timedelta(minutes=90)), [])

    def test_new_utc_day_refires_only_after_refire_hours(self) -> None:
        late = datetime(2026, 11, 27, 23, 50, tzinfo=UTC)
        self.assertEqual(len(self.run_at(late)), 2)
        # 자정을 30분 넘겼을 뿐인 같은 사건 → 다시 내지 않는다
        self.assertEqual(self.run_at(late + timedelta(minutes=30)), [])
        # 12시간 넘게 지난 새 날 → 새 uid 로 다시
        nxt = self.run_at(late + timedelta(hours=13))
        self.assertEqual(sorted(i.uid for i in nxt), ["apewisdom:MSFT:2026-11-28:L1", "apewisdom:TSLA:2026-11-28:L3"])

    def test_holiday_rebound_is_not_a_spike_once_we_have_our_own_history(self) -> None:
        def tsla(mentions: int, prev: int) -> None:
            for r in self.fake.ape[1]["results"]:
                if r["ticker"] == "TSLA":
                    r.update({"mentions": mentions, "mentions_24h_ago": prev, "rank": 8, "rank_24h_ago": 8})

        def tsla_items(now: datetime) -> List[Item]:
            self.store.kv_set("trends:fired", {})
            return [i for i in self.run_at(now, save=False) if i.assets_hint == ["TSLA"]]

        # 나흘 동안 TSLA 는 하루 100건 안팎이 평소, 휴일(26일)에는 30건
        for d in (20, 23, 24, 25):
            tsla(100, 95)
            self.assertEqual(tsla_items(datetime(2026, 11, d, 17, 30, tzinfo=UTC)), [])
        tsla(30, 100)
        self.assertEqual(tsla_items(datetime(2026, 11, 26, 17, 30, tzinfo=UTC)), [])
        # 휴일 다음 날: 100건 = '24시간 전의 3.3배'지만 평소 수준 → 급증이 아니다
        tsla(100, 30)
        self.assertEqual(tsla_items(NOW), [])
        st = self.collector.stats["apewisdom"]["TSLA"]
        self.assertEqual((st["ratio"], st["level"], st["typical"], st.get("below_typical")), (3.33, 3, 100.0, True))
        # 평소의 1.5배를 넘으면 낸다
        tsla(160, 30)
        got = tsla_items(NOW + timedelta(minutes=30))
        self.assertEqual([i.uid for i in got], ["apewisdom:TSLA:2026-11-27:L5"])
        self.assertIn("최근 5일의 하루 최대치 중앙값은 100건", got[0].summary)
        self.assertEqual(got[0].extra["typical"], 100.0)
        self.assertEqual(self.store.kv_get("trends:ape:hist")["TSLA"]["2026-11-27"], 160)
        # 기록이 5일 미만인 종목·새 설치에서는 이 조건을 쓰지 않는다(다른 테스트들이 그 경우다). 끌 수도 있다.
        self.set("collectors.trends.apewisdom_typical_mult", 0)
        tsla(100, 30)
        self.assertEqual([i.uid for i in tsla_items(NOW + timedelta(minutes=60))], ["apewisdom:TSLA:2026-11-27:L3"])
        # 기록은 21일치만 남긴다
        self.run_at(NOW + timedelta(days=30), save=False)
        self.assertEqual(sorted(self.store.kv_get("trends:ape:hist")["TSLA"]), ["2026-12-27"])

    def test_page2_failure_is_tolerated_page1_failure_is_not_fatal(self) -> None:
        self.fake.ape[2] = net.FetchError("u", 503, "down")
        self.assertEqual(len(self.run_at(NOW)), 2)
        self.fake.ape[1] = net.FetchError("u", 503, "down")
        self.assertEqual(self.run_at(NOW + timedelta(days=2)), [])
        self.assertIn("error", self.collector.stats["apewisdom"])

    def test_thresholds_are_configurable(self) -> None:
        self.set("collectors.trends.apewisdom_ratio_min", 5.0)
        items = self.run_at(NOW)
        # TSLA 3.3배는 이제 배율 미달 → 순위 조건(37위 → 8위)으로만 걸린다
        self.assertEqual(sorted(i.uid for i in items), ["apewisdom:MSFT:2026-11-27:L1", "apewisdom:TSLA:2026-11-27:L1"])
        tsla = [i for i in items if i.assets_hint == ["TSLA"]][0]
        self.assertEqual(tsla.title, "테슬라 레딧 언급 순위 37위 → 8위 (40건, 24시간 전 12건)")
        self.set("collectors.trends.apewisdom_min_mentions", 50)
        self.set("collectors.trends.apewisdom_ratio_min", 2.0)
        self.store.kv_set("trends:fired", {})
        self.assertEqual(sorted(i.uid for i in self.run_at(NOW, save=False)),
                         ["apewisdom:MSFT:2026-11-27:L1", "apewisdom:TSLA:2026-11-27:L1"])


# ====================================================================== 2. Stocktwits

class StocktwitsTests(TrendsCase):
    def setUp(self) -> None:
        super().setUp()
        self.only("stocktwits")

    def add_trending(self, sym: str, rank: int = 3) -> None:
        self.fake.st_trending["symbols"].insert(0, {"symbol": sym, "trending_score": 9.5, "rank": rank, "watchlist_count": 695524})

    def test_trending_entry_fires_once_after_absence(self) -> None:
        # fixture: TSLA 는 처음부터 목록에 있고 NVDA 는 없다
        for k in range(14):                                           # 6.5시간 동안 30분마다
            self.assertEqual(self.run_at(NOW + timedelta(minutes=30 * k)), [], "k=%d" % k)
        self.add_trending("NVDA")
        t = NOW + timedelta(hours=7)
        items = self.run_at(t)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.check_common(it)
        self.assertEqual(it.source, "trends:stocktwits")
        self.assertEqual(it.assets_hint, ["NVDA"])
        self.assertEqual(it.uid, "stocktwits:trending:NVDA:2026-11-28")
        self.assertEqual(it.title, "엔비디아 Stocktwits 트렌딩 진입 (31개 중 3위)")
        self.assertEqual(it.tier, 5)
        self.assertEqual(it.publisher, "Stocktwits")
        self.assertIsNone(it.polarity_hint)
        self.assertEqual(it.url, "https://stocktwits.com/symbol/NVDA")
        # 계속 목록에 있으면 다시 내지 않는다
        self.assertEqual(self.run_at(t + timedelta(minutes=30)), [])
        self.assertEqual(self.run_at(t + timedelta(minutes=60)), [])
        # 목록에서 빠졌다가 24시간 안에 돌아오면 '진입'이 아니다
        self.fake.st_trending["symbols"].pop(0)
        for k in range(2, 12):
            self.assertEqual(self.run_at(t + timedelta(minutes=60 * k)), [])
        self.add_trending("NVDA")
        self.assertEqual(self.run_at(t + timedelta(hours=12)), [])

    def test_trending_reentry_after_24h_absence_fires_again(self) -> None:
        self.add_trending("NVDA")
        self.assertEqual(self.run_at(NOW), [])                        # 첫 실행: '없었다'고 말할 근거가 없다
        self.fake.st_trending["symbols"].pop(0)
        t = NOW
        for k in range(1, 28):                                        # 27시간 동안 매시간, NVDA 없음
            t = NOW + timedelta(hours=k)
            self.assertEqual(self.run_at(t), [])
        self.add_trending("NVDA", rank=1)
        items = self.run_at(t + timedelta(hours=1))
        self.assertEqual([i.uid for i in items], ["stocktwits:trending:NVDA:2026-11-28"])

    def test_trending_cold_start_short_history_and_gap(self) -> None:
        # 기록이 6시간이 안 되면 내지 않는다
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.run_at(NOW + timedelta(minutes=30)), [])
        self.add_trending("NVDA")
        self.assertEqual(self.run_at(NOW + timedelta(minutes=60)), [])
        # 맥이 30시간 꺼져 있다 켜진 직후(기록 초기화) 새로 보인 종목도 내지 않는다
        self.add_trending("AMD")
        self.assertEqual(self.run_at(NOW + timedelta(hours=31)), [])
        st = self.store.kv_get("trends:st:trending")
        self.assertEqual(sorted(st["seen"]), ["AMD", "NVDA", "TSLA"])

    def build_baseline(self, days: List[int], sym_streams: Dict[str, Any]) -> None:
        for d in days:
            t = datetime(2026, 11, d, 17, 30, tzinfo=UTC)             # 평일 12:30 ET
            self.fake.streams = {s: f(t) for s, f in sym_streams.items()}
            self.assertEqual(self.run_at(t), [], "day %d" % d)

    def test_velocity_spike_vs_same_hour_baseline(self) -> None:
        normal = lambda t: msgs(t, 30, 58.0, bull=3, bear=3)          # 분당 0.5건
        self.build_baseline([19, 20, 23, 24, 25, 26], {"NVDA": normal, "AMD": normal, "MU": normal, "TSLA": normal})
        self.fake.streams = {
            "NVDA": msgs(NOW, 30, 5.0, bull=15, bear=3),              # 분당 5.8건, 낙관 83%
            "AMD": msgs(NOW, 30, 5.0, bull=2, bear=10),               # 비관 83%
            "MU": msgs(NOW, 30, 5.0, bull=5, bear=4),                 # 태그 9건 → 방향 없음
            "TSLA": msgs(NOW, 30, 30.0),                              # 분당 0.97건 = 1.9배 → 미달
        }
        items = self.run_at(NOW)
        by = {it.assets_hint[0]: it for it in items}
        self.assertEqual(sorted(by), ["AMD", "MU", "NVDA"])
        for it in items:
            self.check_common(it)
            self.assertEqual(it.source, "trends:stocktwits")
            self.assertEqual(it.tier, 5)
            self.assertIn("bull_ratio", it.extra)
            self.assertGreaterEqual(it.extra["ratio"], 3.0)
        n = by["NVDA"]
        self.assertEqual(n.title, "엔비디아 Stocktwits 게시 속도 급증: 평소 같은 시간대의 11.6 배 (분당 5.8건)")
        self.assertEqual(n.uid, "stocktwits:velocity:NVDA:2026-11-27:L9")
        self.assertEqual(n.polarity_hint, 0.3)
        self.assertAlmostEqual(n.extra["bull_ratio"], 0.833, places=3)
        self.assertAlmostEqual(n.extra["baseline_per_min"], 0.5, places=3)
        self.assertEqual(by["AMD"].polarity_hint, -0.3)
        self.assertIsNone(by["MU"].polarity_hint)
        self.assertAlmostEqual(by["MU"].extra["bull_ratio"], 0.556, places=3)
        st = self.collector.stats["stocktwits"]["streams"]
        self.assertEqual(st["TSLA"]["samples"], 6)
        self.assertAlmostEqual(st["TSLA"]["ratio"], 1.93, places=1)
        self.assertEqual(st["NVDA"]["bucket"], "w12")
        # 같은 시간대에 다시 돌아도(11분 뒤) 같은 단계는 다시 내지 않는다
        later = NOW + timedelta(minutes=11)
        self.fake.streams = {"NVDA": msgs(later, 30, 5.0, bull=15, bear=3)}
        self.assertEqual(self.run_at(later), [])
        # 급증 표본이 기준선을 망가뜨리지 않았다(3배까지만 반영)
        base = self.store.kv_get("trends:st:base")
        self.assertLess(base["NVDA"]["w12"][0], 1.0)

    def test_no_fire_before_six_samples_or_in_other_hour_bucket(self) -> None:
        normal = lambda t: msgs(t, 30, 58.0)
        self.build_baseline([20, 23, 24, 25, 26], {"NVDA": normal})   # 표본 5개
        self.fake.streams = {"NVDA": msgs(NOW, 30, 5.0)}
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.collector.stats["stocktwits"]["streams"]["NVDA"]["samples"], 5)
        self.assertIsNone(self.collector.stats["stocktwits"]["streams"]["NVDA"]["baseline"])
        # 다른 시간대(13시 ET)는 기준선이 따로다
        t = NOW + timedelta(minutes=40)
        self.fake.streams = {"NVDA": msgs(t, 30, 5.0)}
        self.assertEqual(self.run_at(t), [])
        self.assertEqual(self.collector.stats["stocktwits"]["streams"]["NVDA"]["bucket"], "w13")

    @staticmethod
    def sparse(t: datetime, recent: int) -> List[Dict[str, Any]]:
        """한산한 종목의 실제 모양: 최근 30건이 이틀에 걸쳐 있고 그중 recent 건만 최근 50분 안."""
        old = msgs(t, 30 - recent, 60.0 * 40, newest_age_min=120.0)
        return msgs(t, recent, 50.0) + old

    def test_quiet_symbol_does_not_fire_on_tiny_counts(self) -> None:
        self.build_baseline([19, 20, 23, 24, 25, 26], {"ASML": lambda t: self.sparse(t, 2)})    # 시간당 2건
        self.fake.streams = {"ASML": self.sparse(NOW, 8)}             # 시간당 8건 = 4배지만 분당 0.2건 미만
        self.assertEqual(self.run_at(NOW), [])
        st = self.collector.stats["stocktwits"]["streams"]["ASML"]
        self.assertAlmostEqual(st["velocity_per_min"], 8 / 60.0, places=3)
        self.assertAlmostEqual(st["ratio"], 4.0, places=1)

    def test_quiet_symbol_floor_is_configurable(self) -> None:
        self.set("collectors.trends.stocktwits_min_velocity", 0.1)
        self.build_baseline([19, 20, 23, 24, 25, 26], {"ASML": lambda t: self.sparse(t, 2)})
        self.fake.streams = {"ASML": self.sparse(NOW, 8)}
        items = self.run_at(NOW)
        self.assertEqual([i.uid for i in items], ["stocktwits:velocity:ASML:2026-11-27:L4"])
        self.assertIsNone(items[0].polarity_hint)
        self.assertIn("낙관·비관 태그 없음", items[0].summary)

    def test_real_stream_fixtures_record_stats(self) -> None:
        self.fake.streams = {"NVDA": fx("trends_stocktwits_stream_NVDA.json"), "ASML": fx("trends_stocktwits_stream_ASML.json")}
        self.assertEqual(self.run_at(NOW), [])                        # 기준선이 없으니 첫날은 조용하다
        st = self.collector.stats["stocktwits"]
        self.assertGreater(st["streams"]["NVDA"]["velocity_per_min"], 3.0)
        self.assertEqual(st["streams"]["NVDA"]["bull_ratio"], 0.75)
        self.assertLess(st["streams"]["ASML"]["velocity_per_min"], 0.05)
        self.assertEqual(st["trending"]["watched_present"], ["TSLA"])
        self.assertEqual(st["calls_last_hour"], 13)                   # 트렌딩 1 + 미국 관심 종목 12

    def test_never_stores_or_forwards_bodies_or_usernames(self) -> None:
        normal = lambda t: msgs(t, 30, 58.0, bull=3, bear=3)
        self.build_baseline([19, 20, 23, 24, 25, 26], {"NVDA": normal})
        self.fake.streams = {"NVDA": msgs(NOW, 30, 5.0, bull=15, bear=3)}
        items = self.run_at(NOW)
        self.assertEqual(len(items), 1)
        blob = json.dumps([[i.title, i.summary, i.url, i.extra, i.uid] for i in items], ensure_ascii=False)
        blob += self.kv_dump()
        blob += "\n".join(str(tuple(r)) for r in self.store.db.execute("SELECT * FROM items").fetchall())
        self.assertNotIn(SECRET_BODY, blob)
        self.assertNotIn(SECRET_USER, blob)

    def test_call_budget_40_per_hour(self) -> None:
        self.set("collectors.trends.stocktwits_min_gap_min", 0)
        for k in range(4):                                            # 한 시간에 4번 강제로 돌려도
            self.run_at(NOW + timedelta(minutes=15 * k))
        self.assertEqual(self.fake.count("api.stocktwits.com"), 40)   # 13+13+13+1
        self.assertEqual(self.collector.stats["stocktwits"]["skipped_for_budget"], 12)
        # 한 시간이 지나면 다시 쓴다
        self.run_at(NOW + timedelta(minutes=61))
        self.assertEqual(self.fake.count("api.stocktwits.com"), 53)

    def test_default_cadence_stays_under_budget(self) -> None:
        for k in range(48):                                           # 24시간, 30분 주기
            self.run_at(NOW + timedelta(minutes=30 * k))
        self.assertEqual(self.fake.count("api.stocktwits.com"), 48 * 13)   # 시간당 26회
        self.assertNotIn("skipped_for_budget", self.collector.stats["stocktwits"])

    def test_forced_rerun_does_not_double_count_baseline(self) -> None:
        self.fake.streams = {"NVDA": msgs(NOW, 30, 58.0)}
        self.run_at(NOW)
        self.run_at(NOW + timedelta(minutes=2))                       # 강제 재실행
        self.assertEqual(self.store.kv_get("trends:st:base")["NVDA"]["w12"][1], 1)
        self.assertEqual(self.fake.count("api.stocktwits.com"), 13 + 1)    # 두 번째는 트렌딩만

    def test_rate_limited_stops_cycle_and_warns(self) -> None:
        self.fake.streams = {s: net.FetchError("u", 429, "rate limited") for s in ("NVDA", "MU", "AMD", "TSM", "AVGO", "ASML", "MSFT", "GOOGL", "AMZN", "META", "AAPL", "TSLA")}
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.fake.count("api.stocktwits.com"), 2)    # 트렌딩 + 첫 종목에서 중단
        self.assertTrue(any("429" in n for n in self.notes))

    def test_everything_failing_counts_as_source_failure(self) -> None:
        self.fake.fail["api.stocktwits.com"] = net.FetchError("u", None, "timeout")
        self.assertEqual(self.run_at(NOW), [])
        self.assertIn("error", self.collector.stats["stocktwits"])
        self.assertEqual(self.store.kv_get("trends:fail")["stocktwits"], 1)


# ====================================================================== 3. Yahoo trending

class YahooTests(TrendsCase):
    def setUp(self) -> None:
        super().setUp()
        self.only("yahoo")

    def test_entry_logic(self) -> None:
        for k in range(13):
            self.assertEqual(self.run_at(NOW + timedelta(minutes=30 * k)), [])
        self.assertEqual(self.fake.count("query1.finance.yahoo.com"), 13)          # 실행당 1회
        self.assertEqual(self.collector.stats["yahoo"]["watched_present"],
                         ["AAPL", "AMD", "AMZN", "GOOGL", "META", "MSFT", "MU", "NVDA", "TSLA"])
        self.fake.yahoo["finance"]["result"][0]["quotes"].insert(1, {"symbol": "AVGO"})
        t = NOW + timedelta(hours=6, minutes=30)
        items = self.run_at(t)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.check_common(it)
        self.assertEqual(it.source, "trends:yahoo")
        self.assertEqual(it.title, "브로드컴 야후 파이낸스 트렌딩 진입 (26개 중 2위)")
        self.assertEqual(it.uid, "yahoo:trending:AVGO:2026-11-28")
        self.assertEqual(it.tier, 5)
        self.assertEqual(it.publisher, "Yahoo Trending")
        self.assertIsNone(it.polarity_hint)
        self.assertEqual(self.run_at(t + timedelta(minutes=30)), [])

    def test_multi_ticker_asset_uses_best_rank_and_bad_payload_is_isolated(self) -> None:
        self.run_at(NOW)
        self.assertIn("GOOGL", self.store.kv_get("trends:yahoo:trending")["seen"])   # GOOGL·GOOG 둘 다 있어도 한 종목
        self.fake.yahoo = {"finance": {"result": None, "error": {"code": "x"}}}
        self.assertEqual(self.run_at(NOW + timedelta(minutes=30)), [])


# ====================================================================== 4. Hacker News

class HackerNewsTests(TrendsCase):
    T0 = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)      # fixture 의 355점 글(04:31Z)이 12시간 안에 드는 시각

    def setUp(self) -> None:
        super().setUp()
        self.only("hackernews")

    def test_count_spike_and_hot_story(self) -> None:
        self.fake.hn_base = {"nvidia": 14, "micron": 28}              # 14일 평균 하루 1.0건 / 2.0건
        self.fake.hn_count = {"nvidia": fx("trends_hn_count_nvidia.json")["nbHits"], "micron": 5}   # 12건 / 5건(2.5배)
        self.fake.hn_hot = {"nvidia": fx("trends_hn_hot_nvidia.json")["hits"]}
        items = self.run_at(self.T0)
        self.assertEqual(sorted(i.uid for i in items), ["hackernews:count:NVDA:2026-11-25:L9", "hackernews:hot:NVDA:50638503"])
        for it in items:
            self.check_common(it)
            self.assertEqual(it.source, "trends:hackernews")
            self.assertEqual(it.tier, 4)
            self.assertEqual(it.publisher, "Hacker News")
            self.assertEqual(it.assets_hint, ["NVDA"])
        cnt = [i for i in items if ":count:" in i.uid][0]
        self.assertEqual(cnt.title, "엔비디아 해커뉴스 글 급증: 24시간 12건 (14일 평균 하루 1.0건의 12.0 배)")
        self.assertIsNone(cnt.polarity_hint)
        self.assertEqual(cnt.extra["count_24h"], 12)
        hot = [i for i in items if ":hot:" in i.uid][0]
        self.assertEqual(hot.title, "엔비디아 해커뉴스 화제 글: 355점·댓글 80개")
        self.assertIn("Show HN: Old Nvidia and ATI tech demos, running again in the browser", hot.summary)
        self.assertIn("https://news.ycombinator.com/item?id=50638503", hot.summary)
        self.assertEqual(hot.url, "https://news.ycombinator.com/item?id=50638503")
        self.assertEqual(hot.polarity_hint, 0.0)                      # 남의 제목으로 방향을 지어내지 않게
        # 12시간보다 오래된 글(292점, 1714점)은 서버 필터가 무시됐더라도 내지 않는다
        self.assertNotIn("Jensen Huang Reinstated", " ".join(i.summary for i in items))
        self.assertEqual(self.collector.stats["hackernews"]["MU"], {"kw": "micron", "count_24h": 5, "mean_14d": 2.0, "ratio": 2.5, "hot": 0})
        # 질의: 종목 15개 × (14일 기준 1 + 24시간 건수 1 + 화제 글 1)
        self.assertEqual(self.fake.count("hn.algolia.com"), 45)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.fake.calls[0]).query)
        self.assertEqual(q["restrictSearchableAttributes"], ["title"])

    def test_baseline_cached_per_day_and_no_duplicates(self) -> None:
        self.fake.hn_base = {"nvidia": 14}
        self.fake.hn_count = {"nvidia": 12}
        self.fake.hn_hot = {"nvidia": fx("trends_hn_hot_nvidia.json")["hits"]}
        self.assertEqual(len(self.run_at(self.T0)), 2)
        self.assertEqual(self.run_at(self.T0 + timedelta(minutes=30)), [])
        self.assertEqual(self.fake.count("hn.algolia.com"), 45 + 30)   # 둘째 실행은 기준선을 다시 묻지 않는다
        self.assertEqual(self.store.kv_get("trends:hn:base")["NVDA"], {"date": "2026-11-25", "kw": "nvidia", "mean": 1.0, "n14": 14})
        # 다음 날에는 기준선을 새로 센다
        self.run_at(self.T0 + timedelta(days=1), save=False)
        self.assertEqual(self.fake.count("hn.algolia.com"), 45 + 30 + 45)

    def test_hot_story_is_emitted_once_even_across_midnight(self) -> None:
        t1 = datetime(2026, 11, 25, 23, 30, tzinfo=UTC)
        story = {"objectID": "777", "title": "Tesla recalls every Cybertruck", "points": 410, "num_comments": 250,
                 "created_at_i": int((t1 - timedelta(hours=1)).timestamp())}
        self.fake.hn_hot = {"tesla": [story]}
        first = self.run_at(t1)
        self.assertEqual([i.uid for i in first], ["hackernews:hot:TSLA:777"])
        self.assertEqual(first[0].polarity_hint, 0.0)
        story["points"] = 900
        self.assertEqual(self.run_at(t1 + timedelta(hours=1)), [])    # 날짜가 바뀌어도 같은 글은 한 번만
        self.store.kv_set("trends:fired", {})
        again = self.run_at(t1 + timedelta(hours=2), save=False)
        self.assertEqual([self.store.add_item(i) for i in again], [None])

    def test_trigger_rules(self) -> None:
        self.fake.hn_base = {"nvidia": 14, "micron": 0, "tsmc": 0, "amd": 70, "broadcom": 28}
        self.fake.hn_count = {
            "nvidia": 4,       # 4배지만 5건 미만
            "micron": 5,       # 평소 0건 → 5건
            "tsmc": 4,         # 평소 0건이어도 5건 미만
            "amd": 14,         # 하루 5건이 평소 → 2.8배
            "broadcom": 6,     # 하루 2건이 평소 → 3배
        }
        items = self.run_at(self.T0)
        self.assertEqual(sorted(i.assets_hint[0] for i in items), ["AVGO", "MU"])
        mu = [i for i in items if i.assets_hint == ["MU"]][0]
        self.assertEqual(mu.title, "마이크론 해커뉴스 글 급증: 24시간 5건 (14일 평균 하루 0.0건)")
        self.assertEqual(mu.uid, "hackernews:count:MU:2026-11-25:L5")
        self.assertEqual([i for i in items if i.assets_hint == ["AVGO"]][0].uid, "hackernews:count:AVGO:2026-11-25:L3")

    def test_hot_story_requires_whole_word_in_title_and_points(self) -> None:
        ts = int((self.T0 - timedelta(hours=2)).timestamp())
        self.fake.hn_hot = {"amd": [
            {"objectID": "1", "title": "Running amd64 containers on Apple Silicon", "points": 500, "num_comments": 1, "created_at_i": ts},
            {"objectID": "2", "title": "AMD unveils Zen 7", "points": 149, "num_comments": 1, "created_at_i": ts},
            {"objectID": "3", "title": "AMD unveils Zen 7 (official)", "points": 150, "num_comments": 12, "created_at_i": ts},
        ]}
        items = self.run_at(self.T0)
        self.assertEqual([i.uid for i in items], ["hackernews:hot:AMD:3"])

    def test_keyword_overrides_from_settings(self) -> None:
        self.set("collectors.trends.hn_keywords", {"NVDA": "geforce", "AAPL": ""})
        self.run_at(self.T0)
        kws = set(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["query"][0] for u in self.fake.calls)
        self.assertIn("geforce", kws)
        self.assertNotIn("nvidia", kws)
        self.assertNotIn("apple", kws)                                # 빈 문자열이면 그 종목은 건너뛴다
        self.assertEqual(kws, {"geforce", "micron", "amd", "tsmc", "broadcom", "asml", "samsung", "sk hynix", "hanmi",
                               "microsoft", "google", "amazon", "meta", "tesla"})

    def test_all_queries_failing_is_a_source_failure(self) -> None:
        self.fake.fail["hn.algolia.com"] = net.FetchError("u", 500, "x")
        self.assertEqual(self.run_at(self.T0), [])
        self.assertIn("error", self.collector.stats["hackernews"])


# ====================================================================== 5. 보도량(우리 DB)

class CoverageTests(TrendsCase):
    def setUp(self) -> None:
        super().setUp()
        self.only("coverage")

    def test_spike_vs_similar_hours_of_previous_three_days(self) -> None:
        self.fill_baseline("NVDA", NOW, [1, 2, 3], per_window=2)      # 9개 구간, 각 2건
        self.fill_current("NVDA", NOW, 9)
        items = self.run_at(NOW)
        self.assertEqual(self.fake.calls, [])                         # 네트워크를 쓰지 않는다
        self.assertEqual(len(items), 1)
        it = items[0]
        self.check_common(it)
        self.assertEqual(it.source, "trends:coverage")
        self.assertEqual(it.tier, 1)
        self.assertEqual(it.publisher, "보도량")
        self.assertEqual(it.assets_hint, ["NVDA"])
        self.assertEqual(it.title, "엔비디아 보도량 급증: 최근 1시간 9건, 평소 같은 시간대의 4.5 배 (매체 9곳)")
        self.assertEqual(it.uid, "coverage:NVDA:2026-11-27:L4")
        self.assertIsNone(it.polarity_hint)
        self.assertEqual(it.extra["count_60m"], 9)
        self.assertEqual(it.extra["baseline_median"], 2.0)
        self.assertEqual(it.extra["coverage"], 9)
        self.assertNotIn("지금 기사", it.summary)                      # 남의 기사 제목은 요약에 섞지 않는다
        self.assertEqual(self.collector.stats["coverage"]["NVDA"], {"count_60m": 9, "baseline_median": 2.0, "windows": 9, "ratio": 4.5})
        # 30분 뒤 같은 단계 → 다시 내지 않는다
        self.assertEqual(self.run_at(NOW + timedelta(minutes=5)), [])

    def test_needs_eight_items_and_three_times_baseline(self) -> None:
        self.fill_baseline("NVDA", NOW, [1, 2, 3], per_window=2)
        self.fill_current("NVDA", NOW, 7)                             # 3.5배지만 8건 미만
        self.assertEqual(self.run_at(NOW), [])
        self.fill_baseline("MU", NOW, [1, 2, 3], per_window=4)
        self.fill_current("MU", NOW, 11)                              # 11건이지만 2.75배
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.collector.stats["coverage"]["MU"]["ratio"], 2.75)

    def test_no_baseline_without_collection_history(self) -> None:
        # 지난 사흘 그 시간대에 수집이 돌지 않았다(runs 없음) → '평소 0건'으로 보지 않고 판단을 미룬다
        self.fill_baseline("NVDA", NOW, [1, 2, 3], per_window=0, runs=False)
        self.fill_current("NVDA", NOW, 12)
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.collector.stats["coverage"]["NVDA"]["windows"], 0)
        # 수집은 돌았고 기사가 0건이었다면 평소 0건이 맞다 → 발화
        for d in (1, 2, 3):
            self.add_run(NOW - timedelta(days=d, minutes=15))
        items = self.run_at(NOW)
        self.assertEqual([i.uid for i in items], ["coverage:NVDA:2026-11-27:L9"])

    def test_same_outlet_same_title_counts_once_and_weak_mentions_are_ignored(self) -> None:
        self.fill_baseline("NVDA", NOW, [1, 2, 3], per_window=1)
        self.fill_current("NVDA", NOW, 4)
        for k in range(6):                                            # 같은 매체·같은 제목이 여러 경로로 6번
            self.add_news("NVDA", "엔비디아 같은 기사", "연합뉴스", NOW - timedelta(minutes=10 + k))
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.collector.stats["coverage"]["NVDA"]["count_60m"], 5)
        # 종목 피드 힌트뿐인 약한 언급(가중치 0.4)은 세지 않는다
        self.fill_baseline("AMD", NOW, [1, 2, 3], per_window=1)
        self.fill_current("AMD", NOW, 12, weight=0.4)
        self.assertEqual(self.run_at(NOW), [])

    def test_weekday_compares_with_weekdays_only(self) -> None:
        mon = datetime(2026, 11, 23, 17, 30, tzinfo=UTC)              # 월 12:30 ET
        self.fill_baseline("NVDA", mon, [1, 2], per_window=20)        # 토·일: 비교 대상이 아니다
        self.fill_baseline("NVDA", mon, [3, 4, 5], per_window=1)      # 금·목·수
        self.fill_current("NVDA", mon, 8)
        items = self.run_at(mon)
        self.assertEqual([i.uid for i in items], ["coverage:NVDA:2026-11-23:L8"])
        self.assertEqual(self.collector.stats["coverage"]["NVDA"], {"count_60m": 8, "baseline_median": 1.0, "windows": 9, "ratio": 8.0})

    def test_korean_ticker_uses_seoul_calendar(self) -> None:
        t = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)                  # 목 10:00 KST
        self.fill_baseline("005930", t, [1, 2, 3], per_window=3)
        self.fill_current("005930", t, 10)
        items = self.run_at(t)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].assets_hint, ["005930"])
        self.assertTrue(items[0].title.startswith("삼성전자 보도량 급증: 최근 1시간 10건, 평소 같은 시간대의 3.3 배"))

    def test_counts_by_publish_time_not_fetch_time(self) -> None:
        # 맥이 자다 깨어 6시간 전 기사 20건을 한꺼번에 받아도(저장 시각은 지금) 급증이 아니다
        self.fill_baseline("NVDA", NOW, [1, 2, 3], per_window=1)
        for k in range(20):
            self.add_news("NVDA", "밀린 기사 %d" % k, "매체%d" % k, NOW - timedelta(hours=6, minutes=k))
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.collector.stats["coverage"]["NVDA"]["count_60m"], 0)


# ====================================================================== 결합·격리·스위치

class ComboAndIsolationTests(TrendsCase):
    def hot_tesla(self, now: datetime, oid: str = "4242") -> Dict[str, Any]:
        return {"objectID": oid, "title": "Tesla FSD v15 drives coast to coast", "points": 600, "num_comments": 300,
                "created_at_i": int((now - timedelta(hours=1)).timestamp())}

    def test_two_sources_same_run_emit_combo(self) -> None:
        self.only("apewisdom", "hackernews")
        self.fake.hn_hot = {"tesla": [self.hot_tesla(NOW)]}
        items = self.run_at(NOW)
        by_src: Dict[str, List[Item]] = {}
        for it in items:
            self.check_common(it)
            by_src.setdefault(it.source, []).append(it)
        self.assertEqual(sorted(by_src), ["trends:apewisdom", "trends:combo", "trends:hackernews"])
        self.assertEqual(len(by_src["trends:combo"]), 1)              # MSFT 는 출처가 하나뿐 → 결합 없음
        combo = by_src["trends:combo"][0]
        self.assertEqual(combo.assets_hint, ["TSLA"])
        self.assertEqual(combo.uid, "combo:TSLA:2026-11-27:n2")
        self.assertEqual(combo.title, "테슬라 관심 쏠림: 해커뉴스·레딧 2곳에서 동시 포착")
        self.assertIn("해커뉴스 화제 글 600점; 레딧 언급 3.3 배", combo.summary)
        self.assertEqual(items[0].source, "trends:combo")             # 결합 항목이 맨 앞(먼저 채점되도록)
        self.assertEqual(sorted(combo.extra["sources"]), ["apewisdom", "hackernews"])
        self.assertIsNone(combo.polarity_hint)
        singles = [i.magnitude_hint for i in items if i.assets_hint == ["TSLA"] and i.source != "trends:combo"]
        self.assertGreater(combo.magnitude_hint, max(singles))
        self.assertLessEqual(combo.magnitude_hint, 0.75)
        self.assertEqual(combo.tier, 3)                               # 해커뉴스(4)+소셜(5) → 한 단계 상향
        self.assertNotIn("FSD", combo.title + combo.summary)          # 결합 문구에는 남의 글 제목을 넣지 않는다
        # 다음 실행: 아무것도 다시 나오지 않는다
        self.assertEqual(self.run_at(NOW + timedelta(minutes=30)), [])

    def test_combo_across_runs_within_window_then_expires(self) -> None:
        self.only("apewisdom")
        self.assertEqual(sorted(i.assets_hint[0] for i in self.run_at(NOW)), ["MSFT", "TSLA"])
        self.only("hackernews")
        t = NOW + timedelta(minutes=60)
        self.fake.hn_hot = {"tesla": [self.hot_tesla(t)]}
        items = self.run_at(t)
        self.assertEqual(sorted(i.source for i in items), ["trends:combo", "trends:hackernews"])
        # 기억 창(120분)이 지난 뒤의 새 신호는 혼자다
        t2 = NOW + timedelta(hours=5)
        self.fake.hn_hot = {"tesla": [self.hot_tesla(t2, "4243")]}
        items = self.run_at(t2)
        self.assertEqual([i.source for i in items], ["trends:hackernews"])

    def test_third_source_upgrades_combo_and_combo_can_be_switched_off(self) -> None:
        self.only("apewisdom", "hackernews", "coverage")
        self.fake.hn_hot = {"tesla": [self.hot_tesla(NOW)]}
        self.assertEqual([i.uid for i in self.run_at(NOW) if i.source == "trends:combo"], ["combo:TSLA:2026-11-27:n2"])
        t = NOW + timedelta(minutes=30)
        self.fill_baseline("TSLA", t, [1, 2, 3], per_window=1)
        self.fill_current("TSLA", t, 9)
        items = self.run_at(t)
        self.assertEqual(sorted(i.uid for i in items), ["combo:TSLA:2026-11-27:n3", "coverage:TSLA:2026-11-27:L9"])
        combo = [i for i in items if i.source == "trends:combo"][0]
        self.assertEqual(combo.magnitude_hint, 0.75)
        self.assertEqual(combo.tier, 1)                               # 보도량(우리 DB 집계)이 끼면 1등급
        self.assertEqual(combo.extra["coverage"], 9)
        # 결합을 끄면 개별 신호만
        self.store.kv_set("trends:fired", {})
        self.set("collectors.trends.combo", False)
        again = self.run_at(t + timedelta(minutes=30), save=False)
        self.assertNotIn("trends:combo", [i.source for i in again])

    def test_one_source_failing_does_not_block_others_and_warns_on_third_failure(self) -> None:
        self.only("apewisdom", "yahoo", "hackernews")
        self.fake.fail["apewisdom.io"] = net.FetchError("u", 503, "down")
        self.fake.hn_hot = {"tesla": [self.hot_tesla(NOW)]}
        items = self.run_at(NOW)
        self.assertEqual([i.source for i in items], ["trends:hackernews"])
        self.assertIn("error", self.collector.stats["apewisdom"])
        self.assertEqual(self.notes, [])
        self.run_at(NOW + timedelta(minutes=30))
        self.assertEqual(self.notes, [])
        self.run_at(NOW + timedelta(minutes=60))
        self.assertEqual(len(self.notes), 1)                          # 연속 3회째에 한 번만
        self.assertIn("ApeWisdom", self.notes[0])
        self.run_at(NOW + timedelta(minutes=90))
        self.assertEqual(len(self.notes), 1)
        del self.fake.fail["apewisdom.io"]
        self.assertEqual(sorted(i.source for i in self.run_at(NOW + timedelta(minutes=120))),
                         ["trends:apewisdom", "trends:apewisdom", "trends:combo"])
        self.assertEqual(self.store.kv_get("trends:fail")["apewisdom"], 0)

    def test_every_source_is_switchable_and_all_off_makes_no_requests(self) -> None:
        self.only()
        self.assertEqual(self.run_at(NOW), [])
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.collector.stats, {s: "off" for s in SUBS})
        for sub, host in (("apewisdom", "apewisdom.io"), ("stocktwits", "api.stocktwits.com"),
                          ("yahoo", "query1.finance.yahoo.com"), ("hackernews", "hn.algolia.com")):
            self.fake.calls = []
            self.only(sub)
            self.run_at(NOW + timedelta(hours=2), save=False)
            self.assertEqual(set(self.fake.hosts()), {host}, sub)

    def test_defaults_naver_off_others_on(self) -> None:
        # 기본 설정 그대로: 네이버(robots.txt 가 Disallow: /)에는 요청하지 않는다
        self.run_at(NOW)
        hosts = set(self.fake.hosts())
        self.assertEqual(hosts, {"apewisdom.io", "api.stocktwits.com", "query1.finance.yahoo.com", "hn.algolia.com"})
        self.assertEqual(self.collector.stats["naver"], "off")
        self.assertEqual(self.collector.name, "trends")
        self.assertEqual(self.collector.interval_min, 30)
        ctx = RunContext(self.cfg, self.store, now=NOW)
        self.assertTrue(self.collector.enabled(ctx))
        self.assertEqual(self.collector.interval(ctx), 30)
        self.assertEqual(self.store.kv_get("trends:last_stats")["at"], to_iso(NOW))

    def test_registered_in_collector_list(self) -> None:
        from radar.collectors import ALL_COLLECTORS
        self.assertIn(T.TrendsCollector, ALL_COLLECTORS)


# ====================================================================== (선택) 네이버 — 켰을 때만

class NaverOptInTests(TrendsCase):
    def setUp(self) -> None:
        super().setUp()
        self.only("naver")

    @staticmethod
    def posts(now: datetime, n: int, span_min: float) -> List[str]:
        newest = now.astimezone(KST) - timedelta(minutes=1)
        return [(newest - timedelta(minutes=span_min * i / float(n - 1))).strftime("%Y-%m-%dT%H:%M:%S") for i in range(n)]   # KST, 오프셋 없음

    def test_discussion_velocity_and_search_rank_when_enabled(self) -> None:
        days = [datetime(2026, 11, d, 1, 0, tzinfo=UTC) for d in (18, 19, 20, 23, 24, 25)]       # 평일 10:00 KST
        self.fake.naver_top = ["035420", "000660"] + ["%06d" % i for i in range(1, 30)]          # 005930 은 순위 밖
        for t in days:
            self.fake.naver_posts = {"005930": self.posts(t, 100, 95.0)}                         # 시간당 63건
            self.assertEqual(self.run_at(t), [])
        t = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
        self.fake.naver_posts = {"005930": self.posts(t, 100, 20.0)}                             # 시간당 297건
        items = self.run_at(t)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.check_common(it)
        self.assertEqual(it.source, "trends:naver")
        self.assertEqual(it.assets_hint, ["005930"])
        self.assertEqual(it.uid, "naver:discussion:005930:2026-11-26:L4")
        self.assertIn("삼성전자 네이버 종목토론 글 급증", it.title)
        self.assertEqual(set(self.fake.hosts()), {"m.stock.naver.com"})
        # 인기검색 10위권 '진입'(직전 폴링이 3시간 안이어야 판단한다)
        self.run_at(t + timedelta(hours=2))
        self.fake.naver_top = ["005930"] + self.fake.naver_top
        t2 = t + timedelta(hours=4)
        self.fake.naver_posts = {}
        items = self.run_at(t2)
        self.assertEqual([i.uid for i in items], ["naver:searchtop:005930:2026-11-26"])
        self.assertEqual(items[0].title, "삼성전자 네이버 인기검색 10위권 진입 (현재 1위)")
        blob = json.dumps([[i.title, i.summary, i.extra] for i in items], ensure_ascii=False) + self.kv_dump()
        self.assertNotIn(SECRET_BODY, blob)
        self.assertNotIn(SECRET_USER, blob)


# ====================================================================== 파이프라인 연결

class PipelineIntegrationTests(TrendsCase):
    def test_items_flow_through_ingest_analyze_decide(self) -> None:
        self.only("apewisdom", "coverage")
        self.fill_baseline("TSLA", NOW, [1, 2, 3], per_window=1)
        self.fill_current("TSLA", NOW, 9)
        with freeze_time(NOW):
            items = self.run_at(NOW, save=False)
            self.assertEqual(sorted(i.source for i in items), ["trends:apewisdom", "trends:apewisdom", "trends:combo", "trends:coverage"])
            pipe = Pipeline(self.cfg, self.store)
            touched = pipe.ingest(items)
            self.assertEqual(len(touched), 4)                         # 항목 하나가 스토리 하나
            analyzed = pipe.analyze(touched)
            scores: Dict[str, float] = {}
            for sid, (ctx, impacts) in analyzed.items():
                row = self.store.story_items(sid)[0]
                self.assertEqual(ctx.event_type, "trend_spike")
                self.assertEqual(ctx.kind, KIND_TREND)
                self.assertTrue(impacts, row["source"])
                top = impacts[0]
                self.assertEqual(top.direction, 0.0, row["title"])    # 관심도는 방향이 아니다
                self.assertEqual(ctx.surprise, 0.0, row["title"])     # 배율 숫자가 '깜짝' 표지로 읽히지 않는다
                scores[row["source"] + ":" + top.asset] = top.score
            self.assertEqual(sorted(scores), ["trends:apewisdom:MSFT", "trends:apewisdom:TSLA", "trends:combo:TSLA", "trends:coverage:TSLA"])
            # 소셜 한 곳 < 보도량 < 결합. 즉시 알림 기준(65)을 넘을 수 있는 것은 결합뿐이다.
            t_instant = float(self.cfg.get("alerts.instant_threshold", 65))
            self.assertLess(scores["trends:apewisdom:TSLA"], scores["trends:coverage:TSLA"])
            self.assertLess(scores["trends:coverage:TSLA"], t_instant)
            self.assertGreater(scores["trends:combo:TSLA"], scores["trends:coverage:TSLA"])
            self.assertGreaterEqual(scores["trends:combo:TSLA"], t_instant)
            self.store.kv_set("seeded", "x")
            instant = pipe.decide(analyzed)
            self.assertEqual(len(instant), 1)
            self.assertEqual(self.store.story_items(instant[0])[0]["source"], "trends:combo")
            # 같은 항목을 다시 넣어도 스토리가 늘지 않는다
            self.assertEqual(pipe.ingest(items), set())


if __name__ == "__main__":
    unittest.main()
