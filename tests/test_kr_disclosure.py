"""kr_disclosure 수집기 테스트 — 전부 오프라인(가짜 net.fetch).

픽스처(tests/fixtures/kr_*)
- 실제 응답에서 잘라 낸 것(행·표 HTML 은 원문 그대로):
    kr_dart_mainO_2026MMDD_pN.html      DART '5%ㆍ임원보고' 탭(mainO.do)
    kr_kind_details_<종목>.html          KIND 종목별 상세검색(details.do, POST)
    kr_kind_view_* / kr_kind_contents_*  KIND 공시뷰어 2단계(docNo, setPath)
    kr_kind_body_*.htm                   KIND 공시 본문(소유상황보고서 2건, 거래계획보고서 1건).
                                         생년월일·주소·연락처 칸은 값만 가렸다.
- 실제 형식을 따라 만든 것(파일 이름에 constructed, 또는 이 파일의 own_xml()):
    OpenDART document.xml 원문(XML, ACODE/AUNIT 속성) — 이 기기에 인증키가 없어 실제 ZIP 은 받아 보지 못했다.
    DART 원문 뷰어 main.do 목차 JS — robots.txt 가 막은 경로라 받지 않았다.
    OpenDART 오류 응답(status 010), majorstock.json.

실행: cd market-radar && /usr/bin/python3 -B -m unittest tests.test_kr_disclosure -v
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import unittest
import urllib.parse
import zipfile
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from tests.helpers import UTC, RadarTestCase

from radar import net
from radar.collectors import kr_disclosure as K
from radar.collectors.base import RunContext
from radar.models import KIND_FILING, KIND_INSIDER, TIER_OFFICIAL

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
DOT = "\u318d"      # 공시 제목의 가운뎃점 'ㆍ'


def fx(name: str) -> str:
    with open(os.path.join(FIX, name), "r", encoding="utf-8", newline="") as f:
        return f.read()


def kst(y: int, mo: int, d: int, h: int, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=K.KST).astimezone(UTC)


# ───────────────────────────── 만든 문서(실제 형식을 따름) ─────────────────────────────

_DART_ROW = """						<tr>
							<td>
								%(time)s
							</td>
							<td class="tL">
							    <span class="innerWrap">
							    	<span class="tagCom_kospi" title="유가증권시장" style="cursor:default">유</span>
									<a href="javascript:openCorpInfoNew('%(corp)s', 'winCorpInfo', '/dsae001/selectPopup.ax');" title="%(name)s 기업개황 새창" >
										%(name)s
									</a>
								</span>
							</td>
							<td class="tL">
								<a href="/dsaf001/main.do?rcpNo=%(rcp)s"  onclick="openReportViewer('%(rcp)s'); return false;" id="r_%(rcp)s"
									title="%(title)s 공시뷰어 새창" >%(title)s

								</a>
							</td>
							<td class="tL ellipsis" title="%(filer)s">%(filer)s</td>
							<td>%(day)s</td>
							<td></td>
						</tr>
"""


def dart_page(rows: List[Dict[str, str]], page: int = 1, pages: int = 1) -> str:
    """실제 mainO.do 행 마크업을 그대로 본뜬 목록 쪽."""
    body = "".join(_DART_ROW % r for r in rows)
    return ('<table class="tbList"><tbody>\n%s</tbody></table>\n<div class="pageInfo">[%d/%d] [총 %d건]</div>'
            % (body, page, pages, len(rows)))


def drow(hm: str, corp: str, name: str, rcp: str, title: str, filer: str, day: str) -> Dict[str, str]:
    return {"time": hm, "corp": corp, "name": name, "rcp": rcp, "title": title, "filer": filer, "day": day.replace("-", ".")}


OWN_TITLE = "임원%s주요주주특정증권등소유상황보고서" % DOT
PLAN_TITLE = "임원%s주요주주특정증권등거래계획보고서" % DOT


def own_xml(name: str = "윤풍영", kind: str = "개인(국내)", reg: str = "비등기임원", role: str = "사장", major: str = "-",
            rows: Optional[List[Tuple[str, ...]]] = None, encoding: str = "utf-8") -> str:
    """OpenDART document.xml 안의 소유상황보고서 원문을 본뜬 XML.

    검증된 것은 세부변동내역 칸의 ACODE/AUNIT 이름(RPT_RSN, MDF_DM, STR_KND, BFR_STK_CNT, MDF_STK_CNT, AFR_STK_CNT,
    ACI_AMT2, RMK, TRD_PLN_RD)과 IFR_NM/IFR_ID2/IFR_TP 뿐이다. 직위·등기여부·주요주주 칸의 코드는 확인하지 못했으므로
    여기서는 일부러 알 수 없는 코드(X_*)를 붙여, 파서가 '왼쪽 칸의 이름표'로 읽어 내는지를 본다.
    rows: (보고사유, 변동일, 종류, 변동전, 증감, 변동후, 단가, 비고, 거래계획 보고일자)
    """
    if rows is None:
        rows = [("장내매수(+)", "2026년 11월 23일", "보통주", "-", "1,500", "1,500", "1,077,263", "-", "-")]
    trs = []
    for r in rows:
        trs.append(
            '<TR><TU AUNIT="RPT_RSN" AUNITVALUE="01">%s</TU><TU AUNIT="MDF_DM" AUNITVALUE="x">%s</TU>'
            '<TU AUNIT="STR_KND" AUNITVALUE="01">%s</TU><TE ACODE="BFR_STK_CNT">%s</TE><TE ACODE="MDF_STK_CNT">%s</TE>'
            '<TE ACODE="AFR_STK_CNT">%s</TE><TE ACODE="ACI_AMT2">%s</TE><TE ACODE="RMK">%s</TE>'
            '<TU AUNIT="TRD_PLN_RD" AUNITVALUE="">%s</TU></TR>' % r)
    return """<?xml version="1.0" encoding="%s"?>
