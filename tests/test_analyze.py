"""분석 엔진(radar/analyze/*) 독립 검증. 표준 라이브러리 unittest, 오프라인.

실행: cd ~/market-radar && /usr/bin/python3 -B -m unittest discover -s tests -p 'test_analyze.py' -v

expectedFailure + 'FIXED(2026-12-02):' 주석이 붙은 테스트는 '엔진이 고쳐져야 통과하는' 결함 기록이다.
(고쳐지면 unexpected success 로 실패하니 그때 데코레이터를 떼면 된다.)
"""
from __future__ import annotations

import math
import os
import sys
import unittest
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import (  # noqa: E402
    NOON, RadarTestCase, business_days, closes_from_returns, cycle, ents, fmt_table, freeze_time, gauss_series,
    insert_series, news, story_ctx,
)
from radar.analyze import betas as B  # noqa: E402
from radar.analyze import insider as INS  # noqa: E402
from radar.analyze import text as T  # noqa: E402
from radar.analyze.cluster import StoryClusterer  # noqa: E402
from radar.analyze.entities import HINT_W, SUMMARY_W, TITLE_W, EntityMatcher, merge_entities  # noqa: E402
from radar.analyze.events import GENERAL, EventClassifier  # noqa: E402
from radar.analyze.exposure import compute_exposures, describe_path  # noqa: E402
from radar.analyze.impact import Scorer  # noqa: E402
from radar.models import KIND_INSIDER, KIND_MARKET  # noqa: E402
from radar.pipeline import Pipeline  # noqa: E402


# =========================================================================== text
class TextTests(unittest.TestCase):
    def test_tokens_korean_strips_particles(self) -> None:
        toks = T.tokens("SK하이닉스가 엔비디아에 HBM4를 공급한다")
        self.assertIn("하이닉스", toks)       # '하이닉스가' → 조사 제거
        self.assertIn("엔비디아", toks)       # '엔비디아에'
        self.assertIn("hbm4", toks)
        self.assertNotIn("하이닉스가", toks)

    def test_tokens_english_lowercase_stopwords_possessive(self) -> None:
        toks = T.tokens("Nvidia's Q3 revenue beats estimates, shares jump 5%")
        self.assertEqual(toks, ["nvidia", "q3", "revenue", "beats", "estimates", "jump", "5%"])

    def test_tokens_drop_korean_stopwords_and_single_chars(self) -> None:
        toks = T.tokens("[속보] 삼성전자 주가 오늘 급등 a b")
        self.assertNotIn("속보", toks)
        self.assertNotIn("주가", toks)
        self.assertNotIn("오늘", toks)
        self.assertNotIn("a", toks)
        self.assertIn("삼성전자", toks)

    def test_tokens_empty_and_none_like(self) -> None:
        self.assertEqual(T.tokens(""), [])
        self.assertEqual(T.features(""), [])
        self.assertEqual(T.token_set(""), set())

    def test_features_korean_bigrams_english_words(self) -> None:
        f = T.features("[속보] 삼성전자, 3분기 영업이익 12조원")
        for bg in ("삼성", "성전", "전자", "영업", "업이", "이익"):
            self.assertIn(bg, f)
        self.assertNotIn("속보", f)            # 대괄호 꼬리표는 특징에서 빠진다
        f2 = T.features("Exclusive: Nvidia to buy 10% stake")
        self.assertIn("nvidia", f2)
        self.assertIn("10%", f2)
        self.assertNotIn("to", f2)

    def test_features_ignore_bracket_tags_so_same_story_matches(self) -> None:
        a = set(T.features("[단독] 삼성전자 HBM4 엔비디아 퀄 통과"))
        b = set(T.features("삼성전자 HBM4 엔비디아 퀄 통과(종합)"))
        self.assertEqual(a, b)

    def test_strip_publisher_tail(self) -> None:
        self.assertEqual(T.strip_publisher_tail("Nvidia beats estimates - Reuters", "Reuters"), "Nvidia beats estimates")
        self.assertEqual(T.strip_publisher_tail("삼성전자 영업익 12조 | 한국경제", "한국경제"), "삼성전자 영업익 12조")
        self.assertEqual(T.strip_publisher_tail("Nvidia beats – REUTERS", "Reuters"), "Nvidia beats")
        # 매체명을 모르면 건드리지 않는다(제목 속 하이픈을 잘라먹지 않게).
        self.assertEqual(T.strip_publisher_tail("Nvidia - the AI king - Reuters"), "Nvidia - the AI king - Reuters")
        # 매체명이 꼬리에 없으면 그대로.
        self.assertEqual(T.strip_publisher_tail("Samsung - SK hynix rivalry", "Reuters"), "Samsung - SK hynix rivalry")
        self.assertEqual(T.strip_publisher_tail("", "Reuters"), "")

    def test_urgency_flag(self) -> None:
        for t in ("[속보] 삼성전자 영업익 12조", "[단독] SK하이닉스 HBM4", "<속보> 삼성", "Exclusive: Nvidia to", "Breaking - Fed cuts",
                  "[URGENT] Fed", "BREAKING: Fed cuts rates"):
            with self.subTest(t=t):
                self.assertTrue(T.urgency_flag(t))
        for t in ("(종합) 삼성전자 실적", "속보 없이 조용한 삼성", "Nvidia signs exclusive deal", "", "[포토] 삼성 행사"):
            with self.subTest(t=t):
                self.assertFalse(T.urgency_flag(t))
        self.assertFalse(T.urgency_flag(None))  # type: ignore[arg-type]

    def test_strip_html_and_normalize(self) -> None:
        self.assertEqual(T.strip_html("<b>Nvidia</b> &amp; AMD<br/>rise"), "Nvidia & AMD rise")
        self.assertEqual(T.normalize("삼성전자　 실적…  “깜짝”"), '삼성전자 실적... "깜짝"')
        self.assertEqual(T.strip_html(""), "")

    def test_detect_lang(self) -> None:
        self.assertEqual(T.detect_lang("삼성전자 실적 발표"), "ko")
        self.assertEqual(T.detect_lang("Nvidia beats estimates"), "en")
        self.assertEqual(T.detect_lang("Nvidia HBM 삼"), "en")   # 한글 한 글자뿐이면 영어

    def test_weighted_jaccard(self) -> None:
        one = lambda t: 1.0  # noqa: E731
        self.assertAlmostEqual(T.weighted_jaccard(["a", "b", "c"], ["b", "c", "d"], one), 2.0 / 4.0)
        self.assertEqual(T.weighted_jaccard([], ["a"], one), 0.0)
        self.assertEqual(T.weighted_jaccard(["a"], ["a"], one), 1.0)
        # 흔한 토큰(낮은 IDF)만 겹치면 유사도가 낮아야 한다.
        idf = lambda t: 0.1 if t == "nvidia" else 1.0  # noqa: E731
        common_only = T.weighted_jaccard(["nvidia", "earnings", "beat"], ["nvidia", "lawsuit", "filed"], idf)
        rare_overlap = T.weighted_jaccard(["nvidia", "earnings", "beat"], ["amd", "earnings", "beat"], idf)
        self.assertLess(common_only, 0.05)
        self.assertGreater(rare_overlap, 0.6)
        self.assertEqual(T.weighted_jaccard(["a"], ["a"], lambda t: 0.0), 0.0)   # 0 나눗셈 없이 0

    def test_jaccard_containment_similar(self) -> None:
        self.assertAlmostEqual(T.jaccard("abc", "bcd"), 0.5)
        self.assertEqual(T.jaccard([], []), 0.0)
        self.assertAlmostEqual(T.containment(["a", "b"], ["a", "b", "c", "d"]), 1.0)
        self.assertEqual(T.similar(["a", "b"], ["a", "b"]), 1.0)       # 짧은 제목은 완전 일치만
        self.assertEqual(T.similar(["a", "b"], ["a", "c"]), 0.0)
        self.assertGreaterEqual(T.similar(list("abcd"), list("abcdefgh")), 0.85)


# =========================================================================== cluster
KO_HBM = [
    ("삼성전자, 엔비디아에 HBM4 공급 개시…퀄 테스트 통과", "연합뉴스"),
    ("[속보] 삼성전자 HBM4, 엔비디아 퀄 테스트 통과", "한국경제"),
    ("삼성전자, 엔비디아 HBM4 퀄 테스트 통과…공급 개시 임박", "매일경제"),
    ("삼성 HBM4 엔비디아 품질 테스트 통과", "조선비즈"),
]
KO_EARN = [
    ("삼성전자 3분기 영업이익 12조원…컨센서스 상회", "연합뉴스"),
    ("삼성전자, 3분기 영업익 12조…시장 예상 웃돌아", "머니투데이"),
]
KO_STRIKE = [("삼성전자 노조, 내달 총파업 예고", "연합뉴스")]
KO_HYNIX_INVEST = [
    ("SK하이닉스, 용인 클러스터에 20조 추가 투자", "연합뉴스"),
    ("SK하이닉스 용인 반도체 클러스터 20조원 추가 투자 결정", "서울경제"),
]
KO_HYNIX_EARN = [("SK하이닉스 3분기 영업이익 11조…사상 최대", "연합뉴스")]
EN_NVDA_EARN = [
    ("Nvidia beats estimates as data center revenue hits record", "Reuters"),
    ("Nvidia tops estimates on record data center revenue", "Bloomberg"),
    ("Nvidia revenue beats estimates, data center sales hit record", "CNBC"),
]
EN_NVDA_RUBIN = [("Nvidia unveils Rubin GPU platform at GTC", "Reuters")]
EN_NVDA_CURBS = [
    ("Nvidia faces new export curbs on China chip sales", "Reuters"),
    ("U.S. weighs new export curbs on Nvidia chip sales to China", "Bloomberg"),
]
EN_SAMSUNG_HBM = [("Samsung Electronics passes Nvidia HBM4 qualification test", "Reuters")]


