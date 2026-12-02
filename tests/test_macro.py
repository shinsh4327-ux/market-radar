"""radar.collectors.macro 오프라인 테스트 (네트워크 없음).

fixtures/macro_* 는 실제 응답을 한 번 받아 줄인 것이다.
- macro_nasdaq_<조회날짜>.json : api.nasdaq.com 경제 캘린더(미국·한국 행 + 다른 나라 3행, 설명문은 60자로 자름).
  2026-11-27 에 받은 것과 2026-12-02 에 받은 것(12-01_after, 12-02, 12-04)이 섞여 있다.
  '12-01' 과 '12-01_after' 는 같은 조회 날짜를 발표 전(11-27)·발표 후(12-02)에 받은 진짜 쌍이다(한국 수출).
- macro_ff_thisweek_2026-12-02.json : ForexFactory 주간 일정(미국 행 전부 + 다른 통화 6행).
- macro_kcs_list_*.html / macro_kcs_detail_*.html : 관세청 보도자료 목록·상세(표 부분만, 작성자 칸 비움).
발표 '직전' 상태가 fixture 에 없는 날은 실제 응답의 actual 칸만 '&nbsp;'(이 엔드포인트의 빈 값)로 비워 만든다.

실행: cd market-radar && /usr/bin/python3 -B -m unittest tests.test_macro -v
"""
from __future__ import annotations

import copy
import json
import logging
import os
import time
import unittest
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from tests.helpers import UTC, RadarTestCase, freeze_time

from radar import digest, net
from radar.analyze.impact import Scorer
from radar.collectors import ALL_COLLECTORS
from radar.collectors import macro as M
from radar.collectors.base import RunContext
from radar.models import KIND_MACRO, TIER_OFFICIAL, Item, from_iso, to_iso

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fx(name: str) -> Any:
    with open(os.path.join(FIX, name), "r", encoding="utf-8") as f:
        return json.load(f)


def tx(name: str) -> str:
    with open(os.path.join(FIX, name), "r", encoding="utf-8") as f:
        return f.read()


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, 0, tzinfo=UTC)


def rows_of(name: str, query_date: str) -> List[Dict[str, Any]]:
    rows = M.parse_calendar(fx(name), query_date)
    assert rows is not None
    return rows


def blank_actuals(payload: Dict[str, Any], from_hm: str = "00:00") -> Dict[str, Any]:
    """실제 응답에서 예정 시각이 from_hm 이후인 행의 actual 을 '&nbsp;' 로 비운다(발표 전 상태 재현)."""
    out = copy.deepcopy(payload)
    for r in out["data"]["rows"]:
        hm = str(r.get("gmt") or "")
        if len(hm) == 5 and hm[2] == ":" and hm >= from_hm:
            r["actual"] = "&nbsp;"
    return out


def defs_of(cfg: Any) -> List[Dict[str, Any]]:
    return list(cfg.macro_releases)


def def_by_label(cfg: Any, label: str) -> Dict[str, Any]:
    for d in cfg.macro_releases:
        if d.get("label") == label:
            return d
    raise KeyError(label)


def selected(cfg: Any, rows: Sequence[Dict[str, Any]]) -> Dict[str, Tuple[Dict[str, Any], int]]:
    return {d["label"]: (row, n) for d, row, n in M.select_releases(rows, defs_of(cfg))}


class NoNetworkCase(RadarTestCase):
    """net.fetch 를 막아 둔다: 어떤 테스트도 실수로 실제 요청을 보내지 못한다."""

    def setUp(self) -> None:
        super().setUp()
        p = mock.patch.object(net, "fetch", side_effect=AssertionError("테스트에서 실제 네트워크 호출"))
        p.start()
        self.addCleanup(p.stop)
        logging.disable(logging.CRITICAL)            # ctx.warn 이 남기는 경고 로그로 테스트 출력이 지저분해지지 않게
        self.addCleanup(logging.disable, logging.NOTSET)

    def ctx(self, now: datetime) -> RunContext:
        return RunContext(self.cfg, self.store, now)