<DOCUMENT xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="dart4.xsd">
<DOCUMENT-NAME ACODE="00634">임원ㆍ주요주주특정증권등소유상황보고서</DOCUMENT-NAME>
<BODY>
<TABLE><TBODY>
<TR><TD>보고의무발생일&nbsp;:</TD><TD>2026년 11월 23일</TD></TR>
</TBODY></TABLE>
<SECTION-1><TITLE>2. 보고자에 관한 사항</TITLE>
<TABLE><TBODY>
<TR><TD>보고구분</TD><TD>신규</TD><TD>보고자 구분</TD><TU AUNIT="IFR_TP" AUNITVALUE="1">%s</TU></TR>
<TR><TD>성명(명칭)</TD><TD>한 글</TD><TE ACODE="IFR_NM">%s</TE><TD>한자(영문)</TD><TE ACODE="X_NM2">-</TE></TR>
<TR><TD>생년월일 또는&cr;사업자등록번호 등</TD><TE ACODE="IFR_ID2">000000</TE></TR>
<TR><TD>발행회사와의 관계</TD><TD>임원(등기여부)</TD><TU AUNIT="X_REG">%s</TU><TD>직위명</TD><TE ACODE="X_ROLE">%s</TE></TR>
<TR><TD>주요주주</TD><TU AUNIT="X_MAJOR">%s</TU></TR>
</TBODY></TABLE>
</SECTION-1>
<SECTION-1><TITLE>3. 특정증권등의 소유상황</TITLE>
<TABLE ACLASS="EXTRACTION"><THEAD>
<TR><TH>보고사유</TH><TH>변동일*</TH><TH>특정증권등의&cr;종류</TH><TH>소 유 주 식 수 (주)</TH><TH>취득/처분&cr;단가(원)**</TH><TH>비 고</TH><TH>거래계획&cr;보고일자</TH></TR>
<TR><TH>변동전</TH><TH>증감</TH><TH>변동후</TH></TR>
</THEAD><TBODY>
%s
<TR><TD>합 계</TD><TE ACODE="BFR_STK_SUM">-</TE><TE ACODE="MDF_STK_SUM">-</TE><TE ACODE="AFR_STK_SUM">-</TE><TE ACODE="ACI_AMT_SUM">-</TE><TD>-</TD><TD></TD></TR>
</TBODY></TABLE>
</SECTION-1>
</BODY>
</DOCUMENT>
""" % (encoding, kind, name, reg, role, major, "\n".join(trs))


def zip_of(rcp: str, xml_text: str, encoding: str = "utf-8") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(rcp + ".xml", xml_text.encode(encoding))
    return buf.getvalue()


def _table_of(body: str, must: str) -> str:
    for m in re.finditer(r"<table\b.*?</table\s*>", body, re.S | re.I):
        if must in re.sub(r"\s+|&nbsp;", "", m.group(0)):
            return m.group(0)
    raise AssertionError("table with %r not found" % must)


# ───────────────────────────── 가짜 네트워크 ─────────────────────────────

class FakeNet(object):
    """radar.net.fetch 대역. URL 로 픽스처를 골라 주고, 모든 호출을 기록한다."""

    EMPTY_DART = dart_page([])

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, Dict[str, str]]] = []
        self.dart_pages: Dict[Tuple[str, int], str] = {}
        self.kind_lists: Dict[str, str] = {
            "005930": fx("kr_kind_details_005930.html"),
            "000660": fx("kr_kind_details_000660.html"),
            "042700": fx("kr_kind_details_042700.html"),
        }
        self.corp = {"042700": "00161383 ", "005930": "00126380 ", "000660": "00164779 "}
        # KIND 공시뷰어: 접수번호 → (뷰어 쪽, searchContents 쪽, 본문)
        self.kind_docs: Dict[str, Tuple[str, str, str]] = {}
        for acptno, tag in (("20261123000347", "own_buy_000660"), ("20261127001133", "own_new_005930"),
                            ("20261104000043", "plan_042700")):
            self.kind_docs[acptno] = (fx("kr_kind_view_%s.html" % tag), fx("kr_kind_contents_%s.html" % tag),
                                      fx("kr_kind_body_%s.htm" % tag))
        self.kind_generic_body: Optional[str] = None   # 등록되지 않은 접수번호에 줄 본문(이름만 제출인으로 바꿔 준다)
        self.opendart_docs: Dict[str, bytes] = {}
        self.opendart_major: Optional[str] = None
        self.viewer_main: Dict[str, str] = {}
        self.viewer_sections: Dict[str, str] = {}
        self.errors: List[Tuple[str, Optional[int], int]] = []   # (URL 일부, 상태코드, 남은 횟수)
        self.raw: Dict[str, bytes] = {}                           # URL 일부 → 그대로 돌려줄 본문

    # ---- 기록 조회 ----
    def urls(self, part: str = "") -> List[str]:
        return [u for _m, u, _f in self.calls if part in u]

    def fail(self, part: str, status: Optional[int], times: int = 10 ** 6) -> None:
        self.errors.append((part, status, times))

    # ---- net.fetch 자리 ----
    def __call__(self, url: str, *, headers: Any = None, data: Any = None, method: Any = None, timeout: float = 20.0,
                 retries: int = 2, ok_statuses: tuple = (200,)) -> net.Response:
        fields = dict(urllib.parse.parse_qsl(data.decode("utf-8"))) if data else {}
        self.calls.append((method or "GET", url, fields))
        hdrs = headers or {}
        ua = [v for k, v in hdrs.items() if k.lower() == "user-agent"]
        assert not ua, "수집기가 User-Agent 를 바꿔 보내면 안 된다: %r" % ua
        for i, (part, status, left) in enumerate(self.errors):
            if part in url and left > 0:
                self.errors[i] = (part, status, left - 1)
                raise net.FetchError(url, status, "fake")
        for part, body in self.raw.items():
            if part in url:
                return net.Response(url, 200, {"content-type": "text/html; charset=UTF-8"}, body)
        return net.Response(url, 200, {"content-type": "text/html; charset=UTF-8"}, self._route(url, fields, hdrs))

    def _route(self, url: str, fields: Dict[str, str], hdrs: Dict[str, str]) -> bytes:
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        host, path = u.netloc, u.path
        if host == "dart.fss.or.kr" and path == "/dsac001/mainO.do":
            day = q["selectDate"].replace(".", "-")
            assert q.get("maxResults") == "100"
            return self.dart_pages.get((day, int(q["currentPage"])), self.EMPTY_DART).encode("utf-8")
        if host == "dart.fss.or.kr" and path == "/corp/searchExistAll.ax":
            return self.corp.get(q["textCrpNm"], "").encode("utf-8")
        if host == "dart.fss.or.kr" and path == "/dsaf001/main.do":
            if q["rcpNo"] not in self.viewer_main:
                raise AssertionError("robots.txt 가 막은 DART 뷰어 경로를 불렀다: " + url)
            return self.viewer_main[q["rcpNo"]].encode("utf-8")
        if host == "dart.fss.or.kr" and path == "/report/viewer.do":
            if q.get("eleId") not in self.viewer_sections:
                raise AssertionError("robots.txt 가 막은 DART 뷰어 경로를 불렀다: " + url)
            assert hdrs.get("Referer", "").startswith("https://dart.fss.or.kr/dsaf001/main.do?rcpNo=")
            return ("\ufeff" + self.viewer_sections[q["eleId"]]).encode("utf-8")
        if host == "kind.krx.co.kr" and path == "/disclosure/details.do":
            assert fields.get("method") == "searchDetailsSub" and fields.get("orderMode") == "1" and fields.get("orderStat") == "D"
            assert hdrs.get("Referer") == K.KIND_LIST_REFERER
            code = fields["repIsuSrtCd"]
            assert re.fullmatch(r"A\d{6}", code), code
            return self._kind_range(self.kind_lists.get(code[1:], ""), fields["fromDate"], fields["toDate"]).encode("utf-8")
        if host == "kind.krx.co.kr" and path == "/common/disclsviewer.do" and q.get("method") == "search":
            return self._kind_doc(q["acptno"])[0].encode("utf-8")
        if host == "kind.krx.co.kr" and path == "/common/disclsviewer.do" and q.get("method") == "searchContents":
            for acptno in list(self.kind_docs) + list(self._generic_acptnos()):
                view, contents, _body = self._kind_doc(acptno)
                if K.parse_kind_docno(view) == q["docNo"]:
                    return contents.encode("utf-8")
            raise AssertionError("unknown docNo " + url)
        if host == "kind.krx.co.kr" and path.startswith("/external/"):
            for acptno in list(self.kind_docs) + list(self._generic_acptnos()):
                _view, contents, body = self._kind_doc(acptno)
                if K.parse_kind_setpath(contents) == url:
                    return body.encode("utf-8")
            raise AssertionError("unknown KIND body " + url)
        if host == "opendart.fss.or.kr" and path == "/api/document.xml":
            assert q.get("crtfc_key"), "인증키 없이 OpenDART 를 불렀다"
            return self.opendart_docs.get(q["rcept_no"], fx("kr_opendart_error_010.xml").replace("010", "013").encode("utf-8"))
        if host == "opendart.fss.or.kr" and path == "/api/majorstock.json":
            return (self.opendart_major or '{"status":"013","message":"조회된 데이타가 없습니다."}').encode("utf-8")
        raise AssertionError("예상하지 못한 요청: " + url)

    @staticmethod
    def _kind_range(page: str, frm: str, to: str) -> str:
        """실제 서버처럼 기간 밖의 행을 뺀다(픽스처는 한 달치)."""
        def keep(m: Any) -> str:
            d = re.search(r"(\d{4}-\d\d-\d\d) \d\d:\d\d", m.group(0))
            return m.group(0) if (d is None or frm <= d.group(1) <= to) else ""
        return re.sub(r"<tr\b[^>]*>.*?</tr>", keep, page, flags=re.S | re.I)

    def _generic_acptnos(self) -> Dict[str, str]:
        """본문 픽스처가 따로 없는 KIND 접수번호 → 제출인."""
        if self.kind_generic_body is None:
            return {}
        out = {}
        for page in self.kind_lists.values():
            for r in K.parse_kind_list(page)[0]:
                if r["acptno"] not in self.kind_docs:
                    out[r["acptno"]] = r["filer"]
        return out

    def _kind_doc(self, acptno: str) -> Tuple[str, str, str]:
        if acptno in self.kind_docs:
            return self.kind_docs[acptno]
        filer = self._generic_acptnos().get(acptno)
        if filer is None:
            raise AssertionError("unknown acptno " + acptno)
        doc_no = "9" + acptno[1:]
        view = "<select id='mainDoc'><option value=''>선택</option><option value='%s|Y' selected='selected'>본문</option></select>" % doc_no
        contents = "<script>parent.setPath('https://kind.krx.co.kr/external/x/%s/1_toc.htm','https://kind.krx.co.kr/external/x/%s/1.htm','/external/x','08','20');</script>" % (doc_no, doc_no)
        return view, contents, (self.kind_generic_body or "").replace("조용선", filer)


class KrCase(RadarTestCase):
    """가짜 네트워크 + 고정 시각으로 수집기를 돌리는 기반."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeNet()
        p = mock.patch.object(K.net, "fetch", self.fake)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(K.time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        logging.disable(logging.CRITICAL)            # ctx.warn 이 남기는 로그로 출력이 어지럽지 않게
        self.addCleanup(logging.disable, logging.NOTSET)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DART_API_KEY", None)
        self.key: Optional[str] = None
        self.col = K.KrDisclosureCollector()

    def ctx(self, now: datetime) -> RunContext:
        return RunContext(cfg=self.cfg, store=self.store, now=now,
                          secrets=lambda name: self.key if name == "dart_api_key" else None)

    def run_at(self, now: datetime, **kw: Any) -> Tuple[List[Any], RunContext]:
        ctx = self.ctx(now)
        items = self.col.collect(ctx, **kw)
        self.store.commit()
        return items, ctx

    def check_contract(self, items: List[Any]) -> None:
        """파이프라인이 기대하는 Item 규약."""
        uids = set()
        for it in items:
            self.assertIn(it.event_hint, self.cfg.event_types, it.title)
            self.assertIn(it.kind, (KIND_FILING, KIND_INSIDER))
            self.assertIn(it.source, ("kind", "dart"))
            self.assertEqual(it.publisher, "KIND" if it.source == "kind" else "DART")
            self.assertEqual(it.tier, TIER_OFFICIAL)
            self.assertEqual(it.lang, "ko")
            self.assertIsNotNone(it.published_at.tzinfo)
            self.assertEqual(it.published_at.utcoffset(), timedelta(0))
            self.assertTrue(it.uid)
            self.assertNotIn((it.source, it.uid), uids, "uid 중복: %s" % it.title)
            uids.add((it.source, it.uid))
            self.assertEqual(len(it.assets_hint), 1)
            self.assertRegex(it.assets_hint[0], r"^\d{6}$")
            self.assertTrue(it.url.startswith("https://kind.krx.co.kr/common/disclsviewer.do?method=search&acptno=")
                            or it.url.startswith("https://dart.fss.or.kr/dsaf001/main.do?rcpNo="))
            if it.polarity_hint is not None:
                self.assertTrue(-1.0 <= it.polarity_hint <= 1.0)
            if it.magnitude_hint is not None:
                self.assertTrue(0.0 < it.magnitude_hint <= 1.0)
            json.dumps(it.extra, ensure_ascii=False)      # 저장소가 JSON 으로 넣는다

    def by_uid(self, items: List[Any], uid: str) -> Any:
        hit = [it for it in items if it.uid == uid]
        self.assertEqual(len(hit), 1, "uid %s: %d건" % (uid, len(hit)))
        return hit[0]


# ───────────────────────────── 파서 ─────────────────────────────

class ParserTests(unittest.TestCase):
    def test_dart_list_real_page(self) -> None:
        rows, cur, pages = K.parse_dart_list(fx("kr_dart_mainO_20261127_p1.html"))
        self.assertEqual((cur, pages), (1, 2))
        self.assertEqual(len(rows), 14)
        first = rows[0]
        self.assertEqual(first, {"rcp_no": "20261127002011", "title": OWN_TITLE, "corp_code": "01085026",
                                 "corp_name": "유진테크놀로지", "time": "17:53", "date": "2026-11-27", "filer": "이미연"})
        samsung = [r for r in rows if r["corp_code"] == "00126380"]
        self.assertEqual([r["rcp_no"] for r in samsung],
                         ["20261127002010", "20261127001958", "20261127001928", "20261127001860", "20261127001789"])
        self.assertEqual([r["time"] for r in samsung], ["17:50", "17:24", "17:13", "16:51", "16:36"])
        fams = set(K.classify_title(r["title"])["family"] for r in rows)
        self.assertEqual(fams, {"own", "plan", "major"})
        for r in rows:
            self.assertRegex(r["rcp_no"], r"^\d{14}$")
            self.assertRegex(r["corp_code"], r"^\d{8}$")
            self.assertRegex(r["time"], r"^\d\d:\d\d$")
            self.assertTrue(r["filer"])

    def test_dart_list_page2_and_correction(self) -> None:
        rows, cur, pages = K.parse_dart_list(fx("kr_dart_mainO_20261127_p2.html"))
        self.assertEqual((cur, pages), (2, 2))
        corr = [r for r in rows if r["rcp_no"] == "20261127001233"][0]
        self.assertEqual(corr["title"], "[기재정정] " + OWN_TITLE)
        c = K.classify_title(corr["title"])
        self.assertTrue(c["correction"])
        self.assertEqual(c["family"], "own")

    def test_dart_list_empty_and_garbage(self) -> None:
        self.assertEqual(K.parse_dart_list(fx("kr_dart_mainO_empty_20261128.html")), ([], 1, 1))     # 공시 없는 날(실제 응답)
        self.assertEqual(K.parse_dart_list(dart_page([])), ([], 1, 1))
        self.assertEqual(K.parse_dart_list("<html>점검 중</html>"), ([], 1, 1))

    def test_kind_list_real_page(self) -> None:
        rows, total = K.parse_kind_list(fx("kr_kind_details_000660.html"))
        self.assertEqual((len(rows), total), (22, 22))
        self.assertEqual(rows[0], {"acptno": "20261127001094", "dt": "2026-11-27 17:38", "company": "SK하이닉스",
                                   "title": "풍문 또는 보도에 대한 해명(미확정)", "filer": "에스케이하이닉스", "code5": "00066"})
        titles = [r["title"] for r in rows]
        self.assertIn("자기주식 취득 결정", titles)
        self.assertIn("연결재무제표기준영업(잠정)실적(공정공시)", titles)
        self.assertIn("[정정] 타법인주식및출자증권취득결정", titles)
        self.assertIn(OWN_TITLE, titles)
        self.assertEqual(rows, sorted(rows, key=lambda r: r["dt"], reverse=True))      # 최신순(orderMode=1, orderStat=D)

    def test_title_table_examples(self) -> None:
        d = DOT
        cases = [
            ("자기주식 취득 결정", "buyback", 1.0),
            ("자기주식취득 신탁계약 체결 결정", "buyback", 1.0),
            ("주식 소각 결정", "buyback", 1.0),
            ("현금%s현물 배당 결정" % d, "buyback", 1.0),
            ("자기주식 처분 결정", "buyback", -0.5),
            ("유상증자결정", "issuance", -1.0),
            ("전환사채권발행결정", "issuance", -0.7),
            ("신주인수권부사채권발행결정", "issuance", -0.7),
            ("연결재무제표기준영업(잠정)실적(공정공시)", "earnings", None),
            ("영업(잠정)실적(공정공시)", "earnings", None),
            ("단일판매%s공급계약체결" % d, "supply_contract", 0.6),
            ("단일판매%s공급계약해지" % d, "supply_contract", -0.6),
            ("풍문 또는 보도에 대한 해명(미확정)", "disclosure", None),
            ("조회공시 요구(현저한 시황변동)", "disclosure", None),
            ("타법인주식및출자증권취득결정", "mna", None),
            ("회사합병결정", "mna", None),
            ("회사분할결정", "mna", None),
            ("대표이사변경", "mgmt_change", None),
            ("대표이사(대표집행임원)변경(안내공시)", "mgmt_change", None),
        ]
        for title, ev, pol in cases:
            c = K.classify_title(title)
            self.assertEqual((c["event"], c["polarity"]), (ev, pol), title)
            self.assertFalse(c["skip"] or c["family"] or c["correction"] or c["routine"], title)
        for title in ("풍문 또는 보도에 대한 해명(미확정)", "자기주식 취득 결정", "유상증자결정"):
            self.assertIsNone(K.classify_title(title)["magnitude"], title)       # 이벤트 유형의 기본 강도를 쓴다

    def test_title_family_routine_noise(self) -> None:
        for title, fam in ((OWN_TITLE, "own"), (PLAN_TITLE, "plan"), ("주식등의대량보유상황보고서(일반)", "major"),
                           ("주식등의대량보유상황보고서(약식)", "major")):
            self.assertEqual(K.classify_title(title)["family"], fam)
        # 가운뎃점 표기가 달라도(ㆍ U+318D / ᆞ U+119E / · U+00B7 / 없음) 같은 공시로 본다
        for dot in ("\u318d", "\u119e", "\u00b7", ""):
            self.assertEqual(K.classify_title("임원%s주요주주특정증권등소유상황보고서" % dot)["family"], "own")
            self.assertEqual(K.classify_title("단일판매%s공급계약체결" % dot)["event"], "supply_contract")
        for title in ("기업설명회(IR) 개최(안내공시)", "기업집단현황공시[분기별공시(대표회사용)]", "최대주주등소유주식변동신고서",
                      "분기보고서(일반법인) (2026.09)", "특수관계인에대한증여", "자기주식취득결과보고서"):
            c = K.classify_title(title)
            self.assertEqual((c["event"], c["magnitude"], c["routine"]), ("disclosure", 0.1, True), title)
        for title in ("주식선물%s주식옵션 2단계 가격제한폭 확대요건 도달(하락)" % DOT, "중간(분기)배당락 기준가격 안내"):
            self.assertTrue(K.classify_title(title)["skip"], title)

    def test_corrections_never_strong(self) -> None:
        for title in ("[정정] 타법인주식및출자증권취득결정", "[기재정정] 유상증자결정", "[정정] 자기주식 취득 결정",
                      "[첨부정정] 단일판매%s공급계약체결" % DOT, "[기재정정] " + OWN_TITLE):
            c = K.classify_title(title)
            self.assertTrue(c["correction"], title)
            self.assertEqual(c["magnitude"], 0.1, title)
            self.assertFalse(c["base"].startswith("["), title)

    def test_every_rule_event_exists_in_events_json(self) -> None:
        with open(os.path.join(os.path.dirname(FIX), "..", "config", "events.json"), "r", encoding="utf-8") as f:
            keys = set(json.load(f)["event_types"].keys())
        used = set(ev for _p, ev, _pol, _mag in K.TITLE_RULES)
        used |= {"disclosure", "insider_buy", "insider_sell", "insider_plan", "ownership_change"}
        self.assertFalse(used - keys, used - keys)
        for _p, _ev, pol, mag in K.TITLE_RULES:
            self.assertTrue(pol is None or -1.0 <= pol <= 1.0)
            self.assertTrue(mag is None or 0.0 < mag <= 1.0)

    def test_numbers_dates(self) -> None:
        self.assertEqual(K.signed_int("1,500"), 1500)
        self.assertEqual(K.signed_int("△1,500"), -1500)
        self.assertEqual(K.signed_int("−20"), -20)
        self.assertEqual(K.signed_int("+3"), 3)
        self.assertIsNone(K.signed_int("-"))
        self.assertIsNone(K.signed_int("1,5 00주"))
        self.assertEqual(K.iso_date("2026년 11월 23일"), "2026-11-23")
        self.assertEqual(K.iso_date("2026.11.23"), "2026-11-23")
        self.assertEqual(K.iso_date("20261123"), "2026-11-23")
        self.assertEqual(K.iso_date("-"), "")
        self.assertEqual(K.iso_date("2026년 13월 40일"), "")
        self.assertEqual(K.kst_to_utc("2026-11-27", "17:38"), datetime(2026, 11, 27, 8, 38, tzinfo=UTC))
        self.assertEqual(K.kst_to_utc("2026.11.27", "07:49"), datetime(2026, 11, 26, 22, 49, tzinfo=UTC))
        self.assertIsNone(K.kst_to_utc("없음", "07:49"))

    def test_price_cell(self) -> None:
        self.assertEqual(K.parse_price("1,077,263", 1500), 1077263.0)
        self.assertEqual(K.parse_price("53,000원", 10), 53000.0)
        self.assertIsNone(K.parse_price("-", 10))
        self.assertIsNone(K.parse_price("( )", 10))
        self.assertIsNone(K.parse_price("0", 10))
        # '총액(단가)' 쌍: 총액 = 수량 × 단가일 때만
        self.assertEqual(K.parse_price("5,000,000(50,000)", 100), 50000.0)
        self.assertIsNone(K.parse_price("5,000,000(51,000)", 100))
        # 체결 내역: 수량 합이 증감과 같을 때만 가중평균
        self.assertAlmostEqual(K.parse_price("100주: 50,000원, 300주: 52,000원", 400), 51500.0)
        self.assertIsNone(K.parse_price("100주: 50,000원, 300주: 52,000원", 500))
        self.assertIsNone(K.parse_price("1,07 7,263", 1500))

    def test_money_format(self) -> None:
        self.assertEqual(K.fmt_krw(1615894500), "16.2억원")
        self.assertEqual(K.fmt_krw(10000800000), "100.0억원")
        self.assertEqual(K.fmt_krw(2.5e12), "2.50조원")
        self.assertEqual(K.fmt_krw(35000000), "3,500만원")
        self.assertEqual(K.fmt_usd(1154210), "$1.2M")
        self.assertEqual(K.fmt_usd(84000), "$84K")

    def test_person_and_role(self) -> None:
        self.assertEqual(K.person_name("곽 동 신", "곽동신"), "곽동신")
        self.assertEqual(K.person_name("", "국민연금공단"), "국민연금공단")
        self.assertEqual(K.person_name("BlackRock Fund Advisors", ""), "BlackRock Fund Advisors")
        self.assertEqual(K.clean_role("한미반도체 회장", ("한미반도체", "Hanmi Semiconductor")), "회장")
        self.assertEqual(K.clean_role("-"), "")
        self.assertEqual(K.clean_role("사장", ("SK하이닉스",)), "사장")
        self.assertEqual(K.clean_role("한미반도체", ("한미반도체",)), "한미반도체")

    def test_ownership_real_kind_body_buy(self) -> None:
        d = K.parse_ownership_doc(fx("kr_kind_body_own_buy_000660.htm"))
        self.assertIsNotNone(d)
        ident = d["identity"]
        self.assertEqual((ident["name"], ident["kind"], ident["reg"], ident["role"], ident["major"], ident["stock_code"]),
                         ("윤풍영", "개인(국내)", "비등기임원", "사장", "-", "000660"))
        self.assertEqual(len(d["rows"]), 1)                    # '합 계' 행은 빠진다
        trades, others = K.normalize_rows(d["rows"], "2026-11-23")
        self.assertEqual(others, [])
        t = trades[0]
        self.assertEqual((t["side"], t["shares"], t["price"], t["date"], t["after"], t["before"], t["planned"]),
                         ("buy", 1500, 1077263.0, "2026-11-23", 1500, None, False))

    def test_ownership_real_kind_body_new_report(self) -> None:
        d = K.parse_ownership_doc(fx("kr_kind_body_own_new_005930.htm"))
        trades, others = K.normalize_rows(d["rows"], "2026-11-27")
        self.assertEqual(trades, [])
        self.assertEqual(len(others), 1)
        self.assertEqual((others[0]["reason"], others[0]["delta"], others[0]["date"], others[0]["why"]),
                         ("신규보고(+)", 487, "2026-11-24", "reason"))
        self.assertEqual(d["identity"]["role"], "상무")

    def test_ownership_xml_matches_html(self) -> None:
        """같은 내용의 XML(ACODE/AUNIT)과 HTML 본문이 같은 결과를 내야 한다."""
        x = K.parse_ownership_doc(own_xml())
        h = K.parse_ownership_doc(fx("kr_kind_body_own_buy_000660.htm"))
        self.assertEqual(K.normalize_rows(x["rows"], "2026-11-23"), K.normalize_rows(h["rows"], "2026-11-23"))
        for k in ("name", "kind", "reg", "role", "major"):
            self.assertEqual(x["identity"][k], h["identity"][k], k)

    def test_ownership_not_found(self) -> None:
        self.assertIsNone(K.parse_ownership_doc("<html><table><tr><td>다른 서식</td></tr></table></html>"))
        self.assertIsNone(K.parse_ownership_doc(""))
        self.assertIsNone(K.parse_plan_doc(fx("kr_kind_body_own_buy_000660.htm")))

    def test_normalize_rules(self) -> None:
        rows = [
            ("장내매수(+)", "2026.11.20", "보통주", "1,000", "500", "1,500", "100주: 50,000원, 400주: 51,000원", "-", "-"),   # 0 정상+체결내역
            ("장내매도(-)", "20261119", "보통주", "1,500", "-300", "1,200", "52,000", "-", "-"),                            # 1 정상 매도
            ("장내매도(-)", "2026년 11월 18일", "보통주", "1,200", "△200", "1,000", "52,500", "-", "2026년 10월 01일"),      # 2 사전계획
            ("장내매수(+)", "2026년 11월 17일", "우선주", "0", "100", "100", "40,000", "-", "-"),                          # 3 보통주 아님
            ("장내매수(+)", "2026년 11월 17일", "보통주", "0", "100", "100", "40,000", "특정금전신탁", "-"),                # 4 신탁
            ("장내매수(+)", "2026년 11월 17일", "보통주", "0", "-100", "100", "40,000", "-", "-"),                         # 5 부호 모순
            ("장내매수(-)", "2026년 11월 17일", "보통주", "0", "100", "100", "40,000", "-", "-"),                          # 6 사유 부호 모순
            ("장내매수(+)", "2026년 11월 17일", "보통주", "50", "100", "999", "40,000", "-", "-"),                         # 7 전후 불일치
            ("장내매수(+)", "2026년 12월 30일", "보통주", "0", "100", "100", "40,000", "-", "-"),                          # 8 미래 일자
            ("신규선임(+)", "2026년 11월 17일", "보통주", "0", "100", "100", "-", "-", "-"),                               # 9 장내 아님
            ("증여(-)", "2026년 11월 17일", "보통주", "100", "-100", "0", "-", "-", "-"),                                  # 10
            ("주식매수선택권 행사(+)", "2026년 11월 17일", "보통주", "0", "100", "100", "30,000", "-", "-"),               # 11
            ("장내매수(+) 및 증여", "2026년 11월 17일", "보통주", "0", "100", "100", "30,000", "-", "-"),                  # 12 완전 일치 아님
            ("장내매수(+)", "2026년 11월 16일", "보통주", "0", "100", "100", "40,000", "-", "2026년 11월 23일"),            # 13 계획일이 변동일 뒤(오기입)
        ]
        d = K.parse_ownership_doc(own_xml(rows=rows))
        self.assertEqual(len(d["rows"]), len(rows))
        trades, others = K.normalize_rows(d["rows"], "2026-11-23")
        self.assertEqual([(t["side"], t["shares"], t["date"], t["planned"]) for t in trades], [
            ("buy", 500, "2026-11-20", False), ("sell", 300, "2026-11-19", False), ("sell", 200, "2026-11-18", True),
            ("buy", 100, "2026-11-16", False)])
        self.assertAlmostEqual(trades[0]["price"], (100 * 50000 + 400 * 51000) / 500.0)
        self.assertTrue(trades[3]["plan_suspect"])
        self.assertEqual([o["why"] for o in others],
                         ["class", "indirect", "quantity", "sign", "holdings", "date", "reason", "reason", "reason", "reason"])

    def test_plan_real_kind_body(self) -> None:
        d = K.parse_plan_doc(fx("kr_kind_body_plan_042700.htm"))
        self.assertIsNotNone(d)
        self.assertEqual(d["purpose"], "최대주주(곽동신 회장)의 책임경영과 기업가치에 대한 자신감")
        self.assertEqual(d["ratio"], 0.12)
        self.assertEqual(d["rows"], [{"start": "2026-12-04", "end": "2026-12-04", "days": "1", "method": "장내매수(+)",
                                      "cls": "보통주", "shares": 55560, "price": 180000.0, "amount": 10000800000, "side": "buy"}])
        self.assertEqual((d["identity"]["reg"], d["identity"]["major"]), ("등기임원", "사실상지배주주"))
        # 직전 6개월 거래 내역 표(거래일·거래방법 …)를 계획 행으로 잘못 읽지 않는다
        self.assertEqual(len(d["rows"]), 1)

    def test_opendart_zip(self) -> None:
        text, status, msg = K.extract_opendart_zip(zip_of("20261123000192", own_xml()), "20261123000192")
        self.assertEqual(status, "000")
        self.assertEqual(K.parse_ownership_doc(text)["identity"]["name"], "윤풍영")
        # 오류는 HTTP 200 + XML 로 온다: 'PK' 가 아니면 풀지 않는다
        text, status, msg = K.extract_opendart_zip(fx("kr_opendart_error_010.xml").encode("utf-8"))
        self.assertEqual((text, status, msg), (None, "010", "등록되지 않은 인증키입니다."))
        text, status, msg = K.extract_opendart_zip(b"PK\x03\x04 broken")
        self.assertIsNone(text)
        # 오래된 문서는 EUC-KR
        euc = zip_of("20170523000256", own_xml(encoding="euc-kr"), "cp949")
        text, status, _ = K.extract_opendart_zip(euc, "20170523000256")
        self.assertEqual(status, "000")
        self.assertEqual(K.parse_ownership_doc(text)["identity"]["name"], "윤풍영")

    def test_viewer_tree(self) -> None:
        parts = K.parse_viewer_tree(fx("kr_dart_viewer_main_constructed.html"), "20261123000192")
        self.assertEqual(set(parts), {"임원ㆍ주요주주특정증권등소유상황보고서", "1.발행회사에관한사항", "2.보고자에관한사항",
                                      "3.특정증권등의소유상황"})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(parts["3.특정증권등의소유상황"]).query))
        self.assertEqual(q, {"rcpNo": "20261123000192", "dcmNo": "11223344", "eleId": "4", "offset": "10383",
                             "length": "9120", "dtd": "dart4.xsd"})
        single = K.parse_viewer_tree(fx("kr_dart_viewer_single_constructed.html"), "20261104000002")
        self.assertEqual(list(single), ["(single)"])
        self.assertIn("dcmNo=55667788", single["(single)"])
        self.assertEqual(K.parse_viewer_tree("<html></html>", "20261104000002"), {})

    def test_kind_viewer_chain_pages(self) -> None:
        self.assertEqual(K.parse_kind_docno(fx("kr_kind_view_own_buy_000660.html")), "20261123000974")
        self.assertEqual(K.parse_kind_setpath(fx("kr_kind_contents_own_buy_000660.html")),
                         "https://kind.krx.co.kr/external/2026/11/23/000347/20261123000974/00634.htm")
        self.assertEqual(K.parse_kind_docno("<html></html>"), "")
        self.assertEqual(K.parse_kind_setpath("<script>parent.setPath('a','https://evil.example.com/x.htm')</script>"), "")

    def test_majorstock(self) -> None:
        j = json.loads(fx("kr_opendart_majorstock_constructed.json"))
        d = K.pick_majorstock(j, "20261123000999")
        self.assertEqual((d["stkrt"], d["stkrt_irds"], d["stkqy_irds"]), (5.45, 1.03, 7280000.0))
        self.assertIsNone(K.pick_majorstock(j, "20990101000001"))
        self.assertIsNone(K.pick_majorstock({"status": "013"}, "20261123000999"))

    def test_check_days(self) -> None:
        f = K.KrDisclosureCollector._check_days
        fri = date(2026, 11, 27)
        self.assertEqual(f("2026-11-27", fri, 2), ["2026-11-27"])                       # 같은 날 두 번째 실행
        self.assertEqual(f(None, fri, 2), ["2026-11-26", "2026-11-27"])                 # 첫 실행: 직전 영업일 하루만
        self.assertEqual(f("2026-11-26", fri, 2), ["2026-11-26", "2026-11-27"])         # 그날의 첫 실행
        self.assertEqual(f("2026-11-20", fri, 2), ["2026-11-25", "2026-11-26", "2026-11-27"])   # 긴 공백: lookback 까지만
        mon = date(2026, 11, 30)
        self.assertEqual(f("2026-11-27", mon, 2), ["2026-11-27", "2026-11-30"])         # 주말을 건너뛴다


