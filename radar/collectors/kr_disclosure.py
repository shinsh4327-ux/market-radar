"""한국 공시·내부자 거래 수집기 (KIND 종목별 공시 + DART '5%ㆍ임원보고' 탭).

두 원천
- Source A  KIND 상세검색(details.do, POST, 종목당 1회): 거래소 경유 공시 전부, 분 단위 시각.
- Source B  DART 최근공시 '5%ㆍ임원보고' 탭(mainO.do, 시장 전체 목록): 임원ㆍ주요주주 소유상황보고서(D002),
            대량보유상황보고서(D001), 거래계획보고서(사전공시). 관심 종목(corp_code)만 걸러낸다.
  이 세 가지 '지분공시'는 KIND 목록에도 똑같이 뜨므로 DART 를 주 경로로 삼고 KIND 쪽 행은 내보내지 않는다
  (DART 가 fallback_after_min 이상 계속 실패할 때만 KIND 행으로 대신 내보내고, 교차 중복을 막는다).

거래 상세(누가·직위·보고사유·변동일·수량·단가)를 읽는 순서
  (i)   OpenDART document.xml — ctx.secret('dart_api_key') 또는 환경변수 DART_API_KEY 가 있을 때(공식 API).
  (ii)  KIND 공시뷰어 본문(disclsviewer.do → external/.../*.htm) — 키 불필요, 공시 1건당 요청 3회.
        collectors.kr_disclosure.kind_detail(기본 True). False 로 두면 키가 없을 때 곧바로 (iv)로 간다.
  (iii) DART 원문 뷰어(main.do → viewer.do) — dart.viewer_fallback 이 True 일 때만.
        ※ 이 경로(/dsaf001/main.do, /report/viewer.do)는 dart.fss.or.kr robots.txt 가 Disallow 로 막아 둔 곳이다.
          그래서 기본값은 반드시 False 이고, 사용자가 본인 판단으로 켠 경우에만 쓴다.
  (iv)  모두 안 되면 상세 없는 항목(event 'disclosure', 강도 0.15)을 내고 실행당 한 번 경고한다.

KIND 공시 제목 → 이벤트 분류표 (제목에서 공백·가운뎃점을 지운 뒤 위에서부터 첫 일치. event 는 events.json 의 키)
  ┌ 건너뜀(기계적 안내) ─ 가격제한폭 확대요건 도달 / 배당락·권리락 / 기준가격 안내
  ├ 지분공시(→Source B) ─ 소유상황보고서 / 거래계획보고서 / 대량보유상황보고서
  ├ buyback  +1.0       ─ 자기주식 취득 결정 / 자기주식취득 신탁계약 체결 결정 / 주식 소각 결정
  ├ buyback  +1.0 (0.3) ─ 현금ㆍ현물 배당 결정 / 분기·중간배당
  ├ buyback  -0.5 (0.3) ─ 자기주식 처분 결정        · buyback -0.3 (0.25) ─ 자기주식취득 신탁계약 해지 결정
  ├ issuance -1.0       ─ 유상증자결정 / 유무상증자결정   · issuance -0.7 ─ 전환사채·신주인수권부사채·교환사채
  ├ issuance +0.5 (0.4) ─ 무상증자결정              · disclosure -0.7 (0.5) ─ 감자결정
  ├ earnings (방향 미정) ─ 영업(잠정)실적 / 매출액또는손익구조 변동   · guidance ─ 영업실적 등에 대한 전망
  ├ supply_contract +0.6 ─ 단일판매ㆍ공급계약체결     · -0.6 ─ 단일판매ㆍ공급계약해지
  ├ customer_capex +1.0 ─ 신규시설투자등 (공시 회사 자신에겐 지출, 장비·소재 공급사엔 수혜로 전파)
  ├ disclosure          ─ 풍문 또는 보도에 대한 해명 / 조회공시
  ├ mna                 ─ 타법인주식및출자증권 취득·처분 결정 / 합병 / 분할 / 영업양수도 / 주식교환 / 공개매수
  ├ mgmt_change         ─ 대표이사 변경
  ├ ownership_change    ─ 최대주주 변경(0.7) / 최대주주 변경을 수반하는 주식담보제공 계약(0.4)
  ├ litigation          ─ 소송 등의 제기·판결 / 횡령ㆍ배임 / 회생절차 / 벌금 등의 부과
  ├ disclosure -0.8 (0.7) ─ 매매거래정지 / 관리종목 지정 / 상장폐지 / 불성실공시법인 지정 (해제는 +0.3, 0.3)
  ├ disclosure -0.3 (0.35) ─ 투자경고·위험·주의 종목 / 단기과열 / 공매도 과열
  ├ disclosure +0.3 (0.3) ─ 기업가치 제고 계획     · disclosure -0.7 (0.6) ─ 생산중단 / 영업정지 / 재해발생
  └ disclosure (0.1)    ─ 그 밖의 일상 공시(기업설명회(IR)개최, 기업집단현황공시, 최대주주등소유주식변동신고서 …)
  정정([정정]·[기재정정] 등)은 유형은 그대로 두되 강도를 0.1 로 낮추고 제목 머리표를 유지한다(새 신호로 보지 않음).
  철회·취소 공시는 방향을 반대로(×0.5) 하고 강도 0.3.

내부자 거래 정규화(사용자의 stock-alerts 연구 extract.py 에서 검증된 규칙을 표준 라이브러리로 옮긴 것)
- 장내 거래만 신호: 보고사유가 '장내매수|장내매도(±)' 와 완전 일치, 종류 '보통주', 부호·수량 일관, 변동후=변동전+증감.
- 단가: 단일 숫자 / '총액(단가)' 쌍(총액=수량×단가일 때만) / 'N주: P원, …' 체결 내역(수량 합이 증감과 같을 때 가중평균).
- 거래계획 보고일자가 변동일보다 앞서 적힌 행은 사전계획 거래(planned)로 낮춘다. 비고에 신탁·집합투자·투자일임 등이
  있으면 간접 보유로 보고 제외. 보고자 구분이 개인·일반 법인이 아니면(금융기관·연기금 등) 강도를 크게 낮춘다.
- 변동일은 장내 거래의 '결제일'(T+2)이다. 알림에 변동일을 그대로 보여 주고, 접수일보다 10일 넘게 오래된 거래는
  stale 로 표시해 강도를 절반으로 낮춘다.
- 신규보고·신규선임·증여·상속·주식매수선택권 등 장내 매매가 아닌 사유는 사용자의 원장에서 원천 행의 절반(13,601/26,703)을
  차지하는 잡음이라 'disclosure' 강도 0.05 로만 남긴다(기록은 남기되 알림은 되지 않게). 단, 장외매도·시간외매매(블록딜)처럼
  금액이 큰 장외 거래($1M 이상 또는 주요주주)는 'ownership_change' 로 올린다.
"""
from __future__ import annotations

import html as _html
import io
import json
import math
import os
import re
import time
import unicodedata
import urllib.parse
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from .. import net
from ..analyze import insider as INS
from ..models import KIND_FILING, KIND_INSIDER, TIER_OFFICIAL, UTC, Item, from_iso, to_iso
from ..timeutil import KST
from .base import Collector, RunContext
from .feeds import decode_xml

# 연구 노트 권고: 호스트당 1초 이상 간격(설정에서 이미 정했으면 그 값을 존중한다).
net.HOST_MIN_INTERVAL.setdefault("dart.fss.or.kr", 1.0)
net.HOST_MIN_INTERVAL.setdefault("kind.krx.co.kr", 1.0)

DART_LIST_URL = "https://dart.fss.or.kr/dsac001/mainO.do?selectDate=%s&currentPage=%d&maxResults=100"
DART_CORP_URL = "https://dart.fss.or.kr/corp/searchExistAll.ax?textCrpNm=%s"
DART_MAIN_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=%s"          # 사람이 여는 링크(알림에 넣는다)
DART_VIEWER_URL = "https://dart.fss.or.kr/report/viewer.do?"
KIND_LIST_URL = "https://kind.krx.co.kr/disclosure/details.do"
KIND_LIST_REFERER = "https://kind.krx.co.kr/disclosure/details.do?method=searchDetailsMain"
KIND_VIEW_URL = "https://kind.krx.co.kr/common/disclsviewer.do?method=search&acptno=%s"
KIND_CONTENTS_URL = "https://kind.krx.co.kr/common/disclsviewer.do?method=searchContents&docNo=%s"
OPENDART_DOC_URL = "https://opendart.fss.or.kr/api/document.xml?"
OPENDART_MAJOR_URL = "https://opendart.fss.or.kr/api/majorstock.json?"

SEED_CORP_MAP = {"005930": "00126380", "000660": "00164779"}   # 실제 호출로 확인된 값
STATE_KEY = "kr_disclosure:state"
CORP_MAP_KEY = "dart_corp_map"

REMINDER_BUY = "참고: 본인 검증에서 내부자 매수 추종은 비용 후 우위가 확인되지 않음"
REMINDER_SELL = "참고: 내부자 매도는 매수보다 정보가치가 낮음(세금·분산 목적이 많음)"

BLOCK_RE = re.compile(r"접속이 차단|비정상적인 접근|Too Many Requests|Web firewall security policies", re.I)
TRUST_RE = re.compile(r"신탁|집합투자|투자일임|수탁|펀드|특수관계인합산|공동보유|공동명의|명의신탁|사전계획|매매계획|거래계획|자동매매")
ORDINARY_CORP_KINDS = ("국내법인", "외국법인", "법인(국내)", "법인(외국)", "일반법인", "기타법인")

FAMILY_OWN, FAMILY_PLAN, FAMILY_MAJOR = "own", "plan", "major"
FAMILY_RULES: List[Tuple[str, str]] = [
    ("소유상황보고서", FAMILY_OWN),
    ("거래계획보고서", FAMILY_PLAN),
    ("대량보유상황보고서", FAMILY_MAJOR),
]
NOISE_RE = re.compile(r"가격제한폭확대요건도달|배당락|권리락|기준가격안내")

