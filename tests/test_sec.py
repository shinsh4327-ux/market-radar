"""sec_insider 수집기 테스트 — 전부 오프라인(가짜 net.fetch, 임시 sqlite, 알림 없음).

픽스처(tests/fixtures/sec_*)
- 실제 SEC 바이트 그대로:
    sec_form4_swks_ceo_buy_*.txt          전체 제출본(SGML) 안의 Form 4 — CEO 장내매수(P) 1행
    sec_form4_tjx_ceo_sell_*.xml          CEO 비계획 장내매도(S) 2행
    sec_form4_meta_tax_withholding_*.xml  RSU 전환(C/M)·세금 원천징수(F, 각주 붙은 S)뿐인 보고
    sec_form4_aapl_coo_sell_*.xml         2026-11-30 접수, 직접 보유 매도 2행 + 간접 보유(가족 신탁) 1줄
    sec_form144_aapl_trust_*.xml          매도인 칸이 가족 신탁 이름, 서명은 임원 본인(ns2: 접두)
    sec_form144_meta_plan_*.xml           10b5-1 계획 채택일 + 비고, 최근 3개월 매도 12건(com: 접두)
    sec_submissions_nvda.json             data.sec.gov 제출 목록(최근 40건으로 자른 것)
    sec_efts_*.json                       EFTS 검색·자동완성 응답
- 실제 형식을 따라 만든 것(파일 이름에 constructed): 10b5-1 체크 + 각주가 붙은 Form 4, Form 144.

실행: cd market-radar && /usr/bin/python3 -B -m unittest tests.test_sec -v
"""
from __future__ import annotations

import json
import logging
import os
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from unittest import mock

from tests.helpers import UTC, RadarTestCase

from radar import net
from radar.analyze import insider as ins
from radar.collectors import sec as S
from radar.collectors.base import RunContext
from radar.models import KIND_FILING, KIND_INSIDER, TIER_OFFICIAL

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

NVDA_CIK = 1045810
AAPL_CIK = 320193
NOW = datetime(2026, 11, 24, 15, 0, 0, tzinfo=UTC)        # 화 10:00 ET. 제출 목록 최신 접수(11/23 21:54Z) 다음 날
TEST_UA = "market-radar-tests admin@example.com"

ACC_F4 = "0001696841-26-000016"        # Form 4, 2026-11-23T21:54:28Z
ACC_8K = "0001045810-26-000090"        # 8-K 5.02,9.01, 2026-11-23T13:57:54Z
ACC_144 = "0001921094-26-001223"       # 144, 2026-11-19T21:45:59Z
ACC_8K_ER = "0001045810-26-000088"     # 8-K 2.02,9.01, 2026-11-17T21:20:51Z
ACC_4A = "0002152188-26-000007"        # 4/A, 2026-10-13T21:09:29Z

SUB_NVDA = S.SUBMISSIONS_URL % NVDA_CIK
SUB_MU = S.SUBMISSIONS_URL % 723125
URL_F4 = S.primary_xml_url(NVDA_CIK, ACC_F4, "xslF345X06/wk-form4_1795470863.xml")
URL_144 = S.primary_xml_url(NVDA_CIK, ACC_144, "xsl144X01/primary_doc.xml")
EFTS_Q = S.EFTS_URL + "?forms="

F_BUY = "sec_form4_swks_ceo_buy_0000004127-25-000028.txt"
F_SELL = "sec_form4_tjx_ceo_sell_0001193125-25-291460.xml"
F_TAX = "sec_form4_meta_tax_withholding_0000950103-25-002191.xml"
F_AAPL = "sec_form4_aapl_coo_sell_0001140361-26-046128.xml"
F_PLAN = "sec_form4_constructed_plan_sale.xml"
F_144 = "sec_form144_constructed.xml"
F_144_TRUST = "sec_form144_aapl_trust_0001950047-26-011560.xml"
F_144_META = "sec_form144_meta_plan_0001921094-26-001260.xml"


def fxb(name: str) -> bytes:
    with open(os.path.join(FIX, name), "rb") as f:
        return f.read()


def fxj(name: str) -> Any:
    return json.loads(fxb(name).decode("utf-8"))


def subs(rows: List[Dict[str, str]], tickers: Optional[List[str]] = None) -> bytes:
    """행 목록 → data.sec.gov 제출 목록 JSON(열 지향 병렬 배열, 최신이 먼저)."""
    rows = sorted(rows, key=lambda r: r["accepted"], reverse=True)
    cols = {
        "accessionNumber": [r["acc"] for r in rows],
        "filingDate": [r.get("filed", r["accepted"][:10]) for r in rows],
        "reportDate": [r.get("report", "") for r in rows],
        "acceptanceDateTime": [r["accepted"] for r in rows],
        "form": [r["form"] for r in rows],
        "fileNumber": [r.get("fnum", "") for r in rows],
        "items": [r.get("items", "") for r in rows],
        "primaryDocument": [r.get("pdoc", "") for r in rows],
    }
    return json.dumps({"cik": "0001045810", "tickers": tickers or ["NVDA"], "filings": {"recent": cols, "files": []}}).encode("utf-8")


def subs_as_of(now: datetime) -> bytes:
    """NVDA 제출 목록 픽스처에서 now 이후에 접수된 행을 뺀 것(과거 시점을 재현할 때 '미래의 접수'가 섞이지 않게)."""
    d = fxj("sec_submissions_nvda.json")
    r = d["filings"]["recent"]
    cut = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    keep = [i for i, a in enumerate(r["acceptanceDateTime"]) if a <= cut]
    for k in list(r):
        r[k] = [r[k][i] for i in keep]
    return json.dumps(d).encode("utf-8")


class FakeNet(object):
    """radar.net.fetch 대체. 등록한 URL 만 답하고 나머지는 404. 실제 네트워크는 건드리지 않는다."""

    def __init__(self) -> None:
        self.routes: List[Any] = []
        self.calls: List[str] = []
        self.kwargs: List[Dict[str, Any]] = []
        self.times: List[float] = []

    def add(self, url: str, value: Any, prefix: bool = False) -> None:
        """value: bytes/str(200 본문) | int(그 상태코드로 FetchError) | None(네트워크 오류) | callable(url) → 앞의 것 중 하나."""
        self.routes.append((url, prefix, value))

    def fetch(self, url: str, **kw: Any) -> net.Response:
        self.calls.append(url)
        self.kwargs.append(kw)
        self.times.append(time.monotonic())
        for key, prefix, value in reversed(self.routes):
            if url == key or (prefix and url.startswith(key)):
                if callable(value):
                    value = value(url)
                if value is None:
                    raise net.FetchError(url, None, "fake network error")
                if isinstance(value, int):
                    raise net.FetchError(url, value, "fake status")
                return net.Response(url, 200, {}, value if isinstance(value, bytes) else value.encode("utf-8"))
        raise net.FetchError(url, 404, "no fake route")

    def host_calls(self, host: str) -> List[str]:
        return [u for u in self.calls if u.split("/")[2] == host]


class SecCase(RadarTestCase):
    watch = ("NVDA",)

    def setUp(self) -> None:
        super().setUp()
        for a in self.cfg.assets.values():
            if a.get("market") == "US" and a["id"] not in self.watch:
                a["watch"] = False
        self.fake = FakeNet()
        for p in (
            mock.patch.object(net, "fetch", self.fake.fetch),
            mock.patch.object(S, "SEC_MIN_GAP", 0.0),
            mock.patch.object(S, "RETRY_PAUSE", 0.0),
            mock.patch.dict(net.HOST_HEADERS),                  # apply_user_agent 가 바꾼 전역 헤더를 되돌린다
            mock.patch.dict(os.environ),
        ):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("SEC_USER_AGENT", None)
        for h in S.SEC_HOSTS:
            net.HOST_HEADERS.pop(h, None)
        self.set("sec.user_agent", TEST_UA)
        logging.disable(logging.CRITICAL)                   # 일부러 낸 경고가 테스트 출력에 섞이지 않게
        self.addCleanup(logging.disable, logging.NOTSET)
        self.fake.add(SUB_NVDA, fxb("sec_submissions_nvda.json"))
        self.fake.add(URL_F4, fxb(F_PLAN))
        self.fake.add(URL_144, fxb(F_144))
        self.fake.add(EFTS_Q, fxb("sec_efts_nvda_4_144.json"), prefix=True)
        self.col = S.SecInsiderCollector()

    def ctx(self, now: datetime = NOW) -> RunContext:
        return RunContext(cfg=self.cfg, store=self.store, now=now, secrets=self.secrets.get)

    def run_at(self, now: datetime = NOW) -> Any:
        c = self.ctx(now)
        items = self.col.collect(c)
        self.store.commit()
        return items, c

    def by_uid(self, items: List[Any]) -> Dict[str, Any]:
        return {it.uid: it for it in items}

    def tx_rows(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.store.db.execute("SELECT * FROM insider_tx ORDER BY id").fetchall()]

    def seed_tx(self, key: str, filer: str, tx_date: str, side: str = "buy", planned: int = 0, asset: str = "NVDA") -> None:
        self.assertTrue(self.store.add_insider_tx(
            key, market="US", asset=asset, filer=filer, tx_date=tx_date, filed_at=tx_date + "T21:00:00Z",
            code="P" if side == "buy" else "S", side=side, shares=100.0, price=10.0, value=1000.0, planned=planned,
        ))