# ---------------------------------------------------------------------------
# 값 파서·날짜
# ---------------------------------------------------------------------------
class ValueParserTest(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(M.parse_value("4.3%"), (4.3, "%"))
        self.assertEqual(M.parse_value("90K"), (90000.0, ""))
        v, u = M.parse_value("42.65B")
        self.assertAlmostEqual(v, 42.65e9)
        self.assertEqual(u, "")
        self.assertEqual(M.parse_value("1,697K"), (1697000.0, ""))
        self.assertEqual(M.parse_value("7.739M"), (7739000.0, ""))
        self.assertEqual(M.parse_value("3.001T"), (3.001e12, ""))
        self.assertEqual(M.parse_value("-149.50B")[0], -149.5e9)
        self.assertEqual(M.parse_value("−0.4%"), (-0.4, "%"))      # 유니코드 마이너스
        self.assertEqual(M.parse_value("339.90"), (339.9, ""))
        self.assertEqual(M.parse_value("25"), (25.0, ""))

    def test_empty_cells(self) -> None:
        for s in ("&nbsp;", " ", "", None, "\xa0", "-", "N/A"):
            self.assertEqual(M.parse_value(s), (None, ""), repr(s))
            self.assertIsNone(M.clean_value(s), repr(s))
        self.assertIsNone(M.parse_number("All Day"))
        self.assertIsNone(M.parse_number("abc"))
        self.assertEqual(M.clean_value(" 4.3% "), "4.3%")

    def test_date_shift(self) -> None:
        # 조회 날짜 = 실제(미 동부) 날짜 + 1일
        self.assertEqual(M.query_date_for(date(2026, 12, 4)), "2026-12-05")      # 12/4(금) 고용보고서
        self.assertEqual(M.real_date_for("2026-12-05"), date(2026, 12, 4))
        self.assertEqual(M.real_date_for("2026-12-10"), date(2026, 12, 9))       # FOMC
        self.assertEqual(M.query_date_for(date(2026, 12, 31)), "2027-01-01")
        self.assertEqual(M.query_date_for(date(2026, 12, 4), 0), "2026-12-04")

    def test_et_date_and_release_time(self) -> None:
        self.assertEqual(M.et_date(utc(2026, 12, 2, 3, 0)), date(2026, 12, 1))   # 22:00 ET 전날
        self.assertEqual(M.et_date(utc(2026, 12, 2, 6, 40)), date(2026, 12, 2))
        # 'gmt' 필드는 미 동부시간: 겨울(EST)과 여름(EDT)
        self.assertEqual(M.release_time_utc("2026-12-04", "08:30"), utc(2026, 12, 4, 13, 30))
        self.assertEqual(M.release_time_utc("2026-07-02", "08:30"), utc(2026, 7, 2, 12, 30))
        # 한국 09:00 발표는 전날 19:00 ET 로 실린다
        self.assertEqual(M.release_time_utc("2026-11-30", "19:00"), utc(2026, 12, 1, 0, 0))
        for hm in ("All Day", "24H", "Tentative", "", None, "25:00"):
            self.assertIsNone(M.release_time_utc("2026-12-04", hm), repr(hm))


class ParseCalendarTest(unittest.TestCase):
    def test_rows_are_shifted_and_cleaned(self) -> None:
        rows = rows_of("macro_nasdaq_2026-12-05.json", "2026-12-05")
        self.assertTrue(all(r["date"] == "2026-12-04" for r in rows))
        nfp = [r for r in rows if r["event"] == "Nonfarm Payrolls"][0]
        self.assertEqual((nfp["time"], nfp["country"], nfp["actual"], nfp["consensus"], nfp["previous"]),
                         ("08:30", "United States", None, "90K", "165K"))
        hours = [r for r in rows if r["event"] == "Average Weekly Hours"][0]
        self.assertIsNone(hours["consensus"])            # ' ' → None
        self.assertNotIn("description", nfp)

    def test_no_record_and_bad_shapes(self) -> None:
        self.assertIsNone(M.parse_calendar(fx("macro_nasdaq_2026-11-29.json"), "2026-11-29"))
        for bad in (None, [], "x", {}, {"data": {}}, {"data": {"rows": None}}):
            self.assertIsNone(M.parse_calendar(bad, "2026-11-29"), repr(bad))
        self.assertEqual(M.parse_calendar({"data": {"rows": []}}, "2026-11-29"), [])


# ---------------------------------------------------------------------------
# 지표 매칭
# ---------------------------------------------------------------------------
class ReleaseMatchingTest(NoNetworkCase):
    def test_core_cpi_does_not_fall_into_cpi(self) -> None:
        rows = rows_of("macro_nasdaq_2026-11-11.json", "2026-11-11")
        defs = defs_of(self.cfg)
        by_event = {r["event"]: M.best_def(r, defs) for r in rows if r["country"] == "United States"}
        self.assertEqual(by_event["Core CPI"][0]["label"], "미 근원 CPI")
        self.assertEqual(by_event["Core CPI"][1], 0)
        self.assertEqual(by_event["CPI"][0]["label"], "미 CPI")
        self.assertEqual(by_event["CPI"][1], 0)
        self.assertEqual(by_event["Core CPI Index"][0]["label"], "미 근원 CPI")     # 등급 1: 근원 CPI 쪽에 묶이되
        self.assertEqual(by_event["Core CPI Index"][1], 1)
        self.assertEqual(by_event["Cleveland CPI"][1], 2)                           # 앞에 수식어 = 다른 지표
        self.assertIsNone(by_event["Real Earnings"][0])

        sel = selected(self.cfg, rows)
        core, n_core = sel["미 근원 CPI"]
        cpi, n_cpi = sel["미 CPI"]
        self.assertEqual((core["event"], core["actual"], core["consensus"]), ("Core CPI", "0.3%", "0.2%"))
        self.assertEqual((cpi["event"], cpi["actual"], cpi["consensus"]), ("CPI", "0.4%", "0.3%"))
        self.assertEqual((n_core, n_cpi), (1, 1))        # 지수 수준('CPI Index, s.a' 등)은 후보에서 빠진다
        # 한국 실업률(18:00 행)은 미국 정의에 걸리지 않는다
        self.assertNotIn("미 실업률", sel)

    def test_duplicate_mm_yy_rows(self) -> None:
        sel = selected(self.cfg, rows_of("macro_nasdaq_2026-11-14.json", "2026-11-14"))
        ppi, n = sel["미 PPI"]
        self.assertEqual((ppi["event"], ppi["actual"], ppi["consensus"], n), ("PPI", "0.3%", "0.4%", 2))   # 전월비(절댓값 작은 쪽)
        # 소매판매: 전년비(6.82%, 예상 없음)가 먼저 나오지만 예상치가 있는 전월비를 고른다
        sel = selected(self.cfg, rows_of("macro_nasdaq_2026-11-18.json", "2026-11-18"))
        rs, n = sel["미 소매판매"]
        self.assertEqual((rs["actual"], rs["consensus"], rs["previous"], n), ("0.2%", "0.1%", "0.8%", 2))
        # 근원 PCE: 전월비 0.3% / 전년비 3.3% 두 행 중 전월비
        sel = selected(self.cfg, rows_of("macro_nasdaq_2026-11-26.json", "2026-11-26"))
        pce, n = sel["미 근원 PCE"]
        self.assertEqual((pce["actual"], pce["consensus"], n), ("0.3%", "0.3%", 2))

    def test_variant_choice_is_stable_before_and_after_release(self) -> None:
        after = rows_of("macro_nasdaq_2026-11-18.json", "2026-11-18")
        before = M.parse_calendar(blank_actuals(fx("macro_nasdaq_2026-11-18.json")), "2026-11-18")
        a = selected(self.cfg, after)["미 소매판매"][0]
        b = selected(self.cfg, before)["미 소매판매"][0]
        self.assertIsNone(b["actual"])
        self.assertEqual((a["consensus"], a["previous"]), (b["consensus"], b["previous"]))

    def test_pick_variant_modes(self) -> None:
        pool = [
            {"event": "X", "actual": None, "consensus": None, "previous": "6.57%"},
            {"event": "X", "actual": None, "consensus": "0.1%", "previous": "0.8%"},
            {"event": "X", "actual": None, "consensus": "2.9%", "previous": "2.8%"},
        ]
        self.assertEqual(M.pick_variant(pool)["consensus"], "0.1%")
        self.assertEqual(M.pick_variant(pool, "max_abs")["consensus"], "2.9%")
        self.assertEqual(M.pick_variant(pool, "first")["consensus"], "0.1%")
        self.assertEqual(M.pick_variant(pool, "last")["consensus"], "2.9%")
        no_cons = [{"event": "X", "previous": "3.1%"}, {"event": "X", "previous": "0.4%"}]
        self.assertEqual(M.pick_variant(no_cons)["previous"], "0.4%")

    def test_modifier_only_rows_are_not_the_indicator(self) -> None:
        rows = [r for r in rows_of("macro_nasdaq_2026-12-05.json", "2026-12-05")
                if r["event"] in ("Private Nonfarm Payrolls", "U6 Unemployment Rate")]
        self.assertEqual(M.select_releases(rows, defs_of(self.cfg)), [])
        # 'Atlanta Fed GDPNow' 는 GDP 가 아니다(낱말 경계)
        gdpnow = [r for r in rows_of("macro_nasdaq_2026-11-18.json", "2026-11-18") if "GDPNow" in r["event"]]
        self.assertEqual(len(gdpnow), 1)
        self.assertIsNone(M.best_def(gdpnow[0], defs_of(self.cfg))[0])

    def test_nasdaq_name_aliases(self) -> None:
        # ISM 서비스업 = Nasdaq 의 'ISM Non-Manufacturing PMI' (하위 지수는 제외)
        sel = selected(self.cfg, rows_of("macro_nasdaq_2026-12-04.json", "2026-12-04"))
        ism, n = sel["ISM 서비스업 PMI"]
        self.assertEqual((ism["event"], ism["consensus"], ism["previous"], n), ("ISM Non-Manufacturing PMI", "54.5", "54.5", 1))
        self.assertEqual(sel["미 신규 실업수당 청구"][0]["consensus"], "188K")
        # 미국 GDP 성장률 = 'GDP' 행만. 'GDP Price Index'·'GDP Sales' 는 아니다.
        rows = rows_of("macro_nasdaq_2026-11-26.json", "2026-11-26")
        gdp, n = selected(self.cfg, rows)["미 GDP 성장률"]
        self.assertEqual((gdp["event"], gdp["actual"], gdp["consensus"], n), ("GDP", "4.3%", "3.4%", 1))
        only_price = [r for r in rows if r["event"] in ("GDP Price Index", "GDP Sales")]
        self.assertEqual(len(only_price), 2)
        self.assertEqual(M.select_releases(only_price, defs_of(self.cfg)), [])
        # 한국 소비자물가 = 한국 'CPI' 두 행 중 전년비(절댓값 큰 쪽). 미국 CPI 정의와 섞이지 않는다.
        sel = selected(self.cfg, rows_of("macro_nasdaq_2026-12-02.json", "2026-12-02"))
        kcpi, n = sel["한국 소비자물가"]
        self.assertEqual((kcpi["country"], kcpi["actual"], kcpi["consensus"], n), ("South Korea", "2.7%", "2.9%", 2))
        self.assertNotIn("미 CPI", sel)
        self.assertEqual(sel["ISM 제조업 PMI"][0]["actual"], "55.4")

    def test_config_can_override_aliases_and_pick(self) -> None:
        d = dict(def_by_label(self.cfg, "한국 소비자물가"), aliases=[], pick="min_abs")
        self.assertEqual(M.select_releases(rows_of("macro_nasdaq_2026-12-02.json", "2026-12-02"), [d]), [])
        d = dict(def_by_label(self.cfg, "한국 소비자물가"), pick="min_abs")
        got = M.select_releases(rows_of("macro_nasdaq_2026-12-02.json", "2026-12-02"), [d])
        self.assertEqual(got[0][1]["actual"], "-0.3%")


# ---------------------------------------------------------------------------
# 서프라이즈·항목
# ---------------------------------------------------------------------------
def claims_row(actual: Optional[str] = "189K", consensus: Optional[str] = "201K", previous: Optional[str] = "202K") -> Dict[str, Any]:
    return {"date": "2026-11-25", "time": "08:30", "country": "United States", "event": "Initial Jobless Claims",
            "actual": actual, "consensus": consensus, "previous": previous}


class SurpriseTest(NoNetworkCase):
    def test_prior_sigma_z(self) -> None:
        d = def_by_label(self.cfg, "미 신규 실업수당 청구")
        s = M.compute_surprise(claims_row(), d, [])
        self.assertAlmostEqual(s["surprise"], -12000.0)
        self.assertAlmostEqual(s["raw_z"], -0.8)
        self.assertAlmostEqual(s["z"], 0.8)                 # sign=-1: 청구 감소 = 고용 호조 = (+)
        self.assertEqual((s["sigma"], s["sigma_source"], s["ref_kind"]), (15000.0, "prior", "consensus"))

    def test_history_sigma_replaces_prior_after_enough_prints(self) -> None:
        d = def_by_label(self.cfg, "미 신규 실업수당 청구")
        sur = [10e3, -10e3, 20e3, -20e3, 30e3, -30e3, 5e3, -5e3]
        hist = [["2026-%02d-01" % (i + 1), 200e3 + x, 200e3, 199e3] for i, x in enumerate(sur)]
        sd = M._stdev(sur)
        sigma, src, n = M.history_sigma(hist, d, "2026-11-25")
        self.assertEqual((src, n), ("history", 8))
        self.assertAlmostEqual(sigma, sd)
        self.assertGreater(sd, 0.5 * 15000.0)
        s = M.compute_surprise(claims_row(), d, hist)
        self.assertAlmostEqual(s["raw_z"], -12000.0 / sd)
        # 7개뿐이면 사전값, 같은 날짜·이후 날짜는 이력에서 뺀다(미래 참조 방지)
        self.assertEqual(M.history_sigma(hist[:7], d, "2026-11-25")[:2], (15000.0, "prior"))
        self.assertEqual(M.history_sigma(hist, d, "2026-08-01")[1:], ("prior", 7))
        # 우연히 조용했던 이력: 사전 σ 의 절반 아래로는 내려가지 않는다
        quiet = [["2026-%02d-01" % (i + 1), 200e3 + (100 if i % 2 else -100), 200e3, None] for i in range(8)]
        self.assertEqual(M.history_sigma(quiet, d, "2026-11-25")[:2], (7500.0, "history"))

    def test_clip_and_missing_reference(self) -> None:
        d = def_by_label(self.cfg, "미 신규 실업수당 청구")
        s = M.compute_surprise(claims_row(actual="400K"), d, [])
        self.assertEqual((s["raw_z"], s["z"]), (4.0, -4.0))
        self.assertIsNone(M.compute_surprise(claims_row(actual=None), d, []))
        self.assertIsNone(M.compute_surprise(claims_row(consensus=None), d, []))           # use_previous 아님
        self.assertIsNone(M.compute_surprise(claims_row(consensus="0.3%"), d, []))         # 단위가 섞인 행
        exports = def_by_label(self.cfg, "한국 수출")
        row = {"date": "2026-11-30", "time": "19:00", "country": "South Korea", "event": "Exports",
               "actual": "100.2%", "consensus": None, "previous": "93.9%"}
        s = M.compute_surprise(row, exports, [])
        self.assertEqual(s["ref_kind"], "previous")
        self.assertAlmostEqual(s["z"], (100.2 - 93.9) / 5.0)

    def test_factor_payload_signs(self) -> None:
        moves, zs = M.factor_payload({"impulse_per_sigma": {"us10y": 6.0, "ndx": -0.6, "dxy": 0, "bad": "x"}}, 1.5)
        self.assertEqual(moves, {"us10y": 9.0, "ndx": -0.9})
        self.assertEqual(zs, {"us10y": 1.5, "ndx": -1.5})
        moves, zs = M.factor_payload({"impulse_per_sigma": {"us10y": 6.0, "ndx": -0.6}}, -1.0)
        self.assertEqual((moves, zs), ({"us10y": -6.0, "ndx": 0.6}, {"us10y": -1.0, "ndx": 1.0}))

    def test_sigma_text(self) -> None:
        self.assertEqual(M._sigma_text(0.84), "+0.8σ")
        self.assertEqual(M._sigma_text(-1.26), "-1.3σ")
        self.assertEqual(M._sigma_text(4.0), "+4σ 이상")
        self.assertEqual(M._sigma_text(-4.0), "-4σ 이하")


class ReleaseItemTest(NoNetworkCase):
    NOW = utc(2026, 11, 25, 13, 40)

    def item(self, label: str, row: Dict[str, Any], hist: Sequence[Sequence[Any]] = (), n: int = 1) -> Item:
        return M.build_release_item(self.cfg, def_by_label(self.cfg, label), row, hist, self.NOW, n, "flip")

    def test_jobless_claims_below_consensus_reads_as_yields_up(self) -> None:
        it = self.item("미 신규 실업수당 청구", claims_row())
        self.assertEqual(it.title, "미 신규 실업수당 청구 189K (예상 201K, 이전 202K) — 예상 하회 -0.8σ")
        self.assertEqual(it.uid, "macro:United States:Initial Jobless Claims:2026-11-25")
        self.assertEqual((it.source, it.kind, it.tier, it.lang, it.event_hint), ("macro_calendar", KIND_MACRO, TIER_OFFICIAL, "ko", "macro_release"))
        self.assertEqual(it.published_at, utc(2026, 11, 25, 13, 30))
        self.assertIsNone(it.polarity_hint)
        self.assertIsNone(it.magnitude_hint)
        self.assertEqual(it.assets_hint, ["us10y"])
        x = it.extra
        self.assertEqual(x["factor_moves"], {"us10y": 1.2})        # 청구가 예상보다 적다 → 금리 상승 쪽
        self.assertEqual(x["factor_z"], {"us10y": 0.8})
        self.assertIs(x["quant_only"], True)
        self.assertIs(x["expected_only"], True)
        self.assertEqual((x["surprise_z"], x["raw_z"], x["surprise"]), (0.8, -0.8, -12000.0))
        self.assertEqual((x["actual"], x["consensus"], x["previous"]), (189000.0, 201000.0, 202000.0))
        self.assertEqual((x["actual_s"], x["consensus_s"], x["previous_s"]), ("189K", "201K", "202K"))
        self.assertEqual((x["sigma"], x["sigma_source"], x["ref_kind"], x["release_tier"], x["detected"]),
                         (15000.0, "prior", "consensus", 2, "flip"))
        self.assertIs(x["below_min_z"], False)
        # 문구가 부호와 어긋나지 않는다: 수치는 '낮다', 읽는 법은 '금리 상승'
        self.assertIn("예상보다 낮은 수치", it.summary)
        self.assertIn("미 국채금리 상승", it.summary)
        self.assertNotIn("금리 하락", it.summary)
        self.assertIn("미 10년물 금리 +1.2bp", it.summary)
        self.assertIn("11/25 08:30 ET / 11/25 22:30 KST 발표", it.summary)
        self.assertIn("사전 가정값", it.summary)

    def test_jobless_claims_above_consensus_reads_as_yields_down(self) -> None:
        it = self.item("미 신규 실업수당 청구", claims_row(actual="231K"))
        self.assertIn("— 예상 상회 +2.0σ", it.title)
        self.assertEqual(it.extra["factor_moves"], {"us10y": -3.0})
        self.assertEqual(it.extra["factor_z"], {"us10y": -2.0})
        self.assertEqual((it.extra["surprise_z"], it.extra["raw_z"]), (-2.0, 2.0))
        self.assertIn("예상보다 높은 수치", it.summary)
        self.assertIn("미 국채금리 하락", it.summary)
        self.assertNotIn("금리 상승", it.summary)

    def test_title_direction_matches_factor_moves_for_every_definition(self) -> None:
        """모든 정의에 대해: 실제 > 예상이면 제목은 '상회', factor_moves 의 부호는 sign × impulse 와 같다."""
        def num(v: float) -> str:
            return ("%.6f" % v).rstrip("0").rstrip(".")

        for d in self.cfg.macro_releases:
            sigma = float(d["sigma"])
            for direction in (1.0, -1.0):
                row = {"date": "2026-11-25", "time": "08:30", "country": d["country"], "event": M._matches(d)[0],
                       "actual": num(10.0 * sigma + direction * 2 * sigma), "consensus": num(10.0 * sigma), "previous": None}
                it = M.build_release_item(self.cfg, d, row, [], self.NOW)
                self.assertIn("상회" if direction > 0 else "하회", it.title, d["label"])
                self.assertIn("예상보다 %s 수치" % ("높은" if direction > 0 else "낮은"), it.summary, d["label"])
                for f, imp in d["impulse_per_sigma"].items():
                    want_up = direction * float(d.get("sign", 1)) * float(imp) > 0
                    self.assertEqual(it.extra["factor_moves"][f] > 0, want_up, (d["label"], f))
                    self.assertEqual(it.extra["factor_z"][f] > 0, want_up, (d["label"], f))
                    self.assertIn(M._phrase(self.cfg, f, want_up), it.summary, (d["label"], f))
                    self.assertNotIn(M._phrase(self.cfg, f, not want_up), it.summary, (d["label"], f))

    def test_unemployment_rate_and_cpi_conventions(self) -> None:
        row = {"date": "2026-12-04", "time": "08:30", "country": "United States", "event": "Unemployment Rate",
               "actual": "4.3%", "consensus": "4.1%", "previous": "4.1%"}
        it = self.item("미 실업률", row)
        self.assertEqual(it.extra["factor_moves"], {"us10y": -6.0, "dxy": -0.3, "usdkrw": -0.2})
        self.assertIn("미 국채금리 하락·달러 약세·원/달러 환율 하락(원화 강세)", it.summary)
        row = {"date": "2026-11-10", "time": "08:30", "country": "United States", "event": "Core CPI",
               "actual": "0.3%", "consensus": "0.2%", "previous": "0.3%"}
        it = self.item("미 근원 CPI", row)
        self.assertIn("— 예상 상회 +1.0σ", it.title)
        self.assertEqual(it.extra["factor_moves"], {"us10y": 6.0, "dxy": 0.3, "usdkrw": 0.25, "ndx": -0.6})
        self.assertEqual(it.extra["factor_z"], {"us10y": 1.0, "dxy": 1.0, "usdkrw": 1.0, "ndx": -1.0})
        self.assertIn("나스닥 하락", it.summary)

    def test_in_line_print(self) -> None:
        row = {"date": "2026-11-25", "time": "08:30", "country": "United States", "event": "Core PCE Price Index",
               "actual": "0.3%", "consensus": "0.3%", "previous": "0.3%"}
        it = self.item("미 근원 PCE", row, n=2)
        self.assertTrue(it.title.endswith("— 예상 부합"))
        self.assertEqual(it.extra["surprise_z"], 0.0)
        self.assertIs(it.extra["below_min_z"], True)
        self.assertEqual(it.extra["factor_moves"], {"us10y": 0.0, "dxy": 0.0, "usdkrw": 0.0, "ndx": 0.0})
        self.assertEqual([str(v) for v in it.extra["factor_moves"].values()], ["0.0"] * 4)      # '-0.0' 이 새지 않는다
        self.assertEqual([str(v) for v in it.extra["factor_z"].values()], ["0.0"] * 4)
        self.assertIsNone(it.magnitude_hint)
        self.assertIn("추가 충격은 제한적", it.summary)
        self.assertIn("높게 나오면 통상 미 국채금리 상승", it.summary)
        self.assertEqual(it.extra["n_variants"], 2)
        self.assertIn("전월비", it.extra["variant_note"])

    def test_no_consensus_means_no_surprise(self) -> None:
        it = self.item("미 신규 실업수당 청구", claims_row(consensus=None))
        self.assertTrue(it.title.endswith("— 예상치 없음"))
        self.assertIsNone(it.extra["surprise_z"])
        self.assertNotIn("factor_moves", it.extra)
        self.assertEqual(it.magnitude_hint, 0.1)

    def test_previous_based_wording(self) -> None:
        row = {"date": "2026-11-30", "time": "19:00", "country": "South Korea", "event": "Exports",
               "actual": "83.9%", "consensus": None, "previous": "93.9%"}
        it = M.build_release_item(self.cfg, def_by_label(self.cfg, "한국 수출"), row, [], utc(2026, 12, 1, 0, 10))
        self.assertIn("— 이전치 대비 하락 -2.0σ", it.title)
        self.assertEqual(it.extra["factor_moves"], {"usdkrw": 0.3, "kospi": -0.6})
        self.assertIn("원/달러 환율 상승(원화 약세)·코스피 하락", it.summary)
        self.assertIn("예상치가 없어 이전치 대비로 계산", it.summary)

    def test_scorer_accepts_the_payload(self) -> None:
        """Item.extra 가 분석기(Scorer.score_factor_moves)가 읽는 모양 그대로인지: 팩터 자체의 영향이 부호대로 나온다."""
        it = self.item("미 신규 실업수당 청구", claims_row(actual="261K"))       # +4σ → 금리 하락
        x = it.extra
        impacts = Scorer(self.cfg, self.store).score_factor_moves(
            {k: float(v) for k, v in x["factor_moves"].items()}, {k: float(v) for k, v in x["factor_z"].items()},
            label=x["label"], observed=not x["expected_only"])
        us10y = [im for im in impacts if im.asset == "us10y"]
        self.assertEqual(len(us10y), 1)
        self.assertEqual(us10y[0].direction, -1.0)
        self.assertEqual(us10y[0].expected_move_pct, -6.0)
        self.assertEqual(us10y[0].confidence, 0.55)         # expected_only → 관측이 아닌 '예상'


# ---------------------------------------------------------------------------
# 캘린더 수집기: 두 번의 조회 사이에 actual 이 채워지는 순간
# ---------------------------------------------------------------------------
class CalendarCase(NoNetworkCase):
    NOREC = fx("macro_nasdaq_2026-11-29.json")

    def collector(self, table: Dict[str, Any], ff: Any = None, replay_days: int = 0) -> M.MacroCalendarCollector:
        """table: 조회 날짜 → 응답(없는 날짜는 'No record found'). ff: 주간 일정(None 이면 조회 실패)."""
        c = M.MacroCalendarCollector(replay_days)
        self.calls: List[str] = []
        self.ff_calls = 0

        def fetch_payload(q: str) -> Any:
            self.calls.append(q)
            v = table.get(q, self.NOREC)
            if isinstance(v, Exception):
                raise v
            return copy.deepcopy(v)

        def fetch_ff() -> Any:
            self.ff_calls += 1
            if ff is None:
                raise net.FetchError(M.FF_WEEK, None, "down")
            return copy.deepcopy(ff)

        c.fetch_payload = fetch_payload      # type: ignore[assignment]
        c.fetch_ff = fetch_ff                # type: ignore[assignment]
        return c


class FireDetectionTest(CalendarCase):
    def test_real_pair_korea_exports_fires_once(self) -> None:
        """진짜 발표 전/후 응답 쌍: 11/30 19:00 ET(12/1 09:00 KST) 한국 수출."""
        before, after = fx("macro_nasdaq_2026-12-01.json"), fx("macro_nasdaq_2026-12-01_after.json")
        # 1차: 17:00 ET — 아직 비어 있다
        ctx = self.ctx(utc(2026, 11, 30, 22, 0))
        items = self.collector({"2026-12-01": before}, ff=[]).collect(ctx)
        self.assertEqual(self.calls[0], "2026-12-01")                       # '오늘'(11/30 ET) = 조회 날짜 12-01
        self.assertEqual([it.uid for it in items], ["macro_upcoming:2026-11-30"])
        self.assertEqual(self.store.kv_get("macro_fired"), {})
        up = self.store.kv_get("macro_upcoming")
        self.assertEqual([(u["label"], u["when_utc"], u["previous"], u["consensus"]) for u in up],
                         [("한국 수출", "2026-12-01T00:00:00Z", "93.9%", None)])
        stored = self.store.kv_get("macro_rows:2026-11-30")
        self.assertTrue(stored and all(r["country"] in ("United States", "South Korea") for r in stored))

        # 2차: 19:10 ET — 값이 채워졌다(예상치도 같이 생겼다)
        ctx = self.ctx(utc(2026, 12, 1, 0, 10))
        items = self.collector({"2026-12-01": after}, ff=[]).collect(ctx)
        self.assertEqual(self.calls, ["2026-12-01"])                         # 좁은 조회: 오늘만
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.uid, "macro:South Korea:Exports:2026-11-30")
        self.assertEqual(it.title, "한국 수출 100.2% (예상 96.8%, 이전 93.9%) — 예상 상회 +0.7σ")
        self.assertEqual(it.published_at, utc(2026, 12, 1, 0, 0))
        self.assertEqual(it.extra["detected"], "flip")
        self.assertEqual(it.extra["factor_moves"], {"usdkrw": -0.102, "kospi": 0.204})
        self.assertEqual(it.extra["factor_z"], {"usdkrw": -0.68, "kospi": 0.68})
        self.assertIs(it.extra["quant_only"], True)
        self.assertIs(it.extra["expected_only"], True)
        self.assertIn("원/달러 환율 하락(원화 강세)·코스피 상승", it.summary)
        fired = self.store.kv_get("macro_fired")
        self.assertEqual(fired[it.uid]["emitted"], True)
        self.assertEqual(self.store.kv_get("macro_hist:South Korea|Exports"), [["2026-11-30", 100.2, 96.8, 93.9]])
        recent = self.store.kv_get("macro_recent")
        self.assertEqual([(r["uid"], r["surprise_z"], r["minor"]) for r in recent], [(it.uid, 0.68, False)])
        self.assertEqual(self.store.kv_get("macro_upcoming"), [])            # 발표된 행은 일정에서 빠진다
        self.assertEqual(ctx.notes, [])

        # 3차: 다시 조회해도 또 내지 않는다
        ctx = self.ctx(utc(2026, 12, 1, 0, 20))
        self.assertEqual(self.collector({"2026-12-01": after}, ff=[]).collect(ctx), [])
        self.assertEqual(self.store.kv_get("macro_hist:South Korea|Exports"), [["2026-11-30", 100.2, 96.8, 93.9]])
        self.assertEqual(len(self.store.kv_get("macro_recent")), 1)

    def test_us_morning_releases_across_two_polls(self) -> None:
        """11/25(수) 08:30 ET 발표 묶음. 발표 전 상태는 실제 응답의 actual 을 비워 만든다."""
        real = fx("macro_nasdaq_2026-11-26.json")
        pre = blank_actuals(real)                        # 08:00 ET: 전부 비어 있음
        post = blank_actuals(real, "20:00")              # 08:40 ET: 20:00 ET 한은 결정은 아직
        items = self.collector({"2026-11-26": pre}, ff=[]).collect(self.ctx(utc(2026, 11, 25, 13, 0)))
        self.assertEqual([it.extra.get("lookahead") for it in items], [True])
        la = items[0]
        self.assertEqual([u["label"] for u in la.extra["upcoming"]],
                         ["미 근원 PCE", "미 GDP 성장률", "미 신규 실업수당 청구", "한은 기준금리 결정"])     # 같은 시각이면 등급 순
        self.assertIn("11/25 22:30 KST 미 근원 PCE(예상 0.3%)", la.title)
        self.assertIn("외 1건", la.title)

        ctx = self.ctx(utc(2026, 11, 25, 13, 40))
        items = self.collector({"2026-11-26": post}, ff=[]).collect(ctx)
        by = {it.extra["event"]: it for it in items}
        self.assertEqual(sorted(by), ["Core PCE Price Index", "GDP", "Initial Jobless Claims"])
        claims = by["Initial Jobless Claims"]
        self.assertEqual(claims.title, "미 신규 실업수당 청구 189K (예상 201K, 이전 202K) — 예상 하회 -0.8σ")
        self.assertEqual(claims.extra["factor_moves"], {"us10y": 1.2})
        self.assertEqual(claims.extra["detected"], "flip")
        self.assertTrue(by["Core PCE Price Index"].title.endswith("— 예상 부합"))
        self.assertEqual(by["Core PCE Price Index"].extra["n_variants"], 2)
        gdp = by["GDP"]
        self.assertEqual(gdp.title, "미 GDP 성장률 4.3% (예상 3.4%, 이전 2.2%) — 예상 상회 +1.8σ")
        self.assertEqual(gdp.extra["factor_moves"], {"us10y": 5.4, "dxy": 0.27})
        self.assertTrue(all(it.published_at == utc(2026, 11, 25, 13, 30) for it in items))
        self.assertEqual([u["label"] for u in self.store.kv_get("macro_upcoming")], ["한은 기준금리 결정"])

        # 3차(08:50 ET): 같은 응답 → 아무것도 다시 나오지 않는다
        self.assertEqual(self.collector({"2026-11-26": post}, ff=[]).collect(self.ctx(utc(2026, 11, 25, 13, 50))), [])
        # 4차(20:10 ET): 한은 결정이 채워지면 그것만 나온다
        items = self.collector({"2026-11-26": real}, ff=[]).collect(self.ctx(utc(2026, 11, 26, 1, 10)))
        self.assertEqual([it.title for it in items], ["한은 기준금리 결정 3.25% (예상 3.25%, 이전 3.00%) — 예상 부합"])

    def test_yesterday_evening_row_is_rechecked_after_et_midnight(self) -> None:
        """한국 지표(19:00 ET)가 미 동부 자정을 넘겨 채워지는 경우: 다음 날 좁은 조회에서도 어제를 다시 본다."""
        before, after = fx("macro_nasdaq_2026-12-01.json"), fx("macro_nasdaq_2026-12-01_after.json")
        self.collector({"2026-12-01": before}, ff=[]).collect(self.ctx(utc(2026, 12, 1, 4, 50)))      # 23:50 ET, 아직 빈 값
        self.assertEqual(self.store.kv_get("macro_fired"), {})
        state = self.store.kv_get("macro_cal_state")
        state["last_wide"] = to_iso(utc(2026, 12, 1, 5, 0))       # 날짜가 바뀐 뒤 넓은 조회를 이미 했다고 가정
        state["lookahead_date"] = "2026-12-01"
        state["far_date"] = "2026-12-01"
        self.store.kv_set("macro_cal_state", state)
        items = self.collector({"2026-12-01": after}, ff=[]).collect(self.ctx(utc(2026, 12, 1, 5, 10)))  # 00:10 ET 12/1
        self.assertEqual(self.calls, ["2026-12-02", "2026-12-02", "2026-12-01"])     # 오늘(빈 응답 → 한 번 더), 그리고 어제
        self.assertEqual([it.uid for it in items], ["macro:South Korea:Exports:2026-11-30"])

    def test_empty_response_does_not_erase_stored_rows(self) -> None:
        before = fx("macro_nasdaq_2026-12-01.json")
        self.collector({"2026-12-01": before}, ff=[]).collect(self.ctx(utc(2026, 11, 30, 22, 0)))
        stored = self.store.kv_get("macro_rows:2026-11-30")
        ctx = self.ctx(utc(2026, 11, 30, 22, 10))
        self.assertEqual(self.collector({}, ff=[]).collect(ctx), [])           # 'No record found'
        self.assertEqual(self.store.kv_get("macro_rows:2026-11-30"), stored)
        self.assertEqual(self.calls, ["2026-12-01"])                           # 저장분이 있으면 한 번만 묻는다
        self.assertEqual(len(self.store.kv_get("macro_upcoming")), 1)
        self.assertEqual(ctx.notes, [])

    def test_fetch_error_is_reported_and_isolated(self) -> None:
        err = net.FetchError("u", 503, "busy")
        ctx = self.ctx(utc(2026, 11, 30, 22, 0))
        items = self.collector({"2026-12-01": err}, ff=[]).collect(ctx)
        self.assertEqual(items, [])
        self.assertEqual(len(ctx.notes), 1)
        self.assertIn("경제 캘린더(Nasdaq) 조회 실패: 2026-11-30", ctx.notes[0])
        self.assertEqual(self.store.kv_get("macro_fired"), {})
        self.assertIsNone(self.store.kv_get("macro_rows:2026-11-30"))
        # 오늘 실패는 다음 실행에서 그대로 다시 시도된다
        items = self.collector({"2026-12-01": fx("macro_nasdaq_2026-12-01_after.json")}, ff=[]).collect(self.ctx(utc(2026, 12, 1, 0, 10)))
        self.assertEqual([it.extra.get("detected") for it in items if not it.extra.get("lookahead")], ["catchup"])

    def test_old_release_is_recorded_but_not_emitted(self) -> None:
        after = fx("macro_nasdaq_2026-12-01_after.json")
        items = self.collector({"2026-12-01": after}, ff=[]).collect(self.ctx(utc(2026, 12, 2, 4, 0)))    # 12/1 23:00 ET
        self.assertEqual(self.calls[:3], ["2026-12-02", "2026-12-02", "2026-12-01"])   # 오늘(12/1 ET), 그리고 어제
        fired = self.store.kv_get("macro_fired")
        self.assertEqual(fired["macro:South Korea:Exports:2026-11-30"]["emitted"], True)   # 28시간 전: 아직 30시간 안
        self.assertEqual([it.extra["detected"] for it in items], ["catchup"])
        # 30시간을 넘기면 기록(이력)만 하고 내보내지 않는다
        self.store.db.execute("DELETE FROM kv")
        self.set("macro.max_age_hours", 6)
        items = self.collector({"2026-12-01": after}, ff=[]).collect(self.ctx(utc(2026, 12, 2, 4, 0)))
        self.assertEqual(items, [])
        self.assertEqual(self.store.kv_get("macro_fired")["macro:South Korea:Exports:2026-11-30"]["emitted"], False)
        self.assertEqual(len(self.store.kv_get("macro_hist:South Korea|Exports")), 1)

    def test_replay_reemits_recent_releases(self) -> None:
        table = {"2026-12-02": fx("macro_nasdaq_2026-12-02.json"), "2026-12-01": fx("macro_nasdaq_2026-12-01_after.json")}
        now = utc(2026, 12, 2, 6, 40)
        first = self.collector(table, ff=[], replay_days=3).collect(self.ctx(now))
        again = self.collector(table, ff=[], replay_days=3).collect(self.ctx(now + timedelta(minutes=10)))
        want = ["macro:South Korea:CPI:2026-12-01", "macro:South Korea:Exports:2026-11-30", "macro:United States:ISM Manufacturing PMI:2026-12-01"]
        self.assertEqual(sorted(it.uid for it in first), want)
        self.assertEqual(sorted(it.uid for it in again), want)                 # 재생 모드는 이미 낸 것도 다시 낸다
        kcpi = [it for it in first if it.extra["event"] == "CPI"][0]
        self.assertEqual(kcpi.title, "한국 소비자물가 2.7% (예상 2.9%, 이전 2.8%) — 예상 하회 -1.0σ")
        self.assertIn("전년비", kcpi.extra["variant_note"])
        self.assertEqual(len(self.store.kv_get("macro_hist:South Korea|Inflation Rate")), 1)   # 이력은 날짜당 한 번
        self.assertIn("2026-11-30", self.calls)                                # 3일 전까지 거슬러 조회

    def test_time_budget_defers_non_today_dates(self) -> None:
        clock = [0.0]

        def fake_monotonic() -> float:
            clock[0] += 30.0                     # 조회 한 번이 30초씩 걸린 셈
            return clock[0]

        ctx = self.ctx(utc(2026, 11, 30, 22, 0))
        with mock.patch.object(M, "_monotonic", fake_monotonic):
            c = self.collector({"2026-12-01": fx("macro_nasdaq_2026-12-01.json")}, ff=[])
            c.collect(ctx)
        self.assertEqual(self.calls[0], "2026-12-01")           # '오늘'은 예산과 무관하게 먼저 본다
        self.assertLessEqual(len(self.calls), 2)
        self.assertTrue(any("시간 예산" in n for n in ctx.notes))
        self.assertNotIn("last_wide", self.store.kv_get("macro_cal_state"))   # 넓은 조회는 다음 실행에서 다시

    def test_request_parameters_are_bounded(self) -> None:
        c = M.MacroCalendarCollector()
        seen: List[Tuple[str, Dict[str, Any]]] = []

        def fake_get_json(url: str, **kw: Any) -> Any:
            seen.append((url, kw))
            return copy.deepcopy(self.NOREC) if "nasdaq" in url else []

        with mock.patch.object(net, "get_json", fake_get_json):
            c.collect(self.ctx(utc(2026, 12, 2, 6, 40)))
        nasdaq = [(u, kw) for u, kw in seen if "api.nasdaq.com" in u]
        self.assertEqual(nasdaq[0][0], "https://api.nasdaq.com/api/calendar/economicevents?date=2026-12-03")
        self.assertTrue(all(kw["timeout"] <= 12 and kw["retries"] <= 1 for _, kw in seen))
        self.assertEqual([kw["retries"] for u, kw in nasdaq if u.endswith("2026-12-03")], [1, 1])     # 오늘만 재시도 1회
        self.assertTrue(all(kw["retries"] == 0 for u, kw in nasdaq if not u.endswith("2026-12-03")))
        self.assertEqual([u for u, _ in seen if "faireconomy" in u], [M.FF_WEEK])
        for _, kw in seen:                                       # 브라우저 흉내·개인정보 헤더 없음
            self.assertEqual(kw.get("headers"), {"Accept": "application/json"})
        self.assertLessEqual(len(nasdaq), 9)

    def test_shift_watchdog_warns_once(self) -> None:
        rows = [{"gmt": "08:%02d" % i, "country": "United States", "eventName": "Thing %d" % i, "actual": "&nbsp;",
                 "consensus": " ", "previous": "1.0%"} for i in range(10)]
        payload = {"data": {"rows": rows}}
        now = utc(2026, 12, 2, 20, 0)                            # 15:00 ET: 08:xx 행이 전부 비어 있다
        ctx = self.ctx(now)
        self.collector({"2026-12-03": payload}, ff=[]).collect(ctx)
        self.assertEqual(sum("날짜 밀림" in n for n in ctx.notes), 1)
        ctx = self.ctx(now + timedelta(minutes=10))
        self.collector({"2026-12-03": payload}, ff=[]).collect(ctx)
        self.assertEqual(ctx.notes, [])