class ClusterTests(RadarTestCase):
    def _ingest_groups(self, groups: List[List[Tuple[str, str]]]) -> List[List[int]]:
        pipe = Pipeline(self.cfg, self.store)
        out: List[List[int]] = []
        k = 0
        for g in groups:
            ids: List[int] = []
            for title, pub in g:
                k += 1
                touched = pipe.ingest([news(title, publisher=pub, at=NOON - timedelta(minutes=90 - k))])
                self.assertEqual(len(touched), 1, title)
                ids.append(next(iter(touched)))
            out.append(ids)
        return out

    def test_near_duplicates_collapse_and_unrelated_stay_separate(self) -> None:
        groups = [KO_HBM, KO_EARN, KO_STRIKE, KO_HYNIX_INVEST, KO_HYNIX_EARN, EN_NVDA_EARN, EN_NVDA_RUBIN, EN_NVDA_CURBS, EN_SAMSUNG_HBM]
        with freeze_time(NOON):
            ids = self._ingest_groups(groups)
        # 같은 사건(매체만 다름)은 한 스토리
        for g, sid in zip(groups, ids):
            with self.subTest(group=g[0][0]):
                self.assertEqual(len(set(sid)), 1, "같은 사건이 여러 스토리로 갈라짐: %s" % sid)
        # 서로 다른 사건은 서로 다른 스토리(같은 회사라도)
        firsts = [s[0] for s in ids]
        self.assertEqual(len(set(firsts)), len(groups), "다른 사건이 합쳐짐: %s" % firsts)
        # 매체 수 집계
        for g, sid in zip(groups, ids):
            st = self.store.get_story(sid[0])
            with self.subTest(story=st["title"]):
                self.assertEqual(st["n_publishers"], len(g))
                self.assertEqual(st["n_items"], len(g))

    def test_different_languages_never_merge(self) -> None:
        # 같은 사건의 한국어 기사와 영어 기사: 영어 고유명사(HBM4)만 겹쳐도 합쳐지면 안 된다.
        with freeze_time(NOON):
            ids = self._ingest_groups([KO_HBM[:2], EN_SAMSUNG_HBM])
            pipe = Pipeline(self.cfg, self.store)
            # 한글 토큰이 거의 없는 한국어 기사(lang='ko')와 사실상 같은 영문 토큰을 가진 영어 기사
            a = news("HBM4 Nvidia Samsung 퀄 통과 공급", publisher="전자신문", lang="ko", at=NOON - timedelta(minutes=5))
            b = news("HBM4 Nvidia Samsung supply qualification", publisher="Reuters", lang="en", at=NOON - timedelta(minutes=4))
            sa = pipe.ingest([a])
            sb = pipe.ingest([b])
        self.assertNotEqual(ids[0][0], ids[1][0])
        self.assertEqual(self.store.get_story(ids[0][0])["lang"], "ko")
        self.assertEqual(self.store.get_story(ids[1][0])["lang"], "en")
        self.assertNotEqual(sa, sb)

    def test_same_publisher_twice_counts_once(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            pipe.ingest([news(EN_NVDA_EARN[0][0], publisher="Reuters")])
            pipe.ingest([news(EN_NVDA_EARN[1][0], publisher="reuters ")])   # 대소문자·공백만 다른 같은 매체
        st = self.store.recent_stories(NOON - timedelta(hours=1))[0]
        self.assertEqual(st["n_items"], 2)
        self.assertEqual(st["n_publishers"], 1)

    def test_same_url_is_same_story_even_if_title_rewritten(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            u = "https://www.reuters.com/technology/nvidia-q3/"
            s1 = pipe.ingest([news("Nvidia results due after the bell", url=u, source="rss")])
            s2 = pipe.ingest([news("Nvidia crushes forecasts; stock soars", url=u + "?utm_source=x", source="google_news")])
        self.assertEqual(s1, s2)

    def test_window_expiry_starts_new_story(self) -> None:
        title = EN_NVDA_EARN[0][0]
        with freeze_time(NOON - timedelta(hours=13)):       # 창(12h) 밖
            s1 = Pipeline(self.cfg, self.store).ingest([news(title, publisher="Reuters", at=NOON - timedelta(hours=13))])
        with freeze_time(NOON):
            s2 = Pipeline(self.cfg, self.store).ingest([news(title, publisher="Bloomberg", at=NOON)])
        self.assertNotEqual(s1, s2)
        with freeze_time(NOON + timedelta(hours=1)):        # 창 안
            s3 = Pipeline(self.cfg, self.store).ingest([news(title, publisher="CNBC", at=NOON + timedelta(hours=1))])
        self.assertEqual(s2, s3)

    def test_best_tier_title_becomes_lead(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            s1 = pipe.ingest([news("Nvidia tops estimates on record data center revenue", publisher="Some Blog", tier=4, at=NOON - timedelta(minutes=9))])
            pipe.ingest([news("Nvidia beats estimates as data center revenue hits record", publisher="Reuters", tier=2, at=NOON - timedelta(minutes=3))])
        st = self.store.get_story(next(iter(s1)))
        self.assertEqual(st["best_tier"], 2)
        self.assertEqual(st["title"], "Nvidia beats estimates as data center revenue hits record")
        self.assertEqual(st["published_at"], "2026-11-18T14:51:00Z")     # 가장 이른 시각 유지

    def test_non_news_items_never_cluster(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            mk = lambda uid: news("엔비디아 CFO 장내매도 10,000주", kind=KIND_INSIDER, source="sec_form4", tier=1,  # noqa: E731
                                  publisher="SEC EDGAR", hints=["NVDA"], event_hint="insider_sell", uid=uid)
            s1 = pipe.ingest([mk("acc-1")])
            s2 = pipe.ingest([mk("acc-2")])
            s3 = pipe.ingest([mk("acc-2")])     # 같은 uid 재수집
        self.assertNotEqual(s1, s2)
        self.assertEqual(s3, set())

    def test_short_titles_need_exact_match(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            s1 = pipe.ingest([news("Nvidia soars", publisher="A")])
            s2 = pipe.ingest([news("Nvidia plunges", publisher="B")])
            s3 = pipe.ingest([news("Nvidia soars", publisher="C")])
        self.assertNotEqual(s1, s2)
        self.assertEqual(s1, s3)

    def test_clusterer_reloads_state_from_store(self) -> None:
        # 실행(프로세스)이 바뀌어도 직전 실행의 스토리에 이어 붙는다.
        with freeze_time(NOON):
            s1 = Pipeline(self.cfg, self.store).ingest([news(KO_HBM[0][0], publisher=KO_HBM[0][1])])
        with freeze_time(NOON + timedelta(minutes=10)):
            c = StoryClusterer(self.store, threshold=0.3, window_hours=12)
            self.assertEqual(len(c._recent), 1)
            s2 = Pipeline(self.cfg, self.store).ingest([news(KO_HBM[2][0], publisher=KO_HBM[2][1], at=NOON + timedelta(minutes=9))])
        self.assertEqual(s1, s2)

    # FIXED(2026-12-02): URL 이 빈 뉴스 항목은 canonical_url('') == 'https://' 로 같아져서, 내용이 전혀 다른 기사끼리
    # 'URL 일치'로 한 스토리에 묶인다(radar/analyze/cluster.py:71, radar/models.py canonical_url).
    def test_empty_url_items_do_not_merge(self) -> None:
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            s1 = pipe.ingest([news("Nvidia beats estimates as data center revenue hits record", url="", publisher="A")])
            s2 = pipe.ingest([news("Micron sued by shareholders in class action lawsuit", url="", publisher="B")])
        self.assertNotEqual(s1, s2)


# =========================================================================== entities
class EntityTests(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.m = EntityMatcher(self.cfg)

    def assets(self, title: str, summary: str = "") -> Dict[str, float]:
        return self.m.match(title, summary)["assets"]

    def test_basic_names_and_aliases(self) -> None:
        cases = {
            "Samsung Electronics shares jump": "005930",
            "Samsung to build new fab in Texas": "005930",
            "삼전 신고가": "005930",
            "SK hynix posts record profit": "000660",
            "Hynix HBM share rises": "000660",
            "하닉 급등": "000660",
            "Nvidia unveils Rubin": "NVDA",
            "NVIDIA CORP files 10-Q": "NVDA",
            "Jensen Huang visits Seoul": "NVDA",
            "젠슨 황 방한": "NVDA",
            "마이크론 실적 발표": "MU",
            "Micron Technology guidance": "MU",
            "Google Cloud revenue grows": "GOOGL",
            "Alphabet (GOOG) rises": "GOOGL",
            "AWS outage hits retailers": "AMZN",
            "Azure growth accelerates": "MSFT",
            "Taiwan Semiconductor monthly sales": "TSM",
            "TSMC's 2nm ramp": "TSM",
            "오픈AI 스타게이트 투자": "OPENAI",
            "한미반도체 TC본더 수주": "042700",
            "Applied Materials outlook": "AMAT",
        }
        for title, aid in cases.items():
            with self.subTest(title=title):
                self.assertEqual(self.assets(title).get(aid), TITLE_W)

    def test_samsung_affiliates_are_not_samsung_electronics(self) -> None:
        for t in ("Samsung Biologics wins $1bn order", "Samsung SDI to raise capital", "Samsung Heavy wins LNG carrier order",
                  "Samsung Electro-Mechanics MLCC prices", "삼성바이오로직스 수주", "삼성SDI 유상증자", "삼성전기 실적", "삼성물산 합병",
                  "삼성전자우 급등"):
            with self.subTest(t=t):
                self.assertNotIn("005930", self.assets(t))
        # 한 문장에 계열사와 삼성전자가 같이 나오면 삼성전자만 잡힌다.
        self.assertEqual(self.assets("Samsung SDI and Samsung Electronics both rally"), {"005930": 1.0})

    def test_mu_ticker_is_uppercase_only(self) -> None:
        self.assertIn("MU", self.assets("MU earnings beat"))
        self.assertIn("MU", self.assets("Micron (MU) jumps"))
        self.assertIn("MU", self.assets("$MU soars after hours"))
        self.assertIn("MU", self.assets("NASDAQ:MU hits record"))
        self.assertNotIn("MU", self.assets("Mu variant spreads in Europe"))
        self.assertNotIn("MU", self.assets("mu-opioid receptor study"))
        self.assertNotIn("MU", self.assets("MUSK says Tesla robotaxi is ready"))
        self.assertNotIn("NVDA", self.assets("nvda"))            # 티커는 대문자 그대로만

    def test_meta_word_boundaries(self) -> None:
        self.assertIn("META", self.assets("Meta raises capex guidance"))
        self.assertIn("META", self.assets("메타 설비투자 확대"))
        self.assertIn("META", self.assets("Zuckerberg says AI spending will rise"))
        self.assertNotIn("META", self.assets("metaverse hype fades"))
        self.assertNotIn("META", self.assets("Metadata tools for developers"))
        self.assertNotIn("META", self.assets("metabolic drug trial"))

    def test_english_alias_boundaries(self) -> None:
        self.assertNotIn("AMD", self.assets("amd64 kernel patch"))
        self.assertNotIn("ASML", self.assets("Basml startup raises seed"))
        self.assertNotIn("INTC", self.assets("Intelligent machines conference"))
        self.assertIn("AMD", self.assets("AMD-powered servers"))
        self.assertIn("NVDA", self.assets("Nvidia-backed startup"))
        self.assertIn("000660", self.assets("SK  Hynix"))        # 공백 여러 개

    def test_korean_alias_with_particles(self) -> None:
        for t in ("하이닉스가 HBM 공급을 늘린다", "SK하이닉스는 오늘 실적을 발표했다", "엔비디아의 실적", "삼성전자와 SK하이닉스",
                  "마이크론도 상승", "애플이 아이폰을 출시"):
            with self.subTest(t=t):
                self.assertTrue(self.assets(t), t)
        self.assertEqual(set(self.assets("삼전·하닉 동반 급등")), {"005930", "000660"})
        self.assertEqual(set(self.assets("삼성전자와 SK하이닉스, 마이크론 3사")), {"005930", "000660", "MU"})

    def test_microsoft_is_not_micron_in_korean(self) -> None:
        self.assertEqual(set(self.assets("마이크로소프트 실적 발표")), {"MSFT"})
        self.assertEqual(set(self.assets("마이크론 실적 발표")), {"MU"})

    def test_title_vs_summary_vs_hint_weights(self) -> None:
        e = self.m.match("Chip stocks fall", "Nvidia and Micron led losses", ["AMD"])
        self.assertEqual(e["assets"]["NVDA"], SUMMARY_W)
        self.assertEqual(e["assets"]["MU"], SUMMARY_W)
        self.assertEqual(e["assets"]["AMD"], HINT_W)
        self.assertEqual(e["sectors"]["semis"], TITLE_W)
        # 제목에 있으면 요약·힌트보다 제목 가중치
        e2 = self.m.match("Nvidia falls", "Nvidia led losses", ["NVDA"])
        self.assertEqual(e2["assets"]["NVDA"], TITLE_W)

    def test_hints_for_sector_and_factor_and_unknown(self) -> None:
        e = self.m.match("Shares fall", "", ["NVDA", "memory", "usdkrw", "NOT_AN_ID"])
        self.assertEqual(e["assets"], {"NVDA": HINT_W})
        self.assertEqual(e["sectors"], {"memory": 1.0})
        self.assertEqual(e["factors"], {"usdkrw": 1.0})

    def test_sector_aliases(self) -> None:
        cases = {
            "The semiconductor sector rallies": "semis",
            "Chipmakers slide on tariff fears": "semis",
            "반도체주 일제히 급락": "semis",
            "D램 가격 급등": "memory",
            "HBM demand outstrips supply": "memory",
            "NAND contract prices fall": "memory",
            "GPU shortage worsens": "ai_infra",
            "데이터센터 증설 붐": "ai_infra",
            "AI capex boom continues": "hyperscaler",
            "하이퍼스케일러 투자 계획": "hyperscaler",
            "빅테크 실적 주간": "bigtech",
            "Magnificent Seven lose $1 trillion": "bigtech",
            "EUV 장비 수출": "semi_equip",
        }
        for title, sec in cases.items():
            with self.subTest(title=title):
                self.assertIn(sec, self.m.match(title)["sectors"])
        self.assertNotIn("bigtech", self.m.match("SM7 신형 출시")["sectors"])

    def test_factor_aliases(self) -> None:
        cases = {
            "원/달러 환율 1400원 돌파": "usdkrw",
            "원화 약세 지속": "usdkrw",
            "Fed rate cut hopes fade": "us10y",
            "FOMC minutes show split": "us10y",
            "10-year Treasury yield jumps": "us10y",
            "국채금리 급등": "us10y",
            "crude oil slides 4%": "wti",
            "국제유가 급등": "wti",
            "VIX spikes above 30": "vix",
            "dollar index hits two-year high": "dxy",
            "달러 강세 지속": "dxy",
        }
        for title, fid in cases.items():
            with self.subTest(title=title):
                self.assertIn(fid, self.m.match(title)["factors"])

    def test_no_match_returns_empty_groups(self) -> None:
        e = self.m.match("Local bakery wins regional award", "The owner thanked customers.")
        self.assertEqual(e, {"assets": {}, "sectors": {}, "factors": {}})
        self.assertEqual(self.m.match(""), {"assets": {}, "sectors": {}, "factors": {}})

    def test_merge_entities_keeps_max(self) -> None:
        a = {"assets": {"NVDA": 0.4, "MU": 1.0}, "sectors": {}, "factors": {"us10y": 0.55}}
        b = {"assets": {"NVDA": 1.0}, "sectors": {"memory": 1.0}, "factors": {}}
        m = merge_entities(a, b)
        self.assertEqual(m["assets"], {"NVDA": 1.0, "MU": 1.0})
        self.assertEqual(m["sectors"], {"memory": 1.0})
        self.assertEqual(m["factors"], {"us10y": 0.55})
        self.assertEqual(merge_entities({}, {}), {"assets": {}, "sectors": {}, "factors": {}})

    # FIXED(2026-12-02): 회사 이름 안에 섹터 별칭이 들어 있으면(한미'반도체', Taiwan 'Semiconductor', Lam Research 는 무관) 그 회사 기사 전체가
    # '반도체 섹터 뉴스'로도 잡혀, 무관한 반도체 종목 전부에 섹터 경로 노출(실적 기사면 관련도 0.5)이 생긴다
    # (radar/analyze/entities.py:83 — 섹터 스캔을 자산 별칭을 지우지 않은 원문에 한다).
    def test_company_name_containing_sector_alias_is_not_sector_news(self) -> None:
        self.assertNotIn("semis", self.m.match("한미반도체 3분기 영업이익 사상 최대")["sectors"])
    def test_taiwan_semiconductor_name_is_not_sector_news(self) -> None:
        # FIXED(2026-12-02): 위와 같은 원인(TSM 별칭 'Taiwan Semiconductor' → 섹터 별칭 'semiconductor').
        self.assertNotIn("semis", self.m.match("Taiwan Semiconductor posts record quarterly profit")["sectors"])

    # FIXED(2026-12-02)(낮음): 한글 별칭은 앞뒤 경계 없이 부분 문자열로 찾기 때문에 '파인애플'→애플, '메타버스'→메타로 잡힌다
    # (radar/analyze/entities.py:21-23). 조사 처리를 위해 뒤쪽은 열어 두더라도 앞 글자가 한글이면 제외해야 한다.
    def test_korean_alias_inside_longer_word_is_not_matched(self) -> None:
        self.assertNotIn("AAPL", self.assets("파인애플 가격 급등"))
        self.assertNotIn("META", self.assets("메타버스 열풍 재점화"))


# =========================================================================== events
# (제목, 기대 유형, 기대 극성 부호: +1/-1, 0 은 '부호를 따지지 않음')
EVENT_CASES: List[Tuple[str, str, int]] = [
    ("Nvidia beats estimates as data center revenue hits record", "earnings", 1),
    ("Micron misses estimates, shares fall after earnings", "earnings", -1),
    ("Samsung Electronics Q3 operating profit falls short of estimates", "earnings", -1),
    ("삼성전자 3분기 영업이익 12조원…컨센서스 상회", "earnings", 1),
    ("SK하이닉스, 4분기 영업이익 시장 예상 하회…어닝 쇼크", "earnings", -1),
    ("SK하이닉스 3분기 영업이익 11조…사상 최대", "earnings", 1),
    ("AMD cuts full-year guidance, citing weak PC demand", "guidance", -1),
    ("TSMC warns of weaker demand, cuts revenue outlook", "guidance", -1),
    ("삼성전자, 4분기 매출 전망 하향", "guidance", -1),
    ("Alphabet raises 2026 capital spending forecast to $185 billion", "customer_capex", 1),
    ("Meta lifts capex outlook as AI spending accelerates", "customer_capex", 1),
    ("Microsoft to slow data center investment, pauses some projects", "customer_capex", -1),
    ("Micron cuts capex as memory glut deepens", "customer_capex", -1),
    ("메타, 내년 AI 설비투자 2배로 확대", "customer_capex", 1),
    ("아마존, 데이터센터 투자 축소…일부 프로젝트 보류", "customer_capex", -1),
    ("U.S. tightens export controls on AI chips to China", "export_control", -1),
    ("Trump imposes 25% tariffs on semiconductor imports", "export_control", -1),
    ("美, 對中 HBM 수출통제 강화…삼성·SK하이닉스 영향", "export_control", -1),
    ("트럼프, 반도체에 25% 관세 부과", "export_control", -1),
    ("미국, 반도체 관세 유예 발표", "export_control", 1),
    ("삼성전자, 테슬라와 23조 파운드리 공급계약 체결", "supply_contract", 1),
    ("Nvidia unveils Rubin GPU platform at GTC", "product_tech", 1),
    ("Micron's HBM yields improve, mass production of HBM4 begins", "product_tech", 1),
    ("삼성전자, 2나노 양산 지연…수율 차질", "product_tech", -1),
    ("SK하이닉스, HBM4 세계 최초 양산 돌입", "product_tech", 1),
    ("DRAM contract prices rise 15% in November: TrendForce", "industry_data", 1),
    ("TSMC monthly sales jump 34%", "industry_data", 1),
    ("D램 고정거래가 10% 하락…메모리 업황 둔화", "industry_data", -1),
    ("Morgan Stanley upgrades Micron to overweight, raises price target", "analyst", 1),
    ("Goldman downgrades AMD to sell", "analyst", -1),
    ("모건스탠리, SK하이닉스 목표주가 하향", "analyst", -1),
    ("AMD to acquire server maker ZT Systems for $4.9 billion", "mna", 0),
    ("삼성전자, 10조원 규모 자사주 매입 결정", "buyback", 1),
    ("Apple announces $110 billion share buyback", "buyback", 1),
    ("Microsoft raises dividend 10%", "buyback", 1),
    ("삼성전자 배당 축소 검토", "buyback", -1),
    ("Broadcom launches $5 billion convertible notes offering", "issuance", -1),
    ("한미반도체, 2000억원 규모 유상증자 결정", "issuance", -1),
    ("Nvidia sued by shareholders in class action over AI chip disclosures", "litigation", -1),
    ("공정위, 구글에 과징금 421억 부과", "litigation", -1),
    ("Intel CEO steps down effective immediately", "mgmt_change", 0),
    ("Fed cuts rates by 25 basis points, signals pause", "central_bank", 1),
    ("연준, 기준금리 0.25%p 인상", "central_bank", -1),
    ("Bank of Korea holds rates steady", "central_bank", 0),
    ("US CPI rises 0.4% in October, above forecasts", "macro_release", 0),
    ("미 10월 소비자물가 3.2% 상승…예상 상회", "macro_release", 0),
    ("US nonfarm payrolls rise 250,000, far above expectations", "macro_release", 0),
    ("원/달러 환율 1,450원 돌파…외환당국 구두개입", "fx_rates", 0),
    ("Treasury yields jump as dollar index surges", "fx_rates", 0),
    ("China launches missile drills around Taiwan Strait", "geopolitical", -1),
    ("이스라엘·이란 휴전 합의", "geopolitical", 1),
    ("Nvidia CEO Jensen Huang sells $50 million of shares", "insider_sell", -1),
    ("SK하이닉스 임원, 자사주 1억원 장내매수", "insider_buy", 1),
    ("삼성전자 주가 4% 급락…외국인 순매도", "flow", -1),
    ("5 stocks to buy now: Nvidia, Micron", "noise", 0),
    ("Why Is Nvidia Stock Falling Today?", "noise", 0),
    ("Nvidia stock falls 5% as chip selloff deepens", GENERAL, -1),
    ("Micron shares surge 8% to record high", GENERAL, 1),
]


class EventTests(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.c = EventClassifier(self.cfg)

    def cp(self, title: str, summary: str = "") -> Tuple[str, float]:
        et, _ = self.c.classify(title, summary)
        pol, _ = self.c.polarity(et, title, summary)
        return et, pol

    def test_taxonomy_classification_and_polarity(self) -> None:
        self.assertGreaterEqual(len(EVENT_CASES), 25)
        for title, want_type, want_sign in EVENT_CASES:
            with self.subTest(title=title):
                et, cert = self.c.classify(title)
                pol, pconf = self.c.polarity(et, title)
                self.assertEqual(et, want_type)
                self.assertTrue(0.3 <= cert <= 1.0)
                self.assertTrue(-1.0 <= pol <= 1.0)
                self.assertTrue(0.0 <= pconf <= 1.0)
                if want_sign > 0:
                    self.assertGreater(pol, 0.0)
                elif want_sign < 0:
                    self.assertLess(pol, 0.0)

    def test_every_event_type_referenced_exists(self) -> None:
        for _, et, _ in EVENT_CASES:
            self.assertIn(et, self.cfg.event_types)

    def test_hint_overrides(self) -> None:
        self.assertEqual(self.c.classify("아무 제목", "", "insider_buy"), ("insider_buy", 1.0))
        # 모르는 힌트는 무시하고 규칙으로 분류한다.
        self.assertEqual(self.c.classify("Nvidia beats estimates", "", "no_such_type")[0], "earnings")
        self.assertEqual(self.c.polarity("earnings", "Nvidia misses estimates", "", hint=0.7), (0.7, 1.0))
        self.assertEqual(self.c.polarity("earnings", "x", "", hint=-5.0), (-1.0, 1.0))      # 범위 밖 힌트는 잘라낸다
        self.assertEqual(self.c.polarity("earnings", "x", "", hint=0.0), (0.0, 1.0))        # 0 도 '힌트 있음'

    def test_default_polarity_when_no_lexicon_hit(self) -> None:
        self.assertEqual(self.c.polarity("issuance", "한미반도체 유상증자 결정"), (-1.0, 0.5))
        self.assertEqual(self.c.polarity("insider_buy", "임원 장내매수"), (1.0, 0.5))
        self.assertEqual(self.c.polarity(GENERAL, "Nvidia holds annual meeting"), (0.0, 0.0))
        self.assertEqual(self.c.polarity("no_such_type", "Nvidia holds annual meeting"), (0.0, 0.0))

    def test_no_pattern_is_general_with_low_certainty(self) -> None:
        self.assertEqual(self.c.classify("Nvidia holds annual shareholder meeting"), (GENERAL, 0.3))
        self.assertEqual(self.c.classify(""), (GENERAL, 0.3))

    def test_summary_contributes_less_than_title(self) -> None:
        et, cert_title = self.c.classify("Nvidia beats estimates", "")
        et2, cert_sum = self.c.classify("Nvidia update", "The company beats estimates.")
        self.assertEqual((et, et2), ("earnings", "earnings"))
        self.assertGreater(cert_title, cert_sum)

    def test_rumor_detection(self) -> None:
        for t in ("Samsung reportedly in talks to supply HBM4 to Nvidia", "Apple weighs bid for Intel, sources say",
                  "Nvidia said to be considering China-specific chip", "삼성전자, 마이크론 인수설", "SK하이닉스 美 공장 증설 검토 중",
                  "관계자에 따르면 엔비디아가 삼성 HBM 승인", "엔비디아, 삼성 HBM4 승인한 것으로 알려졌다"):
            with self.subTest(t=t):
                self.assertTrue(self.c.is_rumor(t))
        for t in ("Nvidia beats estimates as data center revenue hits record", "삼성전자 3분기 영업이익 12조원",
                  "Fed cuts rates by 25 basis points"):
            with self.subTest(t=t):
                self.assertFalse(self.c.is_rumor(t))
        # 요약만으로는 표지가 2개 이상이어야 루머.
        self.assertFalse(self.c.is_rumor("Nvidia update", "The company is reportedly fine."))
        self.assertTrue(self.c.is_rumor("Nvidia update", "People familiar said it is reportedly in talks."))

    def test_denial_detection(self) -> None:
        for t in ("Samsung denies report of HBM4 supply deal with Nvidia", "AMD refutes takeover speculation",
                  '삼성전자 "엔비디아 HBM 공급 탈락설 사실무근"', "SK하이닉스, 인수설 부인", "한미반도체, 매각설 해명 공시"):
            with self.subTest(t=t):
                self.assertTrue(self.c.is_denial(t))
        self.assertFalse(self.c.is_denial("Samsung confirms HBM4 supply deal with Nvidia"))
        self.assertFalse(self.c.is_denial("삼성전자 HBM4 공급 확정"))

    def test_surprise_detection(self) -> None:
        self.assertEqual(self.c.surprise("Nvidia posts record revenue"), 1.0)
        self.assertEqual(self.c.surprise("Microsoft unexpectedly cuts data center leases"), 1.0)
        self.assertEqual(self.c.surprise("SK하이닉스 깜짝 실적"), 1.0)
        self.assertEqual(self.c.surprise("메타, AI 설비투자 2배로 확대"), 1.0)
        self.assertEqual(self.c.surprise("Nvidia Q3 results in line with expectations"), -1.0)
        self.assertEqual(self.c.surprise("삼성전자 실적 시장 예상 부합"), -1.0)
        self.assertEqual(self.c.surprise("Nvidia to report earnings next week"), 0.0)
        # 제목에 '깜짝'과 '부합'이 같이 있으면 깜짝이 이긴다(높은 쪽 우선).
        self.assertEqual(self.c.surprise("record quarter, guidance in line"), 1.0)

    # ---- 실제 결함으로 보는 오분류(고쳐지면 unexpected success 로 드러난다) ----

    # FIXED(2026-12-02)(높음): noise 유형의 패턴 `\b(deals?|discounts?|on sale|% off|...)\b` (config/events.json:13)에 prior 3.0 이 붙어,
    # 'deal' 이라는 단어가 든 진짜 사건 기사(공급 계약·인수·무역 합의)가 전부 '홍보·투자칼럼(저가치)'로 분류된다
    # → base 0.05, 전파 계수 0 → 알림이 사라진다.
    def test_supply_deal_is_not_noise(self) -> None:
        self.assertEqual(self.c.classify("SK hynix wins HBM4 supply deal with Nvidia")[0], "supply_contract")
    def test_trade_deal_on_export_controls_is_not_noise(self) -> None:
        # FIXED(2026-12-02)(높음): 위와 같은 원인. '무역 합의(trade deal)' 기사가 noise 가 된다.
        self.assertEqual(self.c.classify("US, China reach trade deal easing chip export controls")[0], "export_control")
    def test_merger_deal_is_not_noise(self) -> None:
        # FIXED(2026-12-02)(높음): 위와 같은 원인.
        self.assertEqual(self.c.classify("AMD agrees $4.9 billion deal for acquisition of ZT Systems")[0], "mna")
    def test_percent_off_highs_is_not_noise(self) -> None:
        # FIXED(2026-12-02)(중간): 같은 패턴의 '% off' 가 주가 기사('5% off record high')를 noise 로 만든다.
        self.assertNotEqual(self.c.classify("Nvidia shares now 15% off record high after export curbs")[0], "noise")

    # FIXED(2026-12-02)(높음): export_control 의 neg_patterns 에 주제어 자체(restrict\w*, ban, curb, 제한, 금지)가 들어 있어
    # '완화' 기사에서 pos 1 : neg 1 로 상쇄 → 극성 0 (config/events.json:250-257). 규제 '완화'가 호재로 안 잡힌다.
    def test_easing_export_restrictions_is_positive(self) -> None:
        et, pol = self.cp("US eases export restrictions on Nvidia chips to China")
        self.assertEqual(et, "export_control")
        self.assertGreater(pol, 0.0)
    def test_easing_export_restrictions_is_positive_ko(self) -> None:
        # FIXED(2026-12-02)(높음): 위와 같은 원인(한국어: '제한'·'금지'가 neg, '완화'·'해제'가 pos → 0).
        et, pol = self.cp("미국, 대중 반도체 수출 제한 완화")
        self.assertEqual(et, "export_control")
        self.assertGreater(pol, 0.0)

    # FIXED(2026-12-02)(중간): product_tech 의 pos_patterns 에 `launch\w*` 가 있어 '출시 지연' 기사가 pos 1 : neg 1 로 상쇄 → 극성 0.
    # (영어 패턴이 유형마다 정규식 하나로 뭉쳐 있어 _count 가 '몇 개 단어가 맞았나'가 아니라 0/1 만 센다 — events.py:23)
    def test_delayed_launch_is_negative(self) -> None:
        et, pol = self.cp("Nvidia delays Rubin chip launch on design flaw")
        self.assertEqual(et, "product_tech")
        self.assertLess(pol, 0.0)

    # FIXED(2026-12-02)(높음): issuance 는 자체 pos/neg 패턴이 없어 일반 어휘로 넘어가는데, 유형을 잡아낸 표현 'to raise $' 의 raise 가
    # 일반 긍정 어휘(`raises?`)에 걸려 극성 +1 이 된다. default_polarity(-1)는 일반 어휘가 하나도 안 걸릴 때만 쓰인다(events.py:83-90).
    def test_capital_raise_is_negative(self) -> None:
        et, pol = self.cp("Micron to raise $2 billion in stock offering")
        self.assertEqual(et, "issuance")
        self.assertLess(pol, 0.0)

    # FIXED(2026-12-02)(중간): 어휘가 현재형만 있다(`raises?`, `lifts?`, `lowers?`). 가장 흔한 애널리스트 헤드라인 형태인
    # 'price target raised / lowered' 의 과거분사가 안 잡혀 극성 0(방향 혼재)로 나간다(config/events.json:451,456,1027,1054).
    def test_price_target_raised_is_positive(self) -> None:
        et, pol = self.cp("Nvidia price target raised to $200 at Citi")
        self.assertEqual(et, "analyst")
        self.assertGreater(pol, 0.0)

    # FIXED(2026-12-02)(중간): '반독점(antitrust)'이 export_control(규제·수출통제·관세) 패턴에 들어 있고 prior 1.2 라서, 과징금·반독점 기사가
    # litigation 대신 export_control 로 간다 → 동종 전파 0.7·섹터 0.6 이 적용돼 무관한 종목까지 부정 영향이 퍼진다.
    def test_antitrust_fine_is_litigation(self) -> None:
        self.assertEqual(self.c.classify("Apple fined 500 million euros by EU antitrust regulators")[0], "litigation")


# =========================================================================== exposure
class ExposureTests(RadarTestCase):
    def ex(self, assets: Optional[Dict[str, float]] = None, event: str = GENERAL, sectors: Optional[Dict[str, float]] = None,
           factors: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        return compute_exposures(self.cfg, ents(assets, sectors, factors), event)

    def test_hyperscaler_capex_up_memory_positive_spender_mixed(self) -> None:
        ex = self.ex({"GOOGL": 1.0}, "customer_capex")
        for aid in ("000660", "005930", "MU", "NVDA", "AVGO", "TSM"):
            with self.subTest(aid=aid):
                self.assertGreater(ex[aid].sign, 0.9)
                self.assertEqual(ex[aid].dominant().channel, "supplier")
                self.assertGreaterEqual(ex[aid].relevance, 0.5)
        # 설비투자를 늘린 당사자: 관련도는 최대지만 방향은 혼재(부호 0 근처)
        self.assertEqual(ex["GOOGL"].relevance, 1.0)
        self.assertLess(abs(ex["GOOGL"].sign), 0.25)
        self.assertTrue(ex["GOOGL"].dominant().mixed)
        # 명세의 시드 그래프: 000660 +0.70, MU +0.70, 005930 +0.55, 하이닉스 ≥ 삼성전자
        self.assertAlmostEqual(ex["000660"].relevance, 0.70, places=2)
        self.assertAlmostEqual(ex["MU"].relevance, 0.70, places=2)
        self.assertAlmostEqual(ex["005930"].relevance, 0.55, places=2)
        # 공급사는 동종 하이퍼스케일러(peer)보다 훨씬 크게 걸린다.
        self.assertGreater(ex["000660"].relevance, 3 * ex["MSFT"].relevance)

    def test_capex_cut_flips_direction_via_polarity_only(self) -> None:
        # 노출 부호는 '극성 +1 일 때의 방향'이므로 감축 기사는 Scorer 가 polarity=-1 을 곱해 음수가 된다.
        with freeze_time(NOON):
            sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5)
            ims = {im.asset: im for im in sc.score(story_ctx(published_at=NOON, event_type="customer_capex", polarity=-1.0,
                                                               entities=ents({"MSFT": 1.0}), best_tier=2, n_publishers=3))}
        self.assertLess(ims["000660"].direction, -0.9)
        self.assertLess(ims["NVDA"].direction, -0.9)
        self.assertEqual(ims["MSFT"].direction_label, "혼재")

    def test_mu_earnings_beat_reads_through_to_korean_memory(self) -> None:
        ex = self.ex({"MU": 1.0}, "earnings")
        self.assertEqual(ex["MU"].relevance, 1.0)
        for aid in ("000660", "005930"):
            self.assertEqual(ex[aid].dominant().channel, "peer")
            self.assertGreater(ex[aid].sign, 0.9)
            self.assertTrue(0.5 <= ex[aid].relevance <= 0.7, ex[aid].relevance)
        self.assertGreater(ex["000660"].relevance, ex["005930"].relevance)   # 연결 강도 0.7 > 0.65
        self.assertLess(ex["000660"].relevance, ex["MU"].relevance)
        # 고객사(엔비디아)로의 전달은 약하다.
        self.assertLess(ex["NVDA"].relevance, 0.2)

    def test_supply_win_is_negative_for_peers(self) -> None:
        ex = self.ex({"000660": 1.0}, "supply_contract")
        self.assertEqual(ex["000660"].sign, 1.0)
        for aid in ("005930", "MU"):
            self.assertEqual(ex[aid].dominant().channel, "peer")
            self.assertLess(ex[aid].sign, -0.9)
            self.assertAlmostEqual(ex[aid].relevance, 0.7 * 0.4, places=3)
        # 장비 공급사(한미반도체)는 같은 방향
        self.assertGreater(ex["042700"].sign, 0.9)
        self.assertEqual(ex["042700"].dominant().channel, "supplier")

    def test_export_control_on_nvda_hits_suppliers_same_direction(self) -> None:
        ex = self.ex({"NVDA": 1.0}, "export_control")
        for aid in ("000660", "005930", "MU", "TSM"):
            with self.subTest(aid=aid):
                self.assertEqual(ex[aid].dominant().channel, "supplier")
                self.assertGreater(ex[aid].sign, 0.9)        # 극성(-)과 곱해져 부정
                self.assertLess(ex[aid].relevance, ex["NVDA"].relevance)
        self.assertGreater(ex["000660"].relevance, ex["005930"].relevance)   # HBM 주력 공급 0.8 > 0.5
        with freeze_time(NOON):
            sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5)
            ims = {im.asset: im for im in sc.score(story_ctx(published_at=NOON, event_type="export_control", polarity=-1.0,
                                                               entities=ents({"NVDA": 1.0}), best_tier=1, n_publishers=4))}
        for aid in ("NVDA", "000660", "005930", "MU"):
            self.assertLess(ims[aid].direction, -0.9)
            self.assertLess(ims[aid].expected_move_pct, 0.0)

    def test_negative_sign_peer_edge_cxmt_bad_news_is_good_for_korean_memory(self) -> None:
        # CXMT→(삼성·하이닉스·마이크론) 은 sign=-1 인 peer 간선: 경쟁자의 악재는 호재.
        ex = self.ex({"CXMT": 1.0}, "earnings")
        for aid in ("005930", "000660", "MU"):
            self.assertLess(ex[aid].sign, -0.9)             # 극성 -1(악재)과 곱하면 +
        ex2 = self.ex({"CXMT": 1.0}, "export_control")      # CXMT 제재(극성 -) → 한국 메모리 +
        with freeze_time(NOON):
            sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5)
            ims = {im.asset: im for im in sc.score(story_ctx(published_at=NOON, event_type="export_control", polarity=-1.0,
                                                               entities=ents({"CXMT": 1.0}), best_tier=1, n_publishers=4))}
        self.assertLess(ex2["000660"].sign, -0.9)
        self.assertGreater(ims["000660"].direction, 0.9)
        self.assertGreater(ims["005930"].direction, 0.9)
        self.assertNotIn("CXMT", ims)                        # watch=false 인 주체는 알림 대상이 아니다

    # FIXED(2026-12-02)(높음): 음수 부호 간선(sign=-1, '경쟁자의 호재는 악재')에 '경쟁 성격' 이벤트의 음수 peer 계수(product_tech -0.3,
    # supply_contract -0.4)를 그대로 곱해 부호가 두 번 뒤집힌다(radar/analyze/exposure.py:88 — m*w*esign*transmit).
    # 결과: 'CXMT DDR5 양산 성공'(호재)이 삼성전자·SK하이닉스에 '긍정'으로 나온다. 명세·간선 주석과 반대.
    def test_cxmt_product_success_is_negative_for_korean_memory(self) -> None:
        ex = self.ex({"CXMT": 1.0}, "product_tech")
        self.assertLess(ex["005930"].sign, 0.0)
        self.assertLess(ex["000660"].sign, 0.0)
    def test_cxmt_supply_win_is_negative_for_korean_memory(self) -> None:
        # FIXED(2026-12-02)(높음): 위와 같은 원인(supply_contract).
        ex = self.ex({"CXMT": 1.0}, "supply_contract")
        self.assertLess(ex["000660"].sign, 0.0)

    def test_sector_only_news_reaches_sector_members(self) -> None:
        ex = self.ex(None, "industry_data", sectors={"memory": 1.0})
        for aid in ("MU", "005930", "000660"):
            self.assertEqual(ex[aid].dominant().channel, "sector")
            self.assertEqual(ex[aid].relevance, 1.0)
            self.assertEqual(ex[aid].sign, 1.0)
        self.assertIn("memory", ex)                  # 섹터 자체도 관심 대상
        self.assertNotIn("NVDA", ex)                 # 메모리 섹터 구성원이 아니다
        self.assertNotIn("AAPL", ex)
        # 소속 가중치(삼성전자 semis 0.8)가 반영된다.
        ex2 = self.ex(None, GENERAL, sectors={"semis": 1.0})
        self.assertAlmostEqual(ex2["005930"].relevance, 0.8 * ex2["NVDA"].relevance, places=6)
        self.assertEqual(describe_path(self.cfg, ex2["NVDA"]), "반도체 섹터 뉴스")

    def test_unwatched_sector_itself_is_not_a_target_but_members_are(self) -> None:
        ex = self.ex(None, "industry_data", sectors={"semi_equip": 1.0})
        self.assertNotIn("semi_equip", ex)
        self.assertIn("ASML", ex)
        self.assertIn("042700", ex)

    def test_direct_mention_beats_sector_path(self) -> None:
        # 기사에 직접 나온 기업은 섹터 경로를 타지 않는다.
        ex = self.ex({"MU": 1.0}, "industry_data", sectors={"memory": 1.0})
        chans = set(c.channel for c in ex["MU"].contributions)
        self.assertNotIn("sector", chans)
        self.assertEqual(ex["MU"].dominant().channel, "self")

    def test_relevance_capped_at_one_when_mentioned_and_linked(self) -> None:
        # 5개 주체가 모두 언급되고 서로 공급망으로 얽힌 경우: 직접 + 여러 간접 경로가 겹쳐도 관련도 ≤ 1.
        ex = self.ex({"NVDA": 1.0, "MSFT": 1.0, "GOOGL": 1.0, "AMZN": 1.0, "META": 1.0, "000660": 1.0}, "customer_capex")
        for aid, e in ex.items():
            with self.subTest(aid=aid):
                self.assertTrue(0.0 < e.relevance <= 1.0, e.relevance)
                self.assertTrue(-1.0 <= e.sign <= 1.0, e.sign)
        self.assertGreater(len(ex["NVDA"].contributions), 1)
        self.assertEqual(ex["NVDA"].relevance, 1.0)
        self.assertEqual(ex["000660"].relevance, 1.0)
        # 모든 이벤트 유형 × 모든 단일 주체에 대해 불변식 확인(충돌·범위 밖 값 없음)
        for et in list(self.cfg.event_types) + ["no_such_type"]:
            for aid in self.cfg.assets:
                for e in compute_exposures(self.cfg, ents({aid: 1.0}), et).values():
                    self.assertTrue(0.0 < e.relevance <= 1.0)
                    self.assertTrue(-1.0 <= e.sign <= 1.0)
                    self.assertTrue(e.contributions)

    def test_multiple_paths_add_a_little(self) -> None:
        one = self.ex({"MSFT": 1.0}, "customer_capex")["000660"].relevance
        two = self.ex({"MSFT": 1.0, "GOOGL": 1.0}, "customer_capex")["000660"].relevance
        self.assertGreater(two, one)
        self.assertAlmostEqual(two, 0.7 + 0.3 * 0.7, places=6)

    def test_mention_weight_scales_relevance(self) -> None:
        full = self.ex({"MU": 1.0}, "earnings")
        body = self.ex({"MU": 0.55}, "earnings")
        self.assertAlmostEqual(body["MU"].relevance, 0.55)
        self.assertAlmostEqual(body["000660"].relevance, 0.55 * full["000660"].relevance)

    def test_factor_mention_targets_the_factor(self) -> None:
        ex = self.ex(None, "fx_rates", factors={"usdkrw": 1.0})
        self.assertEqual(list(ex), ["usdkrw"])
        self.assertEqual(ex["usdkrw"].relevance, 1.0)
        self.assertEqual(self.ex(None, "fx_rates", factors={"spx": 1.0}), {})   # watch=false 팩터

    def test_empty_entities_and_zero_transmit(self) -> None:
        self.assertEqual(self.ex(None, "earnings"), {})
        self.assertEqual(compute_exposures(self.cfg, {}, "earnings"), {})
        # noise: 당사자 외 전파 없음
        ex = self.ex({"NVDA": 1.0}, "noise")
        self.assertNotIn("000660", ex)
        self.assertNotIn("AMD", ex)

    def test_describe_path_texts(self) -> None:
        ex = self.ex({"GOOGL": 1.0}, "customer_capex")
        self.assertEqual(describe_path(self.cfg, ex["GOOGL"]), "직접 언급")
        self.assertEqual(describe_path(self.cfg, ex["000660"]), "알파벳의 공급사 (AI 서버 메모리 수요)")
        ex2 = self.ex({"MU": 1.0}, "earnings")
        self.assertTrue(describe_path(self.cfg, ex2["000660"]).startswith("마이크론와 동종·경쟁"))
        self.assertTrue(describe_path(self.cfg, ex2["NVDA"]).startswith("마이크론의 고객사"))
        self.assertEqual(describe_path(self.cfg, ex2["memory"]), "구성 종목 마이크론 뉴스")

    # FIXED(2026-12-02)(중간): '구성 종목 뉴스 → 섹터' 경로(radar/analyze/exposure.py:103-109)는 이벤트 유형의 전달 계수를 보지 않고
    # sector_weight × transmit['self'] 만 쓴다. 그래서 섹터 전파가 0 으로 설정된 유형(내부자 거래·증자·경영진 변동·자사주)도
    # 섹터에 영향 점수가 생긴다(예: 마이크론 임원 매수 → '반도체 섹터 긍정' 다이제스트 행).
    def test_insider_trade_does_not_spill_to_sector(self) -> None:
        ex = self.ex({"MU": 1.0}, "insider_buy")
        self.assertNotIn("semis", ex)
        self.assertNotIn("memory", ex)


# =========================================================================== impact
SCENARIOS: List[Tuple[str, str, float, float, float, str]] = []     # (시나리오, 자산, 점수, 방향, 신뢰도, 즉시 여부)


class ScorerTests(RadarTestCase):
    """명세(docs/research/impact-method.json)의 풀이 예제를 StoryContext 로 재현한다."""

    @classmethod
    def tearDownClass(cls) -> None:
        if SCENARIOS:
            rows = [(n, a, "%.1f" % s, "%+.2f" % d, "%.2f" % c, i) for n, a, s, d, c, i in SCENARIOS]
            sys.stderr.write("\n\n시나리오별 점수 (즉시 기준 %s점)\n%s\n\n" % (
                "65", fmt_table(rows, ["시나리오", "자산", "점수", "방향", "신뢰", "즉시?"])))

    def setUp(self) -> None:
        super().setUp()
        self._fz = freeze_time(NOON)
        self._fz.__enter__()
        self.addCleanup(self._fz.__exit__, None, None, None)
        self.sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5)
        self.t_instant = float(self.cfg.get("alerts.instant_threshold"))
        self.min_conf = float(self.cfg.get("alerts.instant_min_confidence"))

    def run_ctx(self, name: str, show: Tuple[str, ...] = (), **kw: Any) -> Dict[str, Any]:
        kw.setdefault("published_at", NOON)
        ctx = story_ctx(**kw)
        ims = self.sc.score(ctx)
        # 불변식: 0..100, 내림차순, 방향·신뢰도 범위
        self.assertEqual([im.score for im in ims], sorted((im.score for im in ims), reverse=True))
        for im in ims:
            self.assertTrue(0.0 <= im.score <= 100.0, im)
            self.assertTrue(-1.0 <= im.direction <= 1.0, im)
            self.assertTrue(0.05 <= im.confidence <= 0.95, im)
            self.assertGreaterEqual(im.score, float(self.cfg.get("scoring.min_score_keep")))
        out = {im.asset: im for im in ims}
        for a in show:
            im = out.get(a)
            if im is None:
                SCENARIOS.append((name, a, 0.0, 0.0, 0.0, "(기준 미달·제외)"))
            else:
                SCENARIOS.append((name, a, im.score, im.direction, im.confidence, "즉시" if self.is_instant(ctx, im) else "-"))
        return out

    def is_instant(self, ctx: Any, im: Any) -> bool:
        """pipeline.decide 의 즉시 조건(나이 조건 제외)을 그대로 옮긴 것."""
        return bool(
            im.score >= self.t_instant and not ctx.denied
            and (im.confidence >= self.min_conf or ctx.best_tier == 1)
            and (not ctx.rumor or abs(im.components.get("reaction_z", 0.0)) >= 2.0)
        )

    # ---- 예제 1: 알파벳 설비투자 가이던스 상향(공식, 6개 매체, 깜짝) ----
    def test_official_multi_outlet_capex_raise(self) -> None:
        base = dict(event_type="customer_capex", entities=ents({"GOOGL": 1.0}), best_tier=1, n_publishers=6, surprise=1.0)
        pend = self.run_ctx("1a 알파벳 CapEx 상향(공식·6곳·시장반응 대기)", ("GOOGL", "000660", "MU", "NVDA", "005930"), **base)
        z12 = self.run_ctx("1b 〃 하이닉스 z=+1.2", ("000660",), reactions={"000660": 1.2}, **base)
        z23 = self.run_ctx("1c 〃 하이닉스 z=+2.3", ("000660",), reactions={"000660": 2.3}, **base)
        # 공급사는 긍정, 당사자는 혼재
        for a in ("000660", "MU", "NVDA", "005930"):
            self.assertEqual(pend[a].direction, 1.0)
            self.assertGreater(pend[a].expected_move_pct, 0.0)
        self.assertEqual(pend["GOOGL"].direction_label, "혼재")
        self.assertEqual(pend["GOOGL"].expected_move_pct, 0.0)
        self.assertGreater(pend["GOOGL"].components["expected_abs"], 0.0)    # 방향은 모르지만 변동폭은 추정
        # 명세의 순서: 당사자 > 하이닉스=마이크론=엔비디아 > 삼성전자
        self.assertGreater(pend["GOOGL"].score, pend["000660"].score)
        self.assertEqual(pend["000660"].score, pend["MU"].score)
        self.assertGreater(pend["000660"].score, pend["005930"].score)
        # 시장 반응이 확인될수록 점수·신뢰도가 오른다(명세: 71 → 82 → 93).
        self.assertLess(pend["000660"].score, z12["000660"].score)
        self.assertLess(z12["000660"].score, z23["000660"].score)
        self.assertLess(pend["000660"].confidence, z12["000660"].confidence)
        self.assertEqual(pend["000660"].components["pending"], 1.0)
        self.assertEqual(z12["000660"].components["pending"], 0.0)
        # 등급: 대기 중에는 요약 등급(50~64), 시장 확인 후 즉시(≥65). 당사자는 대기 중에도 즉시.
        self.assertTrue(50 <= pend["000660"].score < self.t_instant, pend["000660"].score)
        self.assertGreaterEqual(z12["000660"].score, self.t_instant)
        self.assertGreaterEqual(pend["GOOGL"].score, self.t_instant)
        # 구성요소 값
        c = pend["000660"].components
        self.assertAlmostEqual(c["base"], 0.55 * 1.25, places=3)
        self.assertAlmostEqual(c["relevance"], 0.70, places=3)
        self.assertAlmostEqual(c["corroboration"], min(1.25, 0.85 + 0.15 * math.log2(6)), places=3)
        self.assertEqual(c["credibility"], 1.0)
        self.assertAlmostEqual(pend["000660"].score, 100 * 0.6875 * 0.7 * (0.85 + 0.15 * math.log2(6)), delta=0.1)

    # ---- 예제 2: 대중 HBM 수출통제 ----
    def test_single_source_rumor_vs_confirmed(self) -> None:
        e = ents({"000660": 1.0, "NVDA": 1.0})
        rumor = self.run_ctx("2a 수출통제 '소식통' 단독(통신사 1곳)", ("000660", "NVDA"), event_type="export_control", polarity=-1.0,
                             entities=e, best_tier=2, n_publishers=1, rumor=True)
        multi = self.run_ctx("2b 〃 4곳 보도 + z=-2.4", ("000660", "NVDA"), event_type="export_control", polarity=-1.0,
                             entities=e, best_tier=2, n_publishers=4, rumor=True, reactions={"000660": -2.4, "NVDA": -2.4})
        official = self.run_ctx("2c 〃 공식 발표(6곳)", ("000660", "NVDA", "005930", "MU"), event_type="export_control", polarity=-1.0,
                                entities=e, best_tier=1, n_publishers=6)
        self.assertLess(rumor["000660"].score, multi["000660"].score)
        self.assertLess(multi["000660"].score, official["000660"].score)
        self.assertLess(rumor["000660"].confidence, official["000660"].confidence)
        # 단독 루머: 요약 등급(30~64), 즉시 아님
        self.assertTrue(30 <= rumor["000660"].score < self.t_instant, rumor["000660"].score)
        self.assertAlmostEqual(rumor["000660"].components["credibility"], 0.9 * 0.75, places=3)
        self.assertAlmostEqual(rumor["000660"].components["corroboration"], 0.85, places=3)
        # 루머는 예상 변동폭도 할인
        self.assertAlmostEqual(abs(rumor["000660"].expected_move_pct), 4.0 * 0.75, places=2)
        self.assertAlmostEqual(abs(official["000660"].expected_move_pct), 4.0, places=2)
        # 방향은 모두 부정
        for d in (rumor, multi, official):
            self.assertEqual(d["000660"].direction, -1.0)
        # 공식 발표는 즉시 기준 통과
        self.assertGreaterEqual(official["000660"].score, self.t_instant)
        # 직접 언급되지 않은 삼성전자·마이크론은 하이닉스(peer)·엔비디아(supplier) 경유로 더 낮게
        self.assertLess(official["005930"].score, official["000660"].score)
        self.assertLess(official["005930"].direction, 0.0)

    def test_denied_rumor_scores_low_and_never_instant(self) -> None:
        kw = dict(event_type="mna", entities=ents({"AMD": 1.0}), best_tier=2, n_publishers=5, rumor=True)
        plain = self.run_ctx("6a 인수 루머(5곳)", ("AMD",), **kw)
        denied = self.run_ctx("6b 〃 회사 부인", ("AMD",), denied=True, **kw)
        self.assertLess(denied["AMD"].score, 0.5 * plain["AMD"].score)
        self.assertEqual(denied["AMD"].components["corroboration"], 0.4)
        self.assertEqual(denied["AMD"].components["denied"], 1.0)
        self.assertLess(denied["AMD"].score, float(self.cfg.get("alerts.digest_threshold")))    # 명세: 22점 LOG
        self.assertLess(denied["AMD"].confidence, plain["AMD"].confidence)
        # 부인된 보도는 매체가 아무리 많아도, 시장이 아무리 움직여도 corroboration 이 0.4 로 고정된다.
        loud = self.run_ctx("6c 〃 부인 + 20곳 + z=3", ("AMD",), denied=True, reactions={"AMD": 3.0},
                            **dict(kw, n_publishers=20))
        self.assertEqual(loud["AMD"].components["corroboration"], 0.4)
        ctx = story_ctx(denied=True, **dict(kw, n_publishers=20))
        self.assertFalse(self.is_instant(ctx, loud["AMD"]))

    def test_analyst_target_only_is_log_level(self) -> None:
        r = self.run_ctx("6d 목표가 상향만(주요 매체 1곳)", ("NVDA",), event_type="analyst", entities=ents({"NVDA": 1.0}),
                         best_tier=3, n_publishers=1)
        self.assertLess(r["NVDA"].score, float(self.cfg.get("alerts.digest_threshold")))

    # ---- 신규성: Store 에 과거 스토리를 만들어 재탕 할인 확인 ----
    def test_stale_rehash_gets_novelty_discount(self) -> None:
        title = "Alphabet raises 2026 capital spending forecast to $185 billion"
        with freeze_time(NOON - timedelta(hours=20)):
            pipe = Pipeline(self.cfg, self.store)
            r0 = cycle(pipe, [news(title, publisher="Reuters", at=NOON - timedelta(hours=20))])
        (ctx0, ims0), = r0["analyzed"].values()
        self.assertEqual(ctx0.event_type, "customer_capex")
        self.assertEqual(ims0[0].components["novelty"], 1.0)        # 첫 보도는 신규성 1.0
        first = {im.asset: im for im in ims0}
        with freeze_time(NOON):
            pipe = Pipeline(self.cfg, self.store)
            # 창(12h) 밖이라 새 스토리가 되지만 내용은 어제 기사 재탕
            r1 = cycle(pipe, [news(title + " on AI demand", publisher="Reuters", url="https://reuters.example.com/rehash")])
            (ctx1, ims1), = r1["analyzed"].values()
            self.assertNotEqual(ctx1.story_id, ctx0.story_id)
            nov = self.sc.novelty(ctx1)
            self.assertAlmostEqual(nov, 0.2, places=6)                 # 바닥값
            # 재탕은 알림 기준 아래로 떨어진다(명세: 'rehash of yesterday's capex story -> 9').
            self.assertTrue(all(im.score < float(self.cfg.get("alerts.digest_threshold")) for im in ims1))
            self.assertEqual(r1["instant"], [])
            self.assertEqual([a for a in self.store.story_alerts(ctx1.story_id)], [])
            top = ims1[0].score if ims1 else 0.0
            SCENARIOS.append(("4a CapEx 첫 보도(통신사 1곳, 20시간 전 채점)", "GOOGL", first["GOOGL"].score, first["GOOGL"].direction, first["GOOGL"].confidence, "-"))
            SCENARIOS.append(("4b 〃 다음 날 재탕(신규성 0.2)", ims1[0].asset if ims1 else "GOOGL", top, 0.0, ims1[0].confidence if ims1 else 0.0, "-"))
            self.assertLess(top, 0.3 * first["GOOGL"].score)
            # 같은 유형이지만 주체가 다른 새 사건은 할인받지 않는다.
            r2 = cycle(pipe, [news("Meta lifts capex outlook as AI spending accelerates", publisher="Reuters")])
            (ctx2, ims2), = r2["analyzed"].values()
            self.assertEqual(ctx2.event_type, "customer_capex")
            self.assertEqual(ims2[0].components["novelty"], 1.0)

    def test_novelty_ignores_other_event_types_and_other_subjects(self) -> None:
        with freeze_time(NOON - timedelta(hours=20)):
            cycle(Pipeline(self.cfg, self.store), [news("Micron beats estimates on record HBM revenue", at=NOON - timedelta(hours=20))])
        toks = set(T.features("Micron beats estimates on record HBM revenue"))
        same = story_ctx(story_id=99, event_type="earnings", entities=ents({"MU": 1.0}), tokens=toks)
        other_type = story_ctx(story_id=99, event_type="guidance", entities=ents({"MU": 1.0}), tokens=toks)
        other_subj = story_ctx(story_id=99, event_type="earnings", entities=ents({"AAPL": 1.0}), tokens=toks)
        self.assertAlmostEqual(self.sc.novelty(same), 0.2)
        self.assertEqual(self.sc.novelty(other_type), 1.0)
        self.assertEqual(self.sc.novelty(other_subj), 1.0)
        # 조회 기간(3일) 밖이면 할인 없음
        with freeze_time(NOON + timedelta(days=4)):
            self.assertEqual(Scorer(self.cfg, self.store).novelty(same), 1.0)
        # 자기보다 나중에 생긴 스토리는 비교 대상이 아니다(첫 보도가 뒤늦은 재탕 때문에 깎이지 않게).
        earlier = story_ctx(story_id=0, event_type="earnings", entities=ents({"MU": 1.0}), tokens=toks)
        self.assertEqual(self.sc.novelty(earlier), 1.0)

    # FIXED(2026-12-02)(높음): 신규성(재탕) 할인이 뉴스가 아닌 항목(kind=insider/market/filing/macro)에도 적용된다
    # (radar/analyze/impact.py:113-152, score_text:200). 수집기가 uid 로 이미 고유하게 만든 '서로 다른 사실'인데 제목 틀이 같아서
    # 재탕 취급된다 → 여러 임원의 동시 매수(클러스터 — 명세 예제 4 '77점 즉시')가 두 번째·세 번째 신고부터 깎이고,
    # 더 커진 주가 급변(2.6σ → 4.4σ)이 오히려 더 낮은 점수를 받는다.
    def test_non_news_items_are_not_discounted_as_rehash(self) -> None:
        pipe = Pipeline(self.cfg, self.store)
        mk = lambda title, uid, mag, h: news(  # noqa: E731
            title, kind=KIND_INSIDER, source="sec_form4", tier=1, publisher="SEC EDGAR", hints=["MU"], event_hint="insider_buy",
            polarity_hint=1.0, magnitude_hint=mag, uid=uid, at=NOON - timedelta(hours=h))
        novs = []
        for it in (mk("마이크론(MU) CFO Mark Murphy 장내매수 10,000주 · $1.2M", "f4-1", 0.60, 3),
                   mk("마이크론(MU) CEO Sanjay Mehrotra 장내매수 20,000주 · $2.4M", "f4-2", 0.70, 2),
                   mk("마이크론(MU) 이사 Mary Pat McCarthy 장내매수 5,000주 · $0.6M", "f4-3", 0.77, 1)):
            (ctx, ims), = cycle(pipe, [it])["analyzed"].values()
            novs.append(ims[0].components["novelty"])
        self.assertEqual(novs, [1.0, 1.0, 1.0])
    def test_bigger_price_move_scores_higher_than_earlier_smaller_one(self) -> None:
        # FIXED(2026-12-02)(높음): 위와 같은 원인(kind=market). 같은 날 더 큰 급변이 '재탕'으로 깎인다.
        pipe = Pipeline(self.cfg, self.store)
        mk = lambda title, uid, mag, h: news(  # noqa: E731
            title, kind=KIND_MARKET, source="market", tier=1, publisher="시장 데이터", hints=["NVDA"], event_hint="price_move",
            polarity_hint=1.0, magnitude_hint=mag, uid=uid, at=NOON - timedelta(hours=h))
        (c1, i1), = cycle(pipe, [mk("엔비디아 +5.2% 급등 (2.6σ, 벤치마크 대비 +3.1%p)", "pm-1", 0.65, 3)])["analyzed"].values()
        (c2, i2), = cycle(pipe, [mk("엔비디아 +8.9% 급등 (4.4σ, 벤치마크 대비 +6.0%p)", "pm-2", 1.0, 0)])["analyzed"].values()
        self.assertGreater(i2[0].score, i1[0].score)

    # ---- 시간 감쇠 ----
    def test_decay_with_age(self) -> None:
        kw = dict(event_type="earnings", entities=ents({"MU": 1.0}), best_tier=2, n_publishers=5, surprise=1.0)
        hl = float(self.cfg.event_types["earnings"]["half_life_h"])
        fresh = self.run_ctx("5a 마이크론 깜짝 실적(통신사·5곳) 직후", ("MU", "000660", "005930"), **kw)
        half = self.run_ctx("5b 〃 36시간 뒤", ("MU",), published_at=NOON - timedelta(hours=hl / 2), **kw)
        full = self.run_ctx("5c 〃 72시간 뒤(반감기)", ("MU",), published_at=NOON - timedelta(hours=hl), **kw)
        self.assertAlmostEqual(full["MU"].components["decay"], 0.5, places=3)
        self.assertAlmostEqual(half["MU"].components["decay"], 0.5 ** 0.5, places=3)
        self.assertAlmostEqual(full["MU"].score, fresh["MU"].score / 2.0, delta=0.15)
        self.assertGreater(fresh["MU"].score, half["MU"].score)
        self.assertGreater(half["MU"].score, full["MU"].score)
        # 미래 시각으로 찍힌 스토리는 감쇠 1.0 (음수 나이로 점수가 부풀지 않는다).
        future = self.run_ctx("미래 시각", (), published_at=NOON + timedelta(hours=5), **kw)
        self.assertEqual(future["MU"].components["decay"], 1.0)
        self.assertEqual(future["MU"].score, fresh["MU"].score)
        # 동종 전이: 하이닉스·삼성전자 긍정, 당사자보다 낮음
        self.assertGreater(fresh["MU"].score, fresh["000660"].score)
        self.assertGreater(fresh["000660"].score, fresh["005930"].score)
        self.assertEqual(fresh["000660"].direction, 1.0)
        self.assertGreaterEqual(fresh["MU"].score, self.t_instant)
        # 간접 경로의 예상 변동은 당사자보다 작다.
        self.assertLess(fresh["000660"].expected_move_pct, fresh["MU"].expected_move_pct)

    # ---- 시장 반응 확인 ----
    def test_market_multiplier_steps(self) -> None:
        mm = Scorer.market_multiplier
        self.assertEqual(mm(None), 1.0)
        self.assertEqual([mm(z) for z in (0.0, 0.49, 0.5, 0.99, 1.0, 1.99, 2.0, 2.99, 3.0, 5.0)],
                         [0.85, 0.85, 1.0, 1.0, 1.15, 1.15, 1.3, 1.3, 1.4, 1.4])
        self.assertEqual(mm(-2.5), mm(2.5))
        zs = [0.0, 0.3, 0.7, 1.2, 2.2, 3.5]
        vals = [mm(z) for z in zs]
        self.assertEqual(vals, sorted(vals))            # 단조 증가

    def test_market_confirmation_and_contra_flag(self) -> None:
        kw = dict(event_type="earnings", entities=ents({"MU": 1.0}), best_tier=2, n_publishers=2)
        pend = self.run_ctx("7a 마이크론 호실적(2곳) 시장반응 대기", ("MU",), **kw)
        shrug = self.run_ctx("7b 〃 z=+0.2 (무반응)", ("MU",), reactions={"MU": 0.2}, **kw)
        agree = self.run_ctx("7c 〃 z=+2.1 (동의)", ("MU",), reactions={"MU": 2.1}, **kw)
        contra = self.run_ctx("7d 〃 z=-2.1 (시장 반대)", ("MU",), reactions={"MU": -2.1}, **kw)
        self.assertLess(shrug["MU"].score, pend["MU"].score)
        self.assertGreater(agree["MU"].score, pend["MU"].score)
        self.assertEqual(shrug["MU"].components["market_conf"], 0.85)
        self.assertEqual(agree["MU"].components["market_conf"], 1.3)
        self.assertEqual(agree["MU"].components["contra"], 0.0)
        self.assertEqual(contra["MU"].components["contra"], 1.0)
        self.assertEqual(contra["MU"].components["reaction_z"], -2.1)
        # 신뢰도: 동의 > 대기 > 무반응 > 반대
        self.assertGreater(agree["MU"].confidence, pend["MU"].confidence)
        self.assertGreater(pend["MU"].confidence, shrug["MU"].confidence)
        self.assertGreater(shrug["MU"].confidence, contra["MU"].confidence)
        # 반대 방향이어도 |z| 가 작으면 contra 아님
        small = self.run_ctx("z=-1.0", (), reactions={"MU": -1.0}, **kw)
        self.assertEqual(small["MU"].components["contra"], 0.0)
        # 방향을 모르는 기사(극성 0)는 contra 판단 대상이 아니다.
        neutral = self.run_ctx("극성 0", (), reactions={"MU": -3.0}, polarity=0.0, **kw)
        self.assertEqual(neutral["MU"].components["contra"], 0.0)
        # 반응은 해당 자산에만 적용된다(하이닉스는 대기 상태 그대로).
        self.assertEqual(agree["000660"].components["pending"], 1.0)
        self.assertEqual(agree["000660"].score, pend["000660"].score)

    # FIXED(2026-12-02)(중간): 명세 3절 "sign(z) 가 예상 방향과 반대이고 |z| ≥ 1.5 면: M 은 유지, direction = mixed, '시장 반대' 표시".
    # 구현은 contra 플래그만 세우고 direction 을 그대로 둔다(radar/analyze/impact.py:214-217). 그래서 주가가 -2σ 로 빠지는 중에도
    # 알림 머리말은 '🟢 마이크론 긍정 NN점'이고(카카오 문구에는 contra 표시가 아예 없다), 점수는 시장 배수로 오히려 올라간다.
    def test_contra_reaction_makes_direction_mixed(self) -> None:
        kw = dict(event_type="earnings", entities=ents({"MU": 1.0}), best_tier=2, n_publishers=2)
        contra = self.run_ctx("contra", (), reactions={"MU": -2.1}, **kw)
        self.assertEqual(contra["MU"].direction_label, "혼재")

    # ---- 단조성 ----
    def test_monotonic_in_obvious_directions(self) -> None:
        def s(**kw: Any) -> float:
            base = dict(event_type="supply_contract", entities=ents({"000660": 1.0}), best_tier=3, n_publishers=1)
            base.update(kw)
            return self.run_ctx("mono", (), **base)["000660"].score

        pubs = [s(n_publishers=n) for n in (1, 2, 4, 8, 16, 64)]
        self.assertEqual(pubs, sorted(pubs))
        self.assertLess(pubs[0], pubs[3])
        self.assertEqual(pubs[-1], pubs[-2])                         # 상한(1.25)에서 포화
        tiers = [s(best_tier=t, n_publishers=2) for t in (5, 4, 3, 2, 1)]
        self.assertEqual(tiers, sorted(tiers))
        self.assertLess(tiers[0], tiers[-1])
        self.assertLess(s(surprise=-1.0), s())
        self.assertLess(s(), s(surprise=1.0))
        self.assertLess(s(rumor=True), s())
        self.assertLess(s(type_certainty=0.3), s(type_certainty=1.0))
        self.assertLess(s(entities=ents({"000660": 0.55})), s())
        self.assertLess(s(best_tier=3, urgent=True), s(best_tier=2, urgent=True))
        self.assertEqual(s(best_tier=3, urgent=True), s(best_tier=3))    # 속보 가산은 통신사·공식 출처만
        self.assertGreater(s(best_tier=2, urgent=True), s(best_tier=2))
        self.assertEqual(s(n_publishers=0), s(n_publishers=1))        # 0 이 들어와도 log2 오류 없음

    def test_official_single_document_is_not_discounted(self) -> None:
        one = self.run_ctx("x", (), event_type="disclosure", entities=ents({"005930": 1.0}), best_tier=1, n_publishers=1)
        self.assertEqual(one["005930"].components["corroboration"], 1.0)
        wire = self.run_ctx("x", (), event_type="disclosure", entities=ents({"005930": 1.0}), best_tier=2, n_publishers=1)
        self.assertEqual(wire["005930"].components["corroboration"], 0.85)

    def test_priority_multiplier(self) -> None:
        kw = dict(event_type="analyst", entities=ents({"NVDA": 1.0}), best_tier=2, n_publishers=2)
        before = self.run_ctx("p", (), **kw)["NVDA"].score
        self.cfg.assets["NVDA"]["priority"] = 1.2
        self.addCleanup(self.cfg.assets["NVDA"].__setitem__, "priority", 1.0)
        after = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5).score(story_ctx(published_at=NOON, **kw))[0].score
        self.assertAlmostEqual(after, before * 1.2, delta=0.1)

    def test_volatility_scales_expected_move_not_score(self) -> None:
        kw = dict(event_type="earnings", entities=ents({"MU": 1.0}), best_tier=2, n_publishers=2)
        lo = Scorer(self.cfg, self.store, sigma_fn=lambda s: 1.0).score(story_ctx(published_at=NOON, **kw))[0]
        ref = Scorer(self.cfg, self.store, sigma_fn=lambda s: 2.5).score(story_ctx(published_at=NOON, **kw))[0]
        hi = Scorer(self.cfg, self.store, sigma_fn=lambda s: 9.0).score(story_ctx(published_at=NOON, **kw))[0]
        self.assertEqual(lo.score, hi.score)
        self.assertAlmostEqual(ref.expected_move_pct, 6.0, places=2)
        self.assertAlmostEqual(lo.expected_move_pct, 6.0 * 0.6, places=2)      # 하한 0.6
        self.assertAlmostEqual(hi.expected_move_pct, 6.0 * 1.5, places=2)      # 상한 1.5
        # 시세가 없으면 기준 변동성으로 대신한다.
        nodata = Scorer(self.cfg, self.store).score(story_ctx(published_at=NOON, **kw))[0]
        self.assertAlmostEqual(nodata.expected_move_pct, 6.0, places=2)

    def test_sector_only_story_is_discounted_and_reaches_members(self) -> None:
        r = self.run_ctx("8 D램 가격 상승(섹터 기사, 통신사 3곳)", ("000660", "005930", "MU", "memory"), event_type="industry_data",
                         entities=ents(None, {"memory": 1.0}), best_tier=2, n_publishers=3)
        for a in ("000660", "005930", "MU", "memory"):
            self.assertEqual(r[a].direction, 1.0)
        self.assertNotIn("NVDA", r)
        expect = 100 * 0.4 * 1.0 * 0.9 * (0.85 + 0.15 * math.log2(3)) * 0.7      # sector_only_factor 0.7
        self.assertAlmostEqual(r["000660"].score, expect, delta=0.1)

    def test_magnitude_hint_overrides_base_and_caps_at_100(self) -> None:
        lo = self.run_ctx("3a 엔비디아 CFO 10b5-1 계획 매도(강도 0.12)", ("NVDA",), kind=KIND_INSIDER, event_type="insider_sell",
                          polarity=-1.0, entities=ents({"NVDA": 1.0}), best_tier=1, magnitude_hint=0.12)
        mid = self.run_ctx("3b 엔비디아 CFO 재량 매도 $20M(강도 0.42)", ("NVDA",), kind=KIND_INSIDER, event_type="insider_sell",
                           polarity=-1.0, entities=ents({"NVDA": 1.0}), best_tier=1, magnitude_hint=0.42)
        hi = self.run_ctx("3c 마이크론 임원 3명 동시 매수(강도 0.77)", ("MU",), kind=KIND_INSIDER, event_type="insider_buy",
                          entities=ents({"MU": 1.0}), best_tier=1, magnitude_hint=0.77)
        one = self.run_ctx("3d 마이크론 이사 1명 $300k 매수(강도 0.25)", ("MU",), kind=KIND_INSIDER, event_type="insider_buy",
                           entities=ents({"MU": 1.0}), best_tier=1, magnitude_hint=0.25)
        self.assertAlmostEqual(lo["NVDA"].score, 12.0, delta=0.1)
        self.assertAlmostEqual(mid["NVDA"].score, 42.0, delta=0.1)
        self.assertAlmostEqual(hi["MU"].score, 77.0, delta=0.1)          # 명세 예제 4: 77 INSTANT
        self.assertAlmostEqual(one["MU"].score, 25.0, delta=0.1)         # 명세 예제 4: 25
        self.assertGreaterEqual(hi["MU"].score, self.t_instant)
        self.assertLess(mid["NVDA"].score, self.t_instant)
        self.assertEqual(lo["NVDA"].direction, -1.0)
        big = self.run_ctx("hint>1", (), event_type="disclosure", entities=ents({"005930": 1.0}), best_tier=1, magnitude_hint=1.5)
        self.assertEqual(big["005930"].score, 100.0)
        zero = self.run_ctx("hint=0", (), event_type="disclosure", entities=ents({"005930": 1.0}), best_tier=1, magnitude_hint=0.0)
        self.assertEqual(zero, {})

    def test_edge_inputs_do_not_crash(self) -> None:
        self.assertEqual(self.sc.score(story_ctx(published_at=NOON, event_type="earnings", entities=ents())), [])
        self.assertEqual(self.sc.score(story_ctx(published_at=NOON, event_type="earnings", entities={})), [])
        unk = self.sc.score(story_ctx(published_at=NOON, event_type="no_such_type", entities=ents({"NVDA": 1.0})))
        self.assertEqual(unk[0].asset, "NVDA")
        # watch=false 주체 단독 기사: 주체 자신은 빠지고 연결된 관심 종목만 남는다.
        r = self.run_ctx("인텔 실적", (), event_type="earnings", entities=ents({"INTC": 1.0}), best_tier=2, n_publishers=3)
        self.assertNotIn("INTC", r)
        self.assertIn("AMD", r)
        # 모르는 자산 id 는 조용히 무시
        r2 = self.sc.score(story_ctx(published_at=NOON, event_type="earnings", entities=ents({"ZZZZ": 1.0})))
        self.assertEqual(r2, [])
        # 범위 밖 등급·확신 값
        r3 = self.sc.score(story_ctx(published_at=NOON, event_type="earnings", entities=ents({"MU": 1.0}), best_tier=9,
                                     type_certainty=7.0, polarity=3.0, polarity_confidence=9.0))
        self.assertTrue(all(0 <= im.score <= 100 and -1 <= im.direction <= 1 and im.confidence <= 0.95 for im in r3))

    # ---- 정량 경로: 팩터 충격 ----
    def _seed_betas(self) -> None:
        self.store.save_betas("NVDA", [("sox", 1.5, 12.0, 0.60, 120), ("us10y", -0.05, -2.5, 0.05, 120), ("vix", -0.02, -0.5, 0.0, 120),
                                       ("sox|mkt", 0.9, 6.0, 0.7, 120)])
        self.store.save_betas("000660", [("sox", 0.8, 5.0, 0.20, 120), ("usdkrw", -0.9, -3.0, 0.08, 120)])
        self.store.save_betas("AAPL", [("sox", 0.5, 1.9, 0.02, 120)])          # 유의하지 않음(|t|<2)
        self.store.commit()

    def _seed_prices(self, symbol: str, sd: float, seed: int) -> float:
        ds = business_days(70)
        insert_series(self.store, symbol, ds, closes_from_returns(gauss_series(seed, 69, sd)))
        return B.asset_sigma(self.store, symbol)

    def test_factor_shock_quant_path(self) -> None:
        self._seed_betas()
        sig_nv = self._seed_prices("NVDA", 3.0, 11)
        sig_hy = self._seed_prices("000660.KS", 4.0, 12)
        self.assertTrue(2.2 < sig_nv < 3.8 and 3.0 < sig_hy < 5.0, (sig_nv, sig_hy))
        sc = Scorer(self.cfg, self.store)                      # 실제 시세로 σ 계산
        ims = {im.asset: im for im in sc.score_factor_moves({"sox": -4.0}, {"sox": -2.5}, label="SOX 급락")}
        for name, a in (("9a SOX -4% (2.5σ) 충격", "sox"), ("9a 〃 → 엔비디아(β 1.5)", "NVDA"), ("9a 〃 → SK하이닉스(β 0.8)", "000660")):
            SCENARIOS.append((name, a, ims[a].score, ims[a].direction, ims[a].confidence, "즉시" if ims[a].score >= self.t_instant and ims[a].confidence >= self.min_conf else "-"))
        # 팩터 자체: |z|/4 × 우선순위
        self.assertAlmostEqual(ims["sox"].score, 100 * 2.5 / 4.0, places=1)
        self.assertEqual(ims["sox"].direction, -1.0)
        self.assertEqual(ims["sox"].expected_move_pct, -4.0)
        self.assertEqual(ims["sox"].confidence, 0.9)
        self.assertEqual(ims["sox"].path, "SOX 급락")
        # 종목: 베타 × 변동, 점수 = |예상|/(1.5σ) × t 보정
        self.assertAlmostEqual(ims["NVDA"].expected_move_pct, -6.0, places=2)
        self.assertEqual(ims["NVDA"].direction, -1.0)
        self.assertAlmostEqual(ims["NVDA"].score, min(100.0, 100 * 6.0 / (1.5 * sig_nv)), delta=0.15)
        self.assertAlmostEqual(ims["000660"].expected_move_pct, -3.2, places=2)
        self.assertAlmostEqual(ims["000660"].score, 100 * 3.2 / (1.5 * sig_hy), delta=0.15)
        self.assertAlmostEqual(ims["NVDA"].components["sigma"], round(sig_nv, 2))
        self.assertNotIn("AAPL", ims)                          # |t| < 2 인 베타는 쓰지 않는다
        self.assertNotIn("MU", ims)                            # 베타가 없는 종목
        self.assertIn("-4.00%", ims["NVDA"].path)
        self.assertIn("민감도 1.50", ims["NVDA"].path)
        # 점수 범위·정렬
        lst = sc.score_factor_moves({"sox": -40.0}, {"sox": -25.0})
        self.assertTrue(all(0 <= im.score <= 100 for im in lst))
        self.assertEqual([im.score for im in lst], sorted([im.score for im in lst], reverse=True))
        # 변동이 클수록 점수도 크다(단조).
        small = {im.asset: im for im in sc.score_factor_moves({"sox": -1.0}, {"sox": -0.7})}
        self.assertLess(small["NVDA"].score, ims["NVDA"].score)
        self.assertAlmostEqual(small["sox"].score, 17.5, places=1)   # 0.7σ → 17.5점: min_score_keep(8) 이상이라 유지
        self.assertLess(small["sox"].score, ims["sox"].score)

    def test_factor_shock_small_factor_kept_or_dropped_by_min_score(self) -> None:
        sc = Scorer(self.cfg, self.store)
        self.assertEqual(sc.score_factor_moves({"sox": 0.3}, {"sox": 0.2}), [])                  # 5점 < 8점
        kept = sc.score_factor_moves({"sox": 0.9}, {"sox": 0.7})
        self.assertEqual([(im.asset, im.score) for im in kept], [("sox", 17.5)])
        self.assertEqual(sc.score_factor_moves({"sox": 5.0}, {}), [])                             # z 를 모르는 팩터는 자체 점수 없음
        self.assertEqual(sc.score_factor_moves({"spx": 5.0}, {"spx": 4.0}), [])                   # watch=false 팩터
        self.assertEqual(sc.score_factor_moves({"nope": 5.0}, {"nope": 4.0}), [])                 # 모르는 팩터
        self.assertEqual(sc.score_factor_moves({}), [])

    def test_dominant_factor_selection_no_double_counting(self) -> None:
        self._seed_betas()
        sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 3.0)
        # NVDA: sox 1.5×(-4) = -6.0 vs us10y -0.05×(+12bp) = -0.6 → sox 가 지배. 합산(-6.6)하지 않는다.
        ims = {im.asset: im for im in sc.score_factor_moves({"sox": -4.0, "us10y": 12.0}, {"sox": -2.5, "us10y": 2.2})}
        self.assertAlmostEqual(ims["NVDA"].expected_move_pct, -6.0, places=2)
        self.assertTrue(ims["NVDA"].path.startswith("필라델피아 반도체지수"))
        # 금리만 움직이면 금리 베타를 쓴다(단위 bp).
        only = {im.asset: im for im in sc.score_factor_moves({"us10y": 40.0}, {"us10y": 4.0})}
        self.assertAlmostEqual(only["NVDA"].expected_move_pct, -2.0, places=2)
        self.assertIn("bp", only["NVDA"].path)
        self.assertEqual(only["us10y"].components["unit_bp"], 1.0)
        self.assertEqual(only["us10y"].expected_move_pct, 40.0)
        self.assertEqual(only["us10y"].direction, 1.0)
        # 하이닉스: 환율 -0.9×(+2%) = -1.8 vs sox 0.8×(-1) = -0.8 → 환율이 지배
        fx = {im.asset: im for im in sc.score_factor_moves({"sox": -1.0, "usdkrw": 2.0}, {"usdkrw": 3.0})}
        self.assertAlmostEqual(fx["000660"].expected_move_pct, -1.8, places=2)
        self.assertTrue(fx["000660"].path.startswith("원/달러 환율"))
        # 시장 통제 베타('sox|mkt')는 충격 계산에 섞이지 않는다.
        self.assertNotIn("sox|mkt", sc.betas()["NVDA"].get("sox", {}))
        self.assertEqual(sc.betas()["NVDA"]["sox"]["beta"], 1.5)

    # FIXED(2026-12-02)(중간): score_factor_moves 의 경로 문구가 '지배 팩터의 변동'이 아니라 for 루프가 마지막으로 돈 팩터의 변동(mv)을 찍는다
    # (radar/analyze/impact.py:313 — best 에 mv 를 담지 않고 루프 변수 mv 를 재사용). 팩터가 둘 이상이면
    # '필라델피아 반도체지수 +12.00% × 민감도 1.50' 처럼 틀린 숫자·틀린 부호가 알림에 나간다(예상 변동 수치 자체는 맞다).
    def test_path_text_shows_the_dominant_factors_own_move(self) -> None:
        self._seed_betas()
        sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 3.0)
        ims = {im.asset: im for im in sc.score_factor_moves({"sox": -4.0, "us10y": 12.0}, {"sox": -2.5, "us10y": 2.2})}
        self.assertIn("필라델피아 반도체지수 -4.00%", ims["NVDA"].path)

    def test_macro_expected_only(self) -> None:
        self._seed_betas()
        sc = Scorer(self.cfg, self.store, sigma_fn=lambda s: 3.0)
        mv, z = {"us10y": 18.0, "usdkrw": 0.75}, {"us10y": 3.0, "usdkrw": 3.0}
        obs = {im.asset: im for im in sc.score_factor_moves(mv, z, label="미 근원 CPI +0.3%p 서프라이즈", observed=True)}
        exp = {im.asset: im for im in sc.score_factor_moves(mv, z, label="미 근원 CPI +0.3%p 서프라이즈", observed=False)}
        SCENARIOS.append(("10 미 근원 CPI 3σ 서프라이즈(예상치, 관측 전)", "us10y", exp["us10y"].score, exp["us10y"].direction, exp["us10y"].confidence,
                          "즉시(공식)" if exp["us10y"].score >= self.t_instant else "-"))
        SCENARIOS.append(("10 〃", "usdkrw", exp["usdkrw"].score, exp["usdkrw"].direction, exp["usdkrw"].confidence,
                          "즉시(공식)" if exp["usdkrw"].score >= self.t_instant else "-"))
        self.assertEqual(obs["us10y"].score, exp["us10y"].score)
        self.assertEqual(exp["us10y"].score, 75.0)
        self.assertEqual(obs["us10y"].confidence, 0.9)
        self.assertEqual(exp["us10y"].confidence, 0.55)             # 기대값일 뿐이면 신뢰도를 낮춘다
        self.assertEqual(exp["us10y"].components["observed"], 0.0)
        self.assertEqual(obs["us10y"].components["observed"], 1.0)
        # Scorer.score: extra 로 들어온 정량 항목은 기본적으로 정량 경로만 탄다.
        ctx = story_ctx(published_at=NOON, kind="macro", event_type="macro_release", best_tier=1, entities=ents({"NVDA": 1.0}),
                        extra={"factor_moves": mv, "factor_z": z, "expected_only": True, "label": "미 근원 CPI"})
        via = {im.asset: im for im in sc.score(ctx)}
        self.assertEqual(via["us10y"].confidence, 0.55)
        self.assertEqual(via["us10y"].path, "미 근원 CPI")
        self.assertTrue(all(im.components.get("factor") or im.components.get("quant") for im in via.values()))
        # quant_only=False 면 텍스트 점수와 합쳐 자산별 최고점을 남긴다.
        ctx2 = story_ctx(published_at=NOON, kind="macro", event_type="macro_release", best_tier=1, entities=ents({"NVDA": 1.0}),
                         extra={"factor_moves": mv, "factor_z": z, "expected_only": True, "quant_only": False})
        both = {im.asset: im for im in sc.score(ctx2)}
        self.assertIn("us10y", both)
        self.assertIn("NVDA", both)
        self.assertEqual(both["NVDA"].path, "직접 언급")            # 텍스트 55점 > 정량(β -0.05 × 18bp = -0.9% → 20점)
        self.assertEqual(len(both), len(set(both)))
        # factor_moves 가 비어 있으면 텍스트 경로
        ctx3 = story_ctx(published_at=NOON, event_type="macro_release", best_tier=1, entities=ents({"NVDA": 1.0}), extra={"factor_moves": {}})
        self.assertEqual(sc.score(ctx3)[0].path, "직접 언급")

    def test_scenario_table_instant_threshold_summary(self) -> None:
        """settings.json 의 즉시 기준(65점)과 요약 기준(30점)이 그대로인지 — 표의 '즉시?' 열 해석 기준."""
        self.assertEqual(self.t_instant, 65)
        self.assertEqual(float(self.cfg.get("alerts.digest_threshold")), 30)
        self.assertEqual(self.min_conf, 0.5)


# =========================================================================== betas
class BetaTests(RadarTestCase):
    def test_ols_exact_linear_model(self) -> None:
        x1 = gauss_series(1, 60)
        x2 = gauss_series(2, 60)
        y = [1.0 + 2.0 * a - 3.0 * b for a, b in zip(x1, x2)]
        res = B.ols(y, [x1, x2])
        assert res is not None
        coef, t, r2 = res
        for got, want in zip(coef, (1.0, 2.0, -3.0)):
            self.assertAlmostEqual(got, want, places=8)
        self.assertAlmostEqual(r2, 1.0, places=10)

    def test_ols_noisy_model_tstats(self) -> None:
        n = 200
        x1, x2, e = gauss_series(3, n), gauss_series(4, n), gauss_series(5, n, 0.5)
        y = [0.5 + 1.5 * a + 0.0 * b + c for a, b, c in zip(x1, x2, e)]
        res = B.ols(y, [x1, x2])
        assert res is not None
        coef, t, r2 = res
        self.assertAlmostEqual(coef[1], 1.5, delta=0.1)
        self.assertGreater(abs(t[1]), 20)
        self.assertLess(abs(t[2]), 2.0)            # 무관한 변수는 유의하지 않다
        self.assertTrue(0.8 < r2 < 1.0)
        # t 값 검산(단변량): t = b / (s / sqrt(Sxx))
        res1 = B.ols(y, [x1])
        assert res1 is not None
        (a, b), (ta, tb), _ = res1
        xm = sum(x1) / n
        sxx = sum((v - xm) ** 2 for v in x1)
        s2 = sum((yy - a - b * xx) ** 2 for xx, yy in zip(x1, y)) / (n - 2)
        self.assertAlmostEqual(tb, b / math.sqrt(s2 / sxx), places=6)

    def test_ols_degenerate_inputs(self) -> None:
        x = gauss_series(6, 9)
        self.assertIsNone(B.ols([2 * v for v in x], [x]))                    # 표본 부족(n < k+8)
        x = gauss_series(6, 30)
        self.assertIsNone(B.ols(x, [[1.0] * 30]))                            # 절편과 완전 공선
        self.assertIsNone(B.ols(x, [x, [2 * v for v in x]]))                 # 설명변수끼리 완전 공선
        res = B.ols([5.0] * 30, [x])                                         # y 가 상수 → R² 0, 오류 없음
        assert res is not None
        self.assertEqual(res[2], 0.0)
        self.assertIsNone(B.ols([], []))

    def test_returns_and_level_changes(self) -> None:
        ser = [("2026-11-02", 100.0), ("2026-11-03", 110.0), ("2026-11-04", 99.0)]
        r = B.pct_returns(ser)
        self.assertEqual(list(r), ["2026-11-03", "2026-11-04"])
        self.assertAlmostEqual(r["2026-11-03"], 10.0)
        self.assertAlmostEqual(r["2026-11-04"], -10.0)
        self.assertEqual(B.pct_returns([("a", 0.0), ("b", 5.0)]), {})        # 0 가격은 건너뛴다
        self.assertEqual(B.pct_returns([]), {})
        lv = B.level_changes([("d1", 4.00), ("d2", 4.12), ("d3", 4.05)], 100.0)
        self.assertAlmostEqual(lv["d2"], 12.0)
        self.assertAlmostEqual(lv["d3"], -7.0)
        self.assertEqual(B.stdev([1.0]), 0.0)
        self.assertAlmostEqual(B.stdev([1.0, 2.0, 3.0, 4.0]), math.sqrt(5.0 / 3.0))

    def test_align_same_day_and_lagged(self) -> None:
        asset = {"2026-11-09": 1.0, "2026-11-10": 2.0, "2026-11-11": 3.0, "2026-11-16": 4.0}      # 월·화·수 … 다음 주 월
        factor = {"2026-11-06": 0.6, "2026-11-09": 0.9, "2026-11-10": 1.0, "2026-11-13": 1.3}     # 금·월·화 … 금
        same = B._align(asset, factor, lag_prev=False)
        self.assertEqual(same, {"2026-11-09": 0.9, "2026-11-10": 1.0})
        lag = B._align(asset, factor, lag_prev=True)
        self.assertEqual(lag["2026-11-09"], 0.6)       # 한국 월요일 ← 미국 금요일
        self.assertEqual(lag["2026-11-10"], 0.9)       # 한국 화요일 ← 미국 월요일
        self.assertEqual(lag["2026-11-11"], 1.0)       # 한국 수요일 ← 미국 화요일(수요일 미국 값 없음)
        self.assertEqual(lag["2026-11-16"], 1.3)       # 다음 주 월요일 ← 미국 금요일
        # 앞선 팩터 값이 없으면 그 날짜는 버린다(같은 날 값으로 대신하지 않는다).
        self.assertEqual(B._align({"2026-11-06": 1.0}, factor, lag_prev=True), {})
        self.assertEqual(B._align(asset, {}, lag_prev=True), {})
        self.assertEqual(B._align({}, factor, lag_prev=True), {})

    def test_asset_sigma(self) -> None:
        ds = business_days(80)
        rets = gauss_series(21, 79, 2.0)
        insert_series(self.store, "NVDA", ds, closes_from_returns(rets))
        got = B.asset_sigma(self.store, "NVDA")
        self.assertAlmostEqual(got, B.stdev(rets[-60:]), places=6)      # 최근 60거래일만
        self.assertEqual(B.asset_sigma(self.store, "NOPE"), 0.0)
        insert_series(self.store, "ONE", ds[:1], [100.0])
        self.assertEqual(B.asset_sigma(self.store, "ONE"), 0.0)

    def test_estimate_betas_end_to_end(self) -> None:
        n = 150
        ds = business_days(n + 1)
        sox = gauss_series(31, n, 2.0)
        spx = [0.5 * s + e for s, e in zip(sox, gauss_series(32, n, 0.6))]
        wti = gauss_series(33, n, 2.0)                                   # 어떤 종목과도 무관
        tnx = [4.0]
        for d in gauss_series(34, n, 0.05):
            tnx.append(tnx[-1] + d)                                      # 금리 수준(%) — 일간 변화 ≈ ±5bp, 종목과 무관
        nvda = [1.5 * s + e for s, e in zip(sox, gauss_series(35, n, 1.0))]
        # 한국 종목: '전날' 미국 SOX 에만 반응(같은 날 SOX 와는 무관)
        hynix = [gauss_series(36, 1, 1.0)[0]] + [0.8 * sox[i - 1] + e for i, e in zip(range(1, n), gauss_series(37, n - 1, 1.0))]
        insert_series(self.store, "^SOX", ds, closes_from_returns(sox))
        insert_series(self.store, "^GSPC", ds, closes_from_returns(spx))
        insert_series(self.store, "CL=F", ds, closes_from_returns(wti))
        insert_series(self.store, "^TNX", ds, tnx)
        insert_series(self.store, "NVDA", ds, closes_from_returns(nvda))
        insert_series(self.store, "000660.KS", ds, closes_from_returns(hynix))
        with freeze_time(NOON):
            saved = B.estimate_betas(self.cfg, self.store)
        self.assertEqual(set(saved), {"NVDA", "000660"})        # 시세가 없는 종목은 건너뛴다
        b = {(r["asset"], r["factor"]): r for r in self.store.get_betas()}
        # 미국 종목: 같은 날 SOX 베타 1.5 복원
        nv = b[("NVDA", "sox")]
        self.assertAlmostEqual(nv["beta"], 1.5, delta=0.12)
        self.assertGreater(nv["tstat"], 15)
        self.assertGreater(nv["r2"], 0.8)
        self.assertEqual(nv["n"], 120)                          # 창 길이
        # 무관한 팩터는 유의하지 않다(|t| < 2) → Scorer 가 쓰지 않는다.
        self.assertLess(abs(b[("NVDA", "wti")]["tstat"]), 2.0)
        self.assertLess(abs(b[("NVDA", "us10y")]["tstat"]), 2.0)
        self.assertLess(abs(b[("000660", "wti")]["tstat"]), 2.0)
        # 금리 팩터 단위는 bp: 일간 ±5bp 수준이므로 베타 절대값이 %/bp 크기(작다)
        self.assertLess(abs(b[("NVDA", "us10y")]["beta"]), 0.2)
        # 한국 종목 대 미국 팩터: 직전 미국 거래일과 맞춰야 0.8 이 복원된다.
        hy = b[("000660", "sox")]
        self.assertAlmostEqual(hy["beta"], 0.8, delta=0.12)
        self.assertGreater(hy["tstat"], 8)
        # (대조) 같은 날로 맞추면 베타가 사라진다 → 시차 정렬이 실제로 쓰였다는 증거
        ret = B.pct_returns([(d, c) for d, c, _ in self.store.price_series("000660.KS", 400)])
        fm = B.factor_moves(self.cfg, self.store, "sox")
        same = B._align(ret, fm, lag_prev=False)
        dates = sorted(same)[-120:]
        res = B.ols([ret[d] for d in dates], [[same[d] for d in dates]])
        assert res is not None
        self.assertLess(abs(res[1][1]), 2.5)
        self.assertLess(abs(res[0][1]), 0.25)
        # 시장 통제 베타: 미국 종목은 spx 통제 후에도 sox 민감도가 남는다. 키는 'sox|mkt'.
        self.assertIn(("NVDA", "sox|mkt"), b)
        self.assertGreater(b[("NVDA", "sox|mkt")]["tstat"], 5)
        self.assertNotIn(("NVDA", "spx|mkt"), b)               # 시장 팩터 자신은 통제 회귀를 하지 않는다
        self.assertIn(("NVDA", "spx"), b)
        # 한국 종목의 시장 팩터(kospi) 시세가 없으면 통제 베타는 생략(오류 없이)
        self.assertNotIn(("000660", "sox|mkt"), b)
        # Scorer 가 읽어서 충격 계산에 쓴다.
        with freeze_time(NOON):
            ims = {im.asset: im for im in Scorer(self.cfg, self.store).score_factor_moves({"sox": -3.0, "wti": 6.0}, {"sox": -2.0})}
        self.assertAlmostEqual(ims["NVDA"].expected_move_pct, -3.0 * nv["beta"], places=2)
        self.assertAlmostEqual(ims["000660"].expected_move_pct, -3.0 * hy["beta"], places=2)

    def test_estimate_betas_skips_short_history_and_is_idempotent(self) -> None:
        ds = business_days(30)
        insert_series(self.store, "NVDA", ds, closes_from_returns(gauss_series(41, 29)))
        insert_series(self.store, "^SOX", ds, closes_from_returns(gauss_series(42, 29)))
        self.assertEqual(B.estimate_betas(self.cfg, self.store), {})            # 수익률 40개 미만
        self.assertEqual(self.store.get_betas(), [])
        ds = business_days(100)
        insert_series(self.store, "NVDA", ds, closes_from_returns(gauss_series(41, 99)))
        insert_series(self.store, "^SOX", ds, closes_from_returns(gauss_series(42, 99)))
        a = B.estimate_betas(self.cfg, self.store)
        n1 = len(self.store.get_betas())
        b = B.estimate_betas(self.cfg, self.store)
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.get_betas()), n1)                       # 다시 돌려도 행이 늘지 않는다
        self.assertEqual(B.estimate_betas(self.cfg, self.store, window=60), a)