# ───────────────────────────── 수집기: 실행 조건 ─────────────────────────────

class WindowTests(KrCase):
    def test_quiet_outside_window(self) -> None:
        for now in (kst(2026, 11, 28, 11), kst(2026, 11, 29, 11),        # 토·일
                    kst(2026, 11, 27, 6, 59), kst(2026, 11, 27, 21, 0), kst(2026, 11, 27, 23, 30)):
            items, ctx = self.run_at(now)
            self.assertEqual(items, [])
            self.assertEqual(ctx.notes, [])
        self.assertEqual(self.fake.calls, [])
        self.assertIsNone(self.store.kv_get(K.STATE_KEY))

    def test_window_edges_run(self) -> None:
        self.run_at(kst(2026, 11, 27, 7, 0))
        self.assertTrue(self.fake.calls)
        n = len(self.fake.calls)
        self.run_at(kst(2026, 11, 27, 20, 59))
        self.assertGreater(len(self.fake.calls), n)

    def test_always_setting(self) -> None:
        self.set("collectors.kr_disclosure.always", True)
        self.run_at(kst(2026, 11, 28, 11))
        days = set(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["selectDate"][0] for u in self.fake.urls("mainO.do"))
        self.assertEqual(days, {"2026.11.27", "2026.11.28"})             # KST 오늘 + 직전 영업일

    def test_today_hook_overrides_weekend(self) -> None:
        self.fake.dart_pages[("2026-11-27", 1)] = fx("kr_dart_mainO_20261127_p1.html")
        self.fake.dart_pages[("2026-11-27", 2)] = fx("kr_dart_mainO_20261127_p2.html")
        self.set("collectors.kr_disclosure.kind_detail", False)
        items, _ = self.run_at(kst(2026, 11, 28, 5, 15), today="2026-11-27")
        self.assertTrue(items)
        fields = [f for m, u, f in self.fake.calls if "details.do" in u]
        self.assertEqual(set(f["toDate"] for f in fields), {"2026-11-27"})
        self.assertEqual(set(f["fromDate"] for f in fields), {"2026-11-26"})

    def test_kst_date_not_local_or_utc(self) -> None:
        # 2026-11-26 23:30 UTC = 11-27 08:30 KST: '오늘'은 27일이어야 한다
        self.run_at(datetime(2026, 11, 26, 23, 30, tzinfo=UTC))
        days = sorted(set(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["selectDate"][0] for u in self.fake.urls("mainO.do")))
        self.assertEqual(days, ["2026.11.26", "2026.11.27"])

    def test_only_kr_assets_and_one_post_per_asset(self) -> None:
        self.run_at(kst(2026, 11, 27, 18, 30))
        posts = [f["repIsuSrtCd"] for m, u, f in self.fake.calls if "details.do" in u]
        self.assertEqual(sorted(posts), ["A000660", "A005930", "A042700"])
        self.assertTrue(all(m == "POST" for m, u, f in self.fake.calls if "details.do" in u))
        hosts = set(urllib.parse.urlsplit(u).netloc for _m, u, _f in self.fake.calls)
        self.assertEqual(hosts, {"kind.krx.co.kr", "dart.fss.or.kr"})

    def test_corp_map_seed_lookup_and_cache(self) -> None:
        self.run_at(kst(2026, 11, 27, 18, 30))
        self.assertEqual(self.fake.urls("searchExistAll.ax"), ["https://dart.fss.or.kr/corp/searchExistAll.ax?textCrpNm=042700"])
        self.assertEqual(self.store.kv_get("dart_corp_map"), {"005930": "00126380", "000660": "00164779", "042700": "00161383"})
        self.run_at(kst(2026, 11, 27, 18, 40))
        self.assertEqual(len(self.fake.urls("searchExistAll.ax")), 1)     # 캐시

    def test_corp_lookup_garbage_is_not_cached(self) -> None:
        self.fake.corp["042700"] = "<html>error</html>"
        _, ctx = self.run_at(kst(2026, 11, 27, 18, 30))
        self.assertNotIn("042700", self.store.kv_get("dart_corp_map"))
        self.assertTrue(any("042700" in n for n in ctx.notes))