# ---------------------------------------------------------------------------
# 일정(look-ahead)과 ForexFactory 보조 일정
# ---------------------------------------------------------------------------
class UpcomingTest(CalendarCase):
    NOW = utc(2026, 12, 2, 6, 40)                # 12/2(수) 01:40 ET — fixtures 를 받은 시각
    FF = fx("macro_ff_thisweek_2026-12-02.json")
    TABLE = {
        "2026-12-02": fx("macro_nasdaq_2026-12-02.json"),
        "2026-12-04": fx("macro_nasdaq_2026-12-04.json"),
        "2026-12-05": fx("macro_nasdaq_2026-12-05.json"),
    }
    KEYS = ("when_utc", "label", "consensus", "previous", "country", "tier")

    def test_build_upcoming_window_and_tier(self) -> None:
        by = {"2026-12-03": rows_of("macro_nasdaq_2026-12-04.json", "2026-12-04"),
              "2026-12-04": rows_of("macro_nasdaq_2026-12-05.json", "2026-12-05")}
        up = M.build_upcoming(by, defs_of(self.cfg), self.NOW, 36.0, 2)
        self.assertEqual([(u["label"], u["when_utc"]) for u in up],
                         [("미 신규 실업수당 청구", "2026-12-03T13:30:00Z"), ("ISM 서비스업 PMI", "2026-12-03T15:00:00Z")])
        up = M.build_upcoming(by, defs_of(self.cfg), self.NOW, 72.0, 1)          # 1등급만, 72시간
        self.assertEqual([u["label"] for u in up], ["미 비농업 고용", "미 실업률"])
        self.assertEqual((up[0]["consensus"], up[0]["previous"], up[0]["country"], up[0]["tier"], up[0]["kst"]),
                         ("90K", "165K", "United States", 1, "12/04 22:30"))
        # 이미 지난 일정과 발표된 행은 빠진다
        self.assertEqual(M.build_upcoming(by, defs_of(self.cfg), utc(2026, 12, 4, 13, 40), 36.0, 2), [])
        done = {"2026-11-25": rows_of("macro_nasdaq_2026-11-26.json", "2026-11-26")}
        self.assertEqual(M.build_upcoming(done, defs_of(self.cfg), utc(2026, 11, 25, 12, 0), 36.0, 2), [])

    def test_ff_parsing(self) -> None:
        self.assertEqual(M.parse_ff_time("2026-12-04T08:30:00-05:00"), utc(2026, 12, 4, 13, 30))
        for bad in ("2026-12-04T08:30:00", "12-04-2026", "", None, 5):
            self.assertIsNone(M.parse_ff_time(bad), repr(bad))
        ev = M.trim_ff(self.FF)
        self.assertTrue(ev and all(e["country"] == "USD" for e in ev))
        self.assertEqual(len(ev), sum(1 for e in self.FF if e["country"] == "USD"))
        self.assertEqual(sorted(ev[0]), ["country", "date", "forecast", "impact", "previous", "title"])
        claims = [e for e in ev if e["title"] == "Unemployment Claims"][0]
        self.assertEqual((claims["forecast"], claims["previous"], claims["impact"]), ("192K", "189K", "Low"))
        self.assertIsNone([e for e in ev if e["title"] == "Challenger Job Cuts y/y"][0]["forecast"])     # '' → None
        for bad in (None, {}, "x", {"data": []}):
            self.assertIsNone(M.trim_ff(bad), repr(bad))
        self.assertEqual(M.trim_ff([{"title": "X", "country": "USD", "date": "bad"}, "junk", {"country": "USD"}]), [])

    def test_ff_upcoming_maps_titles_to_definitions(self) -> None:
        up = M.ff_upcoming(M.trim_ff(self.FF), defs_of(self.cfg), self.NOW, 168.0, 2)
        self.assertEqual([(u["when_utc"], u["label"], u["consensus"], u["previous"], u["tier"]) for u in up], [
            ("2026-12-03T13:30:00Z", "미 신규 실업수당 청구", "192K", "189K", 2),
            ("2026-12-03T15:00:00Z", "ISM 서비스업 PMI", "54.6", "54.5", 2),
            ("2026-12-04T13:30:00Z", "미 비농업 고용", "92K", "165K", 1),
            ("2026-12-04T13:30:00Z", "미 실업률", "4.1%", "4.1%", 1),
            ("2026-12-04T13:30:00Z", "미 시간당 평균임금(전월비)", "0.3%", "0.4%", 2),     # 설정에 없는 '영향 큼' 일정
        ])
        self.assertTrue(all(u["country"] == "United States" and u["source"] == "forexfactory" for u in up))
        self.assertEqual(up[2]["key"], "United States|Nonfarm Payrolls")
        # 이미 지난 12/1 ISM 제조업은 없다. '영향 큼' 추가를 끄면 설정에 있는 지표만.
        self.assertNotIn("ISM 제조업 PMI", [u["label"] for u in up])
        only = M.ff_upcoming(M.trim_ff(self.FF), defs_of(self.cfg), self.NOW, 168.0, 2, include_high=False)
        self.assertEqual(len(only), 4)
        tier1 = M.ff_upcoming(M.trim_ff(self.FF), defs_of(self.cfg), self.NOW, 168.0, 1)
        self.assertEqual([u["label"] for u in tier1], ["미 비농업 고용", "미 실업률"])
        within36 = M.ff_upcoming(M.trim_ff(self.FF), defs_of(self.cfg), self.NOW, 36.0, 2)
        self.assertEqual(len(within36), 2)
        # 정의에 "ff" 를 주면 그 제목을 쓴다
        d = dict(def_by_label(self.cfg, "미 PPI"), ff=["JOLTS Job Openings"])
        got = M.ff_upcoming(M.trim_ff(self.FF), [d], utc(2026, 12, 1, 12, 0), 24.0, 2, include_high=False)
        self.assertEqual([(u["label"], u["consensus"]) for u in got], [("미 PPI", "7.44M")])

    def test_merge_prefers_nasdaq_and_fills_gaps(self) -> None:
        nas = [{"when_utc": "2026-12-03T13:30:00Z", "label": "미 신규 실업수당 청구", "consensus": "188K", "previous": None,
                "country": "United States", "tier": 2, "key": "United States|Initial Jobless Claims", "source": "nasdaq"}]
        ffu = M.ff_upcoming(M.trim_ff(self.FF), defs_of(self.cfg), self.NOW, 36.0, 2)
        merged = M.merge_upcoming(nas, ffu)
        self.assertEqual([(u["label"], u["consensus"], u["previous"], u["source"]) for u in merged], [
            ("미 신규 실업수당 청구", "188K", "189K", "nasdaq"),          # 예상은 Nasdaq 것 유지, 빈 '이전'만 채움
            ("ISM 서비스업 PMI", "54.6", "54.5", "forexfactory"),
        ])
        self.assertEqual(merged[0]["previous_source"], "forexfactory")
        self.assertNotIn("consensus_source", merged[0])
        self.assertIsNone(nas[0]["previous"])                              # 입력은 바꾸지 않는다
        # 같은 지표라도 한 주 떨어진 일정은 따로 둔다
        far = [dict(nas[0], when_utc="2026-12-10T13:30:00Z")]
        self.assertEqual(len(M.merge_upcoming(far, ffu)), 3)
        self.assertEqual(M.merge_upcoming([], []), [])

    def test_collector_merges_both_sources_into_kv(self) -> None:
        ctx = self.ctx(self.NOW)
        items = self.collector(self.TABLE, ff=self.FF).collect(ctx)
        up = self.store.kv_get("macro_upcoming")
        self.assertEqual([tuple(u[k] for k in self.KEYS) for u in up], [
            ("2026-12-03T13:30:00Z", "미 신규 실업수당 청구", "188K", "189K", "United States", 2),
            ("2026-12-03T15:00:00Z", "ISM 서비스업 PMI", "54.5", "54.5", "United States", 2),
            ("2026-12-04T13:30:00Z", "미 비농업 고용", "90K", "165K", "United States", 1),
            ("2026-12-04T13:30:00Z", "미 실업률", "4.1%", "4.1%", "United States", 1),
            ("2026-12-04T13:30:00Z", "미 시간당 평균임금(전월비)", "0.3%", "0.4%", "United States", 2),
        ])
        self.assertEqual([u["source"] for u in up], ["nasdaq"] * 4 + ["forexfactory"])
        for u in up:
            self.assertEqual(to_iso(from_iso(u["when_utc"])), u["when_utc"])       # digest 가 읽는 형식
        la = [it for it in items if it.extra.get("lookahead")]
        self.assertEqual(len(la), 1)
        self.assertEqual(la[0].uid, "macro_upcoming:2026-12-02")
        self.assertEqual(la[0].title, "오늘/내일 주요 지표 일정: 12/03 22:30 KST 미 신규 실업수당 청구(예상 188K), 12/04 00:00 KST ISM 서비스업 PMI(예상 54.5)")
        self.assertEqual(la[0].summary, "12/03 08:30 ET / 12/03(목 22:30) KST 미 신규 실업수당 청구(예상 188K, 이전 189K) · "
                                        "12/03 10:00 ET / 12/04(금 00:00) KST ISM 서비스업 PMI(예상 54.5, 이전 54.5)")
        self.assertEqual([u["label"] for u in la[0].extra["upcoming"]], ["미 신규 실업수당 청구", "ISM 서비스업 PMI"])   # 36시간 안만
        self.assertEqual((la[0].kind, la[0].published_at, la[0].magnitude_hint), (KIND_MACRO, self.NOW, 0.1))
        self.assertEqual(self.ff_calls, 1)
        self.assertEqual(ctx.notes, [])
        # 같은 날 다시 돌려도 일정 항목은 한 번만
        again = self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW + timedelta(minutes=10)))
        self.assertEqual([it for it in again if it.extra.get("lookahead")], [])
        self.assertEqual(len(self.store.kv_get("macro_upcoming")), 5)

    def test_kv_is_filled_from_ff_when_nasdaq_has_no_forward_rows(self) -> None:
        """비평 노트의 상황: 미래 날짜 조회가 전부 'No record found'. 그래도 일정이 비지 않는다."""
        ctx = self.ctx(self.NOW)
        items = self.collector({}, ff=self.FF).collect(ctx)
        up = self.store.kv_get("macro_upcoming")
        self.assertEqual([(u["label"], u["consensus"], u["source"]) for u in up], [
            ("미 신규 실업수당 청구", "192K", "forexfactory"),
            ("ISM 서비스업 PMI", "54.6", "forexfactory"),
            ("미 비농업 고용", "92K", "forexfactory"),
            ("미 실업률", "4.1%", "forexfactory"),
            ("미 시간당 평균임금(전월비)", "0.3%", "forexfactory"),
        ])
        self.assertEqual([set(self.KEYS) <= set(u) for u in up], [True] * 5)
        la = [it for it in items if it.extra.get("lookahead")]
        self.assertEqual(len(la), 1)
        self.assertEqual(la[0].publisher, "Nasdaq·ForexFactory 경제 캘린더")
        self.assertIn("미 신규 실업수당 청구(예상 192K)", la[0].title)
        self.assertEqual(self.store.kv_get("macro_fired"), {})         # 보조 일정은 발표(실제 값)를 만들지 않는다

    def test_ff_is_cached_and_survives_failure(self) -> None:
        self.collector({}, ff=self.FF).collect(self.ctx(self.NOW))
        self.assertEqual(self.ff_calls, 1)
        cache = self.store.kv_get("macro_ff")
        self.assertEqual((cache["tried_at"], cache["fetched_at"]), (to_iso(self.NOW), to_iso(self.NOW)))
        self.assertEqual(cache["next_try"], to_iso(self.NOW + timedelta(hours=3)))
        self.assertTrue(all(e["country"] == "USD" for e in cache["events"]))
        self.collector({}, ff=None).collect(self.ctx(self.NOW + timedelta(minutes=170)))
        self.assertEqual(self.ff_calls, 0)                             # 3시간 안에는 다시 받지 않는다
        ctx = self.ctx(self.NOW + timedelta(minutes=181))
        self.collector({}, ff=None).collect(ctx)                       # 조회 실패 → 저장분으로 계속
        self.assertEqual(self.ff_calls, 1)
        self.assertEqual([n for n in ctx.notes if "ForexFactory" in n], ["ForexFactory 주간 일정 조회 실패(보조 출처, 저장분 사용): down"])
        self.assertEqual(len(self.store.kv_get("macro_upcoming")), 5)
        self.assertEqual(self.store.kv_get("macro_ff")["fetched_at"], to_iso(self.NOW))
        ctx = self.ctx(self.NOW + timedelta(minutes=362))
        self.collector({}, ff={"unexpected": "shape"}).collect(ctx)
        self.assertEqual(sum("형식" in n for n in ctx.notes), 1)
        self.assertEqual(len(self.store.kv_get("macro_upcoming")), 5)

    def test_ff_429_backs_off_and_does_not_leak_the_body(self) -> None:
        c = self.collector(self.TABLE, ff=self.FF)
        c.fetch_ff = lambda: (_ for _ in ()).throw(net.FetchError(M.FF_WEEK, 429, "<!DOCTYPE html>\n<html>Rate limited</html>"))   # type: ignore[assignment]
        ctx = self.ctx(self.NOW)
        c.collect(ctx)
        self.assertEqual(ctx.notes, ["ForexFactory 주간 일정 조회 실패(보조 출처, 저장분 사용): HTTP 429"])
        self.assertEqual(self.store.kv_get("macro_ff")["next_try"], to_iso(self.NOW + timedelta(hours=6)))
        # 보조 출처가 막혀도 Nasdaq 일정만으로 채워진다
        self.assertEqual([u["source"] for u in self.store.kv_get("macro_upcoming")], ["nasdaq"] * 4)
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW + timedelta(hours=5)))
        self.assertEqual(self.ff_calls, 0)
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW + timedelta(hours=6)))
        self.assertEqual(self.ff_calls, 1)
        self.assertEqual(len(self.store.kv_get("macro_upcoming")), 5)

    def test_ff_fallback_can_be_disabled(self) -> None:
        self.set("collectors.macro_calendar.ff_fallback", False)
        self.collector({}, ff=self.FF).collect(self.ctx(self.NOW))
        self.assertEqual(self.ff_calls, 0)
        self.assertEqual(self.store.kv_get("macro_upcoming"), [])

    def test_digest_renders_the_kv(self) -> None:
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW))
        with freeze_time(self.NOW):
            html_out = digest.upcoming_html(self.cfg, self.store)
        self.assertIn("다가오는 주요 지표", html_out)
        self.assertIn("미 신규 실업수당 청구", html_out)
        self.assertIn("예상 188K · 이전 189K", html_out)
        self.assertNotIn("미 비농업 고용", html_out)          # 다이제스트는 자기 창(40시간) 안만 보여 준다
        with freeze_time(self.NOW + timedelta(hours=24)):
            self.assertIn("미 비농업 고용", digest.upcoming_html(self.cfg, self.store))

    def test_far_sweep_runs_once_a_day(self) -> None:
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW))
        self.assertEqual(self.calls, ["2026-12-03", "2026-12-03", "2026-12-02", "2026-12-04", "2026-12-05",
                                      "2026-12-06", "2026-12-07", "2026-12-08"])       # 오늘(빈 응답 재시도), 어제, +1, +2, +3..+5
        state = self.store.kv_get("macro_cal_state")
        self.assertEqual((state["far_date"], state["lookahead_date"], state["lookahead_sent"]), ("2026-12-02",) * 3)
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW + timedelta(minutes=10)))
        self.assertEqual(self.calls, ["2026-12-03", "2026-12-03"])                     # 좁은 조회: 오늘만
        self.collector(self.TABLE, ff=self.FF).collect(self.ctx(self.NOW + timedelta(hours=3)))
        self.assertEqual(self.calls, ["2026-12-03", "2026-12-03", "2026-12-02", "2026-12-04", "2026-12-05"])   # 3시간마다 +2일까지