# (패턴, event_hint, polarity_hint, magnitude_hint) — 모듈 맨 위 표와 같은 순서.
TITLE_RULES: List[Tuple[str, str, Optional[float], Optional[float]]] = [
    (r"자기주식(취득|처분)결과보고서|취득상황보고서|만기전사채취득", "disclosure", None, 0.1),
    (r"자기주식처분결정", "buyback", -0.5, 0.3),
    (r"신탁계약해지결정", "buyback", -0.3, 0.25),
    (r"자기주식취득결정|자기주식취득신탁계약체결결정|주식소각결정|자기주식소각", "buyback", 1.0, None),
    (r"배당결정|분기배당|중간배당", "buyback", 1.0, 0.3),
    (r"유무상증자결정|유상증자결정|유상증자또는주식관련사채", "issuance", -1.0, None),
    (r"무상증자결정", "issuance", 0.5, 0.4),
    (r"전환사채|신주인수권부사채|교환사채", "issuance", -0.7, None),
    (r"감자결정", "disclosure", -0.7, 0.5),
    (r"주식분할결정|주식병합결정", "disclosure", None, 0.3),
    (r"실적공시예고", "disclosure", None, 0.1),
    (r"영업\(잠정\)실적|잠정실적|매출액또는손익구조", "earnings", None, None),
    (r"영업실적등에대한전망|실적전망", "guidance", None, None),
    (r"공급계약해지", "supply_contract", -0.6, None),
    (r"공급계약체결", "supply_contract", 0.6, None),
    (r"신규시설투자", "customer_capex", 1.0, None),
    (r"풍문또는보도에대한해명|조회공시", "disclosure", None, None),
    (r"타법인주식및출자증권(취득|처분|양수|양도)결정|합병|분할|영업양[수도]|주식의?포괄적교환|주식교환|공개매수", "mna", None, None),
    (r"대표이사.*변경|대표집행임원.*변경", "mgmt_change", None, None),
    (r"최대주주변경을수반하는", "ownership_change", None, 0.4),
    (r"최대주주변경", "ownership_change", None, 0.7),
    (r"소송등의제기|소송등의판결|횡령|배임|회생절차|파산신청|벌금등의부과", "litigation", None, None),
    (r"(거래정지|관리종목|투자경고종목|투자위험종목|투자주의종목|단기과열종목|공매도과열종목).*해제", "disclosure", 0.3, 0.3),
    (r"거래정지|관리종목지정|상장폐지|불성실공시법인지정|상장적격성", "disclosure", -0.8, 0.7),
    (r"투자경고종목|투자위험종목|투자주의종목|단기과열종목|공매도과열종목", "disclosure", -0.3, 0.35),
    (r"기업가치제고계획", "disclosure", 0.3, 0.3),
    (r"생산중단|영업정지|재해발생", "disclosure", -0.7, 0.6),
]
_TITLE_RULES_C = [(re.compile(p), ev, pol, mag) for p, ev, pol, mag in TITLE_RULES]
ROUTINE_MAGNITUDE = 0.1
CORRECTION_MAGNITUDE = 0.1
_CORRECTION_RE = re.compile(r"^\s*[\[(]([^\])]*정정[^\])]*)[\])]\s*")
_DOTS_RE = re.compile("[\u318d\u119e\u00b7\u30fb\u2027\u2022\u2219\u22c5\uff65]")


# ───────────────────────────── 문자열·숫자·날짜 도우미 ─────────────────────────────

def _clean(s: Any) -> str:
    # NFKC 는 공시 제목의 가운뎃점 'ㆍ'(U+318D)을 조합용 자모 U+119E 로 바꾼다. 화면(메일·카카오톡)에서 깨져 보일 수
    # 있으므로 원래 글자로 되돌린다(비교는 _tkey 가 점을 모두 지우고 하므로 영향 없음).
    return " ".join(unicodedata.normalize("NFKC", str(s or "")).replace("\u119e", "\u318d").split())


def _norm(s: Any) -> str:
    return re.sub(r"\s+", "", _clean(s)).upper()


def _tkey(title: str) -> str:
    """제목 비교용 키: 공백과 가운뎃점(ㆍ·)을 지운다."""
    return _DOTS_RE.sub("", re.sub(r"\s+", "", unicodedata.normalize("NFKC", title or "")))


def signed_int(s: Any) -> Optional[int]:
    v = _norm(s).replace(",", "").replace("△", "-").replace("▲", "-").replace("−", "-")
    if not re.fullmatch(r"[+-]?\d+(?:\.0+)?", v):
        return None
    return int(Decimal(v))


def iso_date(s: Any) -> str:
    """'2026년 11월 23일' / '2026.11.23' / '20261123' → '2026-11-23'. 실패하면 ''."""
    nums = re.findall(r"\d+", str(s or ""))
    if len(nums) == 1 and len(nums[0]) == 8:
        d = nums[0]
        nums = [d[:4], d[4:6], d[6:]]
    if len(nums) != 3:
        return ""
    try:
        return date(int(nums[0]), int(nums[1]), int(nums[2])).isoformat()
    except ValueError:
        return ""


def parse_price(s: Any, shares: Optional[int] = None) -> Optional[float]:
    """취득/처분 단가 칸. 확실히 읽히는 경우에만 값을 돌려준다(extract.py 의 price() 와 같은 규칙)."""
    raw = _clean(s)
    try:
        if "주" in raw and ":" in raw:
            number = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
            tranche = re.compile(r"(" + number + r")\s*주\s*:\s*(" + number + r"(?:\.[0-9]+)?)\s*(?:원)?")
            fills = tranche.findall(raw)
            remainder = tranche.sub("", raw)
            if fills and shares and re.fullmatch(r"[\s,;/+]*", remainder):
                vals = [(int(q.replace(",", "")), Decimal(v.replace(",", ""))) for q, v in fills]
                if all(q > 0 and v > 0 for q, v in vals) and sum(q for q, _ in vals) == shares:
                    return float(sum(q * v for q, v in vals) / shares)
            return None
        if re.search(r"\d\s+\d", raw):
            return None
        if any("," in it and not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+", it) for it in re.findall(r"[0-9][0-9,]*", raw)):
            return None
        v = _norm(s).replace(",", "")
        m = re.fullmatch(r"(?:취득|처분|@)?\(?[₩￦]?([0-9]+(?:\.[0-9]+)?)\)?(?:\(원\)|원)?\(?(?:원)?\)?", v)
        if m and Decimal(m.group(1)) > 0:
            return float(m.group(1))
        pair = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:원)?\(([0-9]+(?:\.[0-9]+)?)(?:원)?\)(?:원)?", v)
        if pair and shares:
            first, second = Decimal(pair.group(1)), Decimal(pair.group(2))
            if min(first, second) > 0:
                units = set(unit for total, unit in ((first, second), (second, first)) if total == shares * unit)
                if len(units) == 1:
                    return float(units.pop())
    except (InvalidOperation, ValueError, ZeroDivisionError):
        return None
    return None


def fmt_krw(v: float) -> str:
    v = float(v)
    a = abs(v)
    if a >= 1e12:
        return "%.2f조원" % (v / 1e12)
    if a >= 1e8:
        return "%.1f억원" % (v / 1e8)
    if a >= 1e4:
        return "%s만원" % format(int(round(v / 1e4)), ",")
    return "%s원" % format(int(round(v)), ",")


def fmt_usd(v: float) -> str:
    a = abs(v)
    if a >= 1e9:
        return "$%.2fB" % (v / 1e9)
    if a >= 1e6:
        return "$%.1fM" % (v / 1e6)
    return "$%.0fK" % (v / 1e3)


def _fmt_num(v: Optional[float]) -> str:
    if v is None:
        return "-"
    return format(int(round(v)), ",")


def _days_between(d0: str, d1: str) -> int:
    try:
        return (date.fromisoformat(d1) - date.fromisoformat(d0)).days
    except ValueError:
        return 0


def _signed(v: Optional[int]) -> str:
    return "-" if v is None else format(int(v), "+,d")


def _reason_qty(o: Dict[str, Any]) -> str:
    """'신규보고(+) +487주'. 수량 칸이 비어 있으면('-') 사유만 적는다."""
    reason = o.get("reason") or "사유 미기재"
    return reason if o.get("delta") is None else "%s %s주" % (reason, _signed(o["delta"]))


def kst_to_utc(day: str, hm: str = "") -> Optional[datetime]:
    """'2026-11-27' 또는 '2026.11.27' + 'HH:MM' (KST) → UTC aware datetime."""
    d = iso_date(day)
    if not d:
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d\d)\s*", hm or "")
    hh, mm = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    try:
        return datetime(int(d[:4]), int(d[5:7]), int(d[8:10]), hh, mm, tzinfo=KST).astimezone(UTC)
    except ValueError:
        return None


def person_name(doc_name: Any, list_filer: Any = "") -> str:
    """보고서 본문의 성명을 알림용으로. '곽 동 신'처럼 글자 사이를 띄운 표기는 붙이고, 목록의 제출인과 같으면 그 표기를 쓴다."""
    n = _clean(doc_name)
    filer = _clean(list_filer)
    if not n:
        return filer
    if re.fullmatch(r"(?:[가-힣]\s)+[가-힣]", n):
        n = n.replace(" ", "")
    if filer and _norm(n) == _norm(filer):
        return filer
    return n


def clean_role(role: Any, corp_names: Tuple[str, ...] = ()) -> str:
    """직위명 칸. '-' 는 빈 값으로, '한미반도체 회장'처럼 회사명이 앞에 붙은 표기는 회사명을 뗀다(제목에 회사명이 두 번 나오지 않게)."""
    r = _clean(role)
    if r in ("-", ""):
        return ""
    for c in corp_names:
        c = _clean(c)
        if c and r.startswith(c) and len(r) > len(c):
            rest = r[len(c):].strip()
            if rest:
                return rest
    return r


def _filer_key(name: str) -> str:
    v = _norm(name)
    for junk in ("주식회사", "(주)", "㈜", "유한회사", "(유)"):
        v = v.replace(junk, "")
    return v


# ───────────────────────────── 목록 파서 ─────────────────────────────

_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_TAGS_RE = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    return _clean(_html.unescape(_TAGS_RE.sub(" ", fragment.replace("&cr;", " "))))


def parse_dart_list(page: str) -> Tuple[List[Dict[str, str]], int, int]:
    """mainO.do 한 쪽 → (행 목록, 현재 쪽, 전체 쪽). 행: rcp_no, time, date, corp_code, corp_name, title, filer."""
    rows: List[Dict[str, str]] = []
    for tr in _TR_RE.findall(page):
        m = re.search(r'rcpNo=(\d{14})"[^>]*>(.*?)</a>', tr, re.S)
        if not m:
            continue
        corp = re.search(r"openCorpInfoNew\('(\d+)'[^>]*>\s*(.*?)\s*</a>", tr, re.S)
        tm = re.search(r"<td>\s*(\d\d:\d\d)\s*</td>", tr)
        day = re.search(r"<td>\s*(\d{4}\.\d\d\.\d\d)\s*</td>", tr)
        filer = re.search(r'<td class="tL ellipsis" title="([^"]*)">', tr)
        rows.append({
            "rcp_no": m.group(1),
            "title": _text(m.group(2)),
            "corp_code": corp.group(1) if corp else "",
            "corp_name": _text(corp.group(2)) if corp else "",
            "time": tm.group(1) if tm else "",
            "date": iso_date(day.group(1)) if day else "",
            "filer": _clean(_html.unescape(filer.group(1))) if filer else "",
        })
    pg = re.search(r"\[(\d+)/(\d+)\]\s*\[총\s*([\d,]+)건\]", page)
    return rows, (int(pg.group(1)) if pg else 1), (int(pg.group(2)) if pg else 1)