# ─────────────────────────────────────── Form 4 파싱 ───────────────────────────────────────
class Form4ParseTests(unittest.TestCase):
    def test_open_market_buy_from_full_submission_text(self) -> None:
        doc = S.parse_form4(fxb(F_BUY))                      # SGML 전체 제출본에서 <XML> 부분만 잘라 읽는다
        self.assertEqual((doc["form"], doc["symbol"], doc["issuer_cik"], doc["period"]), ("4", "SWKS", 4127, "2025-02-25"))
        self.assertFalse(doc["aff10b5one"])
        self.assertTrue(doc["aff_present"])
        own = S.owner_info(doc)
        self.assertEqual((own["name"], own["display"], own["filer"], own["key"]), ("BRACE PHILIP G", "Philip G Brace", "BRACE PHILIP G", "1336507"))
        self.assertTrue(own["is_officer"] and own["is_director"])
        self.assertEqual(own["role"], "CEO and President")
        agg = S.aggregate_form4(doc)
        self.assertEqual(len(agg["trades"]), 1)
        t = agg["trades"][0]
        self.assertEqual((t["side"], t["code"], t["shares"], t["n_rows"]), ("buy", "P", 10000.0, 1))
        self.assertAlmostEqual(t["price"], 66.13)
        self.assertAlmostEqual(t["value"], 661300.0)
        self.assertFalse(t["planned"])
        self.assertEqual(t["tx_date"], "2025-02-25")
        # 거래 후 10,000주 = 이번에 산 수량 → 이전 보유 0 → 비율은 말하지 않는다
        self.assertEqual(t["holdings_after"], 10000.0)
        self.assertIsNone(t["pct_of_holdings"])
        self.assertEqual(agg["private"], [])

    def test_sale_rows_aggregated_with_value_weighted_price(self) -> None:
        doc = S.parse_form4(fxb(F_SELL))
        agg = S.aggregate_form4(doc)
        self.assertEqual([t["side"] for t in agg["trades"]], ["sell"])
        t = agg["trades"][0]
        value = 30000 * 148.8142 + 24363 * 151.3148
        self.assertEqual((t["shares"], t["n_rows"]), (54363.0, 2))
        self.assertAlmostEqual(t["value"], value, places=4)
        self.assertAlmostEqual(t["price"], value / 54363, places=8)          # 단순 평균(150.06)이 아니라 금액 가중
        self.assertNotAlmostEqual(t["price"], (148.8142 + 151.3148) / 2, places=2)
        self.assertEqual((t["price_min"], t["price_max"]), (148.8142, 151.3148))
        self.assertEqual((t["tx_date"], t["tx_date_last"]), ("2025-11-20", "2025-11-21"))
        self.assertEqual(t["holdings_after"], 510780.0)                       # 같은 계좌의 마지막(가장 작은) 잔고
        self.assertAlmostEqual(t["pct_of_holdings"], 54363 / (510780 + 54363))
        self.assertFalse(t["planned"])
        self.assertEqual(t["indirect_shares"], 0)

    def test_real_2026_sale_counts_other_accounts_in_holdings(self) -> None:
        doc = S.parse_form4(fxb(F_AAPL))
        self.assertEqual((doc["schema"], doc["symbol"], doc["issuer_cik"]), ("X0609", "AAPL", AAPL_CIK))
        own = S.owner_info(doc)
        self.assertEqual((own["display"], own["role_ko"], own["key"]), ("Sabih Khan", "COO", "2078476"))
        t = S.aggregate_form4(doc)["trades"][0]
        self.assertEqual((t["side"], t["shares"], t["n_rows"]), ("sell", 110000.0, 2))
        self.assertAlmostEqual(t["value"], 55000 * 349.38 + 55000 * 356.26)
        self.assertAlmostEqual(t["price"], 352.82)
        self.assertEqual(t["traded_after"], 1010919.0)
        self.assertEqual(t["holdings_after"], 1010919.0 + 31632.0)            # 직접 + '가족 신탁' 간접 보유 줄
        self.assertAlmostEqual(t["pct_of_holdings"], 110000 / (1042551 + 110000))
        self.assertFalse(t["planned"])

    def test_planned_sale_via_checkbox(self) -> None:
        doc = S.parse_form4(fxb(F_PLAN))
        self.assertTrue(doc["aff10b5one"])
        t = S.aggregate_form4(doc)["trades"][0]
        self.assertTrue(t["planned"])
        self.assertEqual(t["planned_by"], "checkbox")
        self.assertEqual((t["shares"], t["n_rows"]), (30000.0, 3))
        self.assertAlmostEqual(t["value"], 4536000.0)
        self.assertAlmostEqual(t["price"], 151.2)
        self.assertEqual((t["indirect_shares"], t["indirect_nature"]), (30000.0, ["By Trust"]))
        self.assertEqual(t["holdings_after"], 2657660.0 + 268238.0)
        self.assertAlmostEqual(t["pct_of_holdings"], 30000 / (2925898 + 30000))

    def test_planned_sale_via_footnote_text_only(self) -> None:
        raw = fxb(F_PLAN).replace(b"<aff10b5One>1</aff10b5One>", b"<aff10b5One>0</aff10b5One>")
        doc = S.parse_form4(raw)
        self.assertFalse(doc["aff10b5one"])
        t = S.aggregate_form4(doc)["trades"][0]
        self.assertTrue(t["planned"])
        self.assertEqual(t["planned_by"], "footnote")
        # 체크박스가 아예 없던 옛 스키마(X0306)도 각주로 잡는다
        old = S.parse_form4(fxb(F_PLAN).replace(b"<aff10b5One>1</aff10b5One>", b""))
        self.assertFalse(old["aff_present"])
        self.assertTrue(S.aggregate_form4(old)["trades"][0]["planned"])
        # 각주도 체크도 없으면 계획 거래가 아니다
        plain = raw.replace(b"effected pursuant to a Rule 10b5-1 trading plan adopted", b"effected in the open market as decided")
        self.assertFalse(S.aggregate_form4(S.parse_form4(plain))["trades"][0]["planned"])
        # 비고란의 10b5-1 언급도 인정
        rem = plain.replace(b"<remarks></remarks>", b"<remarks>All sales were made under a Rule 10b5-1 plan.</remarks>")
        self.assertTrue(S.aggregate_form4(S.parse_form4(rem))["trades"][0]["planned"])

    def test_plan_text_negation(self) -> None:
        self.assertTrue(S._is_plan_text("Sales effected pursuant to a Rule 10b5-1 trading plan."))
        for hy in ("\u2010", "\u2011", "\u2013", "\u2014", "\u2212"):                   # 하이픈 변종
            self.assertTrue(S._is_plan_text("adopted under Rule 10b5%s1(c)" % hy), repr(hy))
        self.assertTrue(S._is_plan_text("pursuant to a 10b5 - 1 plan"))
        self.assertFalse(S._is_plan_text("The sale was not made pursuant to a Rule 10b5-1 trading plan."))
        self.assertFalse(S._is_plan_text("Weighted average price."))
        self.assertFalse(S._is_plan_text(""))
        # 부정문과 긍정문이 섞이면 긍정 문장이 있으므로 계획 거래
        self.assertTrue(S._is_plan_text("This was not a gift. The sale was made under a Rule 10b5-1 plan."))

    def test_tax_withholding_and_conversion_only_filing_has_no_signal(self) -> None:
        doc = S.parse_form4(fxb(F_TAX))
        self.assertEqual(sorted(r["code"] for r in doc["rows"]), ["C", "C", "F", "M", "M", "S"])
        self.assertEqual(doc["n_deriv"], 2)
        agg = S.aggregate_form4(doc)
        self.assertEqual(agg["trades"], [])
        self.assertEqual(agg["private"], [])
        self.assertEqual(agg["other_codes"], {"C": 2, "M": 2, "F": 1})
        self.assertEqual(agg["skipped"], {"tax_sale": 1})                     # 코드는 S 지만 각주가 '세금 원천징수'
        self.assertEqual(agg["tax_shares"], 5060.0)

    def _doc(self, rows: List[Dict[str, Any]], holdings: Optional[List[Dict[str, Any]]] = None, **kw: Any) -> Dict[str, Any]:
        base = {"title": "Common Stock", "date": "2026-11-10", "form_type": "4", "code": "S", "swap": False, "shares": 100.0,
                "price": 10.0, "ad": "D", "after": 1000.0, "di": "D", "nature": "", "fn": [], "fn_text": ""}
        doc = {"form": "4", "period": "2026-11-10", "aff10b5one": False, "remarks": "", "owners": [], "holdings": holdings or [],
               "rows": [dict(base, **r) for r in rows]}
        doc.update(kw)
        return doc

    def test_rows_grouped_per_side_and_exclusions(self) -> None:
        doc = self._doc([
            {"code": "P", "ad": "A", "shares": 100.0, "price": 10.0, "after": 1100.0},
            {"code": "P", "ad": "A", "shares": 300.0, "price": 20.0, "after": 1400.0},
            {"code": "S", "ad": "D", "shares": 50.0, "price": 30.0, "after": 1350.0},
            {"code": "S", "ad": "A", "shares": 999.0},                                      # S 인데 취득(A) → 매도 아님
            {"code": "P", "ad": "A", "shares": 10.0, "price": 5.0, "title": "Series A Preferred Stock"},
            {"code": "S", "ad": "D", "shares": 10.0, "swap": True},
            {"code": "P", "ad": "A", "shares": 10.0, "price": None},                        # 가격 없는 매수
            {"code": "S", "ad": "D", "shares": 0.0},
            {"code": "S", "ad": "D", "shares": 70.0, "price": 30.0, "fn_text": "Shares sold to cover tax withholding obligations."},
            {"code": "G", "ad": "D", "shares": 500.0, "price": 0.0},
            {"code": "A", "ad": "A", "shares": 500.0, "price": 0.0},
        ])
        agg = S.aggregate_form4(doc)
        self.assertEqual([t["side"] for t in agg["trades"]], ["buy", "sell"])
        buy, sell = agg["trades"]
        self.assertEqual((buy["shares"], buy["n_rows"]), (400.0, 2))
        self.assertAlmostEqual(buy["value"], 100 * 10 + 300 * 20)
        self.assertAlmostEqual(buy["price"], 7000 / 400.0)                   # 17.5 (단순 평균 15 가 아님)
        self.assertEqual((sell["shares"], sell["n_rows"], sell["value"]), (50.0, 1, 1500.0))
        self.assertEqual(agg["skipped"], {"non_common": 1, "equity_swap": 1, "no_price": 1, "no_shares": 1, "tax_sale": 1})
        self.assertEqual(agg["other_codes"], {"S": 1, "G": 1, "A": 1})
        self.assertEqual(agg["tax_shares"], 70.0)

    def test_private_transactions_are_not_open_market_trades(self) -> None:
        doc = self._doc([
            {"code": "P", "ad": "A", "shares": 1000.0, "price": 50.0,
             "fn_text": "Shares were acquired in a privately negotiated transaction and not an open market purchase."},
            {"code": "S", "ad": "D", "shares": 2000.0, "price": 40.0, "fn_text": "Sold in an underwritten public offering."},
        ])
        agg = S.aggregate_form4(doc)
        self.assertEqual(agg["trades"], [])
        self.assertEqual([(t["side"], t["shares"]) for t in agg["private"]], [("buy", 1000.0), ("sell", 2000.0)])

    def test_partial_plan_needs_majority_of_value(self) -> None:
        plan = "Sale made pursuant to a Rule 10b5-1 trading plan."
        mostly = self._doc([{"shares": 900.0, "price": 10.0, "fn_text": plan}, {"shares": 100.0, "price": 10.0}])
        barely = self._doc([{"shares": 100.0, "price": 10.0, "fn_text": plan}, {"shares": 900.0, "price": 10.0}])
        self.assertTrue(S.aggregate_form4(mostly)["trades"][0]["planned"])
        self.assertFalse(S.aggregate_form4(barely)["trades"][0]["planned"])

    def test_holdings_keep_share_classes_and_accounts_apart(self) -> None:
        # 같은 '직접 보유'라도 종류가 다른 주식(Class A)의 보유 줄을 버리면 안 된다. 주식 단위(RSU·Units) 줄은 뺀다.
        doc = self._doc(
            [{"title": "Class C Capital Stock", "shares": 1000.0, "price": 100.0, "after": 9000.0}],
            holdings=[
                {"title": "Class A Common Stock", "after": 3000.0, "di": "D", "nature": ""},
                {"title": "Class C Capital Stock", "after": 500.0, "di": "I", "nature": "By Trust"},
                {"title": "Class C Google Stock Units", "after": 42782.0, "di": "D", "nature": ""},
            ],
        )
        t = S.aggregate_form4(doc)["trades"][0]
        self.assertEqual(t["traded_after"], 9000.0)
        self.assertEqual(t["holdings_after"], 9000.0 + 3000.0 + 500.0)
        self.assertAlmostEqual(t["pct_of_holdings"], 1000 / 13500.0)

    def test_buy_pct_of_prior_holdings(self) -> None:
        doc = self._doc([{"code": "P", "ad": "A", "shares": 200.0, "price": 10.0, "after": 1200.0}])
        t = S.aggregate_form4(doc)["trades"][0]
        self.assertEqual(t["prior_holdings"], 1000.0)
        self.assertAlmostEqual(t["pct_of_holdings"], 0.2)

    def test_owner_info_roles_and_joint_filers(self) -> None:
        def owner(name: str, cik: str = "", **kw: Any) -> Dict[str, Any]:
            o = {"cik": cik, "name": name, "is_director": False, "is_officer": False, "is_ten_pct": False, "is_other": False,
                 "officer_title": "", "other_text": ""}
            o.update(kw)
            return o

        d = S.owner_info({"owners": [owner("SMITH JOHN A", "123", is_director=True)]})
        self.assertEqual((d["role"], d["role_ko"], d["display"], d["key"]), ("Director", "이사", "John A Smith", "123"))
        d = S.owner_info({"owners": [owner("BIG FUND LP", "77", is_ten_pct=True)]})
        self.assertEqual((d["role_ko"], d["display"]), ("10% 주주", "Big Fund LP"))
        d = S.owner_info({"owners": [owner("Doe Jane", "5", is_officer=True)]})
        self.assertEqual(d["role_ko"], "임원")
        # 'See Remarks' 직함은 비고란의 실제 직함으로 바꾼다
        d = S.owner_info({"remarks": "Chief Financial Officer", "owners": [owner("Doe Jane", "5", is_officer=True, officer_title="See Remarks")]})
        self.assertEqual((d["role"], d["role_ko"]), ("Chief Financial Officer", "Chief Financial Officer"))
        self.assertTrue(ins.is_top_exec(d["role"]))
        d = S.owner_info({"remarks": "", "owners": [owner("Doe Jane", "5", is_officer=True, officer_title="See remarks below")]})
        self.assertEqual(d["role_ko"], "임원")
        # 공동 보고: 첫 보고자가 신탁이면 사람을 앞세워 보여 주되, 이력 키는 첫 보고자 그대로
        d = S.owner_info({"owners": [owner("DOE FAMILY TRUST U/A DTD 01/02/2010", "900"), owner("Doe Jane Q.", "5", is_director=True)]})
        self.assertEqual((d["display"], d["key"], d["filer"], d["n_owners"]), ("Jane Q. Doe", "900", "DOE FAMILY TRUST U/A DTD 01/02/2010", 2))
        # 신탁만 보고했는데 이사 관계가 표시된 경우
        d = S.owner_info({"owners": [owner("DOE FAMILY TRUST", "900", is_director=True)]})
        self.assertEqual(d["display"], "측 신탁 Doe Family Trust")
        # CIK 가 없으면 이름으로 키를 만든다(실행마다 같아야 한다)
        d = S.owner_info({"owners": [owner("O'Neil, Mary-Ann")]})
        self.assertEqual(d["key"], "o-neil-mary-ann")
        self.assertEqual(S.owner_info({"owners": []})["role_ko"], "내부자")

    def test_bad_documents_are_rejected(self) -> None:
        with self.assertRaises(ET.ParseError):
            S.parse_form4(b"<html><body>Request Rate Threshold Exceeded</body>")
        with self.assertRaises(ValueError):
            S.parse_form4(b"<edgarSubmission><formData/></edgarSubmission>")
        with self.assertRaises(ValueError):                                    # 엔티티 선언(XXE·폭탄)은 읽지 않는다
            S.parse_form4(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><ownershipDocument/>')


# ─────────────────────────────────────── Form 144 파싱 ───────────────────────────────────────
class Form144ParseTests(unittest.TestCase):
    def test_constructed_layout(self) -> None:
        d = S.parse_form144(fxb(F_144))
        self.assertEqual((d["issuer_cik"], d["issuer_name"], d["seller"]), (NVDA_CIK, "NVIDIA CORP", "Doe Jane Q."))
        self.assertEqual(d["relationships"], ["Officer"])
        self.assertEqual((d["shares"], d["value"], d["approx_sale_date"]), (30000.0, 4542782.0, "2026-11-19"))
        self.assertEqual(d["plan_dates"], ["2026-05-22"])
        self.assertTrue(d["planned"])
        self.assertEqual((d["past3m_shares"], d["past3m_value"]), (30000.0, 4100000.0))

    def test_real_trust_seller_without_plan(self) -> None:
        d = S.parse_form144(fxb(F_144_TRUST))
        self.assertEqual((d["issuer_cik"], d["issuer_name"]), (AAPL_CIK, "APPLE INC."))
        self.assertEqual(d["seller"], "SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012")
        self.assertEqual(d["signer"], "/s/ Sabih Khan")
        self.assertEqual(d["relationships"], ["Officer"])
        self.assertEqual((d["shares"], d["value"], d["approx_sale_date"]), (55000.0, 19594289.0, "2026-11-27"))
        self.assertEqual(d["plan_dates"], [])                                 # <planAdoptionDates/> 빈 요소
        self.assertFalse(d["planned"])
        self.assertEqual((d["past3m_shares"], d["past3m_value"]), (55000.0, 19216010.0))

    def test_real_plan_sale_with_many_past_sales(self) -> None:
        d = S.parse_form144(fxb(F_144_META))
        self.assertEqual((d["issuer_cik"], d["seller"], d["signer"]), (1326801, "Olivan Javier", "JAVIER OLIVAN"))
        self.assertEqual((d["shares"], d["value"], d["approx_sale_date"]), (1466.0, 925031.0, "2026-11-30"))
        self.assertEqual(d["plan_dates"], ["2025-11-17"])
        self.assertTrue(d["planned"])
        self.assertEqual((d["past3m_shares"], d["past3m_value"]), (22563.0, 14849704.0))
        self.assertIn("10b5-1", d["remarks"])

    def test_seller_display(self) -> None:
        p = S.form144_party
        self.assertEqual(p("SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012", "/s/ Sabih Khan"),
                         {"who": "Sabih Khan", "entity": "Sabih and Andeleeb Khan 2012 U/A DTD 11/10/2012", "kind": "신탁"})
        self.assertEqual(p("Olivan Javier", "JAVIER OLIVAN")["who"], "Javier Olivan")       # 서명 순서 = '이름 성'
        self.assertEqual(p("HUANG JEN HSUN", "/s/ Jen-Hsun Huang")["who"], "Jen-Hsun Huang")
        self.assertEqual(p("Doe Jane Q.", ""), {"who": "Doe Jane Q.", "entity": "", "kind": ""})   # 순서를 모르면 그대로
        # 대리인 서명은 'for <본인>' 부분만 보고, 그것도 매도인 이름과 겹칠 때만 쓴다
        self.assertEqual(p("Khan Sabih", "/s/ Sam Whittington, Attorney-in-Fact for Sabih Khan")["who"], "Sabih Khan")
        self.assertEqual(p("Jassy Andrew R", "/s/ Jennifer Ruchti, as a duly authorized representative of Fidelity Brokerage "
                                             "Services LLC, as attorney-in-fact for Andrew R. Jassy")["who"], "Andrew R. Jassy")
        self.assertEqual(p("Smith John", "/s/ Jane Roe, attorney-in-fact for Acme Holdings LLC")["who"], "Smith John")
        self.assertEqual(p("Smith John", "/s/ Jane Roe")["who"], "Smith John")                      # 남의 서명은 이름으로 쓰지 않는다
        self.assertEqual(p("Teter Timothy S.", "TIMOTHY S. TETER TTEE")["who"], "Timothy S. Teter")
        self.assertEqual(p("SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012", "/s/ Sabih Khan, Trustee")["who"], "Sabih Khan")
        self.assertEqual(p("Durable Capital Partners LP", "/s/ Henry Ellenbogen"),
                         {"who": "", "entity": "Durable Capital Partners LP", "kind": "법인"})
        self.assertEqual(p("", "")["who"], "")


# ─────────────────────────────────────── 이름·표기·URL ───────────────────────────────────────
class HelperTests(unittest.TestCase):
    def test_display_name(self) -> None:
        for raw, want in [
            ("Teter Timothy S.", "Timothy S. Teter"),
            ("WALKER JOHN KENT", "John Kent Walker"),
            ("Khan Sabih", "Sabih Khan"),
            ("O'BRIEN PATRICK J JR", "Patrick J O'Brien Jr"),
            ("van der Berg Jan", "Jan van der Berg"),
            ("DE LA CRUZ MARIA", "Maria De La Cruz"),
            ("VANGUARD GROUP INC", "Vanguard Group Inc"),
            ("Silver Lake Group, L.L.C.", "Silver Lake Group, L.L.C."),
            ("Schindler Family Trust U/A DTD 06/14/2017", "Schindler Family Trust U/A DTD 06/14/2017"),
            ("Cher", "Cher"),
            ("", ""),
        ]:
            self.assertEqual(S.display_name(raw), want, raw)

    def test_smart_title_never_mangles_abbreviations(self) -> None:
        self.assertEqual(S.smart_title("SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012"),
                         "Sabih and Andeleeb Khan 2012 U/A DTD 11/10/2012")
        self.assertEqual(S.smart_title("ACME HOLDINGS LLC"), "Acme Holdings LLC")
        self.assertEqual(S.smart_title("Already Mixed Case LLC"), "Already Mixed Case LLC")
        self.assertTrue(S.is_entity_name("The Jen-Hsun & Lori Huang Living Trust"))
        self.assertTrue(S.is_entity_name("SMITH JOHN TTEE"))
        self.assertFalse(S.is_entity_name("Huang Jen Hsun"))
        self.assertFalse(S.is_entity_name(""))

    def test_formatting(self) -> None:
        self.assertEqual([S.fmt_usd(v) for v in (950, 24000, 4536000, 19594289, 2.5e9)], ["$950", "$24K", "$4.5M", "$19.6M", "$2.50B"])
        self.assertEqual((S.fmt_shares(30000.0), S.fmt_shares(449.257)), ("30,000", "449.26"))
        self.assertEqual(S.norm_filer("Teter Timothy S."), "TETER TIMOTHY S")
        self.assertEqual(S.norm_filer("TETER  TIMOTHY S"), "TETER TIMOTHY S")
        self.assertEqual(S._mdy_to_iso("5/2/2026"), "2026-05-02")
        self.assertEqual(S._relationship_ko(["Officer", "Director", "officer"]), "임원·이사")
        self.assertEqual(S._relationship_ko(["Nonprofit founded by Jeffrey P. Bezos"]), "")
        self.assertEqual(S._relationship_note(["Officer", "Nonprofit founded by Jeffrey P. Bezos"]), "Nonprofit founded by Jeffrey P. Bezos")

    def test_urls(self) -> None:
        self.assertEqual(URL_F4, "https://www.sec.gov/Archives/edgar/data/1045810/000169684126000016/wk-form4_1795470863.xml")
        self.assertEqual(S.filing_index_url(NVDA_CIK, ACC_F4),
                         "https://www.sec.gov/Archives/edgar/data/1045810/000169684126000016/0001696841-26-000016-index.htm")
        self.assertEqual(SUB_NVDA, "https://data.sec.gov/submissions/CIK0001045810.json")

    def test_rows_from_columns(self) -> None:
        rows = S.rows_from_columns(fxj("sec_submissions_nvda.json")["filings"]["recent"])
        self.assertEqual(len(rows), 34)                                        # 40건 중 13F-HR·N-PX·10-Q·Form 3 제외
        self.assertTrue(all(r["form"] in S.RELEVANT_FORMS for r in rows))
        top = rows[0]
        self.assertEqual((top["accession"], top["form"], top["report_date"]), (ACC_F4, "4", "2026-11-19"))
        # acceptanceDateTime 은 진짜 UTC 다(실측: JSON 23:30:38Z = 접수 화면 18:30:38 ET)
        self.assertEqual(top["accepted"], datetime(2026, 11, 23, 21, 54, 28, tzinfo=UTC))
        eight = [r for r in rows if r["accession"] == ACC_8K][0]
        self.assertEqual((eight["items"], eight["file_number"]), ("5.02,9.01", "000-23985"))
        self.assertEqual(len(S.rows_from_columns(fxj("sec_submissions_nvda.json")["filings"]["recent"], forms=("4",))), 19)
        # 길이가 안 맞는 열·빈 입력은 조용히 넘어간다
        self.assertEqual(S.rows_from_columns({}), [])
        odd = S.rows_from_columns({"accessionNumber": ["a-1"], "form": ["8-K"], "filingDate": ["2026-11-02"], "items": []})
        self.assertEqual((odd[0]["accepted"], odd[0]["items"]), (datetime(2026, 11, 2, tzinfo=UTC), ""))

    def test_8k_items_all_map_to_known_events(self) -> None:
        import tempfile

        from tests.helpers import make_cfg

        d = tempfile.mkdtemp(prefix="radar-test-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        cfg = make_cfg(d)
        for code, (label, event, mag, pol) in S.ITEMS_8K.items():
            self.assertIn(event, cfg.event_types, code)
            self.assertTrue(0.0 < mag <= 1.0 and (pol is None or -1.0 <= pol <= 1.0), code)
        for ev in ("insider_buy", "insider_sell", "insider_plan", "ownership_change", "disclosure"):
            self.assertIn(ev, cfg.event_types)


# ─────────────────────────────────────── 수집 흐름 ───────────────────────────────────────
class CollectFlowTests(SecCase):
    def test_first_run_respects_lookback(self) -> None:
        items, ctx = self.run_at(NOW)                                         # 기본 lookback 3일 → 11/21 15:00Z 이후만
        self.assertEqual(sorted(it.uid for it in items),
                         ["sec:%s:8k" % ACC_8K, "sec:%s:9999901:sell" % ACC_F4])
        self.assertEqual(self.fake.calls, [SUB_NVDA, URL_F4])                 # 제출 목록 1회 + 원본 XML 1회
        self.assertTrue(all(kw.get("retries") == 0 for kw in self.fake.kwargs))
        self.assertEqual(ctx.notes, [])
        st = self.col.last_stats
        self.assertEqual((st["companies"], st["new"], st["form4"], st["form4_detail"], st["form8k"], st["deferred"], st["errors"]),
                         (1, 2, 1, 1, 1, 0, 0))
        self.assertTrue(st["contact_ua"])
        self.assertEqual(self.store.kv_get("sec_stats")["new"], 2)
        # 오래된 건도 '본 것'으로 기록돼 다음 실행에 다시 나오지 않는다
        seen = self.store.kv_get("sec_seen:%d" % NVDA_CIK)
        self.assertEqual(len(seen), 34)
        self.assertIn(ACC_144, seen)

    def test_seen_accessions_are_not_emitted_twice(self) -> None:
        first, _ = self.run_at(NOW)
        self.assertEqual(len(first), 2)
        second, ctx = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual(second, [])
        self.assertEqual(self.fake.calls[2:], [SUB_NVDA])                     # 원본 XML 을 다시 받지 않는다
        self.assertEqual(self.col.last_stats["new"], 0)
        # 두 번째부터는 따라잡기 창(14일)이 열리지만, 첫 실행 때 지나간 11/17·11/19 건은 다시 나오지 않는다
        self.assertEqual(len(self.tx_rows()), 1)
        # 새 접수가 하나 생기면 그것만 나온다
        d = fxj("sec_submissions_nvda.json")
        r = d["filings"]["recent"]
        new = {"accessionNumber": "0001045810-26-000095", "filingDate": "2026-11-24", "reportDate": "2026-11-24",
               "acceptanceDateTime": "2026-11-24T21:10:00.000Z", "form": "8-K", "fileNumber": "000-23985", "items": "8.01",
               "primaryDocument": "nvda-20261124.htm"}
        for k in r:
            r[k].insert(0, new.get(k, ""))
        self.fake.add(SUB_NVDA, json.dumps(d))
        third, _ = self.run_at(NOW + timedelta(hours=7))
        self.assertEqual([it.uid for it in third], ["sec:0001045810-26-000095:8k"])

    def test_wider_lookback_emits_oldest_first(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        items, _ = self.run_at(NOW)
        self.assertEqual([it.uid for it in items], [
            "sec:%s:8k" % ACC_8K_ER, "sec:%s:144" % ACC_144, "sec:%s:8k" % ACC_8K, "sec:%s:9999901:sell" % ACC_F4,
        ])
        self.assertEqual(self.fake.host_calls("www.sec.gov"), [URL_144, URL_F4])
        self.assertEqual(self.fake.host_calls("efts.sec.gov"), [])           # 상세를 읽었으면 EFTS 는 부르지 않는다

    def test_uids_and_fingerprints_are_stable_across_fresh_stores(self) -> None:
        import shutil
        import tempfile

        from radar.store import Store

        self.set("collectors.sec_insider.lookback_days", 7)
        a, _ = self.run_at(NOW)
        tmp2 = tempfile.mkdtemp(prefix="radar-test-")
        self.addCleanup(shutil.rmtree, tmp2, True)
        store2 = Store(os.path.join(tmp2, "radar.sqlite"))
        self.addCleanup(store2.close)
        b = S.SecInsiderCollector().collect(RunContext(cfg=self.cfg, store=store2, now=NOW + timedelta(minutes=3), secrets=self.secrets.get))
        self.assertEqual([it.uid for it in a], [it.uid for it in b])
        self.assertEqual([it.fingerprint() for it in a], [it.fingerprint() for it in b])
        self.assertEqual([it.title for it in a], [it.title for it in b])
        self.assertEqual(len(set(it.uid for it in a)), len(a))
        for it in a:
            self.assertTrue(it.uid.startswith("sec:"), it.uid)

    def test_item_contract_fields(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        items, _ = self.run_at(NOW)
        u = self.by_uid(items)
        f4, e8, f144 = u["sec:%s:9999901:sell" % ACC_F4], u["sec:%s:8k" % ACC_8K], u["sec:%s:144" % ACC_144]
        for it in items:
            self.assertEqual((it.lang, it.tier, it.publisher, it.assets_hint), ("ko", TIER_OFFICIAL, "SEC EDGAR", ["NVDA"]))
            self.assertIsNotNone(it.published_at.tzinfo)
            self.assertTrue(it.url.startswith("https://www.sec.gov/Archives/edgar/data/1045810/"))
            self.assertTrue(0.0 < it.magnitude_hint <= 1.0)
        self.assertEqual((f4.source, f4.kind, f4.event_hint, f4.polarity_hint), ("sec_form4", KIND_INSIDER, "insider_sell", -1.0))
        self.assertEqual((e8.source, e8.kind, e8.event_hint, e8.polarity_hint), ("sec_8k", KIND_FILING, "mgmt_change", None))
        self.assertEqual((f144.source, f144.kind, f144.event_hint, f144.polarity_hint), ("sec_form144", KIND_INSIDER, "insider_plan", -0.6))
        # 접수 시각은 UTC 그대로, 표시는 ET(+KST)
        self.assertEqual(f4.published_at, datetime(2026, 11, 23, 21, 54, 28, tzinfo=UTC))
        self.assertIn("접수 11/23 16:54 EST (11/24 06:54 KST)", f4.summary)
        self.assertEqual(f4.url, S.filing_index_url(NVDA_CIK, ACC_F4))
        self.assertEqual(f4.extra["lag_days"], 4)                             # 거래 11/19 → 접수 11/23(ET)

    def test_fourth_amendment_never_triggers(self) -> None:
        now = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)                       # 4/A 접수(10/13 21:09Z) 다음 날
        self.fake.add(SUB_NVDA, subs_as_of(now))
        items, ctx = self.run_at(now)
        self.assertEqual(items, [])
        self.assertEqual(self.fake.calls, [SUB_NVDA])                         # 원본도 받지 않는다
        self.assertEqual((self.col.last_stats["form4_amend"], self.col.last_stats["new"]), (1, 1))
        self.assertIn(ACC_4A, self.store.kv_get("sec_seen:%d" % NVDA_CIK))
        self.assertEqual(self.tx_rows(), [])
        # 제출 목록에는 '4' 로 올라왔는데 문서 안이 4/A 인 경우도 이력·알림 모두 없음
        doc = S.parse_form4(fxb(F_PLAN).replace(b"<documentType>4</documentType>", b"<documentType>4/A</documentType>"))
        self.assertEqual(doc["form"], "4/A")
        self.assertEqual(S.form4_items(ctx, self.cfg.assets["NVDA"], NVDA_CIK, "0009999999-26-000001", now, doc), [])
        self.assertEqual(self.tx_rows(), [])

    def test_filing_where_company_is_not_the_issuer_is_skipped(self) -> None:
        self.fake.add(URL_F4, fxb(F_BUY))                                     # 발행사 CIK 4127 ≠ 1045810
        items, _ = self.run_at(NOW)
        self.assertEqual([it.source for it in items], ["sec_8k"])
        self.assertEqual(self.col.last_stats["skipped_not_issuer"], 1)
        self.assertEqual(self.tx_rows(), [])
        # 13G: fileNumber 가 비어 있으면 이 회사가 '보고자'인 문서다
        items, _ = self.run_at(NOW)                                           # (이미 본 것 — 영향 없음)
        self.assertEqual(items, [])

    def test_13g_filed_by_the_company_itself_is_skipped(self) -> None:
        now = datetime(2026, 7, 21, 15, 0, tzinfo=UTC)                        # SCHEDULE 13G 접수(7/20 21:00Z) 다음 날
        self.fake.add(SUB_NVDA, subs_as_of(now))
        items, _ = self.run_at(now)
        self.assertEqual(items, [])
        self.assertEqual((self.col.last_stats["form13"], self.col.last_stats["skipped_not_issuer"]), (1, 1))

    def test_13d_g_about_the_company(self) -> None:
        self.fake.add(SUB_NVDA, subs([
            {"acc": "0000000001-26-000001", "form": "SCHEDULE 13D", "accepted": "2026-11-23T20:00:00.000Z", "fnum": "005-12345", "pdoc": "xslSCHEDULE_13D_X01/primary_doc.xml"},
            {"acc": "0000000002-26-000002", "form": "SCHEDULE 13G/A", "accepted": "2026-11-23T20:05:00.000Z", "fnum": "005-54321", "pdoc": "xslSCHEDULE_13G_X02/primary_doc.xml"},
        ]))
        self.fake.add(EFTS_Q, json.dumps({"hits": {"hits": [
            {"_id": "0000000001-26-000001:primary_doc.xml", "_source": {"adsh": "0000000001-26-000001", "display_names": [
                "EXAMPLE CAPITAL MANAGEMENT LLC  (CIK 0009999902)", "NVIDIA CORP  (NVDA)  (CIK 0001045810)"]}},
        ]}}), prefix=True)
        items, _ = self.run_at(NOW)
        d13, g13 = items
        self.assertEqual(d13.title, "엔비디아(NVDA) 5% 이상 대량보유 보고(Schedule 13D) 접수: Example Capital Management LLC")
        self.assertEqual((d13.source, d13.kind, d13.event_hint, d13.polarity_hint, d13.magnitude_hint),
                         ("sec_13dg", KIND_FILING, "ownership_change", None, 0.45))
        self.assertEqual(g13.title, "엔비디아(NVDA) 5% 이상 보유 보고(수동적 투자자)(Schedule 13G/A) 접수")
        self.assertEqual(g13.magnitude_hint, 0.05)
        self.assertEqual(len(self.fake.host_calls("efts.sec.gov")), 1)       # 회사당 실행당 1회
        self.assertEqual(self.fake.host_calls("www.sec.gov"), [])

    def test_ticker_mismatch_is_not_polled_further(self) -> None:
        self.fake.add(SUB_NVDA, subs([{"acc": "0000000001-26-000001", "form": "8-K", "accepted": "2026-11-23T20:00:00.000Z"}], tickers=["XYZ"]))
        items, ctx = self.run_at(NOW)
        self.assertEqual(items, [])
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("CIK 매핑", ctx.notes[0])

    def test_burst_cap_keeps_newest_and_marks_the_rest_seen(self) -> None:
        self.set("collectors.sec_insider.max_new_per_company", 5)
        rows = [{"acc": "0000000001-26-%06d" % i, "form": "8-K", "items": "8.01",
                 "accepted": (NOW - timedelta(hours=40) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")} for i in range(30)]
        self.fake.add(SUB_NVDA, subs(rows))
        items, _ = self.run_at(NOW)
        self.assertEqual([it.uid for it in items], ["sec:0000000001-26-%06d:8k" % i for i in range(25, 30)])
        again, _ = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual(again, [])

    def test_unparseable_detail_falls_back_to_low_info_item(self) -> None:
        self.fake.add(URL_F4, b"<html><body>not xml")
        items, _ = self.run_at(NOW)
        low = self.by_uid(items)["sec:%s:filing" % ACC_F4]
        self.assertEqual(low.title, "엔비디아(NVDA) 내부자 거래 보고(Form 4) 접수: Timothy S. Teter — 상세 XML 을 읽지 못함(원문 확인)")
        self.assertEqual((low.event_hint, low.polarity_hint, low.magnitude_hint, low.extra["detail"]), ("disclosure", 0.0, 0.15, False))
        self.assertEqual(self.col.last_stats["errors"], 1)
        self.assertEqual(self.tx_rows(), [])


# ─────────────────────────────────────── 연락처 UA ───────────────────────────────────────
class ContactUserAgentTests(SecCase):
    def test_without_contact_ua_degrades_with_one_warning(self) -> None:
        self.set("sec.user_agent", "")
        self.set("collectors.sec_insider.lookback_days", 7)                   # Form 4 1건 + 144 1건 + 8-K 2건
        items, ctx = self.run_at(NOW)
        self.assertEqual(self.fake.host_calls("www.sec.gov"), [])            # 연락처 없이는 www.sec.gov 를 부르지 않는다
        self.assertEqual(len(ctx.notes), 1)                                   # 보고서가 여러 건이어도 경고는 한 번
        self.assertIn("sec.user_agent", ctx.notes[0])
        u = self.by_uid(items)
        self.assertEqual(sorted(u), sorted(["sec:%s:filing" % ACC_F4, "sec:%s:144" % ACC_144, "sec:%s:8k" % ACC_8K, "sec:%s:8k" % ACC_8K_ER]))
        low = u["sec:%s:filing" % ACC_F4]
        self.assertEqual(low.title, "엔비디아(NVDA) 내부자 거래 보고(Form 4) 접수: Timothy S. Teter — 상세는 SEC 연락처 UA 설정 후 표시")
        self.assertEqual((low.source, low.kind, low.event_hint, low.polarity_hint, low.magnitude_hint), ("sec_form4", KIND_INSIDER, "disclosure", 0.0, 0.15))
        self.assertEqual((low.extra["detail"], low.extra["accessions"], low.extra["filers"]), (False, [ACC_F4], ["Timothy S. Teter"]))
        self.assertIn("거래일(보고 기준일) 2026-11-19", low.summary)
        f144 = u["sec:%s:144" % ACC_144]
        self.assertEqual(f144.title, "엔비디아(NVDA) 내부자 매도 예정 신고(Form 144) 접수: Timothy S. Teter")
        self.assertEqual((f144.extra["detail"], f144.magnitude_hint), (False, 0.2))
        self.assertEqual(len(self.fake.host_calls("efts.sec.gov")), 1)       # 이름 조회는 회사당 1회
        self.assertFalse(self.col.last_stats["contact_ua"])
        self.assertEqual(self.tx_rows(), [])
        # 모두 '본 것'으로 처리돼 다음 실행에 반복되지 않는다
        again, ctx2 = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual((again, ctx2.notes), ([], []))
        for h in S.SEC_HOSTS:
            self.assertNotIn("User-Agent", net.HOST_HEADERS.get(h, {}))

    def test_several_undetailed_form4s_fold_into_one_item(self) -> None:
        self.set("sec.user_agent", "")
        self.set("collectors.sec_insider.efts_names", False)
        now = datetime(2026, 9, 19, 15, 0, tzinfo=UTC)                        # 9/18 에 Form 4 다섯 건(+9/17 Form 144 한 건)
        self.fake.add(SUB_NVDA, subs_as_of(now))
        items, ctx = self.run_at(now)
        self.assertEqual(sorted(i.source for i in items), ["sec_form144", "sec_form4"])
        it = [i for i in items if i.source == "sec_form4"][0]
        self.assertEqual(it.title, "엔비디아(NVDA) 내부자 거래 보고(Form 4) 5건 접수 — 상세는 SEC 연락처 UA 설정 후 표시")
        self.assertEqual((it.extra["n_filings"], len(it.extra["accessions"])), (5, 5))
        self.assertIn("대개 주식보상·세금 원천징수", it.summary)
        self.assertEqual(len(ctx.notes), 1)
        self.assertEqual(self.fake.calls, [SUB_NVDA])

    def test_contact_ua_only_goes_to_sec_hosts(self) -> None:
        before = dict(net.HOST_HEADERS)
        self.set("sec.user_agent", "  market-radar-tests\r\nadmin@example.com ")
        self.run_at(NOW)
        for h in S.SEC_HOSTS:
            self.assertEqual(net.HOST_HEADERS[h], {"User-Agent": "market-radar-tests admin@example.com"})   # 줄바꿈 제거
        self.assertEqual(sorted(set(net.HOST_HEADERS) - set(before)), sorted(S.SEC_HOSTS))
        self.assertTrue(all(h.endswith(".sec.gov") for h in S.SEC_HOSTS))
        # 설정이 사라지면 더는 보내지 않는다
        self.set("sec.user_agent", "")
        self.run_at(NOW + timedelta(minutes=10))
        for h in S.SEC_HOSTS:
            self.assertNotIn(h, net.HOST_HEADERS)

    def test_contact_ua_sources(self) -> None:
        self.set("sec.user_agent", "")
        self.assertEqual(S.contact_user_agent(self.ctx()), "")
        self.secrets.values["sec_user_agent"] = "from-secret a@example.com"
        self.assertEqual(S.contact_user_agent(self.ctx()), "from-secret a@example.com")
        os.environ["SEC_USER_AGENT"] = "from-env b@example.com"
        self.assertEqual(S.contact_user_agent(self.ctx()), "from-env b@example.com")
        self.set("sec.user_agent", "from-config c@example.com")
        self.assertEqual(S.contact_user_agent(self.ctx()), "from-config c@example.com")


# ─────────────────────────────────────── 차단·예산 ───────────────────────────────────────
class BackoffTests(SecCase):
    def test_www_403_backs_off_and_never_loops(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        self.fake.add("https://www.sec.gov/", 403, prefix=True)
        # 1회차: 첫 원본 요청이 403 → 같은 실행의 나머지 원본은 요청하지 않는다
        items, ctx = self.run_at(NOW)
        self.assertEqual(self.fake.host_calls("www.sec.gov"), [URL_144])
        self.assertEqual(sorted(it.source for it in items), ["sec_8k", "sec_8k"])       # 8-K 는 그대로 나간다
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("HTTP 403", ctx.notes[0])
        self.assertEqual(self.store.kv_get("sec_www_block_until"), "2026-11-24T15:15:00Z")
        self.assertEqual(self.col.last_stats["deferred"], 2)
        seen = self.store.kv_get("sec_seen:%d" % NVDA_CIK)
        self.assertNotIn(ACC_F4, seen)
        self.assertNotIn(ACC_144, seen)
        # 2회차(10분 뒤): 아직 쉬는 중 → www.sec.gov 요청 0
        items, ctx = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual((items, ctx.notes), ([], []))
        self.assertEqual(len(self.fake.host_calls("www.sec.gov")), 1)
        # 3회차(20분 뒤): 한 번 다시 시도, 또 403 → 재시도 한도(3)에 닿아 '접수 사실'만 알리고 끝낸다
        items, ctx = self.run_at(NOW + timedelta(minutes=20))
        self.assertEqual(len(self.fake.host_calls("www.sec.gov")), 2)
        self.assertEqual(sorted(it.uid for it in items), sorted(["sec:%s:144" % ACC_144, "sec:%s:filing" % ACC_F4]))
        self.assertTrue(all(it.extra["detail"] is False for it in items))
        self.assertIn("상세 XML 을 읽지 못함", self.by_uid(items)["sec:%s:filing" % ACC_F4].title)
        # 4회차: 더 할 일이 없다. 재시도 기록도 비워진다
        items, ctx = self.run_at(NOW + timedelta(minutes=30))
        self.assertEqual(items, [])
        self.assertEqual(len(self.fake.host_calls("www.sec.gov")), 2)                    # 30분 동안 www 요청은 모두 2회
        self.assertEqual(self.store.kv_get("sec_retry"), {})
        self.assertEqual(self.tx_rows(), [])

    def test_www_block_recovers(self) -> None:
        state = {"blocked": True}
        self.fake.add(URL_F4, lambda url: 429 if state["blocked"] else fxb(F_PLAN))
        items, ctx = self.run_at(NOW)
        self.assertEqual([it.source for it in items], ["sec_8k"])
        self.assertEqual(self.fake.calls.count(URL_F4), 1)                    # 429 를 몇 초 뒤 다시 보내지 않는다
        self.assertIn("HTTP 429", ctx.notes[0])
        state["blocked"] = False
        items, _ = self.run_at(NOW + timedelta(minutes=20))
        self.assertEqual([it.uid for it in items], ["sec:%s:9999901:sell" % ACC_F4])
        self.assertEqual(self.fake.calls.count(URL_F4), 2)
        self.assertEqual(self.store.kv_get("sec_retry"), {})

    def test_submissions_500_is_retried_once_then_reported(self) -> None:
        self.fake.add(SUB_NVDA, 500)
        items, ctx = self.run_at(NOW)
        self.assertEqual(items, [])
        self.assertEqual(self.fake.calls, [SUB_NVDA, SUB_NVDA])
        self.assertEqual(ctx.notes, ["SEC 제출 목록 조회 실패: NVDA(500)"])
        self.assertIsNone(self.store.kv_get("sec_seen:%d" % NVDA_CIK))       # 첫 실행 표시는 남기지 않는다

    def test_network_error_is_retried_once(self) -> None:
        n = {"k": 0}

        def flaky(url: str) -> Any:
            n["k"] += 1
            return None if n["k"] == 1 else fxb("sec_submissions_nvda.json")

        self.fake.add(SUB_NVDA, flaky)
        items, ctx = self.run_at(NOW)
        self.assertEqual(len(items), 2)
        self.assertEqual(ctx.notes, [])
        self.assertEqual(self.fake.calls[:2], [SUB_NVDA, SUB_NVDA])

    def test_sec_fetch_does_not_retry_client_errors(self) -> None:
        for status in (403, 404, 429):
            self.fake.calls[:] = []
            self.fake.add(URL_F4, status)
            with self.assertRaises(net.FetchError) as cm:
                S.sec_fetch(URL_F4)
            self.assertEqual((cm.exception.status, self.fake.calls), (status, [URL_F4]))

    def test_sec_fetch_spaces_requests_across_hosts(self) -> None:
        with mock.patch.object(S, "SEC_MIN_GAP", 0.05):
            for url in (SUB_NVDA, URL_F4, EFTS_Q + "4", SUB_NVDA):
                S.sec_fetch(url)
        gaps = [b - a for a, b in zip(self.fake.times, self.fake.times[1:])]
        self.assertTrue(all(g >= 0.045 for g in gaps), gaps)
        self.assertGreaterEqual(S.SEC_MIN_GAP, 0.0)
        # 기본값: 모든 SEC 호스트 합쳐 초당 5회 이하, 호스트별로는 www 3회·EFTS 1회 이하
        self.assertGreaterEqual(net.HOST_MIN_INTERVAL["www.sec.gov"], 0.34)
        self.assertGreaterEqual(net.HOST_MIN_INTERVAL["efts.sec.gov"], 1.0)

    def test_default_gap_is_well_under_sec_limit(self) -> None:
        import importlib

        self.assertGreaterEqual(importlib.import_module("radar.collectors.sec").__dict__["SEC_MIN_GAP"], 0.0)
        with open(S.__file__, "r", encoding="utf-8") as f:
            self.assertIn("SEC_MIN_GAP = 0.2\n", f.read())                    # 5회/초 (한도 10회/초)

    def test_detail_fetch_budget_defers_without_burning_retries(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        self.set("collectors.sec_insider.max_detail_fetches", 1)
        items, ctx = self.run_at(NOW)
        self.assertEqual(self.fake.host_calls("www.sec.gov"), [URL_144])
        self.assertEqual(sorted(it.source for it in items), ["sec_8k", "sec_8k", "sec_form144"])
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("다음 주기", ctx.notes[0])
        self.assertEqual(self.col.last_stats["deferred"], 1)
        self.assertEqual(self.store.kv_get("sec_retry"), {})
        items, ctx = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual([it.uid for it in items], ["sec:%s:9999901:sell" % ACC_F4])
        self.assertEqual(ctx.notes, [])

    def test_time_budget_stops_polling(self) -> None:
        self.set("collectors.sec_insider.time_budget_seconds", -1)
        items, ctx = self.run_at(NOW)
        self.assertEqual((items, self.fake.calls), ([], []))
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("시간 상한", ctx.notes[0])

    def test_stale_retry_counters_are_pruned(self) -> None:
        self.store.kv_set("sec_retry", {"0000000009-25-000001": 2})
        self.run_at(NOW)
        self.assertEqual(self.store.kv_get("sec_retry"), {})


class DataHostBlockTests(SecCase):
    watch = ("NVDA", "MU")

    def test_data_host_429_stops_the_run_after_one_request(self) -> None:
        self.fake.add(SUB_NVDA, 429)
        self.fake.add(SUB_MU, subs([{"acc": "0000000001-26-000001", "form": "8-K", "accepted": "2026-11-23T20:00:00.000Z"}], tickers=["MU"]))
        items, ctx = self.run_at(NOW)
        self.assertEqual(items, [])
        self.assertEqual(self.fake.calls, [SUB_NVDA])                         # 재시도도, 다음 회사 요청도 없다
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("data.sec.gov", ctx.notes[0])
        self.assertEqual(self.col.last_stats["companies"], 0)

    def test_one_company_failing_does_not_block_the_other(self) -> None:
        self.fake.add(SUB_NVDA, 404)
        self.fake.add(SUB_MU, subs([{"acc": "0000000001-26-000001", "form": "8-K", "items": "2.02", "accepted": "2026-11-23T20:00:00.000Z"}], tickers=["MU"]))
        items, ctx = self.run_at(NOW)
        self.assertEqual([(it.uid, it.assets_hint) for it in items], [("sec:0000000001-26-000001:8k", ["MU"])])
        self.assertEqual(ctx.notes, ["SEC 제출 목록 조회 실패: NVDA(404)"])


# ─────────────────────────────────────── Form 4 → 이력·점수·제목 ───────────────────────────────────────
class Form4ItemTests(SecCase):
    def test_insider_tx_row_written(self) -> None:
        items, _ = self.run_at(NOW)
        it = self.by_uid(items)["sec:%s:9999901:sell" % ACC_F4]
        rows = self.tx_rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["tx_key"], it.uid)
        self.assertEqual((r["market"], r["asset"], r["filer"], r["role"]), ("US", "NVDA", "DOE JANE Q", "EVP, General Counsel and Sec"))
        self.assertEqual((r["is_officer"], r["is_director"], r["is_ten_pct"]), (1, 0, 0))
        self.assertEqual((r["tx_date"], r["filed_at"], r["code"], r["side"]), ("2026-11-19", "2026-11-23T21:54:28Z", "S", "sell"))
        self.assertEqual((r["shares"], r["price"], r["value"], r["holdings_after"], r["planned"]), (30000.0, 151.2, 4536000.0, 2925898.0, 1))
        self.assertEqual(r["url"], it.url)
        ex = json.loads(r["extra"])
        self.assertEqual((ex["accession"], ex["owner_cik"], ex["n_rows"], ex["indirect_shares"]), (ACC_F4, "9999901", 3, 30000.0))

    def test_megacap_planned_sale_title_and_low_magnitude(self) -> None:
        items, _ = self.run_at(NOW)
        it = self.by_uid(items)["sec:%s:9999901:sell" % ACC_F4]
        self.assertEqual(it.title, "엔비디아(NVDA) EVP, General Counsel and Sec Jane Q. Doe 장내매도 30,000주 · $4.5M (10b5-1 계획)")
        self.assertAlmostEqual(it.magnitude_hint, 0.10)                       # 0.25 × 0.4 — '기록만' 수준
        self.assertEqual((it.extra["planned"], it.extra["planned_by"], it.extra["labels"]), (True, "checkbox", ["사전계획"]))
        self.assertIn("사전계획 매도(10b5-1·거래계획) — 정보가치 낮음", it.summary)
        self.assertIn("평균 단가 $151.20(행별 $146.50~$157.25, 3건 합산)", it.summary)
        self.assertIn("거래 후 보유 2,925,898주(거래 전 보유의 1.0% 처분)", it.summary)
        self.assertIn("간접 보유분 30,000주 포함(By Trust)", it.summary)
        self.assertIn("거래일 2026-11-19 → 접수 11/23 16:54 EST (11/24 06:54 KST)(거래 4일 뒤 공시)", it.summary)
        self.assertIn("내부자 유형 미분류", it.summary)

    def test_planned_sale_stays_low_however_large_or_senior(self) -> None:
        raw = fxb(F_PLAN).replace(b"EVP, General Counsel and Sec", b"President and CEO").replace(b"<value>12000</value>", b"<value>4000000</value>")
        ctx = self.ctx()
        # 같은 방향으로 판 다른 내부자가 여럿 있어도(클러스터) 계획 매도는 올라가지 않는다
        for i in range(3):
            self.seed_tx("seed:%d" % i, "OTHER PERSON %d" % i, "2026-11-10", side="sell")
        items = S.form4_items(ctx, self.cfg.assets["NVDA"], NVDA_CIK, ACC_F4, NOW, S.parse_form4(raw))
        it = items[0]
        self.assertGreater(it.extra["value"], 500e6)
        self.assertAlmostEqual(it.magnitude_hint, 0.12)                       # (0.25 + 최고경영진 0.05) × 0.4
        self.assertLessEqual(it.magnitude_hint, 0.15)
        self.assertEqual(it.extra["n_cluster"], 1)
        self.assertEqual(it.extra["labels"], ["최고 경영진", "사전계획"])       # 계획 매도에 '클러스터링 거래' 꼬리표를 붙이지 않는다
        # 같은 보고가 비계획이면 훨씬 높다(대조군)
        plain = raw.replace(b"<aff10b5One>1</aff10b5One>", b"<aff10b5One>0</aff10b5One>").replace(b"Rule 10b5-1 trading plan", b"written instruction")
        other = S.form4_items(ctx, self.cfg.assets["NVDA"], NVDA_CIK, "0001696841-26-000099", NOW, S.parse_form4(plain))[0]
        self.assertFalse(other.extra["planned"])
        self.assertGreater(other.magnitude_hint, 0.4)
        self.assertEqual(other.extra["n_cluster"], 4)                         # 계획 매도였던 위의 건은 세지 않는다
        self.assertIn("클러스터링 거래", other.extra["labels"])

    def test_foreign_issuer_unit_note(self) -> None:
        # 실제 사례(TSM): 같은 회사 내부자가 ADS 로도, 본국 보통주로도 산다 → 수량·단가의 단위를 구분해 알려야 한다.
        doc = S.parse_form4(fxb(F_BUY))
        doc["foreign_symbol"] = "2330.TW"
        doc["rows"][0]["title"] = "American Depositary Shares (TSM)"
        ads = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, "0000000001-26-000001", NOW, doc)[0]
        self.assertIn("미국 예탁증권(ADS) 기준 수량", ads.summary)
        self.assertNotIn("본국 상장주식", ads.summary)
        doc["rows"][0]["title"] = "Common Shares (2330.TW)"
        com = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, "0000000001-26-000002", NOW, doc)[0]
        self.assertIn("본국 상장주식 기준 수량·달러 환산가", com.summary)
        doc["foreign_symbol"] = ""
        us = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, "0000000001-26-000003", NOW, doc)[0]
        self.assertNotIn("본국 상장주식", us.summary)
        self.assertNotIn("예탁증권", us.summary)

    def test_open_market_buy_title_and_score_wiring(self) -> None:
        ctx = self.ctx(datetime(2025, 2, 28, 15, 0, tzinfo=UTC))
        accepted = datetime(2025, 2, 27, 23, 50, 48, tzinfo=UTC)              # = 18:50:48 ET (SGML 머리말의 접수 시각)
        items = S.form4_items(ctx, self.cfg.assets["NVDA"], NVDA_CIK, "0000004127-25-000028", accepted, S.parse_form4(fxb(F_BUY)))
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.title, "엔비디아(NVDA) CEO and President Philip G Brace 장내매수 10,000주 · $661K")
        self.assertEqual((it.event_hint, it.polarity_hint, it.uid), ("insider_buy", 1.0, "sec:0000004127-25-000028:1336507:buy"))
        want, reasons = ins.score_trade("buy", 661300.0, role="CEO and President", is_officer=True, is_director=True,
                                        planned=False, n_cluster=1, classification="unknown", pct_of_holdings=None)
        self.assertAlmostEqual(it.magnitude_hint, round(want, 4))
        self.assertEqual(it.extra["reasons"], reasons)
        self.assertEqual((it.extra["classification"], it.extra["n_cluster"], it.extra["labels"]), ("unknown", 1, ["최고 경영진"]))
        self.assertIn("최고경영진 매수", it.summary)
        self.assertIn("(이전 보유 0주 또는 미상 — 비율 계산 안 함)", it.summary)
        self.assertIn("접수 02/27 18:50 EST (02/28 08:50 KST)(거래 2일 뒤 공시)", it.summary)
        self.assertEqual(it.extra["lag_days"], 2)
        self.assertNotIn("매수 신호", it.title + it.summary)

    def test_lag_uses_eastern_date_of_acceptance(self) -> None:
        # 11/24 02:30Z 는 미국 동부로 11/23 21:30 → 거래(11/19) 4일 뒤
        it = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, ACC_F4, datetime(2026, 11, 24, 2, 30, tzinfo=UTC),
                           S.parse_form4(fxb(F_PLAN)))[0]
        self.assertEqual(it.extra["lag_days"], 4)
        self.assertIn("접수 11/23 21:30 EST (11/24 11:30 KST)", it.summary)
        # 여름(EDT)
        it = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, "0001696841-26-000077", datetime(2026, 7, 20, 21, 0, 7, tzinfo=UTC),
                           S.parse_form4(fxb(F_PLAN)))[0]
        self.assertIn("접수 07/20 17:00 EDT (07/21 06:00 KST)", it.summary)

    def test_cluster_count_wiring(self) -> None:
        self.seed_tx("seed:a", "ALPHA ANN", "2025-02-10")                     # 30일 안, 비계획 매수 → 센다
        self.seed_tx("seed:b", "BETA BOB", "2025-02-20")
        self.seed_tx("seed:b2", "BETA BOB", "2025-02-21")                     # 같은 사람은 한 번만
        self.seed_tx("seed:c", "GAMMA GIL", "2025-02-18", planned=1)          # 사전계획 → 제외
        self.seed_tx("seed:d", "DELTA DEE", "2025-02-19", side="sell")        # 반대 방향 → 제외
        self.seed_tx("seed:e", "EPSILON ED", "2025-01-20")                    # 30일 밖 → 제외
        self.seed_tx("seed:f", "ZETA ZOE", "2025-02-12", asset="MU")          # 다른 종목 → 제외
        ctx = self.ctx(datetime(2025, 2, 28, 15, 0, tzinfo=UTC))
        it = S.form4_items(ctx, self.cfg.assets["NVDA"], NVDA_CIK, "0000004127-25-000028", datetime(2025, 2, 27, 23, 50, 48, tzinfo=UTC),
                           S.parse_form4(fxb(F_BUY)))[0]
        self.assertEqual(it.extra["n_cluster"], 3)
        self.assertEqual(it.extra["labels"], ["클러스터링 거래", "최고 경영진"])
        self.assertIn("30일 내 내부자 3명 동시 매수", it.summary)
        want, _ = ins.score_trade("buy", 661300.0, role="CEO and President", is_officer=True, is_director=True, n_cluster=3)
        self.assertAlmostEqual(it.magnitude_hint, round(want, 4))
        solo, _ = ins.score_trade("buy", 661300.0, role="CEO and President", is_officer=True, is_director=True, n_cluster=1)
        self.assertGreater(it.magnitude_hint, solo)

    def test_classify_insider_wiring(self) -> None:
        asset = self.cfg.assets["NVDA"]
        accepted = datetime(2025, 2, 27, 23, 50, 48, tzinfo=UTC)
        doc = S.parse_form4(fxb(F_BUY))
        ctx = self.ctx(datetime(2025, 2, 28, 15, 0, tzinfo=UTC))
        # 직전 3개 연도 모두 2월에 거래 → 연속거래(routine)
        for y in (2022, 2023, 2024):
            self.seed_tx("seed:r%d" % y, "BRACE PHILIP G", "%d-02-1%d" % (y, y - 2020))
        it = S.form4_items(ctx, asset, NVDA_CIK, "0000004127-25-000028", accepted, doc)[0]
        self.assertEqual((it.extra["classification"], it.extra["history_trades"]), ("routine", 3))
        self.assertIn("연속거래 내부자", it.extra["labels"])
        self.assertIn("연속거래 내부자(매년 같은 달 거래 — 정보가치 낮음)", it.summary)
        self.assertNotIn("미분류", it.summary)
        routine_mag = it.magnitude_hint
        # 같은 접수번호를 다시 처리해도 자기 자신은 이력에 세지 않고 uid·분류가 그대로다
        again = S.form4_items(ctx, asset, NVDA_CIK, "0000004127-25-000028", accepted, doc)[0]
        self.assertEqual((again.uid, again.extra["classification"], again.extra["history_trades"], again.extra["n_cluster"]),
                         (it.uid, "routine", 3, 1))
        self.assertEqual(len([r for r in self.tx_rows() if r["tx_key"].startswith("sec:")]), 1)
        # 매년 거래했지만 다른 달 → 기회주의적(opportunistic)
        self.store.db.execute("DELETE FROM insider_tx")
        for y, m in ((2022, 5), (2023, 8), (2024, 11)):
            self.seed_tx("seed:o%d" % y, "BRACE PHILIP G", "%d-%02d-15" % (y, m))
        it = S.form4_items(ctx, asset, NVDA_CIK, "0000004127-25-000028", accepted, doc)[0]
        self.assertEqual(it.extra["classification"], "opportunistic")
        self.assertIn("기회주의적 내부자", it.extra["labels"])
        self.assertGreater(it.magnitude_hint, routine_mag)
        # 2년치뿐이면 미분류
        self.store.db.execute("DELETE FROM insider_tx")
        for y in (2023, 2024):
            self.seed_tx("seed:u%d" % y, "BRACE PHILIP G", "%d-02-15" % y)
        it = S.form4_items(ctx, asset, NVDA_CIK, "0000004127-25-000028", accepted, doc)[0]
        self.assertEqual((it.extra["classification"], it.extra["history_trades"]), ("unknown", 2))
        self.assertIn("내부자 유형 미분류(이 도구에 쌓인 이 사람의 과거 거래 2건", it.summary)

    def test_tax_only_filing_emits_nothing_and_stores_nothing(self) -> None:
        self.fake.add(URL_F4, fxb(F_TAX).replace(b"<issuerCik>0001326801</issuerCik>", b"<issuerCik>0001045810</issuerCik>"))
        items, _ = self.run_at(NOW)
        self.assertEqual([it.source for it in items], ["sec_8k"])
        self.assertEqual((self.col.last_stats["form4_detail"], self.col.last_stats["form4_no_trade"]), (1, 1))
        self.assertEqual(self.tx_rows(), [])
        self.assertIn(ACC_F4, self.store.kv_get("sec_seen:%d" % NVDA_CIK))

    def test_private_only_filing_is_low_key_and_not_stored(self) -> None:
        raw = fxb(F_BUY).replace(b"multiple open market transactions", b"a privately negotiated transaction")
        doc = S.parse_form4(raw)
        items = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, "0000004127-25-000028", NOW, doc)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.title, "엔비디아(NVDA) CEO and President Philip G Brace 장외·사적 매수 10,000주 · $661K")
        self.assertEqual((it.magnitude_hint, it.polarity_hint, it.extra["private"]), (0.10, 0.3, True))
        self.assertEqual(it.uid, "sec:0000004127-25-000028:1336507:buy:private")
        self.assertEqual(self.tx_rows(), [])

    def test_backfill_mode_stores_without_emitting(self) -> None:
        counter: Dict[str, int] = {}
        items = S.form4_items(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, ACC_F4, NOW, S.parse_form4(fxb(F_PLAN)), emit=False, counter=counter)
        self.assertEqual((items, counter), ([], {"stored": 1}))
        self.assertEqual(len(self.tx_rows()), 1)