# ---------------------------------------------------------------------------
# 관세청: 목록·상세 파싱
# ---------------------------------------------------------------------------
class KcsParsingTest(unittest.TestCase):
    def test_list_page(self) -> None:
        entries = M.parse_kcs_list(tx("macro_kcs_list_co50_2026-12-02.html"))
        self.assertEqual(len(entries), 50)
        self.assertEqual(entries[0]["date"], "2026-12-01")
        self.assertEqual(entries[-1]["date"], "2026-10-22")
        flash = [(e["id"], e["date"], M.classify_kcs_title(e["title"])["kind"]) for e in entries if M.classify_kcs_title(e["title"])]
        self.assertEqual(flash, [("10185204", "2026-12-01", "month"), ("10184283", "2026-11-23", "d20"),
                                 ("10182926", "2026-11-11", "d10"), ("10181824", "2026-11-02", "month")])
        d20 = [e for e in entries if e["id"] == "10184283"][0]
        self.assertEqual(d20, {"id": "10184283", "hash": "5b141dccc13a13335fe32982d23af29d",
                               "title": "2026년 11월 1일 ~ 11월 20일 수출입 현황 [잠정치]", "date": "2026-11-23"})
        # 5일 전에 받은 10건짜리 목록과 해시가 같다(상세 URL 을 저장해 두고 다시 쓸 수 있는 근거)
        old = {e["id"]: e["hash"] for n in (1, 2, 3) for e in M.parse_kcs_list(tx("macro_kcs_list_p%d.html" % n))}
        self.assertEqual(len(old), 30)
        new = {e["id"]: e["hash"] for e in entries}
        self.assertTrue(all(new[i] == h for i, h in old.items() if i in new))
        self.assertEqual(M.parse_kcs_list("<html><body>점검 중</body></html>"), [])

    def test_title_classification(self) -> None:
        c = M.classify_kcs_title
        self.assertEqual(c("2026년 11월 1일 ~ 11월 20일 수출입 현황 [잠정치]"), {"kind": "d20", "year": 2026, "month": 11, "label": "11월 1~20일"})
        self.assertEqual(c("2026년 11월 1일 ~ 11월 10일 수출입 현황 [잠정치]")["kind"], "d10")
        self.assertEqual(c("2027년 1월 1일~10일 수출입현황(잠정치)"), {"kind": "d10", "year": 2027, "month": 1, "label": "1월 1~10일"})
        self.assertEqual(c("2026년 11월 수출입 현황 [잠정치]"), {"kind": "month", "year": 2026, "month": 11, "label": "11월"})
        for t in ("2026년 10월 월간 수출입 현황 [확정치]", "2026년 10월 수출입 운송비용 현황", "2026년 3분기 기업특성별 무역통계(잠정) 결과",
                  "수출 1조 달러의 빛나는 조연, K-소비재", "숫자로 풀어 보는 수출 1조 달러"):
            self.assertIsNone(c(t), t)

    def test_detail_numbers(self) -> None:
        d20 = M.parse_kcs_detail(tx("macro_kcs_detail_10184283.html"))
        self.assertEqual(d20, {"exports": 774.0, "exports_yoy": 101.5, "imports": 503.0, "imports_yoy": 39.4, "balance": 271.0,
                               "daily_avg": 48.4, "daily_avg_prev_year": 24.8, "daily_avg_yoy": 95.2, "workdays": 16.0,
                               "workdays_prev_year": 15.5, "semi": 385.0, "semi_yoy": None})
        d10 = M.parse_kcs_detail(tx("macro_kcs_detail_10182926.html"))
        self.assertEqual((d10["exports"], d10["exports_yoy"], d10["imports"], d10["balance"], d10["daily_avg_yoy"], d10["workdays"], d10["semi"]),
                         (335.0, 111.9, 247.0, 88.0, 97.7, 7.5, 166.0))
        oct20 = M.parse_kcs_detail(tx("macro_kcs_detail_10180465.html"))
        self.assertEqual((oct20["exports"], oct20["exports_yoy"], oct20["daily_avg"], oct20["daily_avg_yoy"], oct20["semi"]),
                         (616.0, 105.4, 47.4, 65.9, 275.0))
        month = M.parse_kcs_detail(tx("macro_kcs_detail_10181824.html"))
        self.assertEqual((month["exports"], month["exports_yoy"], month["imports_yoy"], month["balance"], month["daily_avg_yoy"], month["semi"]),
                         (1153.0, 93.7, 36.0, 425.0, 76.1, None))

    def test_detail_variants_in_text(self) -> None:
        t = ("상세보기 동기간 수출은 512 억 달러 로 전년동기대비 3.2% 감소 , 수입은 530 억 달러 로 1.5% 증가 했으며 , "
             "무역수지는 18 억 달러 적자 를 기록 ... 반도체 (120억 달러, △3.1%) ... 첨부파일")
        d = M.parse_kcs_detail(t)
        self.assertEqual((d["exports"], d["exports_yoy"], d["imports"], d["imports_yoy"], d["balance"], d["semi"], d["semi_yoy"]),
                         (512.0, -3.2, 530.0, 1.5, -18.0, 120.0, -3.1))
        empty = M.parse_kcs_detail("<html><script>alert('유효하지 않은 요청입니다.')</script></html>")
        self.assertTrue(all(v is None for v in empty.values()))

    def test_compare_with_previous_print(self) -> None:
        cur = {"label": "11월 1~20일", "daily_avg_yoy": 95.2, "exports_yoy": 101.5, "semi_yoy": None}
        prev = {"label": "11월 1~10일", "daily_avg_yoy": 97.7, "exports_yoy": 111.9, "semi_yoy": None}
        pol, txt, basis = M.compare_prints(cur, prev)
        self.assertEqual((pol, basis), (0.0, "daily_avg_yoy"))
        self.assertEqual(txt, "직전 발표(11월 1~10일) 대비 일평균 수출 증가율 +97.7% → +95.2% (-2.5%p, 비슷한 수준).")
        self.assertEqual(M.compare_prints(dict(cur, daily_avg_yoy=80.0), prev)[0], -1.0)
        self.assertIn("둔화", M.compare_prints(dict(cur, daily_avg_yoy=80.0), prev)[1])
        self.assertEqual(M.compare_prints(dict(cur, daily_avg_yoy=103.0), prev)[0], 1.0)
        # 반도체 증가율이 양쪽에 있으면 그것이 기준
        pol, txt, basis = M.compare_prints(dict(cur, semi_yoy=20.0), dict(prev, semi_yoy=41.0))
        self.assertEqual((pol, basis), (-1.0, "semi_yoy"))
        # 일평균이 없으면 총수출 증가율
        self.assertEqual(M.compare_prints({"exports_yoy": 10.0}, {"exports_yoy": 1.0})[2], "exports_yoy")
        self.assertEqual(M.compare_prints(cur, None)[::2], (0.0, None))
        self.assertEqual(M.compare_prints({"exports_yoy": None}, {"label": "x"})[2], None)

    def test_previous_print_selection(self) -> None:
        hist = [
            {"id": "1", "date": "2026-10-21", "label": "10월 1~20일", "exports": 616.0},
            {"id": "2", "date": "2026-11-11", "label": "11월 1~10일", "exports": 335.0},
            {"id": "3", "date": "2026-11-23", "label": "11월 1~20일", "exports": None},       # 숫자를 못 읽은 발표는 기준이 못 된다
            {"id": "4", "date": "2026-12-11", "label": "12월 1~10일", "exports": 300.0},
        ]
        self.assertEqual(M.previous_print(hist, hist[3])["id"], "2")
        self.assertEqual(M.previous_print(hist, hist[1])["id"], "1")
        self.assertIsNone(M.previous_print(hist, hist[0]))
        same_day = hist + [{"id": "5", "date": "2026-12-11", "label": "x", "exports": 1.0}]
        self.assertEqual(M.previous_print(same_day, same_day[4])["id"], "4")               # 같은 날짜면 id 순