def parse_kind_list(page: str) -> Tuple[List[Dict[str, str]], int]:
    """KIND details.do 응답 → (행 목록, 전체 건수). 행: acptno, dt('YYYY-MM-DD HH:MM' KST), company, title, filer, code5."""
    rows: List[Dict[str, str]] = []
    for tr in _TR_RE.findall(page):
        a = re.search(r"openDisclsViewer\('(\d+)'", tr)
        if not a:
            continue
        cells = [_text(c) for c in re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S | re.I)]
        if len(cells) < 5 or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", cells[1]):
            continue
        code = re.search(r"companysummary_open\('(\w+)'", tr)
        rows.append({
            "acptno": a.group(1), "dt": cells[1], "company": cells[2], "title": cells[3], "filer": cells[4],
            "code5": code.group(1) if code else "",
        })
    tot = re.search(r"전체\s*<em>([\d,]+)</em>건", page)
    return rows, (int(tot.group(1).replace(",", "")) if tot else len(rows))


def classify_title(title: str) -> Dict[str, Any]:
    """공시 제목 → {event, polarity, magnitude, family, correction, skip, base}. 모듈 맨 위 표를 따른다."""
    raw = _clean(title)
    correction = False
    base = raw
    while True:
        m = _CORRECTION_RE.match(base)
        if not m:
            break
        correction = True
        base = base[m.end():]
    key = _tkey(base)
    out: Dict[str, Any] = {"event": "disclosure", "polarity": None, "magnitude": ROUTINE_MAGNITUDE, "family": "",
                           "correction": correction, "skip": False, "base": base, "routine": True}
    for pat, fam in FAMILY_RULES:
        if pat in key:
            out["family"] = fam
            out["routine"] = False
            return out
    if NOISE_RE.search(key):
        out["skip"] = True
        return out
    for rx, ev, pol, mag in _TITLE_RULES_C:
        if rx.search(key):
            out.update(event=ev, polarity=pol, magnitude=mag, routine=(mag is not None and mag <= ROUTINE_MAGNITUDE))
            break
    if not out["routine"] and re.search(r"철회|취소", key):
        out["polarity"] = None if out["polarity"] is None else -0.5 * out["polarity"]
        out["magnitude"] = 0.3
    if correction:
        out["magnitude"] = CORRECTION_MAGNITUDE
    return out


# ───────────────────────────── 원문(상세) 파서 ─────────────────────────────

_TABLE_RE = re.compile(r"<table(?![\w-])[^>]*>(.*?)</table\s*>", re.S | re.I)
_CELL_RE = re.compile(r"<(t[dheu])(?![\w-])([^>]*)>(.*?)</\1\s*>", re.S | re.I)
_KEYATTR_RE = re.compile(r"\bA(?:CODE|UNIT)\s*=\s*[\"']([^\"']+)[\"']", re.I)
_STRIP_RE = re.compile(r"<(style|script)\b.*?</\1\s*>|<!--.*?-->", re.S | re.I)
_XML_TAG = {"RPT_RSN": "reason", "MDF_DM": "trade", "STR_KND": "class", "BFR_STK_CNT": "before", "MDF_STK_CNT": "delta",
            "AFR_STK_CNT": "after", "ACI_AMT2": "price", "RMK": "note", "TRD_PLN_RD": "plan"}
_ROW_KEYS = ("reason", "trade", "class", "before", "delta", "after", "price", "note", "plan")


def doc_tables(text: str) -> List[List[List[Tuple[str, str]]]]:
    """DART 서식(XML 원문이든 HTML 뷰어든)의 표 → 표[행[(칸 글, ACODE/AUNIT 키)]]. lxml 없이 정규식만 쓴다."""
    text = _STRIP_RE.sub(" ", text)
    tables = []
    for tb in _TABLE_RE.findall(text):
        rows = []
        for tr in _TR_RE.findall(tb):
            cells = []
            for _tag, attrs, inner in _CELL_RE.findall(tr):
                k = _KEYATTR_RE.search(attrs)
                cells.append((_text(inner), k.group(1).upper() if k else ""))
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def _identity(tables: List[List[List[Tuple[str, str]]]]) -> Dict[str, str]:
    """보고자·발행회사 칸. 생년월일·주소·연락처는 필요 없으므로 읽지 않는다."""
    out = {"name": "", "kind": "", "reg": "", "role": "", "major": "", "stock_code": "", "shares_out": "", "duty_date": "",
           "plan_start": ""}
    by_key = {"IFR_NM": "name", "IFR_TP": "kind", "STF_RYN": "reg", "STF_PSM": "role", "MAIN_SH": "major",
              "CRP_CD": "stock_code", "FLT_SUM": "shares_out", "RPT_RSP_DT": "duty_date"}
    labels = (("보고자구분", "kind"), ("임원(등기여부)", "reg"), ("직위명", "role"), ("주요주주", "major"),
              ("회사코드", "stock_code"), ("발행주식총수", "shares_out"), ("보고의무발생일:", "duty_date"),
              ("거래시작일(결제일):", "plan_start"))
    for tb in tables:
        for row in tb:
            for txt, key in row:
                f = by_key.get(key)
                if f and not out[f]:
                    out[f] = txt
            ks = [_norm(c[0]) for c in row]
            for label, f in labels:
                if not out[f] and label in ks and ks.index(label) + 1 < len(row):
                    out[f] = row[ks.index(label) + 1][0]
            if not out["name"] and "성명(명칭)" in ks and "한글" in ks and ks.index("한글") + 1 < len(row):
                out["name"] = row[ks.index("한글") + 1][0]
    return out


def parse_ownership_doc(text: str) -> Optional[Dict[str, Any]]:
    """임원ㆍ주요주주 소유상황보고서 원문 → {'identity': {...}, 'rows': [세부변동내역 행]}. 표를 못 찾으면 None."""
    tables = doc_tables(text)
    rows: List[Dict[str, str]] = []
    found = False
    for tb in tables:
        keyed = [r for r in tb if any(k == "RPT_RSN" for _, k in r)]
        if keyed:                       # XML 원문: ACODE/AUNIT 속성으로 칸을 식별
            found = True
            for r in keyed:
                rows.append({_XML_TAG[k]: t for t, k in r if k in _XML_TAG})
            continue
        head = -1
        for i, r in enumerate(tb):
            joined = "".join(_norm(c[0]) for c in r)
            if "보고사유" in joined and "변동일" in joined:
                head = i
                break
        if head < 0:
            continue
        all_text = "".join(_norm(c[0]) for r in tb[head:head + 2] for c in r)
        if not ("증감" in all_text and "변동후" in all_text):
            continue
        found = True
        for r in tb[head + 1:]:        # HTML 뷰어: 머리글 아래 9칸 행
            first = _norm(r[0][0])
            if first in ("합계", "계", "변동전") or len(r) < 7:
                continue
            rows.append(dict(zip(_ROW_KEYS, [c[0] for c in r])))
    if not found:
        return None
    return {"identity": _identity(tables), "rows": rows}


def _future_days(filing_date: str, d: str) -> int:
    """d 가 접수일보다 며칠 뒤인가(달력일). 해석할 수 없으면 큰 값."""
    from datetime import date as _date

    try:
        a = _date(int(filing_date[:4]), int(filing_date[5:7]), int(filing_date[8:10]))
        b = _date(int(d[:4]), int(d[5:7]), int(d[8:10]))
    except (ValueError, IndexError):
        return 999
    return (b - a).days


