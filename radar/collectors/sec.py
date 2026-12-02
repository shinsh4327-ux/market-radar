"""SEC EDGAR 수집기: 관심 미국 종목의 내부자 거래(Form 4)·매도 예정 신고(Form 144)·8-K·대량보유(13D/G).

흐름
1. data.sec.gov/submissions/CIK##########.json 을 종목별로 읽어 새 접수번호(accession)를 찾는다.
   (이 호스트는 일반 User-Agent 로 열린다. 연락처 UA 가 없어도 '접수 사실'까지는 알 수 있다.)
2. Form 4 의 상세(누가·얼마나·얼마에)는 www.sec.gov/Archives 의 원본 XML 에만 있고,
   www.sec.gov 는 연락처가 든 User-Agent 를 요구한다. 설정에 있으면 XML 을 읽어 점수를 매기고,
   없으면 '접수됨' 수준의 낮은 정보 항목만 낸다(브라우저 UA 로 위장하지 않는다).
3. 점수는 radar.analyze.insider 의 결정적 규칙을 쓴다. 내부자 거래는 '맥락 정보'이지 매매 신호가 아니다.

Form 4 정규화 규칙(사용자의 stock-alerts 검증 규칙을 따름)
- 표 I(비파생) 거래만. 코드 P + 취득(A) = 매수, 코드 S + 처분(D) = 매도. A/M/F/G/C 등은 점수에서 제외.
- 4/A(정정)는 세기만 하고 새 알림을 만들지 않는다(같은 거래를 두 번 세지 않기 위해 이력에도 넣지 않는다).
- aff10b5One 체크 또는 각주의 '10b5-1' → 사전계획 거래.
- 세금 원천징수·sell-to-cover 각주가 붙은 S 행, 주식스왑, 우선주·옵션류 종목명은 제외.
- 각주가 사적 거래(privately negotiated, not an open market ... 등)라고 밝힌 행은 장내 거래로 치지 않는다.
- 한 보고서의 행들은 (보고자, 방향)별로 합친다: 총 주식 수, 금액 가중 평균가, 총 금액, 거래 후 보유.

옵션 행사·세금 원천징수뿐인 Form 4 는 항목을 내지 않는다(표 I 행의 약 40%가 A/M/F 로, 보상 절차일 뿐
재량 거래가 아니다). 건수만 kv 'sec_stats' 에 남긴다.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from .. import net
from ..analyze import insider as ins
from ..models import KIND_FILING, KIND_INSIDER, TIER_OFFICIAL, Item, to_iso
from ..timeutil import ET as TZ_ET
from ..timeutil import fmt_local
from .base import Collector, RunContext
from .feeds import parse_date

log = logging.getLogger("radar")

PUBLISHER = "SEC EDGAR"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK%010d.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/%s"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/%d/%s/%s"
SEC_HOSTS = ("www.sec.gov", "data.sec.gov", "efts.sec.gov")

# SEC 공정 접근 한도는 초당 10회. 여유 있게 www ≤ 3회/초, EFTS(비공식) ≤ 1회/초.
net.HOST_MIN_INTERVAL["www.sec.gov"] = max(net.HOST_MIN_INTERVAL.get("www.sec.gov", 0.0), 0.34)
net.HOST_MIN_INTERVAL["efts.sec.gov"] = max(net.HOST_MIN_INTERVAL.get("efts.sec.gov", 0.0), 1.0)

# 호스트별 간격과 별개로, SEC 호스트 전체를 합쳐 초당 5회를 넘지 않게 한다(공정 접근 한도 10회/초의 절반).
SEC_MIN_GAP = 0.2
RETRY_PAUSE = 1.5
_sec_last = [0.0]


def sec_fetch(url: str, timeout: float = 20.0) -> net.Response:
    """SEC 요청 하나. 403/429(차단·속도 제한)와 그 밖의 4xx 는 다시 시도하지 않고 바로 던진다.

    radar.net.fetch 의 자동 재시도는 429 도 몇 초 뒤 다시 보내는데, SEC 는 차단 중의 재요청이 차단을 늘린다.
    그래서 재시도 없이 부르고, 네트워크 오류·5xx 만 여기서 한 번 더 시도한다.
    """
    for attempt in (0, 1):
        wait = _sec_last[0] + SEC_MIN_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return net.fetch(url, timeout=timeout, retries=0)
        except net.FetchError as e:
            if attempt or (e.status is not None and e.status < 500):
                raise
            time.sleep(RETRY_PAUSE)
        finally:
            _sec_last[0] = time.monotonic()
    raise AssertionError("unreachable")  # pragma: no cover


def sec_json(url: str, timeout: float = 20.0) -> Any:
    return sec_fetch(url, timeout=timeout).json()


# 확인된 CIK (docs/research/us-insider.json 및 EFTS keysTyped 실측). 그 밖의 티커는 EFTS 로 찾아 kv 에 캐시한다.
KNOWN_CIKS: Dict[str, int] = {
    "NVDA": 1045810, "MU": 723125, "TSM": 1046179, "AMD": 2488, "AVGO": 1730168, "ASML": 937966,
    "AAPL": 320193, "MSFT": 789019, "GOOGL": 1652044, "GOOG": 1652044, "AMZN": 1018724, "META": 1326801,
    "TSLA": 1318605, "BRK-B": 1067983,
}

FORM4 = "4"
FORM4A = "4/A"
FORMS_13 = ("SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A")
RELEVANT_FORMS = (FORM4, FORM4A, "144", "144/A", "8-K", "8-K/A") + FORMS_13

# 8-K 항목 → (한국어 라벨, 이벤트 유형, 기본 강도 0..1, 방향 힌트 또는 None)
# 강도 단계는 조사 노트의 분류(높음/중간/낮음)를 따른다. 9.01(첨부서류)은 단독이면 무시 수준.
ITEMS_8K: Dict[str, Tuple[str, str, float, Optional[float]]] = {
    "1.01": ("중요 계약 체결", "supply_contract", 0.40, None),
    "1.02": ("중요 계약 해지", "disclosure", 0.40, -0.3),
    "1.03": ("파산·법정관리 신청", "disclosure", 0.90, -1.0),
    "1.05": ("중대한 사이버보안 사고", "disclosure", 0.55, -0.6),
    "2.01": ("자산 인수·처분 완료", "mna", 0.50, None),
    "2.02": ("실적 발표(영업실적·재무상태)", "earnings", 0.50, None),
    "2.03": ("직접 금융채무 발생", "disclosure", 0.20, None),
    "2.04": ("채무 조기상환 사유 발생", "disclosure", 0.60, -0.7),
    "2.05": ("구조조정·사업 철수 비용", "disclosure", 0.45, -0.3),
    "2.06": ("중대한 자산 손상", "disclosure", 0.60, -0.7),
    "3.01": ("상장폐지·상장요건 미충족 통지", "disclosure", 0.70, -0.9),
    "3.02": ("미등록 지분증권 매각", "disclosure", 0.20, None),
    "4.01": ("외부감사인 변경", "disclosure", 0.55, -0.4),
    "4.02": ("기존 재무제표 신뢰 불가(재작성)", "disclosure", 0.80, -0.9),
    "5.01": ("지배권 변동", "mna", 0.65, None),
    "5.02": ("임원·이사 선임·사임·보상", "mgmt_change", 0.35, None),
    "5.03": ("정관·회계연도 변경", "disclosure", 0.15, None),
    "5.07": ("주주총회 표결 결과", "disclosure", 0.15, None),
    "7.01": ("Regulation FD 공시", "disclosure", 0.20, None),
    "8.01": ("기타 중요 사건", "disclosure", 0.20, None),
    "9.01": ("재무제표·첨부서류", "disclosure", 0.10, None),
}

_TRUE = ("1", "true", "y", "yes")
_PLAN_RE = re.compile(r"10b5\s*[-\u2010-\u2015\u2212]?\s*1", re.I)      # 하이픈 변종(‑ – — −)까지
_PLAN_NEG_RE = re.compile(r"\b(not|no)\b[^.;]{0,60}10b5", re.I)
_TAX_RE = re.compile(
    r"withh(eld|olding)|sell[- ]to[- ]cover|to (cover|satisfy|pay|fund)[^.;]{0,80}\btax|tax (withholding|obligation|liabilit)",
    re.I,
)
_PRIVATE_RE = re.compile(
    r"not an? open[- ]market|privately[- ]negotiated|private (placement|transaction|sale|purchase)|off[- ]market"
    r"|directly from the (issuer|company)|underwritten|registered direct|public offering|(stock|share|securities) purchase agreement"
    r"|rights offering|tender offer|internal (restructuring|reorgani[sz]ation)"
    r"|(no|not (effect|result in|involve) (any|a)) change in [^.;]{0,50}(beneficial ownership|pecuniary interest)",
    re.I,
)
_TITLE_EXCL_RE = re.compile(
    r"preferred|option|warrant|\brsus?\b|restricted stock unit|phantom|convertible|\bnotes?\b|debenture|performance (unit|share)|\bunits?\b",
    re.I,
)
_ENTITY_RE = re.compile(
    r"\b(llc|l\.l\.c|inc|corp|corporation|company|co|lp|l\.p|llp|ltd|limited|plc|trust|fund|funds|capital|partners|"
    r"holdings?|group|management|advisors?|advisers?|associates|foundation|bank|n\.a|sa|s\.a|ag|gmbh|bv|b\.v|nv|n\.v)\b\.?",
    re.I,
)
# 신탁·유언대용 계좌 표기: Trust, U/A DTD(under agreement dated), TTEE, FBO, GRAT ...
_TRUST_RE = re.compile(
    r"\btrust\b|\bu/?[td]?/?a\b|\bdtd\b|\bdated\b|\bttees?\b|\btrustees?\b|\b(ir)?revocable\b|\bgrat\b|\bfbo\b|\bestate of\b",
    re.I,
)
_KEEP_UPPER = ("LLC", "LP", "LLP", "LLLP", "II", "III", "IV", "FBO", "TTEE", "DTD", "GRAT", "IRA", "USA", "PLC", "NA", "SA", "AG", "NV", "BV")
_SMALL_WORDS = ("and", "of", "the", "for", "by", "under")
_ADS_RE = re.compile(r"depositary|\bad[sr]s?\b", re.I)
_SEE_REMARKS_RE = re.compile(r"^\W*see\b.{0,20}\b(remarks?|below|footnotes?)\b", re.I)
_NAME_PARTICLES = ("van", "von", "de", "del", "della", "di", "da", "la", "le", "du", "dos", "das", "st", "st.", "ten", "ter", "der", "den", "bin", "al", "el")
_NAME_SUFFIXES = ("jr", "jr.", "sr", "sr.", "ii", "iii", "iv")
_DISPLAY_RE = re.compile(r"^(.*?)\s*(?:\(([A-Z0-9][A-Z0-9.,\- ]*)\)\s*)?\(CIK (\d{10})\)\s*$")


# ---------------------------------------------------------------------------
# 작은 도우미
# ---------------------------------------------------------------------------
def _clean(s: Optional[str]) -> str:
    return " ".join((s or "").split())


def _num(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    s = s.strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _int(s: Optional[str]) -> int:
    s = (s or "").strip()
    return int(s) if s.isdigit() else 0


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def fmt_usd(v: float) -> str:
    a = abs(v)
    if a >= 1e9:
        return "$%.2fB" % (v / 1e9)
    if a >= 1e6:
        return "$%.1fM" % (v / 1e6)
    if a >= 1e3:
        return "$%.0fK" % (v / 1e3)
    return "$%.0f" % v


def fmt_shares(v: float) -> str:
    return "{:,.0f}".format(v) if abs(v - round(v)) < 1e-6 else "{:,.2f}".format(v)


def norm_filer(name: str) -> str:
    """이력 대조용 이름: 마침표·쉼표 제거, 공백 정리, 대문자 ('Teter Timothy S.' = 'TETER TIMOTHY S')."""
    return _clean(re.sub(r"[.,]", " ", name or "")).upper()


def is_entity_name(name: str) -> bool:
    """사람 이름이 아니라 신탁·법인·펀드 이름인가(표기 순서를 바꾸면 안 되는 이름)."""
    raw = _clean(name)
    return bool(raw) and bool(
        _ENTITY_RE.search(raw) or _TRUST_RE.search(raw) or "&" in raw or "/" in raw or any(ch.isdigit() for ch in raw)
    )


def entity_kind_ko(name: str) -> str:
    return "신탁" if _TRUST_RE.search(name or "") else "법인"


def _cap(tok: str) -> str:
    return re.sub(r"(?<=[-'])([a-z])", lambda m: m.group(1).upper(), tok.capitalize())


def smart_title(name: str) -> str:
    """전부 대문자인 이름만 읽기 좋게: 'SABIH AND ANDELEEB KHAN 2012 U/A DTD 11/10/2012' → 'Sabih and Andeleeb Khan 2012 U/A DTD 11/10/2012'.

    str.title() 은 'Dtd', 'And', 'Llc' 를 만들어 버린다. 숫자·'/' 가 든 토큰과 약어는 그대로, 접속사는 소문자로 둔다.
    """
    raw = _clean(name)
    if not raw.isupper():
        return raw
    out: List[str] = []
    for i, tok in enumerate(raw.split()):
        core = tok.strip(".,")
        if any(ch.isdigit() for ch in tok) or "/" in tok or core.replace(".", "") in _KEEP_UPPER:
            out.append(tok)
        elif i and core.lower() in _SMALL_WORDS:
            out.append(tok.lower())
        else:
            out.append(_cap(tok))
    return " ".join(out)


def _name_tokens(s: str) -> List[str]:
    # 하이픈·아포스트로피 표기 차이('Jen-Hsun' / 'JEN HSUN')와 중간이름 머리글자는 비교에서 뺀다
    return [t for t in re.findall(r"[a-z]+", (s or "").lower().replace("'", "")) if len(t) > 1]


def form144_party(seller: str, signer: str) -> Dict[str, str]:
    """Form 144 의 매도인 표시. {"who": 사람 이름('이름 성') 또는 "", "entity": 신탁·법인 이름 또는 "", "kind": "신탁"|"법인"|""}

    매도인 칸은 신고인이 직접 적어 '성 이름' 순서가 보장되지 않고, 임원 본인 대신 가족 신탁 이름이 들어가기도 한다.
    서명 칸(noticeSignature/signature)은 보통 '이름 성' 이므로, 서명의 단어가 매도인 이름과 겹칠 때만 서명을 사람 이름으로 쓴다
    (대리인 서명 '/s/ A, attorney-in-fact for B' 는 B 부분만 보고, B 도 매도인 이름과 겹쳐야 쓴다).
    """
    seller = _clean(seller)
    sig = _clean(re.sub(r"^\s*/s/\s*", "", signer or "", flags=re.I))
    m = re.search(r"\bfor\s+([^,;]+)$", sig, re.I)
    if m and ("," in sig or len(sig.split()) > 5):
        sig = _clean(m.group(1))                 # '/s/ A, as attorney-in-fact for Andrew R. Jassy' → 'Andrew R. Jassy'
    sig = re.sub(r"[,\s]+(co-?)?(ttee|trustee)s?\.?$", "", sig, flags=re.I)      # 'TIMOTHY S. TETER TTEE' → 'TIMOTHY S. TETER'
    st, gt = _name_tokens(seller), _name_tokens(sig)
    sig_person = bool(sig) and 2 <= len(gt) <= 4 and not is_entity_name(sig) and "," not in sig
    if not is_entity_name(seller):
        same = sig_person and len(set(st) & set(gt)) >= 2 and (set(gt) <= set(st) or set(st) <= set(gt))
        return {"who": smart_title(sig) if same else smart_title(seller), "entity": "", "kind": ""}
    person = smart_title(sig) if (sig_person and set(gt) <= set(st)) else ""
    return {"who": person, "entity": smart_title(seller), "kind": entity_kind_ko(seller)}


def display_name(name: str) -> str:
    """SEC 식 '성 이름 중간이름' 표기를 '이름 성' 으로. 법인·신탁 이름은 순서를 바꾸지 않는다."""
    raw = _clean(name)
    if not raw:
        return raw
    if is_entity_name(raw):
        return smart_title(raw)
    toks = raw.replace(",", " ").split()
    if len(toks) < 2 or len(toks) > 6:
        return raw
    if raw.isupper():
        toks = [t if (len(t) <= 3 and t.lower().rstrip(".") in ("ii", "iii", "iv")) else t.capitalize() for t in toks]
        toks = [re.sub(r"(?<=[-'])([a-z])", lambda m: m.group(1).upper(), t) for t in toks]
    suffix: List[str] = []
    while len(toks) > 2 and toks[-1].lower() in _NAME_SUFFIXES:
        suffix.insert(0, toks.pop())
    n_last = 1
    while n_last < len(toks) - 1 and toks[n_last - 1].lower() in _NAME_PARTICLES:
        n_last += 1
    last, given = toks[:n_last], toks[n_last:]
    return " ".join(given + last + suffix)


def accession_nodash(accession: str) -> str:
    return accession.replace("-", "")


def filing_index_url(cik: int, accession: str) -> str:
    return ARCHIVE_URL % (int(cik), accession_nodash(accession), accession + "-index.htm")


def primary_xml_url(cik: int, accession: str, primary_document: str) -> str:
    """primaryDocument 의 XSL 접두(xslF345X06/ 등)를 떼면 원본 XML 이다. 파일명은 추측하지 않는다."""
    name = (primary_document or "").split("/")[-1]
    return ARCHIVE_URL % (int(cik), accession_nodash(accession), urllib.parse.quote(name))


def _mdy_to_iso(s: str) -> str:
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", s or "")
    if not m:
        return _clean(s)[:10]
    return "%04d-%02d-%02d" % (int(m.group(3)), int(m.group(1)), int(m.group(2)))


def _is_plan_text(text: str) -> bool:
    if not text or not _PLAN_RE.search(text):
        return False
    # "not made pursuant to a Rule 10b5-1 plan" 같은 부정문은 계획 거래가 아니다(문장 단위로 본다).
    for sent in re.split(r"(?<=[.;])\s+", text):
        if _PLAN_RE.search(sent) and not _PLAN_NEG_RE.search(sent):
            return True
    return False


def extract_xml(raw: Union[bytes, str]) -> bytes:
    """원본 XML 또는 전체 제출본(.txt, SGML)에서 XML 부분만 돌려준다."""
    data = raw if isinstance(raw, bytes) else raw.encode("utf-8")
    m = re.search(br"<XML>\s*(.*?)\s*</XML>", data, re.S)
    data = m.group(1) if m else data.strip()
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data.upper():
        raise ValueError("DTD/entity 선언이 든 XML 은 읽지 않는다")
    return data


# ---------------------------------------------------------------------------
# Form 4 XML 파싱
# ---------------------------------------------------------------------------
def _t(node: Optional[ET.Element], path: str) -> str:
    e = node.find(path) if node is not None else None
    return (e.text or "").strip() if e is not None and e.text else ""


def _v(node: Optional[ET.Element], name: str) -> str:
    # 대부분의 값은 <name><value>..</value><footnoteId id="F1"/></name> 꼴
    return _t(node, name + "/value")


def _bool(s: str) -> bool:
    return s.strip().lower() in _TRUE


def parse_form4(raw: Union[bytes, str]) -> Dict[str, Any]:
    """Form 3/4/5 소유권 XML(네임스페이스 없음, X0306~X0609)을 사전으로. 잘못된 XML 이면 ET.ParseError/ValueError."""
    root = ET.fromstring(extract_xml(raw))
    if _local(root.tag) != "ownershipDocument":
        raise ValueError("ownershipDocument 가 아님: %s" % _local(root.tag))
    foot = {f.get("id") or "": _clean("".join(f.itertext())) for f in root.iter("footnote")}
    aff_raw = _t(root, "aff10b5One")
    doc: Dict[str, Any] = {
        "schema": _t(root, "schemaVersion"),
        "form": _t(root, "documentType"),
        "period": _t(root, "periodOfReport"),
        "issuer_cik": _int(_t(root, "issuer/issuerCik")),
        "issuer_name": _t(root, "issuer/issuerName"),
        "symbol": _t(root, "issuer/issuerTradingSymbol").upper(),
        "foreign_symbol": _t(root, "issuer/issuerForeignTradingSymbol"),
        "aff10b5one": _bool(aff_raw),
        "aff_present": bool(aff_raw),
        "remarks": _clean(_t(root, "remarks")),
        "owners": [],
        "rows": [],
        "holdings": [],
        "n_deriv": len(root.findall("derivativeTable/derivativeTransaction")),
        "footnotes": foot,
    }
    for o in root.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        cik_txt = _t(o, "reportingOwnerId/rptOwnerCik")
        doc["owners"].append({
            "cik": cik_txt.lstrip("0"),
            "name": _clean(_t(o, "reportingOwnerId/rptOwnerName")),
            "is_director": _bool(_t(rel, "isDirector")),
            "is_officer": _bool(_t(rel, "isOfficer")),
            "is_ten_pct": _bool(_t(rel, "isTenPercentOwner")),
            "is_other": _bool(_t(rel, "isOther")),
            "officer_title": _clean(_t(rel, "officerTitle")),
            "other_text": _clean(_t(rel, "otherText")),
        })
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        fn = sorted(set(f.get("id") or "" for f in t.iter("footnoteId")))
        doc["rows"].append({
            "title": _v(t, "securityTitle"),
            "date": _v(t, "transactionDate")[:10],
            "form_type": _t(t, "transactionCoding/transactionFormType"),
            "code": _t(t, "transactionCoding/transactionCode").upper(),
            "swap": _bool(_t(t, "transactionCoding/equitySwapInvolved")),
            "shares": _num(_v(t, "transactionAmounts/transactionShares")),
            "price": _num(_v(t, "transactionAmounts/transactionPricePerShare")),
            "ad": _v(t, "transactionAmounts/transactionAcquiredDisposedCode").upper(),
            "after": _num(_v(t, "postTransactionAmounts/sharesOwnedFollowingTransaction")),
            "di": _v(t, "ownershipNature/directOrIndirectOwnership").upper() or "D",
            "nature": _clean(_v(t, "ownershipNature/natureOfOwnership")),
            "fn": fn,
            "fn_text": " | ".join(foot.get(i, "") for i in fn),
        })
    for h in root.findall("nonDerivativeTable/nonDerivativeHolding"):
        doc["holdings"].append({
            "title": _v(h, "securityTitle"),
            "after": _num(_v(h, "postTransactionAmounts/sharesOwnedFollowingTransaction")),
            "di": _v(h, "ownershipNature/directOrIndirectOwnership").upper() or "D",
            "nature": _clean(_v(h, "ownershipNature/natureOfOwnership")),
        })
    return doc


def _account(row: Dict[str, Any]) -> str:
    # 같은 직접 보유라도 주식 종류가 다르면(예: Class A / Class C) '거래 후 보유' 가 따로 적힌다 → 종류까지 묶어 구분한다.
    return "%s|%s|%s" % (row.get("di") or "D", (row.get("nature") or "").lower(), _clean(row.get("title") or "").lower())


def owner_info(doc: Dict[str, Any]) -> Dict[str, Any]:
    """보고자 요약. 공동 보고(여러 reportingOwner)면 첫 보고자를 대표로, 관계 플래그는 합집합."""
    owners = doc.get("owners") or []
    if not owners:
        return {"name": "", "display": "", "filer": "", "key": "unknown", "cik": "", "role": "", "role_ko": "내부자",
                "is_officer": False, "is_director": False, "is_ten_pct": False, "n_owners": 0}
    first = owners[0]
    is_officer = any(o["is_officer"] for o in owners)
    is_director = any(o["is_director"] for o in owners)
    is_ten = any(o["is_ten_pct"] for o in owners)
    title = next((o["officer_title"] for o in owners if o["is_officer"] and o["officer_title"]), "")
    if title and _SEE_REMARKS_RE.search(title):
        # 직함 칸에 'See Remarks' 만 적고 실제 직함은 비고에 쓰는 보고서가 흔하다
        rem = _clean(doc.get("remarks") or "")
        title = rem if 0 < len(rem) <= 80 else ""
    if is_officer and title:
        role, role_ko = title, title
    elif is_officer:
        role, role_ko = "Officer", "임원"
    elif is_director:
        role, role_ko = "Director", "이사"
    elif is_ten:
        role, role_ko = "10% Owner", "10% 주주"
    else:
        other = next((o["other_text"] for o in owners if o["other_text"]), "")
        role, role_ko = (other or "Other"), (other or "기타 보고자")
    key = first["cik"] or re.sub(r"[^a-z0-9]+", "-", first["name"].lower()).strip("-") or "unknown"
    # 표시용 대표: 공동 보고의 첫 보고자가 신탁·법인이면, 같이 보고한 사람(임원·이사 우선)을 앞세운다.
    # 이력 대조용 key/filer 는 그대로 첫 보고자다(같은 사람의 보고가 늘 같은 키로 쌓이게).
    shown = first
    if is_entity_name(first["name"]):
        people = [o for o in owners if o["name"] and not is_entity_name(o["name"])]
        people = [o for o in people if o["is_officer"] or o["is_director"]] or people
        if people:
            shown = people[0]
    display = display_name(shown["name"])
    if display and is_entity_name(shown["name"]) and (is_officer or is_director):
        display = "측 %s %s" % (entity_kind_ko(shown["name"]), display)      # '이사 측 신탁 XYZ Family Trust'
    return {
        "name": first["name"], "display": display, "filer": norm_filer(first["name"]), "key": key, "cik": first["cik"],
        "role": role[:80], "role_ko": role_ko[:60], "is_officer": is_officer, "is_director": is_director,
        "is_ten_pct": is_ten, "n_owners": len(owners),
    }


def aggregate_form4(doc: Dict[str, Any]) -> Dict[str, Any]:
    """표 I 거래를 방향별로 합친다.

    반환: {"trades": [매수/매도 묶음], "private": [사적 거래 묶음], "skipped": {사유: 행 수}, "other_codes": {코드: 행 수}}
    """
    remarks_plan = _is_plan_text(doc.get("remarks", ""))
    skipped: Dict[str, int] = {}
    other: Dict[str, int] = {}
    groups: Dict[str, List[Dict[str, Any]]] = {"buy": [], "sell": []}
    private: Dict[str, List[Dict[str, Any]]] = {"buy": [], "sell": []}
    tax_shares = 0.0

    def skip(why: str) -> None:
        skipped[why] = skipped.get(why, 0) + 1

    for r in doc.get("rows", []):
        code, ad = r["code"], r["ad"]
        side = "buy" if (code == "P" and ad == "A") else ("sell" if (code == "S" and ad == "D") else "")
        if not side:
            other[code or "?"] = other.get(code or "?", 0) + 1
            continue
        if r["swap"]:
            skip("equity_swap")
            continue
        if _TITLE_EXCL_RE.search(r["title"] or ""):
            skip("non_common")
            continue
        if not r["shares"] or r["shares"] <= 0:
            skip("no_shares")
            continue
        if side == "sell" and _TAX_RE.search(r["fn_text"]):
            skip("tax_sale")
            tax_shares += r["shares"]
            continue
        if _PRIVATE_RE.search(r["fn_text"]):
            private[side].append(r)
            continue
        if side == "buy" and not (r["price"] and r["price"] > 0):
            skip("no_price")
            continue
        groups[side].append(r)

    # 계좌(직접 / 간접:사유)별 최종 보유: 문서 순서상 마지막 행의 '거래 후 보유'
    last_after: Dict[str, float] = {}
    for r in doc.get("rows", []):
        if r["after"] is not None and not _TITLE_EXCL_RE.search(r["title"] or ""):
            last_after[_account(r)] = r["after"]
    held_only: Dict[str, float] = {}
    for h in doc.get("holdings", []):
        if h["after"] is not None and not _TITLE_EXCL_RE.search(h["title"] or "") and _account(h) not in last_after:
            held_only[_account(h)] = held_only.get(_account(h), 0.0) + h["after"]

    def build(side: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        shares = sum(r["shares"] for r in rows)
        priced = [r for r in rows if r["price"] and r["price"] > 0]
        value = sum(r["shares"] * r["price"] for r in priced)
        priced_shares = sum(r["shares"] for r in priced)
        dates = sorted(d for d in (r["date"] for r in rows) if d)
        acct_after: Dict[str, float] = {}
        for r in rows:
            if r["after"] is None:
                continue
            a = _account(r)
            if a not in acct_after:
                acct_after[a] = r["after"]
            elif side == "sell":
                acct_after[a] = min(acct_after[a], r["after"])
            else:
                acct_after[a] = max(acct_after[a], r["after"])
        traded_after = sum(acct_after.values()) if acct_after else None
        total_after: Optional[float] = None
        if acct_after:
            total_after = traded_after or 0.0
            total_after += sum(v for a, v in last_after.items() if a not in acct_after)
            total_after += sum(held_only.values())
        pct: Optional[float] = None
        prior: Optional[float] = None
        if total_after is not None:
            if side == "sell":
                prior = total_after + shares
                pct = shares / prior if prior > 0 else None
            else:
                prior = total_after - shares
                pct = shares / prior if prior > 0 else None      # 이전 보유 0 또는 미상이면 비율을 말하지 않는다
        plan_rows = [r for r in rows if doc.get("aff10b5one") or remarks_plan or _is_plan_text(r["fn_text"])]
        plan_w = sum((r["shares"] * (r["price"] or 0.0)) or r["shares"] for r in plan_rows)
        all_w = sum((r["shares"] * (r["price"] or 0.0)) or r["shares"] for r in rows)
        planned = bool(plan_rows) and plan_w >= 0.5 * all_w
        indirect = [r for r in rows if r["di"] == "I"]
        prices = [r["price"] for r in priced]
        return {
            "side": side, "code": "P" if side == "buy" else "S",
            "shares": shares, "value": value, "price": (value / priced_shares) if priced_shares else 0.0,
            "price_min": min(prices) if prices else None, "price_max": max(prices) if prices else None,
            "n_rows": len(rows),
            "tx_date": dates[0] if dates else (doc.get("period") or "")[:10],
            "tx_date_last": dates[-1] if dates else (doc.get("period") or "")[:10],
            "planned": planned,
            "planned_by": ("checkbox" if doc.get("aff10b5one") else "footnote") if planned else "",
            "holdings_after": total_after, "traded_after": traded_after,
            "prior_holdings": prior, "pct_of_holdings": pct,
            "indirect_shares": sum(r["shares"] for r in indirect),
            "indirect_nature": sorted(set(r["nature"] for r in indirect if r["nature"])),
            "title": rows[0]["title"],
        }

    return {
        "trades": [build(s, groups[s]) for s in ("buy", "sell") if groups[s]],
        "private": [build(s, private[s]) for s in ("buy", "sell") if private[s]],
        "skipped": skipped,
        "other_codes": other,
        "tax_shares": tax_shares,
    }


# ---------------------------------------------------------------------------
# Form 144 XML 파싱 (네임스페이스가 있어 local name 으로만 찾는다)
# ---------------------------------------------------------------------------
def parse_form144(raw: Union[bytes, str]) -> Dict[str, Any]:
    root = ET.fromstring(extract_xml(raw))

    def all_(name: str, node: Optional[ET.Element] = None) -> List[ET.Element]:
        return [e for e in (node if node is not None else root).iter() if _local(e.tag) == name]

    def first(name: str, node: Optional[ET.Element] = None) -> str:
        for e in all_(name, node):
            if e.text and e.text.strip():
                return _clean(e.text)
        return ""

    shares = 0.0
    value = 0.0
    dates: List[str] = []
    classes: List[str] = []
    for sec in all_("securitiesInformation"):
        shares += _num(first("noOfUnitsSold", sec)) or 0.0
        value += _num(first("aggregateMarketValue", sec)) or 0.0
        d = _mdy_to_iso(first("approxSaleDate", sec))
        if d:
            dates.append(d)
        c = first("securitiesClassTitle", sec)
        if c and c not in classes:
            classes.append(c)
    past_shares = 0.0
    past_value = 0.0
    for p in all_("securitiesSoldInPast3Months"):
        past_shares += _num(first("amountOfSecuritiesSold", p)) or 0.0
        past_value += _num(first("grossProceeds", p)) or 0.0
    cik_txt = first("issuerCik")
    plan_dates = [_mdy_to_iso(_clean(e.text)) for e in all_("planAdoptionDate") if e.text and e.text.strip()]
    remarks = first("remarks")
    return {
        "issuer_cik": int(cik_txt) if cik_txt.isdigit() else 0,
        "issuer_name": first("issuerName"),
        "seller": first("nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold"),
        "signer": first("signature"),
        "relationships": [_clean(e.text) for e in all_("relationshipToIssuer") if e.text and e.text.strip()],
        "shares": shares, "value": value,
        "approx_sale_date": min(dates) if dates else "",
        "classes": classes,
        "plan_dates": plan_dates,
        "planned": bool(plan_dates) or _is_plan_text(remarks),
        "past3m_shares": past_shares, "past3m_value": past_value,
        "remarks": remarks,
    }


_REL_KO = {"officer": "임원", "director": "이사", "10% stockholder": "10% 주주", "affiliate": "특수관계인"}


def _relationship_ko(rels: Iterable[str]) -> str:
    """정해진 관계(임원·이사·10% 주주·특수관계인)만 한국어로. 신고인이 자유롭게 적은 문구는 _relationship_note 로."""
    out: List[str] = []
    for r in rels:
        k = _REL_KO.get(r.strip().lower(), "")
        if k and k not in out:
            out.append(k)
    return "·".join(out[:3])


def _relationship_note(rels: Iterable[str]) -> str:
    out: List[str] = []
    for r in rels:
        r = _clean(r)
        if r and r.lower() not in _REL_KO and r not in out:
            out.append(r)
    return ", ".join(out[:2])[:80]


# ---------------------------------------------------------------------------
# submissions JSON
# ---------------------------------------------------------------------------
def rows_from_columns(cols: Dict[str, List[Any]], forms: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """열 지향 병렬 배열(filings.recent 또는 과거 페이지 파일)을 행 목록으로. 관심 양식만 남긴다."""
    want = set(forms) if forms is not None else set(RELEVANT_FORMS)
    acc = cols.get("accessionNumber") or []
    n = len(acc)

    def col(name: str) -> List[Any]:
        v = cols.get(name) or []
        return v if len(v) == n else [""] * n

    form, fdate, rdate, adt = col("form"), col("filingDate"), col("reportDate"), col("acceptanceDateTime")
    items, pdoc, fnum = col("items"), col("primaryDocument"), col("fileNumber")
    out: List[Dict[str, Any]] = []
    for i in range(n):
        f = str(form[i] or "").strip().upper()
        if f not in want:
            continue
        accepted = parse_date(str(adt[i] or "")) or parse_date(str(fdate[i] or ""))
        if accepted is None or not acc[i]:
            continue
        out.append({
            "accession": str(acc[i]), "form": f, "filing_date": str(fdate[i] or ""), "report_date": str(rdate[i] or ""),
            "accepted": accepted, "items": str(items[i] or ""), "primary_document": str(pdoc[i] or ""),
            "file_number": str(fnum[i] or ""),
        })
    return out


def contact_user_agent(ctx: RunContext) -> str:
    """연락처가 든 SEC User-Agent. 설정 → 환경변수 → 비밀 저장소 순. 없으면 빈 문자열."""
    ua = ctx.cfg.get("sec.user_agent", "") or os.environ.get("SEC_USER_AGENT", "") or ""
    if not ua:
        try:
            ua = ctx.secret("sec_user_agent") or ""
        except Exception:  # 비밀 저장소 문제로 수집 전체가 죽지 않게
            ua = ""
    return re.sub(r"[\r\n\t]+", " ", str(ua)).strip()


def apply_user_agent(ua: str) -> None:
    for host in SEC_HOSTS:
        if ua:
            net.HOST_HEADERS[host] = {"User-Agent": ua}
        elif "User-Agent" in net.HOST_HEADERS.get(host, {}):
            # 연락처 UA 설정이 사라졌으면 더는 보내지 않는다(다른 헤더는 그대로 둔다)
            net.HOST_HEADERS[host].pop("User-Agent", None)
            if not net.HOST_HEADERS[host]:
                net.HOST_HEADERS.pop(host, None)


def lookup_cik(symbol: str) -> Optional[int]:
    """EFTS 자동완성으로 티커 → CIK. 티커가 정확히 일치하는 항목만 인정한다."""
    d = sec_json(EFTS_URL + "?keysTyped=" + urllib.parse.quote(symbol), timeout=15)
    for h in ((d.get("hits") or {}).get("hits") or []):
        tickers = [t.strip().upper() for t in re.split(r"[,\s]+", str((h.get("_source") or {}).get("tickers") or "")) if t.strip()]
        if symbol.upper() in tickers and str(h.get("_id", "")).isdigit():
            return int(h["_id"])
    return None


def us_watchlist(ctx: RunContext) -> List[Dict[str, Any]]:
    return [a for a in ctx.cfg.watched_assets() if a.get("market") == "US" and (a.get("symbol") or a.get("id"))]


def resolve_cik(ctx: RunContext, asset: Dict[str, Any]) -> Optional[int]:
    """설정 덮어쓰기(sec.ciks) → 확인된 표 → kv 캐시 → EFTS 조회. 못 찾으면 7일간 다시 묻지 않는다."""
    sym = str(asset.get("symbol") or asset["id"]).upper()
    override = ctx.cfg.get("sec.ciks", {}) or {}
    for k in (sym, asset["id"]):
        if k in override:
            try:
                return int(override[k])
            except (TypeError, ValueError):
                pass
    if sym in KNOWN_CIKS:
        return KNOWN_CIKS[sym]
    cmap = ctx.store.kv_get("sec_cik_map", {}) or {}
    if sym in cmap:
        return int(cmap[sym])
    miss = ctx.store.kv_get("sec_cik_miss", {}) or {}
    last = parse_date(miss.get(sym, "")) if miss.get(sym) else None
    if last is not None and ctx.now - last < timedelta(days=7):
        return None
    try:
        cik = lookup_cik(sym)
    except (net.FetchError, ValueError) as e:
        log.info("sec: CIK lookup failed for %s: %s", sym, e)
        return None
    if cik:
        cmap[sym] = cik
        ctx.store.kv_set("sec_cik_map", cmap)
        return cik
    miss[sym] = to_iso(ctx.now)
    ctx.store.kv_set("sec_cik_miss", miss)
    ctx.warn("SEC: %s 의 CIK 를 찾지 못해 건너뜁니다(SEC 등록 법인이 아니거나 티커 불일치). 필요하면 설정 sec.ciks 에 직접 지정하세요." % sym)
    return None


class _Blocked(Exception):
    """SEC 가 403/429 로 막았다 — 이번 실행에서는 더 요청하지 않는다."""


# ---------------------------------------------------------------------------
# 수집기
# ---------------------------------------------------------------------------
class SecInsiderCollector(Collector):
    name = "sec_insider"
    interval_min = 10

    def collect(self, ctx: RunContext) -> List[Item]:
        ua = contact_user_agent(ctx)
        apply_user_agent(ua)
        block_until = parse_date(ctx.store.kv_get("sec_www_block_until", "") or "")
        st: Dict[str, Any] = {
            "ua": ua,
            "www_ok": bool(ua) and not (block_until is not None and ctx.now < block_until),
            "efts_ok": True,
            "warned_ua": False, "warned_block": False, "warned_budget": False,
            "retry": dict(ctx.store.kv_get("sec_retry", {}) or {}),
            "pending": set(),
            "names": {},
            # 한 번의 실행이 쓰는 요청·시간 상한. 넘는 원본 XML 은 다음 실행으로 미룬다(재시도 횟수는 올리지 않는다).
            "fetch_left": int(ctx.cfg.get("collectors.sec_insider.max_detail_fetches", 60)),
            "deadline": time.monotonic() + float(ctx.cfg.get("collectors.sec_insider.time_budget_seconds", 45)),
            "stats": {"companies": 0, "new": 0, "form4": 0, "form4_detail": 0, "form4_no_trade": 0, "form4_amend": 0,
                      "form144": 0, "form144_dup": 0, "form8k": 0, "form13": 0, "skipped_not_issuer": 0, "deferred": 0,
                      "errors": 0},
        }
        out: List[Item] = []
        failures: List[str] = []
        complete = True
        for asset in us_watchlist(ctx):
            cik = resolve_cik(ctx, asset)
            if not cik:
                continue
            if time.monotonic() > st["deadline"]:
                complete = False
                ctx.warn("SEC 수집이 시간 상한을 넘겨 %s 부터는 다음 주기로 미룹니다." % asset["id"])
                break
            try:
                out.extend(self._poll_company(ctx, asset, cik, st))
                st["stats"]["companies"] += 1
            except _Blocked as e:
                complete = False
                ctx.warn("SEC data.sec.gov 가 요청을 거부했습니다(%s). 이번 실행은 중단하고 다음 주기에 다시 시도합니다." % e)
                break
            except net.FetchError as e:
                st["stats"]["errors"] += 1
                failures.append("%s(%s)" % (asset["id"], e.status or "net"))
            except (ValueError, KeyError, TypeError) as e:
                st["stats"]["errors"] += 1
                failures.append("%s(parse: %s)" % (asset["id"], str(e)[:60]))
        if failures:
            complete = False
            ctx.warn("SEC 제출 목록 조회 실패: " + ", ".join(failures[:8]))
        if complete:
            # 모든 회사를 다 본 실행이면, 더는 대기 중이 아닌 접수번호의 재시도 기록을 지운다(무한히 쌓이지 않게).
            st["retry"] = {k: v for k, v in st["retry"].items() if k in st["pending"]}
        ctx.store.kv_set("sec_retry", st["retry"])
        stats = dict(st["stats"])
        stats["at"] = to_iso(ctx.now)
        stats["contact_ua"] = bool(ua)
        ctx.store.kv_set("sec_stats", stats)
        self.last_stats = stats
        return out

    # ------------------------------------------------------------------ 회사 하나
    def _poll_company(self, ctx: RunContext, asset: Dict[str, Any], cik: int, st: Dict[str, Any]) -> List[Item]:
        cfg = ctx.cfg
        try:
            sub = sec_json(SUBMISSIONS_URL % cik, timeout=20)
        except net.FetchError as e:
            if e.status in (403, 429):
                raise _Blocked(str(e.status))
            raise
        sym = str(asset.get("symbol") or asset["id"]).upper()
        tickers = [str(t).upper() for t in (sub.get("tickers") or [])]
        if tickers and sym not in tickers and asset["id"].upper() not in tickers:
            ctx.warn("SEC: CIK %d 의 티커 %s 에 %s 가 없어 건너뜁니다(CIK 매핑 확인 필요)." % (cik, tickers, sym))
            return []
        rows = rows_from_columns(((sub.get("filings") or {}).get("recent")) or {})
        key = "sec_seen:%d" % cik
        stored = ctx.store.kv_get(key)
        first_run = stored is None
        seen: Set[str] = set(stored or [])
        lookback = float(cfg.get("collectors.sec_insider.lookback_days", 3))
        catchup = float(cfg.get("collectors.sec_insider.catchup_days", 14))
        floor = ctx.now - timedelta(days=lookback if first_run else max(lookback, catchup))
        new = [r for r in rows if r["accession"] not in seen and r["accepted"] >= floor]
        new.sort(key=lambda r: r["accepted"])                      # 오래된 것부터: 이력이 순서대로 쌓인다
        done: Set[str] = set()
        cap = int(cfg.get("collectors.sec_insider.max_new_per_company", 25))
        if len(new) > cap:
            for r in new[:-cap]:
                done.add(r["accession"])                             # 폭주 방지: 가장 최근 cap 건만 처리
            new = new[-cap:]
        out: List[Item] = []
        st["lowinfo"] = []
        for r in new:
            st["stats"]["new"] += 1
            try:
                items, ok = self._handle(ctx, asset, cik, r, new, st)
            except Exception as e:  # 한 건의 문제로 회사 전체를 버리지 않는다
                log.warning("sec: %s %s failed: %s", asset["id"], r["accession"], e)
                st["stats"]["errors"] += 1
                items, ok = [], False
                if self._bump_retry(ctx, r["accession"], st):
                    ok = True
            out.extend(items)
            if ok:
                done.add(r["accession"])
                st["retry"].pop(r["accession"], None)
            else:
                st["stats"]["deferred"] += 1
                st["pending"].add(r["accession"])
        low = self._lowinfo_item(ctx, asset, cik, st.pop("lowinfo", []), st)
        if low is not None:
            out.append(low)
        keep = [r["accession"] for r in sorted(rows, key=lambda r: r["accepted"], reverse=True)
                if r["accession"] in seen or r["accession"] in done or r["accepted"] < floor]
        ctx.store.kv_set(key, keep[:200])
        return out

    def _bump_retry(self, ctx: RunContext, accession: str, st: Dict[str, Any]) -> bool:
        """재시도 횟수를 올리고, 한도를 넘었으면 True(포기)."""
        n = int(st["retry"].get(accession, 0)) + 1
        st["retry"][accession] = n
        return n >= int(ctx.cfg.get("collectors.sec_insider.max_detail_retries", 3))

    def _handle(self, ctx: RunContext, asset: Dict[str, Any], cik: int, r: Dict[str, Any],
                batch: List[Dict[str, Any]], st: Dict[str, Any]) -> Tuple[List[Item], bool]:
        form = r["form"]
        if form == FORM4:
            st["stats"]["form4"] += 1
            return self._form4(ctx, asset, cik, r, batch, st)
        if form == FORM4A:
            st["stats"]["form4_amend"] += 1      # 정정은 세기만 한다(새 알림·이력 추가 없음)
            return [], True
        if form == "144":
            st["stats"]["form144"] += 1
            return self._form144(ctx, asset, cik, r, batch, st)
        if form == "144/A":
            return [], True
        if form in ("8-K", "8-K/A"):
            st["stats"]["form8k"] += 1
            it = self._form8k(ctx, asset, cik, r)
            return ([it] if it else []), True
        if form in FORMS_13:
            st["stats"]["form13"] += 1
            it = self._form13(ctx, asset, cik, r, batch, st)
            return ([it] if it else []), True
        return [], True

    # ------------------------------------------------------------------ 원본 XML
    def _fetch_xml(self, ctx: RunContext, cik: int, r: Dict[str, Any], st: Dict[str, Any]) -> Tuple[Optional[bytes], bool]:
        """(XML 바이트 또는 None, 다음 실행에 다시 시도할지). 연락처 UA 가 없으면 (None, False)."""
        if not st["ua"]:
            if not st["warned_ua"]:
                st["warned_ua"] = True
                ctx.warn(
                    "SEC Form 4/144 상세(누가·몇 주·얼마)는 www.sec.gov 원본 XML 에 있고, SEC 는 연락처가 든 User-Agent 를 요구합니다. "
                    "config/settings.local.json 의 sec.user_agent(또는 환경변수 SEC_USER_AGENT)에 '이름 이메일' 형식으로 넣어 주세요. "
                    "지금은 접수 사실만 알립니다."
                )
            return None, False
        name = (r["primary_document"] or "").split("/")[-1]
        if not name.lower().endswith(".xml"):
            return None, False
        if not st["www_ok"]:
            return None, not self._bump_retry(ctx, r["accession"], st)
        if st["fetch_left"] <= 0 or time.monotonic() > st["deadline"]:
            if not st["warned_budget"]:
                st["warned_budget"] = True
                ctx.warn("SEC 새 보고서가 많아 일부 상세(Form 4/144 원본)는 다음 주기에 이어서 읽습니다.")
            return None, True
        st["fetch_left"] -= 1
        try:
            body = sec_fetch(primary_xml_url(cik, r["accession"], r["primary_document"]), timeout=20).body
            return body, False
        except net.FetchError as e:
            if e.status in (403, 429):
                st["www_ok"] = False
                ctx.store.kv_set("sec_www_block_until", to_iso(ctx.now + timedelta(minutes=15)))
                if not st["warned_block"]:
                    st["warned_block"] = True
                    ctx.warn(
                        "www.sec.gov 가 요청을 거부했습니다(HTTP %s). sec.user_agent 에 연락처(이메일)가 들어 있는지 확인하세요. "
                        "15분간 원본 XML 요청을 쉬고 그 뒤 다시 시도합니다." % e.status
                    )
            give_up = self._bump_retry(ctx, r["accession"], st)
            return None, not give_up

    def _names(self, ctx: RunContext, cik: int, batch: List[Dict[str, Any]], st: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
        """EFTS(일반 UA 로 열림)에서 접수번호별 관련인 이름. {accession: [{name, cik, ticker}]} — 회사당 실행당 1회."""
        if cik in st["names"]:
            return st["names"][cik]
        res: Dict[str, List[Dict[str, Any]]] = {}
        st["names"][cik] = res
        if not ctx.cfg.get("collectors.sec_insider.efts_names", True) or not st["efts_ok"]:
            return res
        forms = sorted(set(r["form"] for r in batch if r["form"] in (FORM4, "144") + FORMS_13))
        dates = sorted(r["filing_date"] for r in batch if r["filing_date"])
        if not forms or not dates:
            return res
        end = max(dates[-1], ctx.now.astimezone(TZ_ET).date().isoformat())
        q = urllib.parse.urlencode({
            "forms": ",".join(forms), "ciks": "%010d" % cik, "dateRange": "custom", "startdt": dates[0], "enddt": end,
        })
        try:
            d = sec_json(EFTS_URL + "?" + q, timeout=15)
        except (net.FetchError, ValueError) as e:
            log.info("sec: EFTS name lookup failed for CIK %d: %s", cik, e)
            if isinstance(e, net.FetchError) and e.status in (403, 429):
                st["efts_ok"] = False      # 막혔으면 이번 실행에서는 EFTS 를 더 부르지 않는다
            return res
        for h in ((d.get("hits") or {}).get("hits") or []):
            src = h.get("_source") or {}
            adsh = src.get("adsh") or str(h.get("_id", "")).split(":")[0]
            people: List[Dict[str, Any]] = []
            for dn in src.get("display_names") or []:
                m = _DISPLAY_RE.match(str(dn))
                if not m or int(m.group(3)) == cik:
                    continue
                people.append({"name": _clean(m.group(1)), "cik": int(m.group(3)), "ticker": (m.group(2) or "").strip()})
            if adsh:
                res[adsh] = people
        return res

    # ------------------------------------------------------------------ Form 4
    def _form4(self, ctx: RunContext, asset: Dict[str, Any], cik: int, r: Dict[str, Any],
               batch: List[Dict[str, Any]], st: Dict[str, Any]) -> Tuple[List[Item], bool]:
        raw, retry_later = self._fetch_xml(ctx, cik, r, st)
        if raw is None and retry_later:
            return [], False
        doc: Optional[Dict[str, Any]] = None
        if raw is not None:
            try:
                doc = parse_form4(raw)
            except (ET.ParseError, ValueError) as e:
                log.warning("sec: Form 4 XML parse failed %s: %s", r["accession"], e)
                st["stats"]["errors"] += 1
        if doc is None:
            people = self._names(ctx, cik, batch, st).get(r["accession"], [])
            if people and all(p["ticker"] for p in people):
                st["stats"]["skipped_not_issuer"] += 1     # 상대방이 상장사 → 이 회사가 다른 회사 지분을 보고한 것
            else:
                st["lowinfo"].append({"row": r, "people": people})
            return [], True
        if doc["issuer_cik"] and doc["issuer_cik"] != cik:
            st["stats"]["skipped_not_issuer"] += 1     # 이 회사가 '보고자'로서 다른 회사 주식을 거래한 보고
            return [], True
        st["stats"]["form4_detail"] += 1
        items = form4_items(ctx, asset, cik, r["accession"], r["accepted"], doc, emit=True)
        if not items:
            st["stats"]["form4_no_trade"] += 1
        return items, True

    def _lowinfo_item(self, ctx: RunContext, asset: Dict[str, Any], cik: int, cands: List[Dict[str, Any]],
                      st: Dict[str, Any]) -> Optional[Item]:
        """상세를 읽지 못한 Form 4 들을 회사별로 한 항목에 묶는다(한 회사가 같은 날 20건 넘게 내는 일이 흔하다)."""
        if not cands:
            return None
        cands = sorted(cands, key=lambda c: c["row"]["accepted"])
        rows = [c["row"] for c in cands]
        names: List[str] = []
        for c in cands:
            for p in c["people"]:
                n = display_name(p["name"])
                if n and n not in names:
                    names.append(n)
        label = ctx.cfg.asset_label(asset["id"])
        why = "상세는 SEC 연락처 UA 설정 후 표시" if not st["ua"] else "상세 XML 을 읽지 못함(원문 확인)"
        who = ", ".join(names[:2]) + (" 외 %d명" % (len(names) - 2) if len(names) > 2 else "")
        n = len(rows)
        report_dates = sorted(set(r["report_date"] for r in rows if r["report_date"]))
        if n == 1:
            title = "%s 내부자 거래 보고(Form 4) 접수%s — %s" % (label, (": " + who) if who else "", why)
            url = filing_index_url(cik, rows[0]["accession"])
            uid = "sec:%s:filing" % rows[0]["accession"]
        else:
            title = "%s 내부자 거래 보고(Form 4) %d건 접수%s — %s" % (label, n, (": " + who) if who else "", why)
            url = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=%010d&type=4&dateb=&owner=include&count=40" % cik
            uid = "sec:%s:filing+%d:%s" % (rows[0]["accession"], n - 1, rows[-1]["accession"])
        when = ""
        if report_dates:
            when = "거래일(보고 기준일) %s" % report_dates[0]
            if report_dates[-1] != report_dates[0]:
                when += "~%s" % report_dates[-1]
        summary = " · ".join(x for x in [
            ("보고자 %s" % ", ".join(names[:6])) + (" 외 %d명" % (len(names) - 6) if len(names) > 6 else "") if names else "",
            when,
            "접수 %s" % fmt_local(ctx.cfg, rows[-1]["accepted"]),
            "매수·매도 구분과 수량·금액은 원문 확인 필요"
            + ("(여러 임원이 한꺼번에 내는 보고는 대개 주식보상·세금 원천징수)" if n >= 3 else ""),
        ] if x)
        return Item(
            source="sec_form4", kind=KIND_INSIDER, title=title, url=url, published_at=rows[-1]["accepted"],
            summary=summary, lang="ko", tier=TIER_OFFICIAL, publisher=PUBLISHER, assets_hint=[asset["id"]],
            event_hint="disclosure", polarity_hint=0.0, magnitude_hint=0.15,
            extra={"form": "4", "cik": cik, "detail": False, "n_filings": n,
                   "accessions": [r["accession"] for r in rows], "filers": names, "report_dates": report_dates},
            uid=uid,
        )

    # ------------------------------------------------------------------ Form 144
    def _form144(self, ctx: RunContext, asset: Dict[str, Any], cik: int, r: Dict[str, Any],
                 batch: List[Dict[str, Any]], st: Dict[str, Any]) -> Tuple[List[Item], bool]:
        raw, retry_later = self._fetch_xml(ctx, cik, r, st)
        if raw is None and retry_later:
            return [], False
        d: Optional[Dict[str, Any]] = None
        if raw is not None:
            try:
                d = parse_form144(raw)
            except (ET.ParseError, ValueError) as e:
                log.warning("sec: Form 144 XML parse failed %s: %s", r["accession"], e)
                st["stats"]["errors"] += 1
        if d is not None and d["issuer_cik"] and d["issuer_cik"] != cik:
            st["stats"]["skipped_not_issuer"] += 1
            return [], True
        if raw is not None and d is not None:
            # 같은 신고서를 중개인이 두 번 접수하는 일이 있다(실측: 1분 간격, 접수번호만 다르고 내용은 바이트까지 같음).
            # 공백을 뺀 본문이 완전히 같을 때만 중복으로 본다 — 수량이 같아도 금액·날짜가 다르면 별개의 신고다.
            digest = hashlib.sha1(b"".join(raw.split())).hexdigest()[:16]
            key = "sec_144_digest:%d" % cik
            known = dict(ctx.store.kv_get(key, {}) or {})
            if known.get(digest, r["accession"]) != r["accession"]:
                st["stats"]["form144_dup"] = st["stats"].get("form144_dup", 0) + 1
                return [], True
            if digest not in known:
                known[digest] = r["accession"]
                ctx.store.kv_set(key, dict(list(known.items())[-60:]))
        label = ctx.cfg.asset_label(asset["id"])
        url = filing_index_url(cik, r["accession"])
        extra: Dict[str, Any] = {"form": "144", "accession": r["accession"], "cik": cik}
        if d is not None and (d["seller"] or d["shares"]):
            rel = _relationship_ko(d["relationships"])
            note = _relationship_note(d["relationships"])      # 예: 'Nonprofit founded by ...' — 직함처럼 이름 앞에 붙이지 않는다
            party = form144_party(d["seller"], d.get("signer", ""))
            if not party["entity"]:
                who = party["who"]
            elif party["who"]:
                who = "%s 측 %s" % (party["who"], party["kind"])          # '임원 Sabih Khan 측 신탁' — 명의는 요약에
            elif "임원" in rel or "이사" in rel:
                who = "측 %s %s" % (party["kind"], party["entity"])
            else:
                who = party["entity"]
            # 같은 사람이 며칠 간격으로 같은 수량을 또 신고하는 일이 흔하다(별개의 접수) → 예정일을 제목에 넣어 구분한다.
            day = ""
            if re.match(r"^\d{4}-\d\d-\d\d$", d["approx_sale_date"] or ""):
                day = "예정일 %d/%d" % (int(d["approx_sale_date"][5:7]), int(d["approx_sale_date"][8:10]))
            size = " · ".join(x for x in [
                ("%s주" % fmt_shares(d["shares"])) if d["shares"] else "",
                fmt_usd(d["value"]) if d["value"] else "",
                day,
            ] if x)
            title = "%s %s 매도 예정 신고(Form 144) %s%s" % (
                label, (" ".join(x for x in [rel, who] if x) or "내부자") + (("(%s)" % note) if note and who else ""),
                size, " (10b5-1 계획)" if d["planned"] else "",
            )
            mag = 0.12 if d["planned"] else 0.20
            if not d["planned"]:
                if d["value"] >= 5e6:
                    mag += 0.05
                if d["value"] >= 25e6:
                    mag += 0.05
            parts = [
                "매도 '예정' 신고이며 체결 내역이 아님(실제 매도는 뒤이은 Form 4 로 확인)",
                ("매도 명의 %s(%s)" % (party["entity"], party["kind"])) if party["entity"] else "",
                ("매도 예정일 %s" % d["approx_sale_date"]) if d["approx_sale_date"] else "",
                ("10b5-1 계획 채택일 %s — 사전계획 매도, 정보가치 낮음" % ", ".join(d["plan_dates"][:2])) if d["plan_dates"] else "",
                ("최근 3개월 기매도 %s주(%s)" % (fmt_shares(d["past3m_shares"]), fmt_usd(d["past3m_value"]))) if d["past3m_shares"] else "",
                "접수 %s" % fmt_local(ctx.cfg, r["accepted"]),
            ]
            extra.update({"detail": True, "seller": d["seller"], "seller_person": party["who"], "seller_entity": party["entity"],
                          "relationships": d["relationships"], "shares": d["shares"],
                          "value": d["value"], "approx_sale_date": d["approx_sale_date"], "planned": d["planned"],
                          "plan_dates": d["plan_dates"], "past3m_shares": d["past3m_shares"], "past3m_value": d["past3m_value"]})
        else:
            people = self._names(ctx, cik, batch, st).get(r["accession"], [])
            who = ", ".join(display_name(p["name"]) for p in people[:2])
            title = "%s 내부자 매도 예정 신고(Form 144) 접수%s" % (label, (": " + who) if who else "")
            mag = 0.20
            parts = [
                "매도 '예정' 신고이며 체결 내역이 아님(실제 매도는 뒤이은 Form 4 로 확인)",
                ("신고인 %s" % who) if who else "",
                "수량·금액·10b5-1 여부는 원문 확인 필요" + ("" if st["ua"] else "(SEC 연락처 UA 설정 시 자동 표시)"),
                "접수 %s" % fmt_local(ctx.cfg, r["accepted"]),
            ]
            extra.update({"detail": False, "filers": [p["name"] for p in people]})
        it = Item(
            source="sec_form144", kind=KIND_INSIDER, title=title, url=url, published_at=r["accepted"],
            summary=" · ".join(p for p in parts if p), lang="ko", tier=TIER_OFFICIAL, publisher=PUBLISHER,
            assets_hint=[asset["id"]], event_hint="insider_plan", polarity_hint=-0.6, magnitude_hint=round(mag, 3),
            extra=extra, uid="sec:%s:144" % r["accession"],
        )
        return [it], True

    # ------------------------------------------------------------------ 8-K
    def _form8k(self, ctx: RunContext, asset: Dict[str, Any], cik: int, r: Dict[str, Any]) -> Optional[Item]:
        codes = [c.strip() for c in (r["items"] or "").split(",") if c.strip()]
        known = [c for c in codes if c in ITEMS_8K]
        ranked = sorted((c for c in known if c != "9.01"), key=lambda c: -ITEMS_8K[c][2]) or known
        amend = r["form"].endswith("/A")
        label = ctx.cfg.asset_label(asset["id"])
        if ranked:
            lead = ranked[0]
            lead_label, event, mag, pol = ITEMS_8K[lead]
            if lead == "1.01":
                # 1.01(중요 계약)은 성격이 여러 가지다: 인수·지배권 항목과 같이 오면 M&A, 채무 항목과 같이 오면 금융 계약.
                if "2.01" in codes or "5.01" in codes:
                    event = "mna"
                elif "2.03" in codes:
                    lead_label, event = "중요 계약 체결(금융채무 동반)", "disclosure"
            head = "%s(Item %s)" % (lead_label, lead)
            if len(ranked) > 1:
                head += " 외 %d건" % (len(ranked) - 1)
        else:
            lead, event, mag, pol = "", "disclosure", 0.20, None
            head = "항목 미표기" if not codes else "Item %s" % ", ".join(codes[:3])
        if amend:
            mag *= 0.6
        title = "%s 8-K%s 공시: %s" % (label, " 정정" if amend else "", head)
        listing = ", ".join("%s %s" % (c, ITEMS_8K[c][0]) if c in ITEMS_8K else c for c in codes) or "없음"
        parts = [
            "항목: %s" % listing,
            ("사건 발생일 %s" % r["report_date"]) if r["report_date"] else "",
            "접수 %s" % fmt_local(ctx.cfg, r["accepted"]),
            "항목 번호만으로 분류한 것으로 본문 내용·방향은 원문 확인 필요",
        ]
        return Item(
            source="sec_8k", kind=KIND_FILING, title=title, url=filing_index_url(cik, r["accession"]),
            published_at=r["accepted"], summary=" · ".join(p for p in parts if p), lang="ko", tier=TIER_OFFICIAL,
            publisher=PUBLISHER, assets_hint=[asset["id"]], event_hint=event, polarity_hint=pol,
            magnitude_hint=round(mag, 3),
            extra={"form": r["form"], "accession": r["accession"], "cik": cik, "items": codes, "lead_item": lead,
                   "report_date": r["report_date"], "primary_document": r["primary_document"]},
            uid="sec:%s:8k" % r["accession"],
        )

    # ------------------------------------------------------------------ 13D / 13G
    def _form13(self, ctx: RunContext, asset: Dict[str, Any], cik: int, r: Dict[str, Any],
                batch: List[Dict[str, Any]], st: Dict[str, Any]) -> Optional[Item]:
        # 제출 목록에서 fileNumber(005-...)가 비어 있으면 이 회사가 '보고자'(다른 회사 지분 보유)인 문서다.
        if not r["file_number"]:
            st["stats"]["skipped_not_issuer"] += 1
            return None
        form = r["form"]
        is_d = "13D" in form
        amend = form.endswith("/A")
        mag = (0.30 if amend else 0.45) if is_d else (0.05 if amend else 0.15)
        people = self._names(ctx, cik, batch, st).get(r["accession"], [])
        who = ", ".join(display_name(p["name"]) for p in people[:2])
        label = ctx.cfg.asset_label(asset["id"])
        kind_ko = "5% 이상 대량보유 보고" if is_d else "5% 이상 보유 보고(수동적 투자자)"
        title = "%s %s(%s) 접수%s" % (label, kind_ko, form.replace("SCHEDULE", "Schedule"), (": " + who) if who else "")
        parts = [
            ("보고자 %s" % who) if who else "",
            "13D 는 경영 참여 가능성이 있는 보유자의 보고" if is_d else "13G 는 지수펀드 등 수동적 보유자의 정기 보고가 대부분(대형주에서는 잡음)",
            "정정 보고(기존 보유 내역 갱신)" if amend else "",
            "지분율·증감은 원문 확인 필요",
            "접수 %s" % fmt_local(ctx.cfg, r["accepted"]),
        ]
        return Item(
            source="sec_13dg", kind=KIND_FILING, title=title, url=filing_index_url(cik, r["accession"]),
            published_at=r["accepted"], summary=" · ".join(p for p in parts if p), lang="ko", tier=TIER_OFFICIAL,
            publisher=PUBLISHER, assets_hint=[asset["id"]], event_hint="ownership_change", polarity_hint=None,
            magnitude_hint=mag,
            extra={"form": form, "accession": r["accession"], "cik": cik, "filers": [p["name"] for p in people]},
            uid="sec:%s:13" % r["accession"],
        )


# ---------------------------------------------------------------------------
# Form 4 → 이력 저장 + 항목
# ---------------------------------------------------------------------------
def _days_between(d1: str, d2: date) -> Optional[int]:
    try:
        return (d2 - date.fromisoformat(d1[:10])).days
    except ValueError:
        return None


def _minus_days(d: str, n: int) -> str:
    try:
        return (date.fromisoformat(d[:10]) - timedelta(days=n)).isoformat()
    except ValueError:
        return d


def form4_items(ctx: RunContext, asset: Dict[str, Any], cik: int, accession: str, accepted: datetime,
                doc: Dict[str, Any], emit: bool = True, counter: Optional[Dict[str, int]] = None) -> List[Item]:
    """파싱된 Form 4 한 건을 insider_tx 이력에 넣고(emit=True 면) 알림 항목을 만든다.

    4/A(정정)는 저장도 알림도 하지 않는다. emit=False 는 과거 이력 채우기용.
    """
    if (doc.get("form") or "4").upper() != "4":
        return []
    agg = aggregate_form4(doc)
    own = owner_info(doc)
    asset_id = asset["id"]
    url = filing_index_url(cik, accession)
    label = ctx.cfg.asset_label(asset_id)
    who = own["display"] or "내부자"
    if own["n_owners"] > 1:
        who += " 외 %d인" % (own["n_owners"] - 1)
    accepted_et = accepted.astimezone(TZ_ET).date()
    out: List[Item] = []

    for tr in agg["trades"]:
        side = tr["side"]
        tx_key = "sec:%s:%s:%s" % (accession, own["key"], side)
        tx_date = tr["tx_date"] or accepted_et.isoformat()
        cls, n_cluster = "unknown", 1
        n_hist = 0
        if emit:
            try:
                since = "%04d-01-01" % (int(tx_date[:4]) - 3)
            except ValueError:
                since = _minus_days(tx_date, 1200)
            hist = [h for h in ctx.store.insider_history(asset_id, since) if not str(h["tx_key"]).startswith("sec:%s:" % accession)]
            mine = [h["tx_date"] for h in hist if h["filer"] == own["filer"]]
            n_hist = len(mine)
            cls = ins.classify_insider(mine, tx_date)
            d30 = _minus_days(tx_date, 30)
            recent = [{"side": h["side"], "planned": h["planned"], "filer": h["filer"]}
                      for h in hist if d30 <= h["tx_date"] <= (tr["tx_date_last"] or tx_date)]
            # 사전계획 거래는 '동시 거래(클러스터)'의 일원으로 치지 않는다(남의 클러스터에도 세지 않는 것과 같은 기준).
            n_cluster = 1 if tr["planned"] else ins.cluster_count(recent, side, own["filer"])
        added = ctx.store.add_insider_tx(
            tx_key, market="US", asset=asset_id, filer=own["filer"], role=own["role"],
            is_officer=int(own["is_officer"]), is_director=int(own["is_director"]), is_ten_pct=int(own["is_ten_pct"]),
            tx_date=tx_date, filed_at=to_iso(accepted), code=tr["code"], side=side, shares=tr["shares"],
            price=round(tr["price"], 6), value=round(tr["value"], 2), holdings_after=tr["holdings_after"],
            planned=int(tr["planned"]), url=url,
            extra={"accession": accession, "owner_cik": own["cik"], "owner_name": own["name"], "n_rows": tr["n_rows"],
                   "tx_date_last": tr["tx_date_last"], "indirect_shares": tr["indirect_shares"]},
        )
        if counter is not None and added:
            counter["stored"] = counter.get("stored", 0) + 1
        if not emit:
            continue
        mag, reasons = ins.score_trade(
            side, tr["value"], role=own["role"], is_officer=own["is_officer"], is_director=own["is_director"],
            is_ten_pct=own["is_ten_pct"], planned=tr["planned"], n_cluster=n_cluster, classification=cls,
            pct_of_holdings=tr["pct_of_holdings"],
        )
        top = ins.is_top_exec(own["role"])
        tags = ins.labels(cls, tr["planned"], n_cluster, top)
        verb = "장내매수" if side == "buy" else "장내매도"
        title = "%s %s %s %s %s주%s%s" % (
            label, own["role_ko"], who, verb, fmt_shares(tr["shares"]),
            (" · " + fmt_usd(tr["value"])) if tr["value"] else "",
            " (10b5-1 계획)" if tr["planned"] else "",
        )
        parts: List[str] = list(reasons)
        if tags:
            parts.append("꼬리표: " + ", ".join(tags))
        if tr["price"]:
            rng = ""
            if tr["price_min"] is not None and tr["price_max"] is not None and tr["price_max"] > tr["price_min"]:
                rng = "(행별 $%.2f~$%.2f, %d건 합산)" % (tr["price_min"], tr["price_max"], tr["n_rows"])
            parts.append("평균 단가 $%.2f%s" % (tr["price"], rng))
        if tr["holdings_after"] is not None:
            hold = "거래 후 보유 %s주" % fmt_shares(tr["holdings_after"])
            if tr["pct_of_holdings"] is not None:
                hold += "(거래 전 보유의 %.1f%% %s)" % (tr["pct_of_holdings"] * 100, "처분" if side == "sell" else "확대")
            elif side == "buy":
                hold += "(이전 보유 0주 또는 미상 — 비율 계산 안 함)"
            parts.append(hold)
        if tr["indirect_shares"]:
            parts.append("간접 보유분 %s주 포함%s" % (
                fmt_shares(tr["indirect_shares"]),
                ("(" + ", ".join(tr["indirect_nature"][:2]) + ")") if tr["indirect_nature"] else "",
            ))
        if agg["tax_shares"]:
            parts.append("세금 원천징수용 매도 %s주는 제외" % fmt_shares(agg["tax_shares"]))
        when = "거래일 %s" % tx_date
        if tr["tx_date_last"] and tr["tx_date_last"] != tx_date:
            when += "~%s" % tr["tx_date_last"]
        lag = _days_between(tr["tx_date_last"] or tx_date, accepted_et)
        when += " → 접수 %s" % fmt_local(ctx.cfg, accepted)
        if lag is not None and lag >= 0:
            when += "(거래 %d일 뒤 공시)" % lag
        parts.append(when)
        if cls == "unknown":
            parts.append("내부자 유형 미분류(이 도구에 쌓인 이 사람의 과거 거래 %d건 — 직전 3개 연도 이력이 다 있어야 분류)" % n_hist)
        if _ADS_RE.search(tr["title"] or ""):
            parts.append("미국 예탁증권(ADS) 기준 수량")
        elif doc.get("foreign_symbol"):
            parts.append("본국 상장주식 기준 수량·달러 환산가")
        out.append(Item(
            source="sec_form4", kind=KIND_INSIDER, title=title, url=url, published_at=accepted,
            summary=" · ".join(parts), lang="ko", tier=TIER_OFFICIAL, publisher=PUBLISHER,
            assets_hint=[asset_id], event_hint="insider_buy" if side == "buy" else "insider_sell",
            polarity_hint=1.0 if side == "buy" else -1.0, magnitude_hint=round(mag, 4),
            extra={
                "form": "4", "accession": accession, "cik": cik, "detail": True,
                "owner": own["name"], "owner_cik": own["cik"], "role": own["role"],
                "is_officer": own["is_officer"], "is_director": own["is_director"], "is_ten_pct": own["is_ten_pct"],
                "side": side, "code": tr["code"], "shares": tr["shares"], "price": round(tr["price"], 4),
                "value": round(tr["value"], 2), "n_rows": tr["n_rows"],
                "holdings_after": tr["holdings_after"], "pct_of_holdings": tr["pct_of_holdings"],
                "planned": tr["planned"], "planned_by": tr["planned_by"],
                "classification": cls, "history_trades": n_hist, "n_cluster": n_cluster, "labels": tags, "reasons": reasons,
                "tx_date": tx_date, "tx_date_last": tr["tx_date_last"], "lag_days": lag,
                "indirect_shares": tr["indirect_shares"], "other_codes": agg["other_codes"], "skipped": agg["skipped"],
            },
            uid=tx_key,
        ))

    if emit and not agg["trades"]:
        # 장내 거래는 없고 각주가 '사적 거래'라고 밝힌 P/S 만 있는 경우: 이력에는 넣지 않고 낮은 강도로만 알린다.
        for tr in agg["private"]:
            side = tr["side"]
            verb = "매수" if side == "buy" else "매도"
            title = "%s %s %s 장외·사적 %s %s주%s" % (
                label, own["role_ko"], who, verb, fmt_shares(tr["shares"]),
                (" · " + fmt_usd(tr["value"])) if tr["value"] else "",
            )
            lag = _days_between(tr["tx_date_last"] or tr["tx_date"], accepted_et)
            summary = " · ".join([
                "각주상 공개시장 거래가 아님(사적 협상·발행사 직접 거래·내부 구조조정 등) — 장내 매매 신호로 보지 않음",
                "거래일 %s → 접수 %s" % (tr["tx_date"], fmt_local(ctx.cfg, accepted)),
            ])
            out.append(Item(
                source="sec_form4", kind=KIND_INSIDER, title=title, url=url, published_at=accepted, summary=summary,
                lang="ko", tier=TIER_OFFICIAL, publisher=PUBLISHER, assets_hint=[asset_id],
                event_hint="insider_buy" if side == "buy" else "insider_sell",
                polarity_hint=0.3 if side == "buy" else -0.3, magnitude_hint=0.10,
                extra={"form": "4", "accession": accession, "cik": cik, "detail": True, "private": True,
                       "owner": own["name"], "role": own["role"], "side": side, "shares": tr["shares"],
                       "value": round(tr["value"], 2), "tx_date": tr["tx_date"], "lag_days": lag},
                uid="sec:%s:%s:%s:private" % (accession, own["key"], side),
            ))
    return out


# ---------------------------------------------------------------------------
# 과거 이력 채우기 (항목을 내지 않는다)
# ---------------------------------------------------------------------------
def backfill(ctx: RunContext, years: float = 3, max_filings: Optional[int] = None,
             symbols: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """관심 미국 종목의 과거 Form 4 를 insider_tx 에 채운다(연속거래/기회주의적 분류에 3개 연도 이력이 필요).

    - 연락처 UA 가 있어야 한다(www.sec.gov 원본 XML). 요청 간격은 radar.net 이 호스트별로 지킨다(약 3회/초 이하).
    - 재개 가능: 회사별 처리한 접수번호를 kv 'sec_backfill:<cik>' 에 남긴다. max_filings 로 한 번에 처리할 양을 제한한다.
    - 403/429 를 만나면 즉시 멈추고 진행 상황을 저장한다.
    """
    ua = contact_user_agent(ctx)
    stats: Dict[str, Any] = {"fetched": 0, "stored": 0, "skipped": 0, "errors": 0, "blocked": False, "complete": [], "remaining": 0}
    if not ua:
        stats["error"] = "sec.user_agent 가 없어 과거 이력을 받을 수 없습니다."
        ctx.warn("SEC 과거 이력 채우기: " + stats["error"])
        return stats
    apply_user_agent(ua)
    cutoff = (ctx.now - timedelta(days=365.25 * float(years))).date().isoformat()
    only = set(s.upper() for s in symbols) if symbols else None
    budget = max_filings if max_filings is not None else 10 ** 9

    for asset in us_watchlist(ctx):
        if stats["blocked"]:
            break
        sym = str(asset.get("symbol") or asset["id"]).upper()
        if only is not None and sym not in only and asset["id"].upper() not in only:
            continue
        cik = resolve_cik(ctx, asset)
        if not cik:
            continue
        key = "sec_backfill:%d" % cik
        state = ctx.store.kv_get(key, {}) or {}
        if state.get("complete_from") and state["complete_from"] <= cutoff:
            stats["complete"].append(asset["id"])
            continue
        done: Set[str] = set(state.get("done") or [])
        try:
            sub = sec_json(SUBMISSIONS_URL % cik, timeout=20)
            filings = sub.get("filings") or {}
            rows = rows_from_columns(filings.get("recent") or {}, forms=(FORM4,))
            for page in filings.get("files") or []:
                if str(page.get("filingTo") or "") >= cutoff and page.get("name"):
                    rows += rows_from_columns(sec_json(SUBMISSIONS_PAGE_URL % page["name"], timeout=30), forms=(FORM4,))
        except net.FetchError as e:
            stats["errors"] += 1
            if e.status in (403, 429):
                stats["blocked"] = True
            continue
        todo = [r for r in rows if r["filing_date"] >= cutoff and r["accession"] not in done]
        todo.sort(key=lambda r: r["accepted"], reverse=True)       # 최근 것부터: 중간에 멈춰도 최근 이력이 먼저 찬다
        n_here = 0
        for r in todo:
            if budget <= 0:
                break
            budget -= 1
            try:
                raw = sec_fetch(primary_xml_url(cik, r["accession"], r["primary_document"]), timeout=30).body
                stats["fetched"] += 1
                doc = parse_form4(raw)
                if doc["issuer_cik"] and doc["issuer_cik"] != cik:
                    stats["skipped"] += 1
                else:
                    form4_items(ctx, asset, cik, r["accession"], r["accepted"], doc, emit=False, counter=stats)
            except net.FetchError as e:
                stats["errors"] += 1
                if e.status in (403, 429):
                    stats["blocked"] = True
                    break
                if e.status != 404:
                    continue            # 일시 오류는 다음 실행에서 다시 시도(done 에 넣지 않는다)
            except (ET.ParseError, ValueError) as e:
                stats["errors"] += 1
                log.info("sec backfill: parse failed %s: %s", r["accession"], e)
            done.add(r["accession"])
            n_here += 1
            if n_here % 20 == 0:
                ctx.store.kv_set(key, {"done": sorted(done), "cutoff": cutoff})
                ctx.store.commit()
        left = len([r for r in todo if r["accession"] not in done])
        state = {"done": sorted(done), "cutoff": cutoff}
        if left == 0 and not stats["blocked"]:
            state["complete_from"] = cutoff
            stats["complete"].append(asset["id"])
        stats["remaining"] += left
        ctx.store.kv_set(key, state)
        ctx.store.commit()
    return stats