# ---------------------------------------------------------------------------
# 관세청 수집기
# ---------------------------------------------------------------------------
class KrExportsCase(NoNetworkCase):
    LIST50 = tx("macro_kcs_list_co50_2026-12-02.html")
    NOW = utc(2026, 11, 24, 0, 30)               # 11/24 09:30 KST: 11/23 게시된 1~20일 발표가 '새 발표'

    def collector(self, lists: Optional[Dict[int, Any]] = None, details: Optional[Dict[str, Any]] = None,
                  replay_days: int = 0) -> M.KrExportsCollector:
        """lists: 쪽 → HTML/예외/호출 가능 객체. details: id → HTML/예외/호출 가능 객체(없으면 fixture 파일)."""
        c = M.KrExportsCollector(replay_days)
        self.calls: List[Tuple[str, Any]] = []
        lists = {1: self.LIST50} if lists is None else lists
        details = details or {}

        def resolve(v: Any) -> Any:
            if callable(v):
                v = v()
            if isinstance(v, Exception):
                raise v
            return v

        def fetch_list(page: int = 1) -> str:
            self.calls.append(("list", page))
            return resolve(lists.get(page, ""))

        def fetch_detail(ntt_id: str, ntt_hash: str) -> str:
            self.calls.append(("detail", ntt_id))
            self.assertRegex(ntt_hash, r"^[0-9a-f]{32}$")
            if ntt_id in details:
                return resolve(details[ntt_id])
            return tx("macro_kcs_detail_%s.html" % ntt_id)

        c.fetch_list = fetch_list            # type: ignore[assignment]
        c.fetch_detail = fetch_detail        # type: ignore[assignment]
        return c

    def state(self) -> Dict[str, Any]:
        return self.store.kv_get("kr_exports_state", {})

    def hist(self) -> List[Tuple[str, Optional[float]]]:
        return [(h["id"], h.get("exports")) for h in self.store.kv_get("kr_exports_hist", [])]