def normalize_rows(rows: List[Dict[str, str]], filing_date: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """세부변동내역 행 → (장내 거래 목록, 그 밖의 행 목록). 규칙은 모듈 설명 참고."""
    trades: List[Dict[str, Any]] = []
    others: List[Dict[str, Any]] = []
    for r in rows:
        reason_raw = _clean(r.get("reason"))
        reason = _norm(reason_raw).replace("−", "-")
        d = iso_date(r.get("trade", ""))
        diff = signed_int(r.get("delta"))
        before = signed_int(r.get("before"))
        after = signed_int(r.get("after"))
        note = _norm(r.get("note"))
        cls = _norm(r.get("class"))
        plan = iso_date(r.get("plan", ""))
        price = parse_price(r.get("price"), abs(diff)) if diff else None
        base = {"reason": reason_raw, "date": d, "cls": _clean(r.get("class")), "delta": diff, "before": before,
                "after": after, "price": price, "plan": plan}
        act = re.fullmatch(r"장내(매수|매도)(?:\(([+-])\))?", reason)
        why = ""
        side = ""
        if not act:
            why = "reason"
        else:
            side = "buy" if act.group(1) == "매수" else "sell"
            if cls != "보통주":
                why = "class"
            elif TRUST_RE.search(note):
                why = "indirect"
            elif not d or (filing_date and _future_days(filing_date, d) > 4):
                # 변동일은 결제일(T+2)이라 접수일보다 며칠 뒤일 수 있다. 그보다 먼 미래 일자만 오기입으로 본다.
                why = "date"
            elif diff is None or diff == 0 or (side == "buy" and diff < 0) or (side == "sell" and diff > 0):
                why = "quantity"
            elif act.group(2) and act.group(2) != ("+" if side == "buy" else "-"):
                why = "sign"
            elif after is not None and (after < 0 or (before is not None and before >= 0 and after != before + diff)):
                why = "holdings"
        if why:
            base["why"] = why
            others.append(base)
            continue
        # 사전계획: 계획 보고일이 변동일보다 앞서야 한다(보고서 작성일을 그대로 적어 넣은 오기입이 실제로 있다).
        base.update(side=side, shares=abs(int(diff or 0)), planned=bool(plan and plan < d), plan_suspect=bool(plan and plan >= d))
        trades.append(base)
    return trades, others


def parse_plan_doc(text: str) -> Optional[Dict[str, Any]]:
    """임원ㆍ주요주주 거래계획보고서 원문 → {'identity', 'purpose', 'ratio', 'rows': [거래계획 행]}. 없으면 None."""
    tables = doc_tables(text)
    rows: List[Dict[str, Any]] = []
    purpose = ""
    ratio: Optional[float] = None
    for tb in tables:
        head = ["".join(_norm(c[0]) for c in r) for r in tb[:2]]
        h0 = head[0] if head else ""
        if h0 == "거래목적" and len(tb) > 1 and not purpose:
            purpose = tb[1][0][0]
        elif "거래개시일" in h0 and "거래방법" in h0:
            for r in tb[1:]:
                c = [x[0] for x in r]
                if len(c) < 8 or not iso_date(c[0]):
                    continue
                shares = signed_int(c[5])
                method = _clean(c[3])
                mk = _norm(method).replace("−", "-")
                side = "sell" if ("매도" in mk or "(-)" in mk) else ("buy" if ("매수" in mk or "(+)" in mk) else "")
                price = parse_price(c[6], abs(shares) if shares else None)
                amount = signed_int(c[7])
                if amount is None and price and shares:
                    amount = int(round(price * abs(shares)))
                rows.append({"start": iso_date(c[0]), "end": iso_date(c[1]), "days": _clean(c[2]), "method": method,
                             "cls": _clean(c[4]), "shares": abs(shares) if shares else 0, "price": price,
                             "amount": abs(amount) if amount else 0, "side": side})
        elif any("거래비율" in h for h in head) and ratio is None:
            for r in tb[1:]:
                try:
                    ratio = float(_norm(r[-1][0]).replace(",", "").replace("%", ""))
                    break
                except ValueError:
                    continue
    if not rows:
        return None
    return {"identity": _identity(tables), "purpose": _clean(purpose), "ratio": ratio, "rows": rows}


def parse_viewer_tree(main_html: str, rcp_no: str) -> Dict[str, str]:
    """DART main.do 의 목차 JS → {공백 없는 절 제목: viewer.do URL}. 목차가 없는 단일 문서는 {'(single)': url}."""
    parts: Dict[str, str] = {}
    for block in re.split(r"(?=node\d+\[.text.\]\s*=)", main_html):
        attrs = dict(re.findall(r"""node\d+\[['"](text|rcpNo|dcmNo|eleId|offset|length|dtd)['"]\]\s*=\s*['"]([^'"]+)""", block))
        label = re.sub(r"\s+", "", _html.unescape(attrs.pop("text", "")))
        if len(attrs) == 6 and label:
            parts[label] = DART_VIEWER_URL + urllib.parse.urlencode(attrs)
    if not parts:
        flat = re.search(
            r"viewDoc\(\s*[\"']" + re.escape(rcp_no) + r"[\"']\s*,\s*[\"'](\d+)[\"']\s*,\s*[\"']([^\"']*)[\"']\s*,\s*[\"']([^\"']*)[\"']"
            r"\s*,\s*[\"']([^\"']*)[\"']\s*,\s*[\"']([^\"']+)[\"']", main_html)
        if flat:
            parts["(single)"] = DART_VIEWER_URL + urllib.parse.urlencode(
                {"rcpNo": rcp_no, "dcmNo": flat.group(1), "eleId": flat.group(2), "offset": flat.group(3),
                 "length": flat.group(4), "dtd": flat.group(5)})
    return parts


def parse_kind_docno(viewer_html: str) -> str:
    m = re.search(r"<option[^>]*value=['\"](\d{8,})\|", viewer_html)
    return m.group(1) if m else ""


def parse_kind_setpath(contents_html: str) -> str:
    m = re.search(r"setPath\(\s*['\"][^'\"]*['\"]\s*,\s*['\"](https://kind\.krx\.co\.kr/[^'\"]+)['\"]", contents_html)
    return m.group(1) if m else ""


def extract_opendart_zip(body: bytes, rcp_no: str = "") -> Tuple[Optional[str], str, str]:
    """document.xml 응답 → (원문 XML 글, 상태코드, 메시지). 오류는 HTTP 200 + XML 로 오므로 'PK' 여부부터 본다."""
    if body[:2] != b"PK":
        t = body[:2000].decode("utf-8", "replace")
        st = re.search(r"<status>\s*(\w+)\s*</status>", t)
        msg = re.search(r"<message>\s*(.*?)\s*</message>", t, re.S)
        return None, (st.group(1) if st else "?"), (_clean(msg.group(1)) if msg else "")
    try:
        zf = zipfile.ZipFile(io.BytesIO(body))
        infos = [i for i in zf.infolist() if i.filename.lower().endswith(".xml") and i.file_size <= 20 * 1024 * 1024]
        if not infos:
            return None, "?", "zip 안에 XML 이 없음"
        infos.sort(key=lambda i: (i.filename != rcp_no + ".xml", -i.file_size))
        return decode_xml(zf.read(infos[0])), "000", ""
    except (zipfile.BadZipFile, OSError, KeyError) as e:
        return None, "?", "zip 해제 실패: %s" % type(e).__name__


# ───────────────────────────── 수집기 ─────────────────────────────

class _Blocked(Exception):
    pass


class _Run:
    """한 번의 실행 동안만 쓰는 상태."""

    def __init__(self, ctx: RunContext, st: Dict[str, Any]):
        self.ctx = ctx
        self.st = st
        self.blocked = set()            # 이번 실행에서 더 부르지 않을 호스트
        self.warns: List[str] = []
        self.details_left = 0
        self.kind_rows: Dict[str, List[Dict[str, str]]] = {}   # 자산 id → KIND 행(지분공시 포함 전부)
        self.kind_ok = False
        self.dart_ok = False
        self.api_key = ""
        self.api_off = False
        self.new_nodetail = 0

    def warn(self, msg: str) -> None:
        if msg not in self.warns:
            self.warns.append(msg)


class KrDisclosureCollector(Collector):
    name = "kr_disclosure"
    interval_min = 10

    # ---- 설정 ----
    def _opt(self, ctx: RunContext, key: str, default: Any) -> Any:
        return ctx.cfg.get("collectors.%s.%s" % (self.name, key), default)

    # ---- HTTP ----
    def _http(self, run: _Run, url: str, fields: Optional[Dict[str, str]] = None, headers: Optional[Dict[str, str]] = None,
              timeout: float = 20.0) -> net.Response:
        host = urllib.parse.urlsplit(url).netloc.lower()
        if host in run.blocked:
            raise _Blocked(host)
        data = None
        hdrs = dict(headers or {})
        if fields is not None:
            data = urllib.parse.urlencode(fields).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")
        resp = None
        for attempt in (0, 1):
            try:
                resp = net.fetch(url, data=data, headers=hdrs, method="POST" if data is not None else None, timeout=timeout, retries=0)
                break
            except net.FetchError as e:
                if e.status in (403, 429):          # 차단 신호: 재시도하지 않고 한동안 쉰다
                    self._block(run, host, "HTTP %s" % e.status)
                    raise _Blocked(host)
                if e.status is None and attempt == 0:
                    time.sleep(1.5)
                    continue
                raise
        assert resp is not None
        if len(resp.body) < 8000 and BLOCK_RE.search(resp.text()[:8000]):
            self._block(run, host, "차단 안내 페이지")
            raise _Blocked(host)
        return resp

    def _block(self, run: _Run, host: str, why: str) -> None:
        run.blocked.add(host)
        minutes = float(self._opt(run.ctx, "block_backoff_min", 120))
        run.st.setdefault("blocked", {})[host] = to_iso(run.ctx.now + timedelta(minutes=minutes))
        run.warn("%s 가 요청을 막음(%s) — %d분간 이 호스트 수집을 쉽니다" % (host, why, int(minutes)))

    # ---- 상태 ----
    def _load_state(self, ctx: RunContext) -> Dict[str, Any]:
        st = ctx.store.kv_get(STATE_KEY, None)
        if not isinstance(st, dict):
            st = {}
        for k in ("dart_seen", "filings", "blocked"):
            if not isinstance(st.get(k), dict):
                st[k] = {}
        return st

    def _save_state(self, ctx: RunContext, st: Dict[str, Any], today: date) -> None:
        keep_seen = (today - timedelta(days=6)).isoformat()
        st["dart_seen"] = {d: v for d, v in st["dart_seen"].items() if d >= keep_seen}
        keep = (today - timedelta(days=int(self._opt(ctx, "state_keep_days", 10)))).isoformat()
        st["filings"] = {k: v for k, v in st["filings"].items() if v.get("date", "") >= keep}
        now_iso = to_iso(ctx.now)
        st["blocked"] = {h: u for h, u in st["blocked"].items() if u > now_iso}
        ctx.store.kv_set(STATE_KEY, st)

    @staticmethod
    def _check_days(last_day: Optional[str], today: date, lookback: int) -> List[str]:
        """확인할 KST 날짜(오름차순). 그날의 첫 실행이면 직전 영업일도 다시 본다(늦게 접수된 공시·잠든 사이의 공백).

        처음 실행이면 오늘 + 직전 영업일 1일, 공백이 길었으면 마지막 실행일까지 거슬러 가되 lookback 영업일을 넘지 않는다.
        """
        days = [today.isoformat()]
        if last_day == today.isoformat():
            return days
        d = today
        n = 0
        while n < max(1, lookback):
            d -= timedelta(days=1)
            if d.weekday() >= 5:
                continue
            n += 1
            if last_day and d.isoformat() < last_day:
                break
            days.append(d.isoformat())
            if not last_day:
                break
        return sorted(days)

    # ---- 진입점 ----
    def collect(self, ctx: RunContext, today: Any = None) -> List[Item]:
        """today: 시험용 훅('YYYY-MM-DD' 또는 date). 주면 그 날짜를 'KST 오늘'로 보고 시간대 제한을 무시한다."""
        kst_now = ctx.now.astimezone(KST)
        if today is not None:
            today_d = today if isinstance(today, date) else date.fromisoformat(str(today))
        else:
            today_d = kst_now.date()
            if not self._opt(ctx, "always", False):
                if kst_now.weekday() >= 5 or not (7 <= kst_now.hour < 21):
                    return []
        assets = [a for a in ctx.cfg.watched_assets() if a.get("market") == "KR" and re.fullmatch(r"\d{6}", str(a.get("id", "")))]
        if not assets:
            return []

        st = self._load_state(ctx)
        run = _Run(ctx, st)
        now_iso = to_iso(ctx.now)
        run.blocked = set(h for h, until in st["blocked"].items() if until > now_iso)
        run.api_key = (ctx.secret("dart_api_key") or os.environ.get("DART_API_KEY") or "").strip()
        # 한 번에 읽을 원문 수. 공식 API(키 있음)는 넉넉히, 키 없이 KIND 본문을 읽을 때는 공시 1건당 요청 3회라 적게 잡는다
        # (KIND 가 막히면 Source A 까지 쉬게 되므로). 남은 공시는 'pending' 으로 두고 다음 실행에서 이어 읽는다.
        run.details_left = int(self._opt(ctx, "max_details_per_run", 20 if run.api_key else 6))
        lookback = int(self._opt(ctx, "lookback_days", 2))
        today_s = today_d.isoformat()

        items: List[Item] = []
        try:
            kind_days = self._check_days(st.get("last_day_kind"), today_d, lookback)
            dart_days = self._check_days(st.get("last_day_dart"), today_d, lookback)
            pending_days = [f.get("date", today_s) for f in st["filings"].values() if f.get("status") in ("new", "pending")]
            kind_from = min(kind_days + [d for d in pending_days if d])
            items += self._collect_kind(run, assets, kind_from, today_s)
            if run.kind_ok:
                st["last_day_kind"] = today_s
            self._scan_dart(run, assets, dart_days)
            if run.dart_ok:
                st["last_day_dart"] = today_s
                st["dart_fail_since"] = ""
            else:
                st["dart_fail_since"] = st.get("dart_fail_since") or now_iso
                self._kind_fallback(run, assets, kind_from)
            self._process_filings(run)
            emit_from = (today_d - timedelta(days=max(1, int(self._opt(ctx, "reemit_days", 1))))).isoformat()
            items += self._emit_filings(run, min([emit_from] + dart_days))
        finally:
            self._save_state(ctx, st, today_d)
            for w in run.warns:
                ctx.warn(w)
        return items

    # ---- Source A: KIND ----
    def _collect_kind(self, run: _Run, assets: List[Dict[str, Any]], from_day: str, to_day: str) -> List[Item]:
        ctx = run.ctx
        out: List[Item] = []
        ok = 0
        for a in assets:
            code = a["id"]
            fields = {
                "method": "searchDetailsSub", "fromDate": from_day, "toDate": to_day, "currentPageSize": "100", "pageIndex": "1",
                "repIsuSrtCd": "A" + code, "searchCodeType": "number", "forward": "details_sub", "orderMode": "1", "orderStat": "D",
            }
            try:
                page = self._http(run, KIND_LIST_URL, fields, headers={"Referer": KIND_LIST_REFERER}).text("utf-8")
            except _Blocked:
                break
            except net.FetchError as e:
                run.warn("KIND 공시 목록 실패(%s): HTTP %s" % (code, e.status))
                continue
            rows, total = parse_kind_list(page)
            rows = [r for r in rows if not r["code5"] or r["code5"] == code[:5]]
            if total > len(rows) and len(rows) >= 100:
                run.warn("KIND %s 공시가 100건을 넘어 일부만 읽음(%d/%d)" % (code, len(rows), total))
            ok += 1
            run.kind_rows[code] = rows
            for r in rows:
                it = self._kind_item(ctx, a, r)
                if it is not None:
                    out.append(it)
        run.kind_ok = ok == len(assets)
        return out

    def _kind_item(self, ctx: RunContext, asset: Dict[str, Any], row: Dict[str, str]) -> Optional[Item]:
        cls = classify_title(row["title"])
        if cls["skip"] or cls["family"]:
            return None             # 지분공시 3종은 Source B(DART)가 맡는다
        pub = kst_to_utc(row["dt"][:10], row["dt"][11:])
        if pub is None:
            return None
        spec = ctx.cfg.event_types.get(cls["event"], {})
        label = spec.get("label", "공시")
        bits = ["KIND 접수 %s KST" % row["dt"], "제출인 %s" % row["filer"]]
        if cls["correction"]:
            bits.insert(0, "정정 공시 — 기존 공시의 수정본이라 새 신호로 보지 않음")
        elif cls["routine"]:
            bits.insert(0, "일상 공시")
        else:
            bits.insert(0, "유형: %s" % label)
            if cls["event"] == "earnings":
                nums = re.findall(r"[-+]?\d[\d,.]*\s*(?:조|억|%)", row["title"])
                bits.append("수치: %s" % ", ".join(nums) if nums else "수치는 원문에서 확인")
            if "미확정" in row["title"]:
                bits.append("미확정 해명 — 재공시 예정")
        return Item(
            source="kind", kind=KIND_FILING, title="%s %s" % (ctx.cfg.asset_name(asset["id"]), _clean(row["title"])),
            url=KIND_VIEW_URL % row["acptno"], published_at=pub, summary=" · ".join(bits), lang="ko", tier=TIER_OFFICIAL,
            publisher="KIND", assets_hint=[asset["id"]], event_hint=cls["event"], polarity_hint=cls["polarity"],
            magnitude_hint=cls["magnitude"], uid=row["acptno"],
            extra={"acptno": row["acptno"], "filer": row["filer"], "correction": cls["correction"], "routine": cls["routine"]},
        )

    # ---- Source B: DART 목록 ----
    def _corp_map(self, run: _Run, assets: List[Dict[str, Any]]) -> Dict[str, str]:
        """corp_code → 종목코드. 종목코드→corp_code 는 kv 'dart_corp_map' 에 캐시한다."""
        ctx = run.ctx
        cached = ctx.store.kv_get(CORP_MAP_KEY, None)
        cmap: Dict[str, str] = dict(SEED_CORP_MAP)
        if isinstance(cached, dict):
            cmap.update({k: v for k, v in cached.items() if re.fullmatch(r"\d{8}", str(v))})
        changed = not isinstance(cached, dict)
        for a in assets:
            code = a["id"]
            if code in cmap:
                continue
            try:
                body = self._http(run, DART_CORP_URL % code).text("utf-8").strip()
            except (_Blocked, net.FetchError):
                run.warn("DART corp_code 조회 실패(%s) — 이 종목의 5%%ㆍ임원보고는 이번에 건너뜀" % code)
                continue
            if re.fullmatch(r"\d{8}", body):
                cmap[code] = body
                changed = True
            else:
                run.warn("DART corp_code 를 찾지 못함(%s)" % code)
        if changed:
            ctx.store.kv_set(CORP_MAP_KEY, cmap)
        ids = set(a["id"] for a in assets)
        return {corp: code for code, corp in cmap.items() if code in ids}

    def _scan_dart(self, run: _Run, assets: List[Dict[str, Any]], days: List[str]) -> None:
        st = run.st
        try:
            corp_to_asset = self._corp_map(run, assets)
        except Exception:
            corp_to_asset = {}
        if not corp_to_asset:
            return
        max_pages = int(self._opt(run.ctx, "dart_max_pages", 5))
        ok_days = 0
        for day in days:
            seen = set(st["dart_seen"].get(day, []))
            page_no = 1
            complete = False
            while page_no <= max_pages:
                url = DART_LIST_URL % (day.replace("-", "."), page_no)
                try:
                    rows, _cur, pages = parse_dart_list(self._http(run, url).text("utf-8"))
                except _Blocked:
                    break
                except net.FetchError as e:
                    run.warn("DART 5%%ㆍ임원보고 목록 실패(%s): HTTP %s" % (day, e.status))
                    break
                hit_seen = False
                for r in rows:
                    if r["rcp_no"] in seen:
                        hit_seen = True
                        continue
                    seen.add(r["rcp_no"])
                    asset = corp_to_asset.get(r["corp_code"])
                    if asset:
                        self._register(run, "dart", r["rcp_no"], asset, r["title"], r["filer"], r["date"] or day, r["time"])
                if hit_seen or page_no >= pages or not rows:
                    complete = True
                    break
                page_no += 1
            else:
                complete = True         # max_pages 까지 읽음
            if complete:
                # 끝까지 읽은 날만 '본 목록'을 남긴다. 중간에 실패한 날을 저장하면 다음 실행이 1쪽의 이미 본 행에서
                # 멈춰 버려 2쪽 이후(더 이른 시각의 공시)를 영영 놓친다. 이미 등록한 공시는 filings 에 남아 중복되지 않는다.
                st["dart_seen"][day] = sorted(seen)
                ok_days += 1
        run.dart_ok = ok_days == len(days)

    def _register(self, run: _Run, src: str, fid: str, asset: str, title: str, filer: str, day: str, hm: str) -> None:
        key = "%s:%s" % (src, fid)
        filings = run.st["filings"]
        if key in filings:
            return
        cls = classify_title(title)
        rec = {"src": src, "id": fid, "asset": asset, "title": _clean(title), "filer": _clean(filer), "date": day, "time": hm,
               "family": cls["family"], "correction": cls["correction"], "status": "new", "tries": 0, "detail": None}
        # 다른 원천으로 이미 내보낸 같은 공시면 중복으로 표시만 해 둔다.
        other = self._match(rec, [f for f in filings.values() if f["src"] != src and f.get("status") != "dup"])
        if other is not None:
            rec["status"] = "dup"
        filings[key] = rec

    @staticmethod
    def _minutes(day: str, hm: str) -> Optional[int]:
        m = re.fullmatch(r"(\d{1,2}):(\d\d)", hm or "")
        return int(m.group(1)) * 60 + int(m.group(2)) if m else None

    def _match(self, rec: Dict[str, Any], candidates: List[Dict[str, Any]], tol: int = 3) -> Optional[Dict[str, Any]]:
        """같은 공시(자산·종류·정정 여부·날짜가 같고 접수 시각이 tol 분 이내, 제출인 일치)를 찾는다.

        DART 와 KIND 의 접수 시각은 대부분 같은 분이지만 1분 어긋난 실제 사례가 있다(08:39 vs 08:40).
        """
        t0 = self._minutes(rec["date"], rec["time"])
        best = None
        for c in candidates:
            if c["asset"] != rec["asset"] or c["family"] != rec["family"] or c["date"] != rec["date"]:
                continue
            if bool(c.get("correction")) != bool(rec.get("correction")):
                continue
            if _filer_key(c["filer"]) != _filer_key(rec["filer"]):
                continue
            t1 = self._minutes(c["date"], c["time"])
            gap = abs(t0 - t1) if (t0 is not None and t1 is not None) else tol
            if gap <= tol and (best is None or gap < best[0]):
                best = (gap, c)
        return best[1] if best else None

    def _kind_family_recs(self, run: _Run, asset: str) -> List[Dict[str, Any]]:
        out = []
        for r in run.kind_rows.get(asset, []):
            cls = classify_title(r["title"])
            if cls["family"]:
                out.append({"src": "kind", "id": r["acptno"], "asset": asset, "title": r["title"], "filer": r["filer"],
                            "date": r["dt"][:10], "time": r["dt"][11:], "family": cls["family"], "correction": cls["correction"]})
        return out

    def _kind_fallback(self, run: _Run, assets: List[Dict[str, Any]], from_day: str) -> None:
        """DART 목록이 오래 실패할 때만 KIND 의 지분공시 행으로 대신한다."""
        since = run.st.get("dart_fail_since") or ""
        try:
            failing_min = (run.ctx.now - from_iso(since)).total_seconds() / 60.0 if since else 0.0
        except ValueError:
            failing_min = 0.0
        if failing_min < float(self._opt(run.ctx, "fallback_after_min", 60)):
            return
        n = 0
        for a in assets:
            for r in self._kind_family_recs(run, a["id"]):
                if r["date"] < from_day or ("kind:" + r["id"]) in run.st["filings"]:
                    continue
                self._register(run, "kind", r["id"], r["asset"], r["title"], r["filer"], r["date"], r["time"])
                n += 1
        if n:
            run.warn("DART 목록이 %d분째 실패 — KIND 목록으로 지분공시 %d건을 대신 읽음" % (int(failing_min), n))

    # ---- 상세 읽기 ----
    def _process_filings(self, run: _Run) -> None:
        ctx = run.ctx
        use_kind = bool(self._opt(ctx, "kind_detail", True))
        use_viewer = bool(ctx.cfg.get("dart.viewer_fallback", False))     # robots.txt Disallow 경로 — 기본 꺼짐
        max_tries = int(self._opt(ctx, "detail_max_tries", 3))
        give_up_h = float(self._opt(ctx, "detail_give_up_hours", 6))
        failed = 0
        todo = [f for f in run.st["filings"].values() if f.get("status") in ("new", "pending")]
        todo.sort(key=lambda f: (f["date"], f["time"]), reverse=True)        # 최신 공시부터
        for f in todo:
            if f["correction"] or f["family"] not in (FAMILY_OWN, FAMILY_PLAN, FAMILY_MAJOR):
                f["status"] = "done"
                continue
            if f["family"] == FAMILY_MAJOR:
                if run.api_key and not run.api_off and f["src"] == "dart":
                    f["detail"] = self._major_detail(run, f)
                f["status"] = "done"
                continue
            if not (run.api_key or use_kind or use_viewer):
                f["status"] = "nodetail"
                f["why"] = "nokey"
                run.new_nodetail += 1
                continue
            if run.details_left <= 0:
                f["status"] = "pending"      # 다음 실행에서 이어서
                continue
            run.details_left -= 1
            text = None
            src = ""
            try:
                if run.api_key and not run.api_off and f["src"] == "dart":
                    text, src = self._opendart_doc(run, f["id"]), "opendart"
                if not text and use_kind:
                    text, src = self._kind_doc(run, f), "kind_viewer"
                if not text and use_viewer and f["src"] == "dart":
                    text, src = self._dart_viewer_doc(run, f["id"]), "dart_viewer"
            except _Blocked:
                text = None
            except net.FetchError as e:
                run.warn("공시 원문 읽기 실패(%s): HTTP %s" % (f["id"], e.status))
                text = None
            detail = None
            if text:
                try:
                    detail = parse_plan_doc(text) if f["family"] == FAMILY_PLAN else parse_ownership_doc(text)
                except Exception as e:   # 서식이 다른 문서 하나가 전체를 막지 않게
                    run.warn("공시 원문 해석 실패(%s): %s" % (f["id"], type(e).__name__))
            if detail:
                if f["family"] == FAMILY_OWN:
                    trades, others = normalize_rows(detail.pop("rows"), f["date"])
                    detail["trades"], detail["others"] = trades, others
                detail["src"] = src
                f["detail"] = detail
                f["status"] = "done"
                continue
            # 실패: 다음 실행에서 다시 해 본다. 호스트가 막혀 시도조차 못 했으면 횟수는 세지 않되 오래되면 포기한다.
            filed = kst_to_utc(f["date"], f["time"]) or ctx.now
            age_h = (ctx.now - filed).total_seconds() / 3600.0
            if not run.blocked:
                f["tries"] = int(f.get("tries", 0)) + 1
            if f["tries"] >= max_tries or (run.blocked and age_h > give_up_h):
                f["status"] = "nodetail"
                f["why"] = "failed"
                failed += 1
            else:
                f["status"] = "pending"
        if failed:
            run.warn("임원ㆍ주요주주 보고 %d건의 원문을 읽지 못해 상세 없이 표시함" % failed)
        if run.new_nodetail:
            run.warn("DART 임원ㆍ주요주주 보고 %d건의 거래 상세를 읽지 못함 — OpenDART 인증키(무료)를 등록하면 "
                     "매수/매도·수량·단가가 표시됩니다(python3 -m radar setup)" % run.new_nodetail)

    def _opendart_doc(self, run: _Run, rcp_no: str) -> Optional[str]:
        """공식 API. 인증키가 URL 에 들어가므로 오류 메시지에 URL 을 절대 넣지 않는다."""
        url = OPENDART_DOC_URL + urllib.parse.urlencode({"crtfc_key": run.api_key, "rcept_no": rcp_no})
        try:
            resp = net.fetch(url, timeout=30, retries=1)
        except net.FetchError as e:
            run.warn("OpenDART document.xml 실패: HTTP %s" % e.status)
            return None
        text, status, msg = extract_opendart_zip(resp.body, rcp_no)
        if text is None:
            if status in ("010", "011", "012", "020", "021", "100", "101", "800", "900", "901"):
                run.api_off = True       # 키·한도·점검 문제: 이번 실행에서는 더 부르지 않는다
                run.warn("OpenDART 응답 %s %s — 이번 실행에서는 공식 API 를 쓰지 않음" % (status, msg))
            return None
        return text

    def _major_detail(self, run: _Run, f: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """대량보유 보고의 보유비율·증감(OpenDART majorstock.json, 키가 있을 때만)."""
        corp = ""
        cmap = run.ctx.store.kv_get(CORP_MAP_KEY, {}) or {}
        corp = cmap.get(f["asset"], SEED_CORP_MAP.get(f["asset"], ""))
        if not corp:
            return None
        url = OPENDART_MAJOR_URL + urllib.parse.urlencode({"crtfc_key": run.api_key, "corp_code": corp})
        try:
            j = json.loads(net.fetch(url, timeout=30, retries=1).text("utf-8"))
        except (net.FetchError, ValueError):
            run.warn("OpenDART majorstock.json 실패")
            return None
        return pick_majorstock(j, f["id"])

    def _kind_doc(self, run: _Run, f: Dict[str, Any]) -> Optional[str]:
        """KIND 공시뷰어 본문(요청 3회). DART 행이면 같은 공시의 KIND 접수번호를 먼저 찾는다."""
        acptno = f["id"] if f["src"] == "kind" else f.get("acptno", "")
        if not acptno:
            m = self._match(f, self._kind_family_recs(run, f["asset"]))
            if m is None:
                return None
            acptno = f["acptno"] = m["id"]
        view_url = KIND_VIEW_URL % acptno
        doc_no = parse_kind_docno(self._http(run, view_url).text("utf-8"))
        if not doc_no:
            return None
        contents_url = KIND_CONTENTS_URL % doc_no
        body_url = parse_kind_setpath(self._http(run, contents_url, headers={"Referer": view_url}).text("utf-8"))
        if not body_url:
            return None
        body = self._http(run, body_url, headers={"Referer": contents_url}).body
        return _decode_html(body)

    def _dart_viewer_doc(self, run: _Run, rcp_no: str) -> Optional[str]:
        """DART 원문 뷰어. robots.txt 가 막아 둔 경로라 dart.viewer_fallback=true 일 때만 호출된다(기본 False)."""
        main_url = DART_MAIN_URL % rcp_no
        parts = parse_viewer_tree(self._http(run, main_url).text("utf-8"), rcp_no)
        urls = [u for label, u in parts.items()
                if label == "(single)" or (re.match(r"^\d+\.", label) and ("보고자에관한사항" in label or "소유상황" in label))]
        if not urls:
            return None
        return "\n".join(self._http(run, u, headers={"Referer": main_url}).body.decode("utf-8-sig", "replace") for u in urls[:3])

    # ---- 항목 만들기 ----
    def _fx(self, ctx: RunContext) -> float:
        q = (ctx.store.kv_get("quotes", {}) or {}).get("KRW=X") or {}
        try:
            p = float(q.get("price") or 0)
        except (TypeError, ValueError):
            p = 0.0
        return p if 500.0 < p < 5000.0 else 1400.0

    def _last_price(self, ctx: RunContext, asset: str) -> Optional[float]:
        sym = (ctx.cfg.assets.get(asset) or {}).get("symbol", "")
        q = (ctx.store.kv_get("quotes", {}) or {}).get(sym) or {}
        try:
            p = float(q.get("price") or 0)
        except (TypeError, ValueError):
            p = 0.0
        if p > 0:
            return p
        series = ctx.store.price_series(sym, 1) if sym else []
        return float(series[-1][1]) if series else None

    def _emit_filings(self, run: _Run, from_day: str) -> List[Item]:
        """상태에 든 공시를 항목으로. 같은 항목을 매번 다시 내도 저장소가 uid 로 거른다(수집 직후 중단돼도 잃지 않게)."""
        ctx = run.ctx
        # 아직 한 번도 내보내지 않은 공시는 날짜와 상관없이 낸다(원문 읽기가 며칠 밀린 'pending' 이 끝난 경우).
        recs = [f for f in run.st["filings"].values() if f.get("status") in ("done", "nodetail")
                and (not f.get("emitted") or f.get("date", "") >= from_day)]
        recs.sort(key=lambda f: (f["date"], f["time"]))
        fx = self._fx(ctx)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for f in recs:       # 1차: 거래 기록을 먼저 다 넣어야 같은 실행 안의 동시 매수(클러스터)를 셀 수 있다
            if f["family"] == FAMILY_OWN and f.get("detail") and not f["correction"]:
                key = "%s:%s" % (f["src"], f["id"])
                groups[key] = self._trade_groups(ctx, f, fx)
                for g in groups[key]:
                    if g["record"]:
                        self._record_tx(ctx, f, g)
        out: List[Item] = []
        for f in recs:
            try:
                out += self._filing_items(ctx, f, fx, groups.get("%s:%s" % (f["src"], f["id"]), []))
                f["emitted"] = True
            except Exception as e:       # 한 건의 오류로 나머지를 잃지 않는다
                run.warn("공시 항목 생성 실패(%s): %s" % (f["id"], type(e).__name__))
        return out

    @staticmethod
    def _who(f: Dict[str, Any], corp_names: Tuple[str, ...] = ()) -> Dict[str, Any]:
        ident = (f.get("detail") or {}).get("identity") or {}
        name = person_name(ident.get("name") or "", f["filer"])
        reg = _norm(ident.get("reg"))
        major = _clean(ident.get("major"))
        kind = _norm(ident.get("kind"))
        is_major = bool(major) and major not in ("-", "해당없음", "해당사항없음")
        role = clean_role(ident.get("role"), corp_names)
        fundlike = bool(kind) and not kind.startswith("개인") and (kind not in ORDINARY_CORP_KINDS or bool(TRUST_RE.search(_norm(name))))
        return {"name": name, "role": role, "is_officer": "임원" in reg, "is_director": reg.startswith("등기"),
                "is_major": is_major, "major": major if is_major else "", "reg": _clean(ident.get("reg")),
                "kind": _clean(ident.get("kind")), "fundlike": fundlike,
                "label": " ".join(x for x in (role or ("주요주주" if is_major else ""), name) if x)}

    @staticmethod
    def _corp_names(ctx: RunContext, asset: str) -> Tuple[str, ...]:
        a = ctx.cfg.assets.get(asset) or {}
        return tuple(x for x in (a.get("name_ko"), a.get("name")) if x)

    def _trade_groups(self, ctx: RunContext, f: Dict[str, Any], fx: float) -> List[Dict[str, Any]]:
        """한 보고서의 장내 거래를 (보고자, 방향)별로 합친다."""
        who = self._who(f, self._corp_names(ctx, f["asset"]))
        trades = (f.get("detail") or {}).get("trades") or []
        stale_days = int(self._opt(ctx, "stale_days", 10))
        last = None
        out = []
        for side in ("buy", "sell"):
            every = sorted([t for t in trades if t["side"] == side], key=lambda t: t["date"])
            if not every:
                continue
            # 첫 보고서에 몇 년 전 거래까지 한꺼번에 적는 경우가 있다: 접수일 기준 최근 거래만 합산하고 나머지는 건수만 알린다.
            rows = [t for t in every if _days_between(t["date"], f["date"]) <= stale_days]
            stale = not rows
            if stale:
                rows = every
            shares = sum(t["shares"] for t in rows)
            priced = [t for t in rows if t.get("price")]
            value = sum(t["shares"] * t["price"] for t in priced)
            estimated = False
            if len(priced) < len(rows):
                if last is None:
                    last = self._last_price(ctx, f["asset"]) or 0.0
                ref = (value / sum(t["shares"] for t in priced)) if priced else last
                value += sum(t["shares"] * ref for t in rows if not t.get("price"))
                estimated = True
            before = rows[0].get("before")
            out.append({
                "side": side, "shares": shares, "value": value, "value_usd": value / fx if fx else 0.0, "estimated": estimated,
                "price": (value / shares) if (shares and value) else 0.0, "tx_date": rows[-1]["date"], "first_date": rows[0]["date"],
                "n_rows": len(rows), "after": every[-1].get("after"), "planned": all(t.get("planned") for t in rows),
                "stale": stale, "n_old": len(every) - len(rows), "age_days": _days_between(rows[-1]["date"], f["date"]),
                "plan_suspect": any(t.get("plan_suspect") for t in rows),
                "pct": (float(shares) / before) if (before and before > 0) else None,
                "record": not who["fundlike"], "who": who,
            })
        out.sort(key=lambda g: -g["value"])
        return out

    def _record_tx(self, ctx: RunContext, f: Dict[str, Any], g: Dict[str, Any]) -> None:
        who = g["who"]
        pub = kst_to_utc(f["date"], f["time"]) or ctx.now
        ctx.store.add_insider_tx(
            "%s:%s:%s:%s" % (f["src"], f["id"], who["name"], g["side"]),
            market="KR", asset=f["asset"], filer=who["name"], role=who["role"], is_officer=int(who["is_officer"]),
            is_director=int(who["is_director"]), is_ten_pct=int(who["is_major"]), tx_date=g["tx_date"], filed_at=to_iso(pub),
            code="장내매수" if g["side"] == "buy" else "장내매도", side=g["side"], shares=float(g["shares"]), price=float(g["price"]),
            value=float(g["value"]), holdings_after=g["after"], planned=int(g["planned"]), url=self._url(f),
            extra={"currency": "KRW", "value_usd": round(g["value_usd"], 2), "estimated": g["estimated"], "n_rows": g["n_rows"]},
        )

    @staticmethod
    def _url(f: Dict[str, Any]) -> str:
        return (DART_MAIN_URL % f["id"]) if f["src"] == "dart" else (KIND_VIEW_URL % f["id"])

    def _item(self, ctx: RunContext, f: Dict[str, Any], title: str, summary: str, event: str, polarity: Optional[float],
              magnitude: Optional[float], extra: Dict[str, Any], uid_suffix: str = "") -> Item:
        ex = {"filing_id": f["id"], "filer": f["filer"], "family": f["family"], "correction": f["correction"]}
        ex.update(extra)
        return Item(
            source=f["src"], kind=KIND_INSIDER, title=title, url=self._url(f), published_at=kst_to_utc(f["date"], f["time"]) or ctx.now,
            summary=summary, lang="ko", tier=TIER_OFFICIAL, publisher="DART" if f["src"] == "dart" else "KIND",
            assets_hint=[f["asset"]], event_hint=event, polarity_hint=polarity, magnitude_hint=magnitude, extra=ex,
            uid=f["id"] + uid_suffix,
        )

    def _filing_items(self, ctx: RunContext, f: Dict[str, Any], fx: float, groups: List[Dict[str, Any]]) -> List[Item]:
        corp = ctx.cfg.asset_name(f["asset"])
        stamp = "%s 접수 %s %s KST" % ("DART" if f["src"] == "dart" else "KIND", f["date"], f["time"])
        fam = f["family"]
        if f["correction"]:
            return [self._item(ctx, f, "%s %s (%s)" % (corp, f["title"], f["filer"]),
                               "정정 보고 — 기존 보고서의 수정본이라 새 신호로 보지 않음 · " + stamp, "disclosure", 0.0, 0.05, {})]
        if fam == FAMILY_MAJOR:
            return [self._major_item(ctx, f, corp, stamp)]
        if fam == FAMILY_PLAN:
            return [self._plan_item(ctx, f, corp, stamp, fx)]
        if fam != FAMILY_OWN:
            return [self._item(ctx, f, "%s %s (%s)" % (corp, f["title"], f["filer"]), stamp, "disclosure", None, ROUTINE_MAGNITUDE, {})]
        detail = f.get("detail")
        if not detail:
            why = ("거래 내역(매수/매도·수량·단가)을 읽으려면 OpenDART 인증키(무료)가 필요 — 지금은 원문 링크에서 확인"
                   if f.get("why") == "nokey" else "거래 내역을 자동으로 읽지 못함 — 원문 링크에서 확인")
            return [self._item(ctx, f, "%s 임원ㆍ주요주주 소유상황보고 (%s)" % (corp, f["filer"]), "%s · %s" % (why, stamp),
                               "disclosure", 0.0, 0.15, {"detail": False})]
        out = [self._trade_item(ctx, f, corp, stamp, g, i, fx) for i, g in enumerate(groups)]
        if not out:
            out.append(self._other_item(ctx, f, corp, stamp, fx))
        return out

    def _trade_item(self, ctx: RunContext, f: Dict[str, Any], corp: str, stamp: str, g: Dict[str, Any], idx: int,
                    fx: float) -> Item:
        who = g["who"]
        side = g["side"]
        tx_date = g["tx_date"]
        # 분류(연속거래/기회주의적): 이 내부자의 과거 4년 거래일. 클러스터: 최근 30일 같은 방향 장내 거래자 수.
        prefix = "%s:%s:" % (f["src"], f["id"])
        try:
            y4 = (date.fromisoformat(tx_date) - timedelta(days=4 * 366)).isoformat()
            d30 = (date.fromisoformat(tx_date) - timedelta(days=30)).isoformat()
        except ValueError:
            y4 = d30 = tx_date
        hist = [r["tx_date"] for r in ctx.store.insider_history(f["asset"], y4, filer=who["name"])
                if not r["tx_key"].startswith(prefix)]
        classification = INS.classify_insider(hist, tx_date)
        recent = [{"side": r["side"], "planned": r["planned"], "filer": r["filer"]}
                  for r in ctx.store.insider_history(f["asset"], d30) if r["tx_date"] <= f["date"]]
        n_cluster = INS.cluster_count(recent, side, who["name"])
        mag, reasons = INS.score_trade(
            side, g["value_usd"], role=who["role"], is_officer=who["is_officer"], is_director=who["is_director"],
            is_ten_pct=who["is_major"], planned=g["planned"], n_cluster=n_cluster, classification=classification,
            pct_of_holdings=g["pct"],
        )
        labels = INS.labels(classification, g["planned"], n_cluster, INS.is_top_exec(who["role"]))
        stale = g["stale"]
        if stale:
            mag *= 0.5
            labels.append("오래된 거래")
            reasons.append("변동일이 접수 %d일 전 — 뒤늦은 보고" % g["age_days"])
        elif g["n_old"]:
            reasons.append("같은 보고서의 %d일 넘은 과거 거래 %d건은 합산에서 제외" % (int(self._opt(ctx, "stale_days", 10)), g["n_old"]))
        if who["fundlike"]:
            mag *= 0.3
            labels.append("기관·펀드성 보고자")
            reasons.append("보고자 구분 '%s' — 타인 자금일 수 있어 내부자 신호로 보지 않음" % who["kind"])
        if g["plan_suspect"]:
            reasons.append("거래계획 보고일자 칸에 변동일 이후 날짜가 적힘(오기입으로 보고 일반 거래로 처리)")
        mag = max(0.03, min(1.0, mag))
        verb = "장내매수" if side == "buy" else "장내매도"
        approx = "약 " if g["estimated"] else ""
        title = "%s %s %s %s주 · %s%s" % (corp, who["label"], verb, _fmt_num(g["shares"]), approx, fmt_krw(g["value"]))
        rel = [x for x in (who["reg"] if who["is_officer"] else "", ("주요주주(%s)" % who["major"]) if who["is_major"] else "") if x]
        bits = [
            "%s%s" % (who["label"], "(%s)" % ", ".join(rel) if rel else ""),
            "%s %s주 @%s원 = %s%s(%s, 환율 %s)" % (verb, _fmt_num(g["shares"]), _fmt_num(g["price"]) if g["price"] else "미기재",
                                               approx, fmt_krw(g["value"]), fmt_usd(g["value_usd"]), _fmt_num(fx)),
            "변동일 %s%s(결제일 기준 — 실제 체결은 통상 2영업일 전)" % (
                tx_date, (" 외 %d건(%s~)" % (g["n_rows"] - 1, g["first_date"])) if g["n_rows"] > 1 else ""),
            "변동 후 보유 %s주" % _fmt_num(g["after"]) if g["after"] is not None else "",
            "단가 미기재분은 최근 시세로 추정" if g["estimated"] else "",
            "꼬리표: %s" % ", ".join(labels) if labels else "",
            "근거: %s" % "; ".join(reasons) if reasons else "",
            stamp,
            REMINDER_BUY if side == "buy" else REMINDER_SELL,
        ]
        extra = {"detail": True, "detail_source": f["detail"].get("src", ""), "insider": who["name"], "role": who["role"], "side": side,
                 "shares": g["shares"], "price": round(g["price"], 2), "value_krw": round(g["value"]), "value_usd": round(g["value_usd"]),
                 "usdkrw": fx, "tx_date": tx_date, "holdings_after": g["after"], "planned": g["planned"], "stale": stale,
                 "n_cluster": n_cluster, "classification": classification, "labels": labels, "estimated": g["estimated"]}
        return self._item(ctx, f, title, " · ".join(b for b in bits if b), "insider_buy" if side == "buy" else "insider_sell",
                          1.0 if side == "buy" else -1.0, round(mag, 3), extra, uid_suffix="" if idx == 0 else ":" + side)

    def _other_item(self, ctx: RunContext, f: Dict[str, Any], corp: str, stamp: str, fx: float) -> Item:
        """장내 매매가 없는 보고서(신규보고·증여·상속·스톡옵션 …). 큰 장외 거래만 지분 변동으로 올린다."""
        who = self._who(f, self._corp_names(ctx, f["asset"]))
        others = f["detail"].get("others") or []
        last = None
        best = None            # 가장 큰 장외 거래
        parts = []
        for o in others[:6]:
            parts.append("%s(%s)" % (_reason_qty(o), o["date"] or "일자 미기재"))
        for o in others:
            rk = _norm(o["reason"])
            if not re.match(r"(장외매도|장외매수|시간외매매)", rk) or not o["delta"] or _norm(o["cls"]) != "보통주":
                continue
            px = o.get("price")
            if not px:
                if last is None:
                    last = self._last_price(ctx, f["asset"]) or 0.0
                px = last
            val = abs(o["delta"]) * px
            if best is None or val > best[0]:
                best = (val, o)
        reasons_txt = "; ".join(parts) + (" 외 %d건" % (len(others) - 6) if len(others) > 6 else "")
        why_map = {"class": "보통주 아님", "indirect": "신탁·일임 등 간접 보유", "date": "변동일 누락·미래 일자",
                   "quantity": "수량·부호 불일치", "sign": "사유와 부호 모순", "holdings": "변동 전후 수량 불일치"}
        dropped = sorted(set(why_map[o["why"]] for o in others if o.get("why") in why_map))
        tail = (" · 장내 거래로 적혔지만 제외: %s" % ", ".join(dropped)) if dropped else ""
        if best is not None and (best[0] / fx >= 1_000_000 or who["is_major"]) and not who["fundlike"]:
            val, o = best
            usd = val / fx
            sell = o["delta"] < 0
            mag = min(0.5, 0.2 + 0.1 * math.log10(max(usd, 1e6) / 1e6))
            title = "%s %s %s %s주 · 약 %s" % (corp, who["label"], re.sub(r"\([+-]\)", "", o["reason"]), _fmt_num(abs(o["delta"])), fmt_krw(val))
            summary = "장외·시간외 거래(장내 매매 아님) · %s · %s(%s) · 변동일 %s · %s" % (who["label"], fmt_krw(val), fmt_usd(usd), o["date"], stamp)
            return self._item(ctx, f, title, summary + tail, "ownership_change", -0.5 if sell else 0.5, round(mag, 3),
                              {"detail": True, "insider": who["name"], "role": who["role"], "value_krw": round(val), "offmarket": True})
        first = others[0] if others else None
        head = _reason_qty(first) if first else "변동 내역 없음"
        title = "%s %s 소유상황보고: %s" % (corp, who["label"], head)
        summary = "장내 매매 아님 — 신호로 보지 않음 · 보고사유: %s · %s" % (reasons_txt or "없음", stamp)
        return self._item(ctx, f, title, summary + tail, "disclosure", 0.0, 0.05,
                          {"detail": True, "insider": who["name"], "role": who["role"], "offmarket": False})

    def _plan_item(self, ctx: RunContext, f: Dict[str, Any], corp: str, stamp: str, fx: float) -> Item:
        detail = f.get("detail")
        if not detail:
            return self._item(ctx, f, "%s 임원ㆍ주요주주 거래계획 사전공시 (%s)" % (corp, f["filer"]),
                              "거래계획보고서 접수(거래 30일 전 사전공시) — 방법·수량·금액은 원문 확인 · " + stamp,
                              "insider_plan", -0.3, 0.3, {"detail": False})
        who = self._who(f, self._corp_names(ctx, f["asset"]))
        rows = detail["rows"]
        sell_amt = sum(r["amount"] for r in rows if r["side"] == "sell")
        buy_amt = sum(r["amount"] for r in rows if r["side"] == "buy")
        total = sell_amt + buy_amt
        selling = sell_amt >= buy_amt
        shares = sum(r["shares"] for r in rows)
        usd = total / fx if fx else 0.0
        ratio = detail.get("ratio")
        mag = 0.2 + 0.1 * math.log10(max(usd, 1e6) / 1e6)
        if ratio is not None and ratio >= 1.0:
            mag += 0.1
        if INS.is_top_exec(who["role"]) or who["is_major"]:
            mag += 0.05
        mag = max(0.15, min(0.8, mag))
        methods = ", ".join(sorted(set(re.sub(r"\([+-]\)", "", r["method"]) for r in rows)))
        start = min(r["start"] for r in rows)
        end = max((r["end"] or r["start"]) for r in rows)
        title = "%s %s 거래계획 사전공시: %s %s주 · %s (%s 개시)" % (
            corp, who["label"], methods, _fmt_num(shares), fmt_krw(total), start[5:].replace("-", "/"))
        lines = ["; ".join("%s %s주 @%s원 = %s (%s~%s)" % (r["method"], _fmt_num(r["shares"]), _fmt_num(r["price"]) if r["price"] else "미기재",
                                                         fmt_krw(r["amount"]), r["start"], r["end"] or "") for r in rows[:4])]
        bits = [
            "%s의 %s 계획" % (who["label"], "매도" if selling else "매수"),
            "거래방법·수량·예상단가: %s" % lines[0],
            "거래금액 %s(%s)" % (fmt_krw(total), fmt_usd(usd)),
            "거래기간 %s~%s" % (start, end),
            ("거래비율 %.2f%%(직전 6개월 거래 합산, 발행주식 대비)" % ratio) if ratio is not None else "",
            ("거래목적: %s" % detail["purpose"]) if detail.get("purpose") else "",
            "실제 거래는 계획 금액의 70~130% 범위에서 달라질 수 있음",
            stamp,
        ]
        extra = {"detail": True, "detail_source": detail.get("src", ""), "insider": who["name"], "role": who["role"],
                 "side": "sell" if selling else "buy", "shares": shares, "value_krw": total, "value_usd": round(usd),
                 "start": start, "end": end, "ratio_pct": ratio, "purpose": detail.get("purpose", "")}
        return self._item(ctx, f, title, " · ".join(b for b in bits if b), "insider_plan", -0.6 if selling else 0.6, round(mag, 3), extra)

    def _major_item(self, ctx: RunContext, f: Dict[str, Any], corp: str, stamp: str) -> Item:
        brief = "약식" in f["title"]
        d = f.get("detail")
        title = "%s %s (%s)" % (corp, f["title"], f["filer"])
        if d and d.get("stkrt") is not None:
            irds = d.get("stkrt_irds") or 0.0
            title = "%s 대량보유 보고: %s 지분 %.2f%%(%+.2f%%p)" % (corp, f["filer"], d["stkrt"], irds)
            pol = 0.0 if abs(irds) < 0.01 else (0.5 if irds > 0 else -0.5)
            mag = max(0.12 if brief else 0.2, min(0.6, 0.2 + 0.1 * abs(irds)))
            summary = "보유비율 %.2f%% · 증감 %+.2f%%p%s · %s" % (
                d["stkrt"], irds, (" · 보고사유: %s" % d["report_resn"][:120]) if d.get("report_resn") else "", stamp)
            return self._item(ctx, f, title, summary, "ownership_change", pol, round(mag, 3), {"detail": True, "stake_pct": d["stkrt"], "stake_chg": irds})
        summary = "5%% 이상 보유자의 지분·보유목적 변동 보고(%s) — 증감 방향은 원문 확인 · %s" % ("약식: 단순투자 등" if brief else "일반", stamp)
        return self._item(ctx, f, title, summary, "ownership_change", 0.0, 0.12 if brief else 0.3, {"detail": False})


def pick_majorstock(j: Any, rcp_no: str) -> Optional[Dict[str, Any]]:
    """majorstock.json 응답에서 해당 접수번호 행을 골라 보유비율·증감을 숫자로."""
    if not isinstance(j, dict) or j.get("status") != "000":
        return None

    def num(v: Any) -> Optional[float]:
        try:
            return float(str(v).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    for row in j.get("list") or []:
        if str(row.get("rcept_no")) == rcp_no:
            return {"kind": "major", "src": "opendart", "stkrt": num(row.get("stkrt")), "stkrt_irds": num(row.get("stkrt_irds")),
                    "stkqy": num(row.get("stkqy")), "stkqy_irds": num(row.get("stkqy_irds")),
                    "report_resn": _clean(row.get("report_resn")), "repror": _clean(row.get("repror"))}
    return None


def _decode_html(body: bytes) -> str:
    """KIND 본문: 대개 UTF-8 이지만 meta charset 을 보고 정한다."""
    m = re.search(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-]+)", body[:2000])
    enc = m.group(1).decode("ascii", "replace").lower() if m else "utf-8"
    if enc in ("euc-kr", "ks_c_5601-1987", "cp949"):
        enc = "cp949"
    try:
        return body.decode(enc)
    except (UnicodeDecodeError, LookupError):
        for alt in ("utf-8", "cp949"):
            try:
                return body.decode(alt)
            except UnicodeDecodeError:
                continue
        return body.decode("utf-8", "replace")