# ───────────────────────────── 수집기: 삼성전자 2026-11-27 (실제 목록) ─────────────────────────────

class SamsungDayTests(KrCase):
    NOW = kst(2026, 11, 27, 18, 30)

    def setUp(self) -> None:
        super().setUp()
        self.fake.dart_pages[("2026-11-27", 1)] = fx("kr_dart_mainO_20261127_p1.html")
        self.fake.dart_pages[("2026-11-27", 2)] = fx("kr_dart_mainO_20261127_p2.html")

    def test_no_key_no_kind_detail(self) -> None:
        """인증키도 없고 KIND 본문 읽기도 끈 경우: 상세 없는 항목 + 실행당 경고 1회."""
        self.set("collectors.kr_disclosure.kind_detail", False)
        items, ctx = self.run_at(self.NOW)
        self.check_contract(items)
        kind = [it for it in items if it.source == "kind"]
        dart = [it for it in items if it.source == "dart"]
        self.assertEqual((len(kind), len(dart)), (9, 14))
        self.assertTrue(all(it.kind == KIND_FILING for it in kind))
        self.assertTrue(all(it.kind == KIND_INSIDER for it in dart))

        # KIND: 지분공시 3종은 내보내지 않는다(DART 가 맡음) → 교차 중복 없음
        self.assertFalse([it for it in kind if "소유상황보고서" in it.title or "거래계획보고서" in it.title])
        rumor = self.by_uid(kind, "20261127001094")
        self.assertEqual(rumor.title, "SK하이닉스 풍문 또는 보도에 대한 해명(미확정)")
        self.assertEqual(rumor.url, "https://kind.krx.co.kr/common/disclsviewer.do?method=search&acptno=20261127001094")
        self.assertEqual(rumor.published_at, datetime(2026, 11, 27, 8, 38, tzinfo=UTC))
        self.assertEqual((rumor.event_hint, rumor.polarity_hint, rumor.magnitude_hint, rumor.assets_hint),
                         ("disclosure", None, None, ["000660"]))
        self.assertIn("미확정", rumor.summary)
        gift = self.by_uid(kind, "20261127000232")
        self.assertEqual((gift.event_hint, gift.magnitude_hint), ("disclosure", 0.1))
        corr = self.by_uid(kind, "20261127000940")
        self.assertEqual(corr.title, "삼성전자 [정정] 특수관계인과의보험거래")
        self.assertEqual(corr.magnitude_hint, 0.1)
        self.assertIn("정정", corr.summary)
        # 기계적 안내(배당락 기준가격)는 건너뛴다
        self.assertFalse([it for it in kind if "기준가격" in it.title or "가격제한폭" in it.title])

        # DART: 상세 없는 소유상황보고 13건 + 정정 1건
        plain = [it for it in dart if not it.extra["correction"]]
        self.assertEqual(len(plain), 13)
        one = self.by_uid(dart, "20261127002010")
        self.assertEqual(one.title, "삼성전자 임원%s주요주주 소유상황보고 (조용선)" % DOT)
        self.assertEqual((one.event_hint, one.magnitude_hint, one.assets_hint), ("disclosure", 0.15, ["005930"]))
        self.assertIn("OpenDART 인증키(무료)", one.summary)
        self.assertEqual(one.url, "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261127002010")
        self.assertEqual(one.published_at, datetime(2026, 11, 27, 8, 50, tzinfo=UTC))
        self.assertFalse(one.extra["detail"])
        fixed = self.by_uid(dart, "20261127001233")
        self.assertTrue(fixed.title.startswith("삼성전자 [기재정정] "))
        self.assertLessEqual(fixed.magnitude_hint, 0.1)
        self.assertEqual(fixed.event_hint, "disclosure")

        # 경고는 실행당 한 번, 내부자 거래 기록은 없다
        self.assertEqual(len([n for n in ctx.notes if "OpenDART" in n]), 1)
        self.assertEqual(self.store.insider_history("005930", "2000-01-01"), [])
        # 원문 요청은 전혀 없다(robots 금지 경로 포함)
        self.assertEqual(self.fake.urls("disclsviewer.do"), [])
        self.assertEqual(self.fake.urls("/dsaf001/") + self.fake.urls("/report/viewer.do") + self.fake.urls("opendart"), [])

    def test_idempotent_and_pages_until_seen(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        items1, _ = self.run_at(self.NOW)
        self.assertEqual(len(self.fake.urls("mainO.do?selectDate=2026.11.27")), 2)      # 1쪽이 전부 새 행 → 2쪽까지
        new1 = [it for it in items1 if self.store.add_item(it) is not None]
        self.assertEqual(len(new1), len(items1))
        self.store.commit()
        n_calls = len(self.fake.calls)

        items2, ctx2 = self.run_at(self.NOW + timedelta(minutes=10))
        second = self.fake.calls[n_calls:]
        dart_calls = [u for _m, u, _f in second if "mainO.do" in u]
        self.assertEqual(dart_calls, ["https://dart.fss.or.kr/dsac001/mainO.do?selectDate=2026.11.27&currentPage=1&maxResults=100"])
        self.assertEqual(set(f["fromDate"] for _m, u, f in second if "details.do" in u), {"2026-11-27"})
        # 같은 항목을 다시 내더라도 저장소가 uid 로 거른다
        self.assertEqual([it for it in items2 if self.store.add_item(it) is not None], [])
        self.assertEqual(sorted(it.uid for it in items2), sorted(it.uid for it in items1))
        self.assertEqual([n for n in ctx2.notes if "OpenDART" in n], [])                # 새 공시가 없으면 경고도 없다

    def test_new_filing_between_runs(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        items1, _ = self.run_at(self.NOW)
        for it in items1:
            self.store.add_item(it)
        row = _DART_ROW % drow("18:35", "00126380", "삼성전자", "20261127009999", OWN_TITLE, "홍길동", "2026-11-27")
        page = fx("kr_dart_mainO_20261127_p1.html")
        i = page.find("<tr>", page.find("<tbody"))
        self.fake.dart_pages[("2026-11-27", 1)] = page[:i] + row + page[i:]
        items2, ctx2 = self.run_at(self.NOW + timedelta(minutes=10))
        fresh = [it for it in items2 if self.store.add_item(it) is not None]
        self.assertEqual([it.uid for it in fresh], ["20261127009999"])
        self.assertEqual(fresh[0].title, "삼성전자 임원%s주요주주 소유상황보고 (홍길동)" % DOT)
        self.assertEqual(len([n for n in ctx2.notes if "OpenDART" in n]), 1)

    def test_page2_failure_is_caught_up(self) -> None:
        """첫 실행에서 2쪽을 못 읽었으면 다음 실행에서 다시 2쪽까지 읽는다(1쪽의 '이미 본 행'에서 멈추지 않는다)."""
        self.set("collectors.kr_disclosure.kind_detail", False)
        self.fake.fail("currentPage=2", 500, times=1)
        items1, ctx1 = self.run_at(self.NOW)
        self.assertEqual(len([it for it in items1 if it.source == "dart"]), 5)
        self.assertTrue(any("DART" in n and "목록 실패" in n for n in ctx1.notes))
        n_calls = len(self.fake.calls)
        items2, _ = self.run_at(self.NOW + timedelta(minutes=10))
        self.assertTrue([u for _m, u, _f in self.fake.calls[n_calls:] if "currentPage=2" in u])
        self.assertEqual(len([it for it in items2 if it.source == "dart"]), 14)

    def test_kind_detail_default_route(self) -> None:
        """기본값: 키가 없으면 KIND 공시 본문에서 상세를 읽는다. 한 번에 읽는 건수는 제한하고 나머지는 다음 실행으로."""
        self.fake.kind_generic_body = fx("kr_kind_body_own_new_005930.htm")
        items1, ctx1 = self.run_at(self.NOW)
        self.check_contract(items1)
        dart1 = [it for it in items1 if it.source == "dart"]
        self.assertEqual(len(dart1), 6 + 1)                                  # 상세 6건(기본 한도) + 정정 1건
        self.assertEqual(len(self.fake.urls("method=search&acptno=")), 6)
        self.assertEqual(len(self.fake.urls("method=searchContents")), 6)
        self.assertEqual(len(self.fake.urls("/external/")), 6)
        self.assertEqual([n for n in ctx1.notes if "OpenDART" in n], [])
        # 최신 공시부터 읽는다
        self.assertIn("20261127002010", [it.uid for it in dart1])
        st = self.store.kv_get(K.STATE_KEY)
        self.assertEqual(sorted(f["status"] for f in st["filings"].values()).count("pending"), 7)

        items2, _ = self.run_at(self.NOW + timedelta(minutes=10))
        items3, _ = self.run_at(self.NOW + timedelta(minutes=20))
        dart3 = [it for it in items3 if it.source == "dart"]
        self.assertEqual(len(dart3), 14)
        self.assertEqual(len(self.fake.urls("/external/")), 13)              # 공시 1건당 본문 1회, 다시 읽지 않는다
        one = self.by_uid(dart3, "20261127002010")
        self.assertEqual(one.title, "삼성전자 상무 조용선 소유상황보고: 신규보고(+) +487주")
        self.assertEqual((one.event_hint, one.magnitude_hint, one.polarity_hint), ("disclosure", 0.05, 0.0))
        self.assertIn("장내 매매 아님", one.summary)
        self.assertTrue(one.extra["detail"])
        # 08:39(DART) ↔ 08:40(KIND) 처럼 1분 어긋난 같은 공시도 짝을 찾는다
        st = self.store.kv_get(K.STATE_KEY)
        self.assertEqual(st["filings"]["dart:20261127000031"]["acptno"], "20261127000108")
        self.assertEqual(st["filings"]["dart:20261127000031"]["status"], "done")
        # 신규보고는 장내 거래가 아니므로 내부자 거래 기록에 넣지 않는다
        self.assertEqual(self.store.insider_history("005930", "2000-01-01"), [])
        # robots.txt 가 막은 DART 뷰어는 한 번도 부르지 않았다
        self.assertEqual(self.fake.urls("/dsaf001/") + self.fake.urls("/report/viewer.do"), [])


# ───────────────────────────── 수집기: SK하이닉스 2026-11-23 사장 장내매수 (실제 공시) ─────────────────────────────

class HynixBuyTests(KrCase):
    NOW = kst(2026, 11, 23, 16, 0)
    RCP = "20261123000192"

    def setUp(self) -> None:
        super().setUp()
        self.fake.dart_pages[("2026-11-23", 1)] = fx("kr_dart_mainO_20261123_p1.html")

    def assert_buy_item(self, it: Any, fxrate: float = 1400.0, source: str = "") -> None:
        self.assertEqual(it.title, "SK하이닉스 사장 윤풍영 장내매수 1,500주 · 16.2억원")
        self.assertEqual((it.source, it.kind, it.publisher, it.uid), ("dart", KIND_INSIDER, "DART", self.RCP))
        self.assertEqual((it.event_hint, it.polarity_hint, it.assets_hint), ("insider_buy", 1.0, ["000660"]))
        self.assertEqual(it.published_at, datetime(2026, 11, 23, 6, 4, tzinfo=UTC))        # 15:04 KST
        self.assertEqual(it.url, "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + self.RCP)
        usd = 1500 * 1077263 / fxrate
        size = 0.7 + 0.3 * __import__("math").log10(usd / 100000.0)
        self.assertAlmostEqual(it.magnitude_hint, round((0.30 + 0.10) * size, 3), places=3)   # 최고경영진(사장) 매수
        for part in ("변동일 2026-11-23", "@1,077,263원", "변동 후 보유 1,500주", "최고 경영진", "최고경영진 매수", "비등기임원",
                     "DART 접수 2026-11-23 15:04 KST", "참고: 본인 검증에서 내부자 매수 추종은 비용 후 우위가 확인되지 않음"):
            self.assertIn(part, it.summary)
        ex = it.extra
        self.assertEqual((ex["insider"], ex["role"], ex["side"], ex["shares"], ex["price"], ex["value_krw"], ex["tx_date"]),
                         ("윤풍영", "사장", "buy", 1500, 1077263.0, 1615894500, "2026-11-23"))
        self.assertEqual((ex["planned"], ex["stale"], ex["n_cluster"], ex["classification"], ex["holdings_after"]),
                         (False, False, 1, "unknown", 1500))
        self.assertEqual(ex["value_usd"], round(usd))
        if source:
            self.assertEqual(ex["detail_source"], source)

    def assert_tx_row(self, fxrate: float = 1400.0) -> None:
        rows = self.store.insider_history("000660", "2026-01-01")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["tx_key"], "dart:%s:윤풍영:buy" % self.RCP)
        self.assertEqual((r["market"], r["asset"], r["filer"], r["role"], r["side"], r["code"]),
                         ("KR", "000660", "윤풍영", "사장", "buy", "장내매수"))
        self.assertEqual((r["is_officer"], r["is_director"], r["is_ten_pct"], r["planned"]), (1, 0, 0, 0))
        self.assertEqual((r["tx_date"], r["filed_at"], r["shares"], r["price"], r["value"], r["holdings_after"]),
                         ("2026-11-23", "2026-11-23T06:04:00Z", 1500.0, 1077263.0, 1615894500.0, 1500.0))
        self.assertAlmostEqual(json.loads(r["extra"])["value_usd"], 1615894500.0 / fxrate, places=1)

    def test_opendart_route(self) -> None:
        self.key = "k" * 40
        self.fake.opendart_docs[self.RCP] = zip_of(self.RCP, own_xml())
        self.store.kv_set("quotes", {"KRW=X": {"price": 1470.0}})
        items, ctx = self.run_at(self.NOW)
        self.check_contract(items)
        self.assert_buy_item(self.by_uid(items, self.RCP), 1470.0, "opendart")
        self.assert_tx_row(1470.0)
        self.assertEqual(len(self.fake.urls("opendart.fss.or.kr/api/document.xml")), 1)
        self.assertEqual(self.fake.urls("disclsviewer.do") + self.fake.urls("/dsaf001/"), [])   # 공식 API 로 충분
        # 같은 날 KIND 목록의 소유상황보고서 행은 따로 내보내지 않는다
        self.assertEqual([it.uid for it in items if it.source == "kind"], ["20261120000721"])
        self.assertEqual(self.by_uid(items, "20261120000721").event_hint, "mna")               # [정정] 타법인주식…
        self.assertEqual(self.by_uid(items, "20261120000721").magnitude_hint, 0.1)
        # 인증키는 경고·상태 어디에도 남지 않는다
        blob = json.dumps(ctx.notes, ensure_ascii=False) + json.dumps(self.store.kv_get(K.STATE_KEY), ensure_ascii=False)
        self.assertNotIn("k" * 40, blob)
        self.assertNotIn("k" * 40, json.dumps([it.extra for it in items]) + "".join(it.url + it.summary for it in items))

    def test_env_key_also_works(self) -> None:
        os.environ["DART_API_KEY"] = "e" * 40
        self.fake.opendart_docs[self.RCP] = zip_of(self.RCP, own_xml())
        items, _ = self.run_at(self.NOW)
        self.assert_buy_item(self.by_uid(items, self.RCP), 1400.0, "opendart")              # 환율 기본값 1400
        self.assertIn("crtfc_key=" + "e" * 40, self.fake.urls("document.xml")[0])

    def test_kind_body_route_real_document(self) -> None:
        """키 없음(기본 설정): 실제 KIND 본문에서 같은 결과가 나온다."""
        items, ctx = self.run_at(self.NOW)
        self.check_contract(items)
        self.assert_buy_item(self.by_uid(items, self.RCP), 1400.0, "kind_viewer")
        self.assert_tx_row(1400.0)
        self.assertEqual(self.fake.urls("disclsviewer.do") + self.fake.urls("/external/"), [
            "https://kind.krx.co.kr/common/disclsviewer.do?method=search&acptno=20261123000347",
            "https://kind.krx.co.kr/common/disclsviewer.do?method=searchContents&docNo=20261123000974",
            "https://kind.krx.co.kr/external/2026/11/23/000347/20261123000974/00634.htm"])
        self.assertEqual(self.fake.urls("opendart") + self.fake.urls("/dsaf001/") + self.fake.urls("/report/viewer.do"), [])
        self.assertEqual([n for n in ctx.notes if "OpenDART" in n], [])

    def test_bad_key_falls_back_to_kind_body(self) -> None:
        self.key = "bad"
        self.fake.raw["document.xml"] = fx("kr_opendart_error_010.xml").encode("utf-8")
        items, ctx = self.run_at(self.NOW)
        self.assert_buy_item(self.by_uid(items, self.RCP), 1400.0, "kind_viewer")
        self.assertTrue(any("OpenDART 응답 010" in n for n in ctx.notes))

    def test_bad_key_without_fallback_gives_detailless_item(self) -> None:
        self.key = "bad"
        self.set("collectors.kr_disclosure.kind_detail", False)
        self.set("collectors.kr_disclosure.detail_max_tries", 1)
        self.fake.raw["document.xml"] = fx("kr_opendart_error_010.xml").encode("utf-8")
        items, ctx = self.run_at(self.NOW)
        it = self.by_uid(items, self.RCP)
        self.assertEqual(it.title, "SK하이닉스 임원%s주요주주 소유상황보고 (윤풍영)" % DOT)
        self.assertEqual((it.event_hint, it.magnitude_hint), ("disclosure", 0.15))
        self.assertEqual(self.store.insider_history("000660", "2000-01-01"), [])

    def test_viewer_fallback_only_when_enabled(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        # 기본값(False): 뷰어를 부르지 않는다(FakeNet 은 등록 안 된 뷰어 요청에 AssertionError 를 낸다)
        items, _ = self.run_at(self.NOW)
        self.assertEqual(self.by_uid(items, self.RCP).magnitude_hint, 0.15)
        self.assertEqual(self.fake.urls("/dsaf001/") + self.fake.urls("/report/viewer.do"), [])

    def test_viewer_fallback_enabled(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        self.set("dart.viewer_fallback", True)
        body = fx("kr_kind_body_own_buy_000660.htm")
        self.fake.viewer_main[self.RCP] = fx("kr_dart_viewer_main_constructed.html")
        self.fake.viewer_sections["3"] = "<html><body>%s</body></html>" % _table_of(body, "보고자구분")
        self.fake.viewer_sections["4"] = "<html><body>%s</body></html>" % _table_of(body, "보고사유")
        items, _ = self.run_at(self.NOW)
        self.assert_buy_item(self.by_uid(items, self.RCP), 1400.0, "dart_viewer")
        self.assertEqual(len(self.fake.urls("/dsaf001/main.do")), 1)
        self.assertEqual(len(self.fake.urls("/report/viewer.do")), 2)        # 2.보고자 + 3.소유상황 절만

    def test_detail_not_refetched_and_tx_not_duplicated(self) -> None:
        items1, _ = self.run_at(self.NOW)
        for it in items1:
            self.store.add_item(it)
        n = len(self.fake.urls("/external/"))
        items2, _ = self.run_at(self.NOW + timedelta(minutes=10))
        self.assertEqual(len(self.fake.urls("/external/")), n)
        self.assertEqual([it for it in items2 if self.store.add_item(it) is not None], [])
        self.assertEqual(len(self.store.insider_history("000660", "2026-01-01")), 1)
        self.assert_buy_item(self.by_uid(items2, self.RCP), 1400.0)           # 다시 만들어도 같은 내용

    def test_detail_retry_then_give_up(self) -> None:
        self.fake.fail("/external/", 500)
        outs = []
        for i in range(4):
            items, ctx = self.run_at(self.NOW + timedelta(minutes=10 * i))
            outs.append(([it for it in items if it.uid == self.RCP], ctx.notes))
        self.assertEqual([len(o[0]) for o in outs], [0, 0, 1, 1])             # 3번 실패한 뒤에야 상세 없이 낸다
        it = outs[2][0][0]
        self.assertEqual((it.event_hint, it.magnitude_hint), ("disclosure", 0.15))
        self.assertIn("자동으로 읽지 못함", it.summary)
        self.assertTrue(any("원문을 읽지 못해" in n for n in outs[2][1]))
        self.assertEqual(len(self.fake.urls("/external/")), 3)

    def test_late_detail_is_still_emitted(self) -> None:
        """원문 읽기가 이틀 밀려도(차단 등) 끝나면 내보낸다."""
        self.fake.fail("/external/", 500, times=2)
        self.run_at(self.NOW)
        self.run_at(self.NOW + timedelta(minutes=10))
        items, _ = self.run_at(kst(2026, 11, 25, 9, 0))
        self.assert_buy_item(self.by_uid(items, self.RCP), 1400.0, "kind_viewer")


# ───────────────────────────── 수집기: 정규화·점수 (만든 XML) ─────────────────────────────

class ScoringTests(KrCase):
    NOW = kst(2026, 11, 23, 16, 0)
    DAY = "2026-11-23"

    def setUp(self) -> None:
        super().setUp()
        self.key = "k" * 40
        self.rows: List[Dict[str, str]] = []

    def add(self, rcp: str, filer: str, xml_text: str, hm: str = "15:04", title: str = OWN_TITLE,
            corp: str = "00164779", name: str = "SK하이닉스") -> None:
        self.rows.insert(0, drow(hm, corp, name, rcp, title, filer, self.DAY))
        self.fake.dart_pages[(self.DAY, 1)] = dart_page(self.rows)
        self.fake.opendart_docs[rcp] = zip_of(rcp, xml_text)

    def dart_items(self) -> List[Any]:
        items, _ = self.run_at(self.NOW)
        self.check_contract(items)
        return [it for it in items if it.source == "dart"]

    def test_cluster_of_two_buyers(self) -> None:
        self.add("20261123000501", "김하나", own_xml("김하나", role="부사장", rows=[
            ("장내매수(+)", "2026년 11월 20일", "보통주", "1,000", "200", "1,200", "600,000", "-", "-")]), hm="10:00")
        self.add("20261123000502", "이두리", own_xml("이두리", reg="등기임원", role="대표이사", rows=[
            ("장내매수(+)", "2026년 11월 23일", "보통주", "10,000", "2,000", "12,000", "610,000", "-", "-")]), hm="11:00")
        a, b = self.dart_items()
        self.assertEqual(a.title, "SK하이닉스 부사장 김하나 장내매수 200주 · 1.2억원")
        self.assertEqual(b.title, "SK하이닉스 대표이사 이두리 장내매수 2,000주 · 12.2억원")
        for it in (a, b):
            self.assertEqual(it.extra["n_cluster"], 2)
            self.assertIn("클러스터링 거래", it.extra["labels"])
            self.assertIn("30일 내 내부자 2명 동시 매수", it.summary)
        self.assertNotIn("최고 경영진", a.extra["labels"])                    # 부사장은 최고경영진으로 치지 않는다
        self.assertIn("최고 경영진", b.extra["labels"])
        self.assertIn("보유 지분 20% 확대", a.summary)                        # 200 / 1,000
        self.assertGreater(b.magnitude_hint, a.magnitude_hint)
        self.assertGreater(a.magnitude_hint, 0.30)
        rows = self.store.insider_history("000660", "2026-01-01")
        self.assertEqual(sorted(r["tx_key"] for r in rows), ["dart:20261123000501:김하나:buy", "dart:20261123000502:이두리:buy"])
        self.assertEqual(sorted((r["filer"], r["is_director"]) for r in rows), [("김하나", 0), ("이두리", 1)])

    def test_sell_aggregates_rows_and_keeps_settlement_date(self) -> None:
        self.add("20261123000510", "박세라", own_xml("박세라", role="전무", rows=[
            ("장내매도(-)", "2026년 11월 19일", "보통주", "5,000", "-1,000", "4,000", "600,000", "-", "-"),
            ("장내매도(-)", "2026년 11월 20일", "보통주", "4,000", "-500", "3,500", "620,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 전무 박세라 장내매도 1,500주 · 9.1억원")
        self.assertEqual((it.event_hint, it.polarity_hint), ("insider_sell", -1.0))
        self.assertEqual((it.extra["shares"], it.extra["value_krw"], it.extra["tx_date"], it.extra["holdings_after"]),
                         (1500, 910000000, "2026-11-20", 3500))
        self.assertAlmostEqual(it.extra["price"], 910000000 / 1500.0, places=1)
        self.assertIn("변동일 2026-11-20 외 1건(2026-11-19~)", it.summary)
        self.assertIn("결제일 기준", it.summary)
        self.assertIn("보유 지분의 30% 처분", it.summary)
        self.assertIn("내부자 매도는 매수보다 정보가치가 낮음", it.summary)
        self.assertNotIn("내부자 매수 추종", it.summary)
        r = self.store.insider_history("000660", "2026-01-01")[0]
        self.assertEqual((r["tx_key"], r["side"], r["code"], r["shares"], r["value"], r["tx_date"]),
                         ("dart:20261123000510:박세라:sell", "sell", "장내매도", 1500.0, 910000000.0, "2026-11-20"))

    def test_buy_and_sell_in_one_filing_get_separate_items(self) -> None:
        self.add("20261123000520", "최오름", own_xml("최오름", role="상무", rows=[
            ("장내매수(+)", "2026년 11월 18일", "보통주", "100", "100", "200", "600,000", "-", "-"),
            ("장내매도(-)", "2026년 11월 20일", "보통주", "200", "-50", "150", "620,000", "-", "-")]))
        items = self.dart_items()
        self.assertEqual(sorted((it.uid, it.event_hint) for it in items),
                         [("20261123000520", "insider_buy"), ("20261123000520:sell", "insider_sell")])
        self.assertEqual(len(self.store.insider_history("000660", "2026-01-01")), 2)

    def test_stale_trade_is_flagged_and_halved(self) -> None:
        row_new = ("장내매수(+)", "2026년 11월 20일", "보통주", "1,000", "200", "1,200", "600,000", "-", "-")
        row_old = ("장내매수(+)", "2026년 10월 30일", "보통주", "1,000", "200", "1,200", "600,000", "-", "-")
        self.add("20261123000530", "김새봄", own_xml("김새봄", role="상무", rows=[row_new]), hm="10:00")
        self.add("20261123000531", "김묵은", own_xml("김묵은", role="상무", rows=[row_old]), hm="10:05",
                 corp="00126380", name="삼성전자")
        fresh, old = self.dart_items()
        self.assertFalse(fresh.extra["stale"])
        self.assertTrue(old.extra["stale"])
        self.assertIn("오래된 거래", old.extra["labels"])
        self.assertIn("변동일이 접수 24일 전", old.summary)
        self.assertAlmostEqual(old.magnitude_hint, round(fresh.magnitude_hint / 2.0, 3), places=3)

    def test_first_report_with_years_of_old_trades(self) -> None:
        """첫 보고서에 옛 거래가 한꺼번에 실린 경우: 최근 거래만 합산하고 나머지는 건수만 알린다."""
        self.add("20261123000535", "한모아", own_xml("한모아", role="상무", rows=[
            ("장내매수(+)", "2023년 03월 02일", "보통주", "0", "1,000", "1,000", "90,000", "-", "-"),
            ("장내매수(+)", "2024년 05월 10일", "보통주", "1,000", "1,000", "2,000", "180,000", "-", "-"),
            ("장내매수(+)", "2026년 11월 19일", "보통주", "2,000", "100", "2,100", "600,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 상무 한모아 장내매수 100주 · 6,000만원")
        self.assertFalse(it.extra["stale"])
        self.assertIn("과거 거래 2건은 합산에서 제외", it.summary)
        self.assertEqual(it.extra["holdings_after"], 2100)

    def test_planned_sale_is_downweighted(self) -> None:
        plain = ("장내매도(-)", "2026년 11월 20일", "보통주", "50,000", "-10,000", "40,000", "600,000", "-", "-")
        planned = plain[:8] + ("2026년 10월 15일",)
        self.add("20261123000540", "문계획", own_xml("문계획", role="전무", rows=[planned]), hm="10:00")
        self.add("20261123000541", "문즉흥", own_xml("문즉흥", role="전무", rows=[plain]), hm="10:05",
                 corp="00126380", name="삼성전자")
        a, b = self.dart_items()
        self.assertTrue(a.extra["planned"])
        self.assertIn("사전계획", a.extra["labels"])
        self.assertFalse(b.extra["planned"])
        self.assertAlmostEqual(a.magnitude_hint, 0.1, places=3)              # 0.25 × 0.4
        self.assertLess(a.magnitude_hint, b.magnitude_hint / 2.0)
        self.assertEqual(self.store.insider_history("000660", "2026-01-01")[0]["planned"], 1)

    def test_fund_like_reporter_is_not_an_insider_signal(self) -> None:
        self.add("20261123000550", "가상자산운용", own_xml("가상자산운용", kind="금융기관", reg="-", role="-", major="10%이상주주", rows=[
            ("장내매수(+)", "2026년 11월 20일", "보통주", "70,000,000", "100,000", "70,100,000", "600,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.event_hint, "insider_buy")
        self.assertIn("기관·펀드성 보고자", it.extra["labels"])
        self.assertLess(it.magnitude_hint, 0.15)
        self.assertEqual(self.store.insider_history("000660", "2026-01-01"), [])      # 클러스터 계산에 섞이지 않게 기록하지 않는다

    def test_major_shareholder_company(self) -> None:
        self.add("20261123000555", "에스케이스퀘어", own_xml("에스케이스퀘어", kind="국내법인", reg="-", role="-", major="10%이상주주", rows=[
            ("장내매수(+)", "2026년 11월 20일", "보통주", "146,100,000", "100,000", "146,200,000", "600,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 주요주주 에스케이스퀘어 장내매수 100,000주 · 600.0억원")
        self.assertNotIn("기관·펀드성 보고자", it.extra["labels"])
        self.assertIn("10% 주주(임원 아님)", it.summary)
        r = self.store.insider_history("000660", "2026-01-01")[0]
        self.assertEqual((r["is_officer"], r["is_ten_pct"]), (0, 1))

    def test_non_open_market_reasons_stay_quiet(self) -> None:
        self.add("20261123000560", "정선물", own_xml("정선물", role="상무", rows=[
            ("증여(-)", "2026년 11월 20일", "보통주", "1,000", "-400", "600", "-", "-", "-"),
            ("주식매수선택권 행사(+)", "2026년 11월 20일", "보통주", "600", "300", "900", "300,000", "-", "-"),
            ("특별관계해소(-)", "2026년 11월 20일", "보통주", "-", "-", "-", "-", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 상무 정선물 소유상황보고: 증여(-) -400주")
        self.assertEqual((it.event_hint, it.magnitude_hint, it.polarity_hint), ("disclosure", 0.05, 0.0))
        self.assertIn("주식매수선택권 행사(+) +300주(2026-11-20)", it.summary)
        self.assertIn("특별관계해소(-)(2026-11-20)", it.summary)                       # 수량 칸이 빈 행은 사유만
        self.assertNotIn(" -주", it.summary)
        self.assertEqual(self.store.insider_history("000660", "2026-01-01"), [])

    def test_dropped_open_market_rows_are_explained(self) -> None:
        self.add("20261123000565", "오신탁", own_xml("오신탁", role="상무", rows=[
            ("장내매수(+)", "2026년 11월 20일", "보통주", "0", "500", "500", "600,000", "특정금전신탁 계약", "-"),
            ("장내매수(+)", "2026년 11월 20일", "우선주", "0", "500", "500", "400,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual((it.event_hint, it.magnitude_hint), ("disclosure", 0.05))
        self.assertIn("장내 거래로 적혔지만 제외: 보통주 아님, 신탁·일임 등 간접 보유", it.summary)
        self.assertEqual(self.store.insider_history("000660", "2026-01-01"), [])

    def test_large_block_trade_becomes_ownership_change(self) -> None:
        self.add("20261123000570", "강블록", own_xml("강블록", reg="등기임원", role="회장", major="최대주주", rows=[
            ("시간외매매(-)", "2026년 11월 20일", "보통주", "5,000,000", "-100,000", "4,900,000", "590,000", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 회장 강블록 시간외매매 100,000주 · 약 590.0억원")
        self.assertEqual((it.event_hint, it.polarity_hint), ("ownership_change", -0.5))
        self.assertTrue(0.2 <= it.magnitude_hint <= 0.5)
        self.assertEqual(self.store.insider_history("000660", "2026-01-01"), [])      # 장내 거래만 기록

    def test_missing_price_is_estimated_from_last_quote(self) -> None:
        self.store.kv_set("quotes", {"000660.KS": {"price": 600000.0}, "KRW=X": {"price": 1500.0}})
        self.add("20261123000580", "유무가", own_xml("유무가", role="상무", rows=[
            ("장내매수(+)", "2026년 11월 20일", "보통주", "0", "100", "100", "-", "-", "-")]))
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 상무 유무가 장내매수 100주 · 약 6,000만원")
        self.assertTrue(it.extra["estimated"])
        self.assertEqual((it.extra["value_usd"], it.extra["usdkrw"]), (40000, 1500.0))
        self.assertIn("단가 미기재분은 최근 시세로 추정", it.summary)

    def test_bad_usdkrw_quote_falls_back_to_1400(self) -> None:
        self.store.kv_set("quotes", {"KRW=X": {"price": 0}})
        self.add(HynixBuyTests.RCP, "윤풍영", own_xml())
        (it,) = self.dart_items()
        self.assertEqual(it.extra["usdkrw"], 1400.0)

    def test_routine_and_opportunistic_classification(self) -> None:
        # 직전 3개 연도 모두 11월에 매수한 사람 → 연속거래 / 3년 모두 거래했지만 다른 달 → 기회주의적
        for filer, months in (("연속이", ("11", "11", "11")), ("기회야", ("02", "05", "08"))):
            for y, m in zip((2023, 2024, 2025), months):
                self.store.add_insider_tx("seed:%s:%d" % (filer, y), market="KR", asset="000660", filer=filer, role="상무",
                                          tx_date="%d-%s-15" % (y, m), filed_at="%d-%s-16T00:00:00Z" % (y, m), code="장내매수",
                                          side="buy", shares=10.0, price=1.0, value=10.0)
        row = ("장내매수(+)", "2026년 11월 20일", "보통주", "1,000", "50", "1,050", "600,000", "-", "-")
        self.add("20261123000590", "연속이", own_xml("연속이", role="상무", rows=[row]), hm="10:00")
        self.add("20261123000591", "기회야", own_xml("기회야", role="상무", rows=[row]), hm="10:05")
        a, b = self.dart_items()
        self.assertEqual((a.extra["classification"], b.extra["classification"]), ("routine", "opportunistic"))
        self.assertIn("연속거래 내부자", a.extra["labels"])
        self.assertIn("기회주의적 내부자", b.extra["labels"])
        self.assertAlmostEqual(b.magnitude_hint / a.magnitude_hint, 1.15 / 0.5, places=1)

    def test_correction_of_ownership_report_is_never_a_signal(self) -> None:
        self.add("20261123000600", "윤풍영", own_xml(), title="[기재정정] " + OWN_TITLE)
        (it,) = self.dart_items()
        self.assertEqual(it.title, "SK하이닉스 [기재정정] %s (윤풍영)" % OWN_TITLE)
        self.assertEqual(it.event_hint, "disclosure")
        self.assertLessEqual(it.magnitude_hint, 0.1)
        self.assertEqual(self.fake.urls("document.xml"), [])                           # 원문도 읽지 않는다
        self.assertEqual(self.store.insider_history("000660", "2026-01-01"), [])

    def test_unparseable_document_does_not_break_the_run(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        self.set("collectors.kr_disclosure.detail_max_tries", 1)
        self.add("20261123000610", "이상한", "<?xml version='1.0' encoding='utf-8'?><DOCUMENT><BODY><P>표 없음</P></BODY></DOCUMENT>", hm="10:00")
        self.add(HynixBuyTests.RCP, "윤풍영", own_xml(), hm="15:04")
        items = self.dart_items()
        self.assertEqual(sorted((it.uid, it.event_hint) for it in items),
                         [("20261123000192", "insider_buy"), ("20261123000610", "disclosure")])

    def test_major_holding_report(self) -> None:
        self.rows.insert(0, drow("14:00", "00164779", "SK하이닉스", "20261123000999", "주식등의대량보유상황보고서(일반)", "가상자산운용", self.DAY))
        self.rows.insert(0, drow("14:10", "00164779", "SK하이닉스", "20261123000998", "주식등의대량보유상황보고서(약식)", "국민연금공단", self.DAY))
        self.fake.dart_pages[(self.DAY, 1)] = dart_page(self.rows)
        self.fake.opendart_major = fx("kr_opendart_majorstock_constructed.json")
        general, brief = self.dart_items()
        self.assertEqual(general.title, "SK하이닉스 대량보유 보고: 가상자산운용 지분 5.45%(+1.03%p)")
        self.assertEqual((general.event_hint, general.polarity_hint), ("ownership_change", 0.5))
        self.assertIn("단순 장내매수에 따른 보유비율 변동", general.summary)
        self.assertEqual(brief.title, "SK하이닉스 주식등의대량보유상황보고서(약식) (국민연금공단)")
        self.assertEqual((brief.event_hint, brief.polarity_hint, brief.magnitude_hint), ("ownership_change", 0.0, 0.12))

    def test_major_holding_report_without_key(self) -> None:
        self.key = None
        self.rows.insert(0, drow("14:00", "00164779", "SK하이닉스", "20261123000999", "주식등의대량보유상황보고서(일반)", "가상자산운용", self.DAY))
        self.fake.dart_pages[(self.DAY, 1)] = dart_page(self.rows)
        (it,) = self.dart_items()
        self.assertEqual((it.event_hint, it.polarity_hint, it.magnitude_hint), ("ownership_change", 0.0, 0.3))
        self.assertEqual(self.fake.urls("opendart"), [])


# ───────────────────────────── 수집기: 거래계획 사전공시 ─────────────────────────────

class PlanTests(KrCase):
    NOW = kst(2026, 11, 4, 10, 0)
    RCP = "20261104000002"

    def setUp(self) -> None:
        super().setUp()
        self.fake.dart_pages[("2026-11-04", 1)] = fx("kr_dart_mainO_20261104_p1.html")

    def test_planned_buy_real_document(self) -> None:
        """한미반도체 회장의 실제 거래계획보고서(장내매수 계획) — 키 없이 KIND 본문으로."""
        items, _ = self.run_at(self.NOW)
        self.check_contract(items)
        it = self.by_uid(items, self.RCP)
        self.assertEqual(it.title, "한미반도체 회장 곽동신 거래계획 사전공시: 장내매수 55,560주 · 100.0억원 (12/04 개시)")
        self.assertEqual((it.source, it.kind, it.event_hint, it.polarity_hint, it.assets_hint),
                         ("dart", KIND_INSIDER, "insider_plan", 0.6, ["042700"]))
        self.assertEqual(it.published_at, datetime(2026, 11, 3, 23, 41, tzinfo=UTC))       # 08:41 KST
        for part in ("회장 곽동신의 매수 계획", "장내매수(+) 55,560주 @180,000원 = 100.0억원", "거래금액 100.0억원($7.1M)",
                     "거래기간 2026-12-04~2026-12-04", "거래비율 0.12%", "거래목적: 최대주주(곽동신 회장)의 책임경영",
                     "70~130%"):
            self.assertIn(part, it.summary)
        self.assertEqual((it.extra["side"], it.extra["shares"], it.extra["value_krw"], it.extra["start"], it.extra["ratio_pct"]),
                         ("buy", 55560, 10000800000, "2026-12-04", 0.12))
        self.assertTrue(0.3 <= it.magnitude_hint <= 0.8)
        # 계획은 체결이 아니므로 내부자 거래 기록에 넣지 않는다
        self.assertEqual(self.store.insider_history("042700", "2000-01-01"), [])
        # KIND 목록의 같은 공시(08:41 거래계획보고서)는 따로 내보내지 않는다. 첫 실행이라 직전 영업일(11-03)의 일상 공시 2건만 나온다.
        kind = [i for i in items if i.source == "kind"]
        self.assertEqual(sorted(i.uid for i in kind), ["20261103000375", "20261103000382"])
        self.assertTrue(all(i.title == "한미반도체 기업설명회(IR) 개최(안내공시)" and i.magnitude_hint == 0.1 for i in kind))

    def test_planned_sale(self) -> None:
        body = fx("kr_kind_body_plan_042700.htm").replace("장내매수(+)", "시간외매매(-)")
        v, c, _b = self.fake.kind_docs["20261104000043"]
        self.fake.kind_docs["20261104000043"] = (v, c, body)
        items, _ = self.run_at(self.NOW)
        it = self.by_uid(items, self.RCP)
        self.assertEqual((it.event_hint, it.polarity_hint, it.extra["side"]), ("insider_plan", -0.6, "sell"))
        self.assertIn("시간외매매 55,560주", it.title)
        self.assertIn("회장 곽동신의 매도 계획", it.summary)

    def test_plan_without_any_detail_source(self) -> None:
        self.set("collectors.kr_disclosure.kind_detail", False)
        items, ctx = self.run_at(self.NOW)
        it = self.by_uid(items, self.RCP)
        self.assertEqual(it.title, "한미반도체 임원%s주요주주 거래계획 사전공시 (곽동신)" % DOT)
        self.assertEqual((it.event_hint, it.magnitude_hint), ("insider_plan", 0.3))
        self.assertFalse(it.extra["detail"])
        self.assertEqual(len([n for n in ctx.notes if "OpenDART" in n]), 1)


# ───────────────────────────── 수집기: 오류·차단 ─────────────────────────────

class FailureTests(KrCase):
    NOW = kst(2026, 11, 27, 18, 30)

    def setUp(self) -> None:
        super().setUp()
        self.set("collectors.kr_disclosure.kind_detail", False)
        self.fake.dart_pages[("2026-11-27", 1)] = fx("kr_dart_mainO_20261127_p1.html")
        self.fake.dart_pages[("2026-11-27", 2)] = fx("kr_dart_mainO_20261127_p2.html")

    def test_kind_403_backs_off_but_dart_continues(self) -> None:
        self.fake.fail("kind.krx.co.kr", 403)
        items, ctx = self.run_at(self.NOW)
        self.assertEqual(len(self.fake.urls("kind.krx.co.kr")), 1)            # 막히면 바로 멈춘다(재시도·다음 종목 없음)
        self.assertEqual(len([it for it in items if it.source == "dart"]), 14)
        self.assertEqual(len([n for n in ctx.notes if "kind.krx.co.kr" in n and "막음" in n]), 1)
        self.run_at(self.NOW + timedelta(minutes=10))
        self.assertEqual(len(self.fake.urls("kind.krx.co.kr")), 1)            # 쉬는 동안에는 부르지 않는다
        self.fake.errors = []
        items3, _ = self.run_at(self.NOW + timedelta(minutes=130))
        self.assertEqual(len(self.fake.urls("kind.krx.co.kr")), 4)            # 120분 뒤 다시 시도(종목 3개)
        self.assertEqual(len([it for it in items3 if it.source == "kind"]), 9)

    def test_block_page_with_http_200(self) -> None:
        self.fake.raw["mainO.do"] = "<html><body>비정상적인 접근으로 접속이 차단되었습니다.</body></html>".encode("utf-8")
        items, ctx = self.run_at(self.NOW)
        self.assertEqual([it for it in items if it.source == "dart"], [])
        self.assertEqual(len(self.fake.urls("mainO.do")), 1)
        self.assertTrue(any("dart.fss.or.kr" in n and "막음" in n for n in ctx.notes))
        self.assertEqual(len([it for it in items if it.source == "kind"]), 9)   # KIND 는 계속 돈다

    def test_one_asset_failing_does_not_stop_the_others(self) -> None:
        class OneBad(FakeNet):
            def __call__(inner, url: str, **kw: Any) -> net.Response:           # noqa: N805
                if "details.do" in url and b"A005930" in (kw.get("data") or b""):
                    inner.calls.append(("POST", url, {}))
                    raise net.FetchError(url, 500, "fake")
                return FakeNet.__call__(inner, url, **kw)
        bad = OneBad()
        bad.dart_pages = self.fake.dart_pages
        with mock.patch.object(K.net, "fetch", bad):
            items, ctx = self.run_at(self.NOW)
        self.assertEqual(sorted(set(it.assets_hint[0] for it in items if it.source == "kind")), ["000660"])
        self.assertTrue(any("KIND 공시 목록 실패(005930)" in n for n in ctx.notes))
        self.assertEqual(len([it for it in items if it.source == "dart"]), 14)

    def test_network_error_everywhere_returns_empty_with_warning(self) -> None:
        self.fake.fail("", None)
        items, ctx = self.run_at(self.NOW)
        self.assertEqual(items, [])
        self.assertTrue(ctx.notes)

    def test_dart_down_for_long_uses_kind_rows_once(self) -> None:
        """DART 목록이 60분 넘게 실패하면 KIND 의 지분공시 행으로 대신하고, DART 가 돌아와도 중복으로 내지 않는다."""
        self.fake.fail("mainO.do", 500)
        items1, _ = self.run_at(self.NOW)
        self.assertEqual([it for it in items1 if it.kind == KIND_INSIDER], [])
        items2, ctx2 = self.run_at(self.NOW + timedelta(minutes=70))
        fallback = [it for it in items2 if it.kind == KIND_INSIDER]
        self.assertEqual(len(fallback), 14)
        self.assertTrue(all(it.source == "kind" and it.publisher == "KIND" for it in fallback))
        self.assertTrue(any("KIND 목록으로 지분공시 14건" in n for n in ctx2.notes))
        self.check_contract(items2)
        for it in items2:
            self.store.add_item(it)
        self.fake.errors = []
        items3, _ = self.run_at(self.NOW + timedelta(minutes=80))
        fresh = [it for it in items3 if self.store.add_item(it) is not None]
        self.assertEqual(fresh, [])                                           # DART 행 14건은 이미 낸 KIND 행과 같은 공시


if __name__ == "__main__":
    unittest.main()