class KrExportsCollectorTest(KrExportsCase):
    def test_new_print_with_comparison_in_one_list_page(self) -> None:
        ctx = self.ctx(self.NOW)
        c = self.collector()
        items = c.collect(ctx)
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283"), ("detail", "10182926")])     # 목록 1쪽 + 새 발표 + 직전 발표
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.uid, "kcs:10184283")
        self.assertEqual(it.title, "11월 1~20일 수출 774억 달러(+101.5%), 일평균 +95.2%, 반도체 385억 달러")
        self.assertEqual((it.source, it.kind, it.tier, it.publisher, it.event_hint, it.lang),
                         ("kr_customs", KIND_MACRO, TIER_OFFICIAL, "관세청", "industry_data", "ko"))
        self.assertEqual(it.published_at, utc(2026, 11, 23, 0, 0))            # 게시일 09:00 KST
        self.assertEqual(it.url, M.KCS_DETAIL % ("10184283", "5b141dccc13a13335fe32982d23af29d"))
        self.assertEqual(it.assets_hint, ["semis", "memory", "005930", "000660", "usdkrw"])
        self.assertEqual((it.polarity_hint, it.magnitude_hint), (0.0, 0.45))
        self.assertIn("수출 774억 달러(+101.5%), 수입 503억 달러(+39.4%), 무역수지 271억 달러 흑자", it.summary)
        self.assertIn("조업일수 16일(전년 15.5일) 기준 일평균 수출 48.4억 달러(+95.2%)", it.summary)
        self.assertIn("반도체 수출 385억 달러(전체 수출의 49.7%)", it.summary)
        self.assertIn("직전 발표(11월 1~10일) 대비 일평균 수출 증가율 +97.7% → +95.2% (-2.5%p, 비슷한 수준).", it.summary)
        x = it.extra
        self.assertEqual((x["basis"], x["prev_period"], x["prev_ntt_id"], x["prev_daily_avg_yoy"], x["semi_share_pct"], x["kind"]),
                         ("daily_avg_yoy", "11월 1~10일", "10182926", 97.7, 49.7, "d20"))
        self.assertEqual(self.hist(), [("10182926", 335.0), ("10184283", 774.0)])
        st = self.state()
        self.assertEqual((st["queue"], st["retry_soon"], st["fail_streak"], st["last_list"]), ([], False, 0, to_iso(self.NOW)))
        self.assertEqual(c.interval(ctx), 60)
        self.assertEqual(ctx.notes, [])

    def test_second_run_refetches_nothing_but_the_list(self) -> None:
        self.collector().collect(self.ctx(self.NOW))
        items = self.collector().collect(self.ctx(self.NOW + timedelta(hours=1)))
        self.assertEqual(self.calls, [("list", 1)])
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])           # 같은 uid: 저장소가 중복으로 거른다
        self.assertIsNotNone(self.store.add_item(items[0]))
        self.assertIsNone(self.store.add_item(self.collector().collect(self.ctx(self.NOW + timedelta(hours=2)))[0]))
        # 게시 4일이 지나면 더 내지 않는다
        self.assertEqual(self.collector().collect(self.ctx(utc(2026, 11, 28, 0, 30))), [])
        self.assertEqual(self.calls, [("list", 1)])

    def test_monthly_print_is_skipped_by_default(self) -> None:
        now = utc(2026, 12, 2, 6, 40)                # 12/1 게시된 '11월 수출입 현황 [잠정치]'만 새 글
        items = self.collector().collect(self.ctx(now))
        self.assertEqual(items, [])
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283"), ("detail", "10182926")])     # 비교용 과거 발표만 채운다
        self.assertEqual(self.hist(), [("10182926", 335.0), ("10184283", 774.0)])
        self.assertEqual(self.collector().collect(self.ctx(now + timedelta(hours=1))), [])
        self.assertEqual(self.calls, [("list", 1)])

    def test_monthly_print_when_enabled(self) -> None:
        self.set("collectors.kr_exports.include_monthly", True)
        month_html = tx("macro_kcs_detail_10181824.html")       # 10월 월간 fixture 를 11월 월간 자리에 쓴다(형식 확인용)
        items = self.collector(details={"10185204": month_html}).collect(self.ctx(utc(2026, 12, 2, 6, 40)))
        self.assertEqual(self.calls[:2], [("list", 1), ("detail", "10185204")])
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0].title.startswith("11월 수출 1,153억 달러(+93.7%), 일평균 +76.1%"))
        self.assertEqual(items[0].extra["prev_period"], "11월 1~20일")

    def test_request_urls(self) -> None:
        c = M.KrExportsCollector()
        seen: List[Tuple[str, Dict[str, Any]]] = []

        def fake_get_text(url: str, **kw: Any) -> str:
            seen.append((url, kw))
            return ""

        with mock.patch.object(net, "get_text", fake_get_text):
            c.fetch_list()
            c.fetch_list(2)
            c.fetch_detail("10184283", "5b141dccc13a13335fe32982d23af29d")
            c.list_count = 10
            c.fetch_list()
        self.assertEqual([u for u, _ in seen], [
            "https://www.customs.go.kr/kcs/na/ntt/selectNttList.do?mi=2891&bbsId=1362&listCo=50",
            "https://www.customs.go.kr/kcs/na/ntt/selectNttList.do?mi=2891&bbsId=1362&listCo=50&currPage=2",
            "https://www.customs.go.kr/kcs/na/ntt/selectNttInfo.do?mi=2891&bbsId=1362&nttSn=10184283&nttSnUrl=5b141dccc13a13335fe32982d23af29d",
            "https://www.customs.go.kr/kcs/na/ntt/selectNttList.do?mi=2891&bbsId=1362",
        ])
        self.assertTrue(all(kw == {"timeout": 12.0, "retries": 0} for _, kw in seen))      # 재시도·헤더 덧붙임 없음

    def test_registered_with_no_arg_constructor(self) -> None:
        names = {cls().name: cls for cls in ALL_COLLECTORS if cls.__module__ == M.__name__}
        self.assertEqual(sorted(names), ["kr_exports", "macro_calendar"])
        self.assertEqual((names["kr_exports"]().interval(self.ctx(self.NOW)), names["macro_calendar"]().interval(self.ctx(self.NOW))), (60, 10))