# =========================================================================== insider
class InsiderTests(unittest.TestCase):
    def test_classify_routine(self) -> None:
        hist = ["2023-11-15", "2024-11-12", "2025-11-20"]
        self.assertEqual(INS.classify_insider(hist, "2026-11-10"), "routine")

    def test_classify_opportunistic(self) -> None:
        hist = ["2023-02-15", "2024-05-12", "2025-08-20"]
        self.assertEqual(INS.classify_insider(hist, "2026-11-10"), "opportunistic")
        # 3년 중 2년만 같은 달이면 routine 이 아니다.
        self.assertEqual(INS.classify_insider(["2023-11-01", "2024-11-01", "2025-03-01"], "2026-11-10"), "opportunistic")

    def test_classify_unknown_when_history_short(self) -> None:
        self.assertEqual(INS.classify_insider([], "2026-11-10"), "unknown")
        self.assertEqual(INS.classify_insider(["2024-11-12", "2025-11-20"], "2026-11-10"), "unknown")
        # 4년 전·5년 전 이력만 있고 최근 3년 중 빠진 해가 있으면 미분류
        self.assertEqual(INS.classify_insider(["2021-11-01", "2022-11-01", "2023-11-01", "2025-11-01"], "2026-11-10"), "unknown")

    def test_classify_ignores_same_day_and_future_and_garbage(self) -> None:
        # 올해(같은 연도)의 이전 거래는 '직전 3개 연도'가 아니다.
        self.assertEqual(INS.classify_insider(["2026-01-05", "2026-11-09"], "2026-11-10"), "unknown")
        # 이번 거래일 이후·당일 날짜, 형식이 깨진 날짜는 무시
        hist = ["2023-11-15", "2024-11-12", "2025-11-20", "2026-11-10", "2027-11-01", "", "nonsense", "2025-xx-01"]
        self.assertEqual(INS.classify_insider(hist, "2026-11-10"), "routine")
        self.assertEqual(INS.classify_insider(["2023-11-15"], ""), "unknown")
        self.assertEqual(INS.classify_insider(["2023-11-15"], "bad-date"), "unknown")
        # 생성기(일회용 이터러블)도 받는다.
        self.assertEqual(INS.classify_insider((d for d in ["2023-11-15", "2024-11-12", "2025-11-20"]), "2026-11-10"), "routine")

    def test_classify_january_and_year_boundary(self) -> None:
        hist = ["2023-01-31", "2024-01-02", "2025-01-15", "2025-12-31"]
        self.assertEqual(INS.classify_insider(hist, "2026-01-05"), "routine")
        self.assertEqual(INS.classify_insider(hist, "2026-12-05"), "opportunistic")     # 12월은 2025년에만

    def test_cluster_count(self) -> None:
        trades = [
            {"filer": "Mark Murphy", "side": "buy", "planned": 0},
            {"filer": "mark murphy ", "side": "buy", "planned": 0},           # 같은 사람(대소문자·공백)
            {"filer": "Sanjay Mehrotra", "side": "buy", "planned": 0},
            {"filer": "April Arnzen", "side": "sell", "planned": 0},           # 반대 방향
            {"filer": "Scott DeBoer", "side": "buy", "planned": 1},            # 사전계획은 세지 않는다
            {"filer": "", "side": "buy", "planned": 0},                        # 이름 없는 행
            {"side": "buy"},
        ]
        self.assertEqual(INS.cluster_count(trades, "buy", "Mary Pat McCarthy"), 3)
        self.assertEqual(INS.cluster_count(trades, "buy", "MARK MURPHY"), 2)   # 본인이 목록에 있어도 한 번만
        self.assertEqual(INS.cluster_count(trades, "sell", "Someone"), 2)
        self.assertEqual(INS.cluster_count([], "buy", "Solo"), 1)

    def test_is_top_exec(self) -> None:
        for r in ("CEO", "President and CEO", "Chief Executive Officer", "Chief Financial Officer", "Chairman of the Board",
                  "Executive Vice President and Chief Financial Officer", "대표이사", "대표이사 사장", "회장", "최고재무책임자"):
            with self.subTest(r=r):
                self.assertTrue(INS.is_top_exec(r))
        for r in ("Executive Vice President", "Senior Vice President, Sales", "EVP, Operations", "Director", "부사장", "상무", "", "10% Owner"):
            with self.subTest(r=r):
                self.assertFalse(INS.is_top_exec(r))
        self.assertFalse(INS.is_top_exec(None))  # type: ignore[arg-type]

    def test_score_trade_orderings(self) -> None:
        cluster_ceo_buy, r1 = INS.score_trade("buy", 2_500_000, role="CEO", is_officer=True, n_cluster=3, classification="opportunistic")
        single_dir_buy, r2 = INS.score_trade("buy", 300_000, role="Director", is_director=True)
        disc_sale, r3 = INS.score_trade("sell", 20_000_000, role="CFO", is_officer=True)
        plan_sale, r4 = INS.score_trade("sell", 20_000_000, role="CFO", is_officer=True, planned=True)
        self.assertGreater(cluster_ceo_buy, single_dir_buy)
        self.assertGreater(cluster_ceo_buy, disc_sale)
        self.assertGreater(disc_sale, plan_sale)
        self.assertGreater(single_dir_buy, plan_sale)
        # 명세 예제 4: 임원 3명(CFO 포함) $2.5M 기회주의적 매수 → 0.77, 이사 1명 $300k → 0.25
        self.assertAlmostEqual(cluster_ceo_buy, 0.77, delta=0.01)
        self.assertAlmostEqual(single_dir_buy, 0.25, delta=0.01)
        # 10b5-1 매도 ≈ 0.12. 재량 매도는 금액만으로는 가중하지 않는다(보유 지분 25% 이상 처분일 때만) → 0.30
        self.assertAlmostEqual(plan_sale, 0.12, delta=0.03)
        self.assertAlmostEqual(disc_sale, 0.30, delta=0.03)
        big_cut, _ = INS.score_trade("sell", 20_000_000, role="CFO", is_officer=True, pct_of_holdings=0.4)
        self.assertGreater(big_cut, disc_sale)
        self.assertTrue(any("동시 매수" in x for x in r1))
        self.assertTrue(any("최고경영진" in x for x in r1))
        self.assertTrue(any("사전계획" in x for x in r4))
        self.assertEqual(r2, [])

    def test_score_trade_modifiers_and_bounds(self) -> None:
        base, _ = INS.score_trade("buy", 500_000, role="Director", is_director=True)
        routine, rr = INS.score_trade("buy", 500_000, role="Director", is_director=True, classification="routine")
        opp, _ = INS.score_trade("buy", 500_000, role="Director", is_director=True, classification="opportunistic")
        planned, _ = INS.score_trade("buy", 500_000, role="Director", is_director=True, planned=True)
        stake, rs = INS.score_trade("buy", 500_000, role="Director", is_director=True, pct_of_holdings=0.5)
        tenpct, _ = INS.score_trade("buy", 500_000, role="10% Owner", is_ten_pct=True)
        self.assertAlmostEqual(routine, base * 0.5, places=6)
        self.assertAlmostEqual(opp, base * 1.15, places=6)
        self.assertAlmostEqual(planned, base * 0.5, places=6)
        self.assertAlmostEqual(stake, base * 1.15, places=6)
        self.assertAlmostEqual(tenpct, base * 0.8, places=6)
        self.assertTrue(any("연속거래" in x for x in rr))
        self.assertTrue(any("50%" in x for x in rs))
        # 금액 단조 증가, 상·하한
        vals = [INS.score_trade("buy", v, role="CEO", is_officer=True)[0] for v in (0, 1_000, 100_000, 1_000_000, 10_000_000, 1e9, 1e12)]
        self.assertEqual(vals, sorted(vals))
        self.assertEqual(vals[-1], vals[-2])               # 크기 계수 상한 1.5
        self.assertEqual(vals[0], vals[1])                 # 하한 0.7
        for side in ("buy", "sell"):
            for v in (-5.0, 0.0, 1.0, 1e15):
                for n in (1, 2, 50):
                    s, _ = INS.score_trade(side, v, role="CEO", is_officer=True, n_cluster=n, classification="opportunistic", pct_of_holdings=0.9)
                    self.assertTrue(0.03 <= s <= 1.0, (side, v, n, s))
        # 동시 매수 가산은 +0.30 에서 포화
        c4 = INS.score_trade("buy", 500_000, n_cluster=4)[0]
        c9 = INS.score_trade("buy", 500_000, n_cluster=9)[0]
        self.assertEqual(c4, c9)
        # 계획 매도는 금액·동시 매도와 무관하게 일정
        self.assertEqual(INS.score_trade("sell", 1e5, planned=True, n_cluster=1)[0], INS.score_trade("sell", 1e9, planned=True, n_cluster=5)[0])
        # 비계획 동시 매도는 단독 매도보다 높다
        self.assertGreater(INS.score_trade("sell", 5e6, n_cluster=3)[0], INS.score_trade("sell", 5e6, n_cluster=1)[0])

    def test_labels(self) -> None:
        self.assertEqual(INS.labels("opportunistic", False, 3, True), ["클러스터링 거래", "최고 경영진", "기회주의적 내부자"])
        self.assertEqual(INS.labels("routine", True, 1, False), ["연속거래 내부자", "사전계획"])
        self.assertEqual(INS.labels("unknown", False, 1, False), [])


if __name__ == "__main__":
    unittest.main()