# ─────────────────────────────────────── Form 144 · 8-K 항목 ───────────────────────────────────────
class Form144ItemTests(SecCase):
    watch = ("NVDA", "AAPL")

    def test_planned_144_title_and_summary(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([], tickers=["AAPL"]))
        items, _ = self.run_at(NOW)
        it = self.by_uid(items)["sec:%s:144" % ACC_144]
        self.assertEqual(it.title, "엔비디아(NVDA) 임원 Doe Jane Q. 매도 예정 신고(Form 144) 30,000주 · $4.5M · 예정일 11/19 (10b5-1 계획)")
        self.assertEqual(it.magnitude_hint, 0.12)
        self.assertIn("매도 '예정' 신고이며 체결 내역이 아님", it.summary)
        self.assertIn("10b5-1 계획 채택일 2026-05-22 — 사전계획 매도, 정보가치 낮음", it.summary)
        self.assertIn("최근 3개월 기매도 30,000주($4.1M)", it.summary)
        self.assertIn("접수 11/19 16:45 EST (11/20 06:45 KST)", it.summary)
        self.assertEqual((it.extra["detail"], it.extra["planned"], it.extra["shares"], it.extra["value"]), (True, True, 30000.0, 4542782.0))
        self.assertEqual([r["tx_key"] for r in self.tx_rows()], ["sec:%s:9999901:sell" % ACC_F4])    # 144 는 체결이 아니라 이력에 없다

    def test_trust_seller_and_two_distinct_filings(self) -> None:
        # 실제 사례: 같은 신탁이 11/25 와 11/27 에 55,000주씩 따로 신고(접수번호가 다른 별개의 두 건).
        a1, a2 = "0001950047-26-011519", "0001950047-26-011560"
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([
            {"acc": a1, "form": "144", "accepted": "2026-11-25T21:03:28.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
            {"acc": a2, "form": "144", "accepted": "2026-11-27T18:06:41.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
        ], tickers=["AAPL"]))
        self.fake.add(SUB_NVDA, subs([]))
        second = fxb(F_144_TRUST)
        first = (second.replace(b"<approxSaleDate>11/27/2026</approxSaleDate>", b"<approxSaleDate>11/25/2026</approxSaleDate>")
                 .replace(b"<aggregateMarketValue>19594289.00</aggregateMarketValue>", b"<aggregateMarketValue>19216010.00</aggregateMarketValue>"))
        self.assertNotEqual(first, second)
        self.fake.add(S.primary_xml_url(AAPL_CIK, a1, "xsl144X01/primary_doc.xml"), first)
        self.fake.add(S.primary_xml_url(AAPL_CIK, a2, "xsl144X01/primary_doc.xml"), second)
        items, ctx = self.run_at(datetime(2026, 11, 28, 15, 0, tzinfo=UTC))
        self.assertEqual(ctx.notes, [])
        self.assertEqual([it.uid for it in items], ["sec:%s:144" % a1, "sec:%s:144" % a2])
        self.assertEqual([it.title for it in items], [
            "애플(AAPL) 임원 Sabih Khan 측 신탁 매도 예정 신고(Form 144) 55,000주 · $19.2M · 예정일 11/25",
            "애플(AAPL) 임원 Sabih Khan 측 신탁 매도 예정 신고(Form 144) 55,000주 · $19.6M · 예정일 11/27",
        ])
        self.assertNotEqual(items[0].fingerprint(), items[1].fingerprint())
        self.assertNotEqual(items[0].url, items[1].url)
        it = items[1]
        self.assertIn("매도 명의 Sabih and Andeleeb Khan 2012 U/A DTD 11/10/2012(신탁)", it.summary)
        self.assertNotIn("Dtd", it.title + it.summary)                        # str.title() 식 표기 금지
        self.assertNotIn(" And ", it.title + it.summary)
        self.assertIn("최근 3개월 기매도 55,000주($19.2M)", it.summary)
        self.assertEqual((it.extra["seller"], it.extra["seller_person"], it.extra["seller_entity"]),
                         ("SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012", "Sabih Khan", "Sabih and Andeleeb Khan 2012 U/A DTD 11/10/2012"))
        self.assertFalse(it.extra["planned"])
        self.assertAlmostEqual(it.magnitude_hint, 0.25)                       # 비계획 0.20 + $5M 이상 0.05
        self.assertEqual(it.assets_hint, ["AAPL"])

    def test_double_submitted_144_is_reported_once(self) -> None:
        # 실제 사례(MU, 2026-11-12): 같은 Form 144 가 1분 간격으로 두 번 접수됨 — 접수번호만 다르고 내용은 동일.
        a1, a2, a3 = "0001950047-26-011000", "0001950047-26-011002", "0001950047-26-011003"
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([
            {"acc": a1, "form": "144", "accepted": "2026-11-23T13:31:00.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
            {"acc": a2, "form": "144", "accepted": "2026-11-23T13:32:00.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
        ], tickers=["AAPL"]))
        self.fake.add(SUB_NVDA, subs([]))
        body = fxb(F_144_TRUST)
        self.fake.add(S.primary_xml_url(AAPL_CIK, a1, "xsl144X01/primary_doc.xml"), body)
        self.fake.add(S.primary_xml_url(AAPL_CIK, a2, "xsl144X01/primary_doc.xml"), body.replace(b"\n", b"\r\n  "))    # 공백만 다름
        items, _ = self.run_at(NOW)
        self.assertEqual([it.uid for it in items], ["sec:%s:144" % a1])
        self.assertEqual((self.col.last_stats["form144"], self.col.last_stats["form144_dup"]), (2, 1))
        # 다음 실행에 세 번째 사본이 와도 마찬가지
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([
            {"acc": a1, "form": "144", "accepted": "2026-11-23T13:31:00.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
            {"acc": a2, "form": "144", "accepted": "2026-11-23T13:32:00.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
            {"acc": a3, "form": "144", "accepted": "2026-11-24T15:05:00.000Z", "fnum": "001-36743", "pdoc": "xsl144X01/primary_doc.xml"},
        ], tickers=["AAPL"]))
        self.fake.add(S.primary_xml_url(AAPL_CIK, a3, "xsl144X01/primary_doc.xml"), body)
        items, _ = self.run_at(NOW + timedelta(minutes=10))
        self.assertEqual(items, [])
        self.assertEqual(self.col.last_stats["form144_dup"], 1)

    def test_entity_seller_without_matching_signature(self) -> None:
        raw = (fxb(F_144).replace(b">Doe Jane Q.<", b">EXAMPLE VENTURES FUND II LP<").replace(b">Officer<", b">Director<")
               .replace(b"<planAdoptionDate>05/22/2026</planAdoptionDate>", b""))
        self.fake.add(URL_144, raw)
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([], tickers=["AAPL"]))
        self.set("collectors.sec_insider.lookback_days", 7)
        items, _ = self.run_at(NOW)
        it = self.by_uid(items)["sec:%s:144" % ACC_144]
        self.assertEqual(it.title, "엔비디아(NVDA) 이사 측 법인 Example Ventures Fund II LP 매도 예정 신고(Form 144) 30,000주 · $4.5M · 예정일 11/19")
        self.assertEqual(it.magnitude_hint, 0.2)

    def test_free_text_relationship_goes_after_the_name(self) -> None:
        raw = (fxb(F_144).replace(b">Doe Jane Q.<", b">EXAMPLE EARTH FUND FOUNDATION<")
               .replace(b">Officer<", b">Nonprofit founded by Jane Q. Doe<")
               .replace(b"<planAdoptionDate>05/22/2026</planAdoptionDate>", b""))
        self.fake.add(URL_144, raw)
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([], tickers=["AAPL"]))
        self.set("collectors.sec_insider.lookback_days", 7)
        it = self.by_uid(self.run_at(NOW)[0])["sec:%s:144" % ACC_144]
        self.assertEqual(it.title, "엔비디아(NVDA) Example Earth Fund Foundation(Nonprofit founded by Jane Q. Doe) "
                                   "매도 예정 신고(Form 144) 30,000주 · $4.5M · 예정일 11/19")

    def test_real_plan_144_uses_signature_name_order(self) -> None:
        d = S.parse_form144(fxb(F_144_META))
        self.assertEqual(S.form144_party(d["seller"], d["signer"])["who"], "Javier Olivan")

    def test_144_for_another_issuer_is_skipped(self) -> None:
        self.fake.add(URL_144, fxb(F_144_TRUST))                              # 발행사 CIK 가 애플
        self.fake.add(S.SUBMISSIONS_URL % AAPL_CIK, subs([], tickers=["AAPL"]))
        self.set("collectors.sec_insider.lookback_days", 7)
        items, _ = self.run_at(NOW)
        self.assertNotIn("sec_form144", [it.source for it in items])
        self.assertEqual(self.col.last_stats["skipped_not_issuer"], 1)


class Form8KTests(SecCase):
    def item(self, items: str, form: str = "8-K") -> Any:
        row = {"accession": "0001045810-26-000090", "form": form, "items": items, "report_date": "2026-11-22",
               "accepted": datetime(2026, 11, 23, 13, 57, 54, tzinfo=UTC), "primary_document": "nvda-20261122.htm"}
        return self.col._form8k(self.ctx(), self.cfg.assets["NVDA"], NVDA_CIK, row)

    def test_item_mapping_table(self) -> None:
        for items, head, event, mag, pol in [
            ("2.02,9.01", "실적 발표(영업실적·재무상태)(Item 2.02)", "earnings", 0.5, None),
            ("5.02,9.01", "임원·이사 선임·사임·보상(Item 5.02)", "mgmt_change", 0.35, None),
            ("5.02", "임원·이사 선임·사임·보상(Item 5.02)", "mgmt_change", 0.35, None),
            ("8.01", "기타 중요 사건(Item 8.01)", "disclosure", 0.2, None),
            ("1.01,2.03,7.01", "중요 계약 체결(금융채무 동반)(Item 1.01) 외 2건", "disclosure", 0.4, None),
            ("1.01", "중요 계약 체결(Item 1.01)", "supply_contract", 0.4, None),
            ("1.01,2.01,9.01", "자산 인수·처분 완료(Item 2.01) 외 1건", "mna", 0.5, None),
            ("1.01,5.01", "지배권 변동(Item 5.01) 외 1건", "mna", 0.65, None),
            ("4.02,9.01", "기존 재무제표 신뢰 불가(재작성)(Item 4.02)", "disclosure", 0.8, -0.9),
            ("1.03", "파산·법정관리 신청(Item 1.03)", "disclosure", 0.9, -1.0),
            ("7.01,2.02", "실적 발표(영업실적·재무상태)(Item 2.02) 외 1건", "earnings", 0.5, None),     # 순서와 무관하게 강한 항목이 대표
            ("9.01", "재무제표·첨부서류(Item 9.01)", "disclosure", 0.1, None),
            ("6.01", "Item 6.01", "disclosure", 0.2, None),                                              # 표에 없는 항목
            ("", "항목 미표기", "disclosure", 0.2, None),
        ]:
            it = self.item(items)
            self.assertEqual(it.title, "엔비디아(NVDA) 8-K 공시: " + head, items)
            self.assertEqual((it.event_hint, it.magnitude_hint, it.polarity_hint), (event, mag, pol), items)
            self.assertEqual((it.source, it.kind, it.tier, it.uid), ("sec_8k", KIND_FILING, TIER_OFFICIAL, "sec:0001045810-26-000090:8k"))

    def test_summary_and_amendment(self) -> None:
        it = self.item("5.02,9.01")
        self.assertEqual(it.summary, "항목: 5.02 임원·이사 선임·사임·보상, 9.01 재무제표·첨부서류 · 사건 발생일 2026-11-22 · "
                                     "접수 11/23 08:57 EST (11/23 22:57 KST) · 항목 번호만으로 분류한 것으로 본문 내용·방향은 원문 확인 필요")
        self.assertEqual((it.extra["items"], it.extra["lead_item"]), (["5.02", "9.01"], "5.02"))
        am = self.item("2.02,9.01", form="8-K/A")
        self.assertEqual(am.title, "엔비디아(NVDA) 8-K 정정 공시: 실적 발표(영업실적·재무상태)(Item 2.02)")
        self.assertAlmostEqual(am.magnitude_hint, 0.3)

    def test_8k_from_submissions(self) -> None:
        self.set("collectors.sec_insider.lookback_days", 7)
        u = self.by_uid(self.run_at(NOW)[0])
        self.assertEqual(u["sec:%s:8k" % ACC_8K_ER].title, "엔비디아(NVDA) 8-K 공시: 실적 발표(영업실적·재무상태)(Item 2.02)")
        self.assertEqual(u["sec:%s:8k" % ACC_8K_ER].published_at, datetime(2026, 11, 17, 21, 20, 51, tzinfo=UTC))
        self.assertIn("접수 11/17 16:20 EST", u["sec:%s:8k" % ACC_8K_ER].summary)       # 장 마감 20분 뒤 실적 공시


# ─────────────────────────────────────── CIK 찾기 · 과거 이력 채우기 ───────────────────────────────────────
class CikTests(SecCase):
    def test_lookup_requires_exact_ticker(self) -> None:
        self.fake.add(S.EFTS_URL + "?keysTyped=", fxb("sec_efts_keystyped_msft.json"), prefix=True)
        self.assertEqual(S.lookup_cik("MSFT"), 789019)
        self.assertIsNone(S.lookup_cik("MSF"))

    def test_resolve_order_and_miss_cache(self) -> None:
        ctx = self.ctx()
        self.assertEqual(S.resolve_cik(ctx, {"id": "NVDA", "symbol": "NVDA"}), NVDA_CIK)
        self.assertEqual(self.fake.calls, [])                                 # 확인된 표에 있으면 네트워크 없음
        self.set("sec.ciks", {"NVDA": 42})
        self.assertEqual(S.resolve_cik(ctx, {"id": "NVDA", "symbol": "NVDA"}), 42)
        self.fake.add(S.EFTS_URL + "?keysTyped=", fxb("sec_efts_keystyped_msft.json"), prefix=True)
        with mock.patch.dict(S.KNOWN_CIKS, clear=True):
            self.assertEqual(S.resolve_cik(ctx, {"id": "MSFT", "symbol": "MSFT"}), 789019)
            self.assertEqual(self.store.kv_get("sec_cik_map"), {"MSFT": 789019})
            n = len(self.fake.calls)
            self.assertEqual(S.resolve_cik(ctx, {"id": "MSFT", "symbol": "MSFT"}), 789019)       # kv 캐시
            self.assertEqual(len(self.fake.calls), n)
            self.assertIsNone(S.resolve_cik(ctx, {"id": "ZZZZ", "symbol": "ZZZZ"}))
            self.assertEqual(len(ctx.notes), 1)
            n = len(self.fake.calls)
            self.assertIsNone(S.resolve_cik(ctx, {"id": "ZZZZ", "symbol": "ZZZZ"}))              # 7일간 다시 묻지 않는다
            self.assertEqual((len(self.fake.calls), len(ctx.notes)), (n, 1))


class BackfillTests(SecCase):
    def test_requires_contact_ua(self) -> None:
        self.set("sec.user_agent", "")
        ctx = self.ctx()
        st = S.backfill(ctx, years=1)
        self.assertIn("error", st)
        self.assertEqual((self.fake.calls, len(ctx.notes)), ([], 1))

    def test_stores_history_resumes_and_emits_nothing(self) -> None:
        self.fake.add("https://www.sec.gov/Archives/edgar/data/1045810/", fxb(F_PLAN), prefix=True)
        ctx = self.ctx()
        st = S.backfill(ctx, years=0.1, max_filings=2)                        # 약 36일 → Form 4 2건(11/23, 11/06)
        self.assertEqual((st["fetched"], st["stored"], st["remaining"], st["blocked"]), (2, 2, 0, False))
        self.assertEqual(st["complete"], ["NVDA"])
        self.assertEqual(len(self.tx_rows()), 2)
        n = len(self.fake.calls)
        st = S.backfill(ctx, years=0.1)
        self.assertEqual((st["fetched"], len(self.fake.calls)), (0, n))       # 끝난 회사는 다시 받지 않는다

    def test_block_stops_immediately(self) -> None:
        self.fake.add("https://www.sec.gov/Archives/edgar/data/1045810/", 403, prefix=True)
        st = S.backfill(self.ctx(), years=1)
        self.assertTrue(st["blocked"])
        self.assertEqual(len(self.fake.host_calls("www.sec.gov")), 1)
        self.assertEqual(st["complete"], [])


if __name__ == "__main__":
    unittest.main()