class KrExportsBudgetTest(KrExportsCase):
    """평소 실행의 시간 예산: 목록 1쪽, 전체 한도 안에서 끝내고, 못 읽은 것은 다음 실행으로 넘긴다."""

    def setUp(self) -> None:
        super().setUp()
        # 실제 한도(15초·4초·2초·1초)를 그대로 쓰면 테스트가 느리다 → 같은 로직을 0.x 초 단위로 줄여서 돌린다.
        for name, v in (("_KCS_MIN_LIST_LEFT", 0.1), ("_KCS_MIN_DETAIL_LEFT", 0.05), ("_KCS_MIN_CALL_LEFT", 0.03), ("_KCS_FAST_FAIL", 0.2)):
            p = mock.patch.object(M, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.set("collectors.kr_exports.time_budget_sec", 0.5)

    def test_defaults(self) -> None:
        self.cfg.settings["collectors"]["kr_exports"].pop("time_budget_sec")
        c = M.KrExportsCollector()
        seen: List[float] = []
        real_bounded = M.call_bounded

        def spy(fn: Callable[[], Any], seconds: float, what: str = "") -> Any:
            seen.append(seconds)
            return real_bounded(fn, seconds, what)

        c.fetch_list = lambda page=1: self.LIST50                              # type: ignore[assignment]
        c.fetch_detail = lambda i, h: tx("macro_kcs_detail_%s.html" % i)       # type: ignore[assignment]
        with mock.patch.object(M, "call_bounded", spy):
            c.collect(self.ctx(self.NOW))
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(0 < s <= 15.0 for s in seen), seen)                # 기본 전체 한도 15초
        self.assertTrue(seen[0] > 14.0 and seen[0] >= seen[1] >= seen[2])      # 남은 예산이 줄어들며 넘어간다
        self.assertLessEqual(c.request_timeout, 12.0)

    def test_call_bounded(self) -> None:
        self.assertEqual(M.call_bounded(lambda: 7, 1.0), 7)
        with self.assertRaises(ValueError):
            M.call_bounded(lambda: (_ for _ in ()).throw(ValueError("x")), 1.0)
        t = time.monotonic()
        with self.assertRaises(net.FetchError) as cm:
            M.call_bounded(lambda: time.sleep(2.0), 0.1, "느린 요청")
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertIn("시간 예산", str(cm.exception))

    def test_slow_detail_is_cut_off_and_resumed_without_the_list(self) -> None:
        ctx = self.ctx(self.NOW)
        c = self.collector(details={"10184283": lambda: time.sleep(3.0) or ""})
        t = time.monotonic()
        items = c.collect(ctx)
        elapsed = time.monotonic() - t
        self.assertLess(elapsed, 1.5)                                    # 한도 0.5초(+여유) 안에 돌아온다: 3초를 기다리지 않는다
        self.assertEqual(items, [])
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283")])     # 예산이 끊기면 다음 상세도 시작하지 않는다
        st = self.state()
        self.assertEqual([(q["id"], q["tries"], q["fresh"]) for q in st["queue"]], [("10184283", 1, True), ("10182926", 0, False)])
        self.assertEqual((st["retry_soon"], st["fail_streak"]), (True, 1))
        self.assertEqual(c.interval(ctx), 10)                            # 10분 뒤 실행에서 이어서
        self.assertEqual(sum("시간 예산" in n for n in ctx.notes), 1)
        self.assertEqual(self.hist(), [])

        # 다음 실행(10분 뒤): 목록은 건너뛰고 저장해 둔 id·해시로 상세부터 읽는다
        ctx = self.ctx(self.NOW + timedelta(minutes=10))
        c = self.collector()
        items = c.collect(ctx)
        self.assertEqual(self.calls, [("detail", "10184283"), ("detail", "10182926")])
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertIn("직전 발표(11월 1~10일) 대비", items[0].summary)
        st = self.state()
        self.assertEqual((st["queue"], st["retry_soon"], st["fail_streak"]), ([], False, 0))
        self.assertEqual(c.interval(ctx), 60)
        self.assertEqual(ctx.notes, [])

    def test_slow_list_raises_within_budget_and_retries_soon(self) -> None:
        ctx = self.ctx(self.NOW)
        c = self.collector(lists={1: lambda: time.sleep(3.0) or ""})
        t = time.monotonic()
        with self.assertRaises(net.FetchError):
            c.collect(ctx)
        self.assertLess(time.monotonic() - t, 1.5)
        self.assertEqual(self.calls, [("list", 1)])
        self.assertEqual((self.state()["retry_soon"], self.state()["fail_streak"]), (True, 1))
        self.assertEqual(c.interval(ctx), 10)

    def test_item_waits_briefly_for_its_comparison_base(self) -> None:
        """새 발표는 읽었지만 직전 발표를 아직 못 읽었다 → 비교 없는 항목을 먼저 내지 않고 잠깐 기다린다."""
        boom = net.FetchError("u", None, "URLError(SSLEOFError(8, 'EOF occurred in violation of protocol'))")
        ctx = self.ctx(self.NOW)
        c = self.collector(details={"10182926": boom})
        self.assertEqual(c.collect(ctx), [])
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283"), ("detail", "10182926"), ("detail", "10182926")])   # 바로 끊긴 연결은 한 번 더
        self.assertEqual(self.hist(), [("10184283", 774.0)])
        self.assertEqual([q["id"] for q in self.state()["queue"]], ["10182926"])
        self.assertEqual(sum("상세 조회 실패" in n for n in ctx.notes), 1)
        # 10분 뒤 직전 발표를 읽으면 비교 문장과 함께 나온다
        items = self.collector().collect(self.ctx(self.NOW + timedelta(minutes=10)))
        self.assertEqual(self.calls, [("detail", "10182926")])
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertEqual(items[0].extra["prev_ntt_id"], "10182926")

    def test_item_is_released_without_comparison_after_the_hold(self) -> None:
        boom = net.FetchError("u", 500, "server error")
        self.assertEqual(self.collector(details={"10182926": boom}).collect(self.ctx(self.NOW)), [])
        self.assertEqual(self.calls.count(("detail", "10182926")), 1)          # HTTP 오류는 같은 실행에서 다시 두드리지 않는다
        items = self.collector(details={"10182926": boom}).collect(self.ctx(self.NOW + timedelta(hours=2, minutes=1)))
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertIn("직전 발표 기록이 없어", items[0].summary)
        self.assertEqual(items[0].polarity_hint, 0.0)
        self.assertNotIn("prev_period", items[0].extra)

    def test_tls_flake_on_list_is_retried_once_inside_the_budget(self) -> None:
        boom = net.FetchError("u", None, "URLError(SSLEOFError(8, 'EOF occurred in violation of protocol'))")
        answers = [boom, self.LIST50]
        c = self.collector(lists={1: lambda: answers.pop(0)})
        items = c.collect(self.ctx(self.NOW))
        self.assertEqual(self.calls[:2], [("list", 1), ("list", 1)])
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertEqual(self.state()["retry_soon"], False)

    def test_list_failure_raises_after_saving_retry_state(self) -> None:
        boom = net.FetchError("u", None, "URLError(SSLEOFError(8, 'EOF'))")
        ctx = self.ctx(self.NOW)
        c = self.collector(lists={1: boom})
        with self.assertRaises(net.FetchError):
            c.collect(ctx)
        self.assertEqual(self.calls, [("list", 1), ("list", 1)])
        self.assertEqual(c.interval(ctx), 10)
        # 계속 실패하면 10분 간격 재시도는 4번까지만, 그 뒤로는 원래 주기(60분)
        for _ in range(4):
            with self.assertRaises(net.FetchError):
                self.collector(lists={1: boom}).collect(ctx)
        self.assertEqual((self.state()["fail_streak"], self.state()["retry_soon"]), (5, False))
        self.assertEqual(c.interval(ctx), 60)
        # 회복되면 초기화
        self.assertEqual(len(self.collector().collect(ctx)), 1)
        self.assertEqual((self.state()["fail_streak"], self.state()["retry_soon"]), (0, False))

    def test_http_error_on_list_is_not_retried(self) -> None:
        with self.assertRaises(net.FetchError):
            self.collector(lists={1: net.FetchError("u", 503, "busy")}).collect(self.ctx(self.NOW))
        self.assertEqual(self.calls, [("list", 1)])

    def test_normal_run_reads_exactly_one_list_page(self) -> None:
        pages = {1: tx("macro_kcs_list_p1.html"), 2: tx("macro_kcs_list_p2.html"), 3: tx("macro_kcs_list_p3.html")}
        items = self.collector(lists=pages).collect(self.ctx(utc(2026, 11, 27, 12, 0)))
        self.assertEqual([c for c in self.calls if c[0] == "list"], [("list", 1)])
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283")])
        # 10건짜리 목록에는 직전 발표가 없다 → 2·3쪽을 뒤지지 않고 비교 없이 낸다(실제 조회는 50건짜리 1쪽)
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertIn("직전 발표 기록이 없어", items[0].summary)

    def test_replay_may_read_more_pages(self) -> None:
        pages = {1: tx("macro_kcs_list_p1.html"), 2: tx("macro_kcs_list_p2.html"), 3: tx("macro_kcs_list_p3.html")}
        ctx = self.ctx(utc(2026, 11, 27, 12, 0))
        items = self.collector(lists=pages, replay_days=20).collect(ctx)
        self.assertEqual(self.calls, [("list", 1), ("list", 2), ("list", 3), ("detail", "10184283"), ("detail", "10182926")])
        self.assertEqual([it.uid for it in items], ["kcs:10184283", "kcs:10182926"])
        self.assertIn("직전 발표(11월 1~10일) 대비", items[0].summary)
        self.assertIn("직전 발표 기록이 없어", items[1].summary)
        self.assertEqual(ctx.notes, [])

    def test_unparsed_print_gets_a_separate_uid_and_is_reparsed_later(self) -> None:
        ctx = self.ctx(self.NOW)
        items = self.collector(details={"10184283": "<table><caption>상세보기</caption><td>형식이 바뀐 본문</td></table>"}).collect(ctx)
        self.assertEqual([it.uid for it in items], ["kcs:10184283:unparsed"])
        self.assertIn("수치 자동 추출 실패", items[0].title)
        self.assertIs(items[0].extra["parse_failed"], True)
        self.assertEqual(sum("수출액을 읽지 못함" in n for n in ctx.notes), 1)
        self.assertEqual(self.state()["retry_soon"], False)
        # 한 시간 뒤: 형식이 바뀐 본문을 매번 다시 받지 않는다
        self.collector().collect(self.ctx(self.NOW + timedelta(hours=1)))
        self.assertEqual(self.calls, [("list", 1)])
        # 6시간 뒤 다시 읽어 성공하면 정식 uid 로 나온다(저장소 중복 제거에 막히지 않는다)
        items = self.collector().collect(self.ctx(self.NOW + timedelta(hours=6, minutes=1)))
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283")])
        self.assertEqual([it.uid for it in items], ["kcs:10184283"])
        self.assertEqual(items[0].extra["prev_ntt_id"], "10182926")

    def test_repeated_detail_failures_give_up_for_a_while(self) -> None:
        self.set("collectors.kr_exports.detail_max_tries", 2)
        boom = net.FetchError("u", 404, "gone")
        details = {"10184283": boom, "10182926": boom}
        self.collector(details=details).collect(self.ctx(self.NOW))
        self.assertEqual([q["tries"] for q in self.state()["queue"]], [1, 1])
        self.collector(details=details).collect(self.ctx(self.NOW + timedelta(minutes=10)))
        st = self.state()
        self.assertEqual(st["queue"], [])
        self.assertEqual(sorted(st["gave_up"]), ["10182926", "10184283"])
        self.collector(details=details).collect(self.ctx(self.NOW + timedelta(hours=1, minutes=10)))
        self.assertEqual(self.calls, [("list", 1)])                           # 포기한 동안은 상세를 두드리지 않는다
        self.collector().collect(self.ctx(self.NOW + timedelta(hours=6, minutes=20)))
        self.assertEqual(self.calls, [("list", 1), ("detail", "10184283"), ("detail", "10182926")])

    def test_empty_list_page_warns(self) -> None:
        ctx = self.ctx(self.NOW)
        self.assertEqual(self.collector(lists={1: "<html>점검 중</html>"}).collect(ctx), [])
        self.assertEqual(sum("게시물을 찾지 못함" in n for n in ctx.notes), 1)


if __name__ == "__main__":
    unittest.main()
