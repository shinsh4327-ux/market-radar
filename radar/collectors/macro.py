"""거시 지표 수집기 두 개.

A) MacroCalendarCollector ('macro_calendar')
   Nasdaq 경제 캘린더(api.nasdaq.com/api/calendar/economicevents, 키 불필요, 비공식)를 읽어
   · 관심 지표(config/events.json 의 macro_releases)의 '실제' 값이 비어 있다가 채워지는 순간(=발표)을 잡고
   · 서프라이즈(실제 − 예상)를 σ 로 환산해 금리·달러·원화·지수의 '예상' 반응을 extra['factor_moves'] 로 넘긴다.
   · 하루 한 번 '오늘/내일 주요 지표 일정' 항목을 만들고, 앞으로 일주일 치 일정을 kv 'macro_upcoming' 에 둔다.
   · 일정은 Nasdaq 의 미래 날짜 조회가 불안정하므로(아래 5) ForexFactory 주간 JSON(nfs.faireconomy.media,
     예상·이전만 있고 실제 값·한국 지표는 없음)을 보조로 읽어 합친다. '실제' 값의 출처는 언제나 Nasdaq 이다.

   실측으로 확인한 이 엔드포인트의 버릇(2026-11-27 재확인):
   1) 날짜 밀림: 조회 날짜 = 실제(미 동부) 날짜 + 1일. 목요일에만 나오는 신규 실업수당 청구가 금요일 날짜 조회에,
      12/4(금) 고용보고서가 date=12-05 에, 12/9(수) FOMC 가 date=12-10 에 들어 있다.
   2) 'gmt' 필드는 GMT 가 아니라 미 동부시간(한국 09:00 발표가 전날 19:00/20:00 으로 나온다).
   3) 빈 값: actual 은 '&nbsp;', consensus 는 ' '. 값은 단위가 붙은 문자열('4.3%', '90K', '42.65B', '1,697K').
   4) 같은 이름의 행이 전월비/전년비로 두 번 나오고 순서가 일정하지 않다(소매판매는 전년비가 먼저였다).
      → 예상치가 있는 행, 그다음 절댓값이 작은 행(통상 전월비), 그다음 먼저 나온 행 순으로 고른다.
   5) 같은 날짜가 어떤 때는 'No record found'(data=null), 몇 분 뒤에는 정상으로 온다 → 빈 응답으로 저장분을 지우지 않는다.
   6) 과거는 약 19일치만 준다 → 본 행을 kv 에 쌓아 자체 서프라이즈 이력을 만든다.
   7) 이름이 설정(events.json)과 다른 지표가 있다(2026-12-02 실측): ISM 서비스업은 'ISM Non-Manufacturing PMI',
      미국 GDP 성장률은 'GDP', 한국 소비자물가는 'CPI'(전년비·전월비 두 행) → _NASDAQ_ALIASES 로 잇는다.

B) KrExportsCollector ('kr_exports')
   관세청 보도자료 게시판에서 '1~10일 / 1~20일 수출입 현황 [잠정치]' 를 찾아 본문 숫자를 뽑는다.
   상세 페이지는 목록에 같이 실린 data-id 와 data-url(해시)을 둘 다 넘겨야 열린다(해시는 게시물마다 고정 — 5일 간격 실측).
   사이트가 느리고(목록 3~8초, 상세 최대 9초) 가끔 TLS 연결을 끊는다(SSLEOFError). 그래서 평소 실행은
   목록 1쪽(listCo=30 → 약 3주치)만 읽고 전체 15초 예산을 넘기지 않는다. 예산 안에 못 읽은 상세는
   kv 대기열에 남겨 다음 실행(대기열이 있으면 10분 뒤)에서 목록을 건너뛰고 바로 읽는다.
   본문(HTML)에는 총수출·수입·무역수지·조업일수·일평균 증가율·반도체 수출액까지만 있고,
   반도체 '증가율'은 첨부(hwpx/pdf)에만 있어 여기서는 None 이 될 수 있다(패턴은 방어적으로 둔다).

kv 키
   macro_rows:<실제날짜>   그날 본 행 목록(관심 국가만, 설명문 제외)
   macro_fired             {uid: {"date","at","emitted"}} 이미 처리한 발표
   macro_hist:<국가>|<match> [[날짜, 실제, 예상, 이전], ...] 자체 서프라이즈 이력
   macro_upcoming          [{when_utc, label, consensus, previous, country, tier, ...}] 다이제스트용(앞으로 약 7일)
   macro_ff                {tried_at, next_try, fetched_at, events} ForexFactory 주간 일정 캐시(미국 행만)
   macro_recent            최근 발표 요약(다이제스트용, 최대 30개)
   macro_cal_state         {last_wide, lookahead_date, far_date, lookahead_sent, dates, shift_warned}
   kr_exports_hist         관세청 발표 파싱 결과 목록(직전 발표와 비교용)
   kr_exports_state        {last_scan, last_list, queue, retry_soon, fail_streak, gave_up}

설정 키(모두 선택, 괄호 안은 기본값)
   macro.max_age_hours(30) · macro.min_abs_z(0.5) · macro.lookahead_hours(36) · macro.lookahead_max_tier(2)
   macro.upcoming_kv_hours(168) · macro.ff_include_high(true) · macro.rows_keep_days(45) · macro.sigma_floor_ratio(0.5)
   collectors.macro_calendar: date_shift_days(1) · lookahead_every_hours(3) · far_days(5) · backfill_days(0)
                              time_budget_sec(40) · ff_fallback(true) · ff_every_min(180)
   collectors.kr_exports:     time_budget_sec(15) · list_count(50) · max_age_days(4) · include_monthly(false)
                              meaningful_pp(5) · bootstrap_prints(1) · hold_hours(2) · reparse_hours(6)
                              detail_max_tries(6) · retry_min(10) · max_quick_retries(4) · replay_pages(3) · replay_budget_sec(90)
   events.json 의 macro_releases 항목에는 "aliases"(Nasdaq 의 다른 이름), "pick"(min_abs|max_abs|first|last),
   "ff"(ForexFactory 제목), "loose", "use_previous" 를 더 줄 수 있다.
"""
from __future__ import annotations

import html
import math
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .. import net
from ..models import KIND_MACRO, TIER_OFFICIAL, UTC, Item, from_iso, to_iso
from ..timeutil import ET, KST
from .base import Collector, RunContext

NASDAQ_CAL = "https://api.nasdaq.com/api/calendar/economicevents?date=%s"
NASDAQ_PAGE = "https://www.nasdaq.com/market-activity/economic-calendar"
FF_WEEK = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
KCS_LIST = "https://www.customs.go.kr/kcs/na/ntt/selectNttList.do?mi=2891&bbsId=1362"
KCS_DETAIL = "https://www.customs.go.kr/kcs/na/ntt/selectNttInfo.do?mi=2891&bbsId=1362&nttSn=%s&nttSnUrl=%s"

# 비공식 엔드포인트·관공서 사이트이므로 넉넉한 간격을 둔다(설정에서 이미 정했으면 건드리지 않는다).
net.HOST_MIN_INTERVAL.setdefault("api.nasdaq.com", 1.2)
net.HOST_MIN_INTERVAL.setdefault("www.customs.go.kr", 1.0)
net.HOST_MIN_INTERVAL.setdefault("nfs.faireconomy.media", 2.0)

DATE_SHIFT_DAYS = 1          # 조회 날짜 = 실제 날짜 + 1
Z_CLIP = 4.0
MIN_HISTORY = 8              # 자체 이력이 이만큼 쌓이면 사전 σ 대신 이력의 표준편차를 쓴다

_WD_KO = ["월", "화", "수", "목", "금", "토", "일"]


def _monotonic() -> float:
    """시간 예산 계산용 시계(테스트에서 바꿔 끼운다)."""
    return time.monotonic()


# ---------------------------------------------------------------------------
# 값 파서
# ---------------------------------------------------------------------------
_NUM = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([KMBT])?\s*(%)?$", re.I)
_MULT = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def clean_value(s: Any) -> Optional[str]:
    """캘린더 셀 → 표시용 문자열. 빈 칸('&nbsp;', ' ', '', '-')은 None."""
    if s is None:
        return None
    t = html.unescape(str(s)).replace("\xa0", " ").strip()
    if not t or t in ("-", "--", "N/A", "n/a"):
        return None
    return t


def parse_value(s: Any) -> Tuple[Optional[float], str]:
    """'4.3%' → (4.3, '%'), '90K' → (90000.0, ''), '42.65B' → (4.265e10, ''), '1,697K' → (1697000.0, '')."""
    t = clean_value(s)
    if t is None:
        return None, ""
    t = t.replace(",", "").replace("−", "-").replace("–", "-").replace(" ", "")
    m = _NUM.match(t)
    if not m:
        return None, ""
    try:
        v = float(m.group(1))
    except ValueError:
        return None, ""
    if m.group(2):
        v *= _MULT[m.group(2).upper()]
    return v, ("%" if m.group(3) else "")


def parse_number(s: Any) -> Optional[float]:
    return parse_value(s)[0]


# ---------------------------------------------------------------------------
# 날짜·시각
# ---------------------------------------------------------------------------
def et_date(now: datetime) -> date:
    return now.astimezone(ET).date()


def query_date_for(real: date, shift_days: int = DATE_SHIFT_DAYS) -> str:
    """실제(미 동부) 날짜의 이벤트를 보려면 넣어야 하는 조회 날짜."""
    return (real + timedelta(days=shift_days)).isoformat()


def real_date_for(query: str, shift_days: int = DATE_SHIFT_DAYS) -> date:
    return date.fromisoformat(query) - timedelta(days=shift_days)


_HM = re.compile(r"^(\d{1,2}):(\d{2})$")


def release_time_utc(real_date: str, hm: Optional[str]) -> Optional[datetime]:
    """'gmt' 필드(실은 미 동부시간 HH:MM) + 실제 날짜 → UTC. 'All Day'·'24H'·'Tentative' 는 None."""
    m = _HM.match((hm or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    d = date.fromisoformat(real_date)
    return datetime(d.year, d.month, d.day, h, mi, tzinfo=ET).astimezone(UTC)


def _fmt(dt: datetime, tz: Any, with_date: bool = True) -> str:
    l = dt.astimezone(tz)
    return l.strftime("%m/%d %H:%M") if with_date else l.strftime("%H:%M")


# ---------------------------------------------------------------------------
# 캘린더 응답 → 행
# ---------------------------------------------------------------------------
def parse_calendar(payload: Any, query_date: str, shift_days: int = DATE_SHIFT_DAYS) -> Optional[List[Dict[str, Any]]]:
    """응답 JSON → 행 목록. 'No record found'(data=null)나 모양이 다른 응답은 None."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    rows = data.get("rows")
    if not isinstance(rows, list):
        return None
    real = real_date_for(query_date, shift_days).isoformat()
    out: List[Dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = clean_value(r.get("eventName"))
        if not name:
            continue
        out.append({
            "date": real,
            "time": (clean_value(r.get("gmt")) or ""),
            "country": clean_value(r.get("country")) or "",
            "event": re.sub(r"\s+", " ", name),
            "actual": clean_value(r.get("actual")),
            "consensus": clean_value(r.get("consensus")),
            "previous": clean_value(r.get("previous")),
        })
    return out


# ---------------------------------------------------------------------------
# 지표 정의와 행 매칭
# ---------------------------------------------------------------------------
def _matches(d: Dict[str, Any]) -> List[str]:
    m = d.get("match")
    if isinstance(m, (list, tuple)):
        return [str(x) for x in m if x]
    return [str(m)] if m else []


def def_key(d: Dict[str, Any]) -> str:
    return "%s|%s" % (d.get("country", ""), _matches(d)[0] if _matches(d) else "")


# Nasdaq 캘린더가 설정(events.json)의 match 와 다른 이름으로 싣는 지표(실측). 별칭은 '이름 전체가 같을 때'만 인정한다
# ('GDP' 별칭이 'GDP Price Index' 를 끌어오지 않게). 정의에 "aliases": [...] / "pick": "..." 가 있으면 그쪽이 우선.
_NASDAQ_ALIASES: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("united states", "ism services pmi"): {"names": ["ISM Non-Manufacturing PMI"]},     # 2026-12-02 조회(12/3 일정)
    ("united states", "gdp growth rate"): {"names": ["GDP"]},                             # 2026-11-25 발표분: 4.3% / 예상 3.4%
    ("south korea", "inflation rate"): {"names": ["CPI"], "pick": "max_abs"},             # 2026-12-01: 전년비 2.7%, 전월비 -0.3%
}


def _builtin_alias(d: Dict[str, Any]) -> Dict[str, Any]:
    ms = _matches(d)
    if not ms:
        return {}
    return _NASDAQ_ALIASES.get((str(d.get("country") or "").lower(), ms[0].strip().lower()), {})


def _aliases(d: Dict[str, Any]) -> List[str]:
    a = d.get("aliases")
    if isinstance(a, (list, tuple)):
        return [str(x) for x in a if x]
    return list(_builtin_alias(d).get("names") or [])


def pick_mode(d: Dict[str, Any]) -> str:
    return str(d.get("pick") or _builtin_alias(d).get("pick") or "min_abs")


def _find_bounded(name: str, needle: str) -> int:
    """name 안에서 needle 을 '낱말 경계'로 찾는다('GDPNow' 는 'GDP' 가 아니다). 없으면 -1."""
    m = re.search(r"(?<![A-Za-z0-9])" + re.escape(needle) + r"(?![A-Za-z0-9])", name, re.I)
    return m.start() if m else -1


def best_def(row: Dict[str, Any], defs: Sequence[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], int]:
    """행에 가장 잘 맞는 정의(가장 긴 match 우선)와 등급.

    등급 0 = 이름이 match 와 정확히 같다, 1 = match 로 시작한다('CPI Index, s.a'),
    2 = 앞에 수식어가 붙었다('Cleveland CPI', 'Private Nonfarm Payrolls' — 다른 지표다).
    별칭(_aliases)은 이름 전체가 같을 때만 등급 0 으로 인정한다.
    """
    name = row.get("event", "")
    country = (row.get("country") or "").lower()
    best: Optional[Tuple[int, int, Dict[str, Any]]] = None      # (-len(match), rank, def)
    for d in defs:
        if (d.get("country") or "").lower() != country:
            continue
        for al in _aliases(d):
            if name.strip().lower() == al.strip().lower():
                cand = (-len(al), 0, d)
                if best is None or cand[:2] < best[:2]:
                    best = cand
        for m in _matches(d):
            pos = _find_bounded(name, m)
            if pos < 0:
                continue
            rank = 0 if name.strip().lower() == m.strip().lower() else (1 if pos == 0 else 2)
            cand = (-len(m), rank, d)
            if best is None or cand[:2] < best[:2]:
                best = cand
    if best is None:
        return None, 9
    return best[2], best[1]


def _ref_abs(row: Dict[str, Any]) -> float:
    for k in ("consensus", "previous", "actual"):
        v = parse_number(row.get(k))
        if v is not None:
            return abs(v)
    return float("inf")


def pick_variant(pool: Sequence[Dict[str, Any]], mode: str = "min_abs") -> Dict[str, Any]:
    """같은 이름의 행(전월비/전년비 등) 중 하나를 고른다.

    예상치가 있는 행이 먼저. 그다음 mode: 'min_abs'(기본, 절댓값이 작은 쪽 = 통상 전월비),
    'max_abs'(통상 전년비), 'first', 'last'. 동률이면 먼저 나온 행.
    발표 전후로 같은 행이 뽑히도록 '실제' 값은 예상·이전이 모두 없을 때만 본다.
    """
    idx = list(range(len(pool)))

    def key(i: int) -> Tuple[int, float, int]:
        r = pool[i]
        has_c = 0 if parse_number(r.get("consensus")) is not None else 1
        if mode == "max_abs":
            a = _ref_abs(r)
            mag = -a if a != float("inf") else float("inf")
        elif mode == "first":
            mag = 0.0
        elif mode == "last":
            mag = 0.0
            return (has_c, mag, -i)
        else:
            mag = _ref_abs(r)
        return (has_c, mag, i)

    return pool[min(idx, key=key)]


def select_releases(rows: Sequence[Dict[str, Any]], defs: Sequence[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any], int]]:
    """하루치 행에서 정의마다 대표 행 하나를 고른다 → [(정의, 행, 같은 이름 행 수)]."""
    groups: Dict[str, Tuple[Dict[str, Any], List[Tuple[int, Dict[str, Any]]]]] = {}
    for r in rows:
        d, rank = best_def(r, defs)
        if d is None:
            continue
        groups.setdefault(def_key(d), (d, []))[1].append((rank, r))
    out: List[Tuple[Dict[str, Any], Dict[str, Any], int]] = []
    for _, (d, cands) in groups.items():
        top = min(rank for rank, _ in cands)
        if top >= 2 and not d.get("loose"):
            continue            # 수식어가 앞에 붙은 이름뿐이면 다른 지표로 본다
        pool = [r for rank, r in cands if rank == top]
        if top >= 1:
            shortest = min(len(r["event"]) for r in pool)
            pool = [r for r in pool if len(r["event"]) == shortest]
            first_name = pool[0]["event"].lower()
            pool = [r for r in pool if r["event"].lower() == first_name]
        out.append((d, pick_variant(pool, pick_mode(d)), len(pool)))
    return out


# ---------------------------------------------------------------------------
# 서프라이즈
# ---------------------------------------------------------------------------
def _stdev(xs: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def history_sigma(hist: Sequence[Sequence[Any]], d: Dict[str, Any], before: str, floor_ratio: float = 0.5) -> Tuple[float, str, int]:
    """(σ, 출처 'history'|'prior', 관측 수). 이력은 [날짜, 실제, 예상, 이전] 목록."""
    prior = float(d.get("sigma") or 0.0)
    sur: List[float] = []
    for h in hist or []:
        if len(h) < 3 or not h[0] or str(h[0]) >= before or h[1] is None:
            continue
        ref = h[2]
        if ref is None and d.get("use_previous") and len(h) > 3:
            ref = h[3]
        if ref is None:
            continue
        sur.append(float(h[1]) - float(ref))
    if len(sur) >= MIN_HISTORY:
        sd = _stdev(sur)
        if sd > 0:
            # 이력이 짧을 때 우연히 조용했던 구간 때문에 σ 가 터무니없이 작아지는 것을 막는다.
            return max(sd, floor_ratio * prior) if prior > 0 else sd, "history", len(sur)
    return prior, "prior", len(sur)


def compute_surprise(row: Dict[str, Any], d: Dict[str, Any], hist: Sequence[Sequence[Any]], floor_ratio: float = 0.5) -> Optional[Dict[str, Any]]:
    """실제·예상(없으면 use_previous 일 때 이전) → 서프라이즈와 z. 계산할 수 없으면 None."""
    actual, _unit_a = parse_value(row.get("actual"))
    if actual is None:
        return None
    cons = parse_number(row.get("consensus"))
    prev = parse_number(row.get("previous"))
    ref, ref_kind = cons, "consensus"
    if ref is None and d.get("use_previous") and prev is not None:
        ref, ref_kind = prev, "previous"
    if ref is None:
        return None
    ref_unit = parse_value(row.get("consensus") if ref_kind == "consensus" else row.get("previous"))[1]
    if ref_unit != _unit_a:
        return None             # '%' 와 수량이 섞인 행(형식 오류)은 서프라이즈를 계산하지 않는다
    sigma, src, n = history_sigma(hist, d, row["date"], floor_ratio)
    if sigma <= 0:
        return None
    surprise = actual - ref
    raw_z = surprise / sigma
    sign = float(d.get("sign", 1) or 1)
    z = max(-Z_CLIP, min(Z_CLIP, sign * raw_z))
    return {
        "actual": actual, "ref": ref, "ref_kind": ref_kind, "surprise": surprise,
        "raw_z": max(-Z_CLIP, min(Z_CLIP, raw_z)), "z": z, "sigma": sigma, "sigma_source": src, "n_hist": n,
    }


def factor_payload(d: Dict[str, Any], z: float) -> Tuple[Dict[str, float], Dict[str, float]]:
    """(factor_moves, factor_z). moves 는 1σ 당 반응 × z (금리는 bp, 나머지는 %)."""
    moves: Dict[str, float] = {}
    zs: Dict[str, float] = {}
    for f, imp in (d.get("impulse_per_sigma") or {}).items():
        try:
            imp = float(imp)
        except (TypeError, ValueError):
            continue
        if imp == 0:
            continue
        moves[f] = round(imp * z, 3) + 0.0          # + 0.0: 예상 부합(z=0)일 때 '-0.0' 이 나가지 않게
        zs[f] = round(z * (1.0 if imp > 0 else -1.0), 2) + 0.0
    return moves, zs


_UP_DOWN = {
    "us10y": ("미 국채금리 상승", "미 국채금리 하락"),
    "dxy": ("달러 강세", "달러 약세"),
    "usdkrw": ("원/달러 환율 상승(원화 약세)", "원/달러 환율 하락(원화 강세)"),
    "ndx": ("나스닥 상승", "나스닥 하락"),
    "spx": ("S&P 500 상승", "S&P 500 하락"),
    "sox": ("반도체지수 상승", "반도체지수 하락"),
    "kospi": ("코스피 상승", "코스피 하락"),
    "wti": ("유가 상승", "유가 하락"),
    "vix": ("변동성 확대", "변동성 축소"),
}


def _phrase(cfg: Any, factor: str, up: bool) -> str:
    p = _UP_DOWN.get(factor)
    if p:
        return p[0] if up else p[1]
    return "%s %s" % (cfg.asset_name(factor), "상승" if up else "하락")


def _unit(cfg: Any, factor: str) -> str:
    return "bp" if (cfg.factors.get(factor) or {}).get("unit") == "bp" else "%"


def _move_text(cfg: Any, moves: Dict[str, float]) -> str:
    parts = []
    for f, mv in moves.items():
        u = _unit(cfg, f)
        parts.append("%s %s%s" % (cfg.asset_name(f), ("%+.1f" if u == "bp" else "%+.2f") % mv, u))
    return ", ".join(parts)


def _sigma_text(z: float) -> str:
    if abs(z) >= Z_CLIP:
        return ("%+.0fσ 이상" if z > 0 else "%+.0fσ 이하") % z      # '-4σ 이상' 은 뜻이 반대로 읽힌다
    return "%+.1fσ" % z


_PICK_NOTE = {
    "min_abs": "예상치가 있고 절댓값이 작은 행(통상 전월비)",
    "max_abs": "예상치가 있고 절댓값이 큰 행(통상 전년비)",
    "first": "예상치가 있는 첫 행",
    "last": "예상치가 있는 마지막 행",
}


def build_release_item(cfg: Any, d: Dict[str, Any], row: Dict[str, Any], hist: Sequence[Sequence[Any]],
                       now: datetime, n_variants: int = 1, detected: str = "flip") -> Item:
    """발표된 행 하나 → Item (지표 서프라이즈 기반 '예상' 반응)."""
    label = d.get("label") or row["event"]
    a_s, c_s, p_s = row.get("actual") or "", row.get("consensus"), row.get("previous")
    when = release_time_utc(row["date"], row.get("time"))
    published = min(when, now) if when else now
    s = compute_surprise(row, d, hist, float(cfg.get("macro.sigma_floor_ratio", 0.5)))
    uid = "macro:%s:%s:%s" % (row["country"], row["event"], row["date"])
    factors = list((d.get("impulse_per_sigma") or {}).keys())
    extra: Dict[str, Any] = {
        "actual": parse_number(a_s), "consensus": parse_number(c_s), "previous": parse_number(p_s),
        "actual_s": a_s, "consensus_s": c_s, "previous_s": p_s,
        "event": row["event"], "country": row["country"], "real_date": row["date"], "time_et": row.get("time") or "",
        "release_tier": int(d.get("tier", 2) or 2), "detected": detected, "n_variants": n_variants,
    }
    if n_variants > 1:
        extra["variant_note"] = "같은 이름의 행 %d개 중 %s을 사용" % (n_variants, _PICK_NOTE.get(pick_mode(d), _PICK_NOTE["min_abs"]))

    refs = []
    if c_s:
        refs.append("예상 %s" % c_s)
    if p_s:
        refs.append("이전 %s" % p_s)
    head = "%s %s" % (label, a_s)
    if refs:
        head += " (%s)" % ", ".join(refs)
    when_txt = ("%s ET / %s KST 발표. " % (_fmt(when, ET), _fmt(when, KST))) if when else ""

    if s is None:
        # 예상치가 없어 서프라이즈를 계산할 수 없다 → 숫자만 전달(점수는 낮게).
        extra.update({"surprise_z": None, "label": "지표 발표(예상치 없음)"})
        return Item(
            source="macro_calendar", kind=KIND_MACRO, title=head + " — 예상치 없음", url=NASDAQ_PAGE, published_at=published,
            summary=when_txt + "시장 예상치가 제공되지 않아 서프라이즈를 계산하지 못했습니다. 수치만 참고하세요.",
            lang="ko", tier=TIER_OFFICIAL, publisher="Nasdaq 경제 캘린더", assets_hint=factors, event_hint="macro_release",
            polarity_hint=None, magnitude_hint=0.1, extra=extra, uid=uid,
        )

    z, raw_z = s["z"], s["raw_z"]
    moves, zs = factor_payload(d, z)
    by_prev = s["ref_kind"] == "previous"
    base_word = "이전치" if by_prev else "예상"
    if abs(raw_z) < 0.05:
        verdict = "이전치와 비슷" if by_prev else "예상 부합"
    elif raw_z > 0:
        verdict = "%s %s %s" % (base_word, "대비 상승" if by_prev else "상회", _sigma_text(raw_z))
    else:
        verdict = "%s %s %s" % (base_word, "대비 하락" if by_prev else "하회", _sigma_text(raw_z))
    title = "%s — %s" % (head, verdict)

    # 요약: 이 지표가 예상보다 높게/낮게 나오면 통상 어떻게 읽히는가(정의의 반응 부호에서 생성).
    sign = float(d.get("sign", 1) or 1)
    imp = {f: float(v) for f, v in (d.get("impulse_per_sigma") or {}).items() if v}
    if abs(raw_z) < 0.05:
        hi = "·".join(_phrase(cfg, f, v * sign > 0) for f, v in imp.items())
        body = "실제 %s 로 %s%s 수준이어서 금리·환율에 주는 추가 충격은 제한적일 가능성이 큽니다." % (
            a_s, base_word, ("(%s)" % (p_s if by_prev else c_s)) if (p_s if by_prev else c_s) else "")
        if hi:
            body += " 참고로 이 지표가 %s보다 높게 나오면 통상 %s 요인입니다." % (base_word, hi)
    else:
        word = "높은" if raw_z > 0 else "낮은"
        eff = "·".join(_phrase(cfg, f, mv > 0) for f, mv in moves.items())
        body = "%s보다 %s 수치" % (base_word, word)
        if eff:
            body += "로, 통상 %s 요인으로 읽힙니다. 서프라이즈 %s 환산 추정 반응: %s(과거 평균 가정치, 실제 반응은 다를 수 있음)." % (
                eff, _sigma_text(raw_z), _move_text(cfg, moves))
        else:
            body += "입니다."
    sig_note = " σ 기준: %s." % ("자체 이력 %d회" % s["n_hist"] if s["sigma_source"] == "history" else "사전 가정값")
    if by_prev:
        sig_note += " 예상치가 없어 이전치 대비로 계산."
    extra.update({
        "surprise_z": round(z, 2), "raw_z": round(raw_z, 2), "surprise": round(s["surprise"], 6), "sigma": s["sigma"],
        "sigma_source": s["sigma_source"], "ref_kind": s["ref_kind"],
        "below_min_z": abs(z) < float(cfg.get("macro.min_abs_z", 0.5)),
    })
    mag: Optional[float] = None
    if moves:
        extra.update({"factor_moves": moves, "factor_z": zs, "quant_only": True, "expected_only": True,
                      "label": "지표 서프라이즈 기반 예상"})
    else:
        extra["label"] = "지표 서프라이즈"
        mag = round(min(0.6, 0.15 * abs(z)), 2)
    return Item(
        source="macro_calendar", kind=KIND_MACRO, title=title, url=NASDAQ_PAGE, published_at=published,
        summary=when_txt + body + sig_note, lang="ko", tier=TIER_OFFICIAL, publisher="Nasdaq 경제 캘린더",
        assets_hint=factors, event_hint="macro_release", polarity_hint=None, magnitude_hint=mag, extra=extra, uid=uid,
    )


# ---------------------------------------------------------------------------
# 일정(look-ahead)
# ---------------------------------------------------------------------------
def build_upcoming(rows_by_date: Dict[str, Sequence[Dict[str, Any]]], defs: Sequence[Dict[str, Any]], now: datetime,
                   hours: float = 36.0, max_tier: int = 2) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    horizon = now + timedelta(hours=hours)
    for day in sorted(rows_by_date):
        for d, row, _n in select_releases(rows_by_date[day], defs):
            if row.get("actual") is not None:
                continue
            if int(d.get("tier", 2) or 2) > max_tier:
                continue
            when = release_time_utc(row["date"], row.get("time"))
            if when is None or when <= now - timedelta(minutes=5) or when > horizon:
                continue
            out.append({
                "when_utc": to_iso(when), "label": d.get("label") or row["event"], "consensus": row.get("consensus"),
                "previous": row.get("previous"), "country": row["country"], "tier": int(d.get("tier", 2) or 2),
                "event": row["event"], "et": _fmt(when, ET), "kst": _fmt(when, KST),
                "key": def_key(d), "source": "nasdaq",
            })
    out.sort(key=lambda u: (u["when_utc"], u["tier"], u["label"]))
    return out


# ---- ForexFactory 주간 일정(보조) ----
_FF_CCY = {"united states": "USD"}          # 이 파일에는 한국(KRW) 행이 없다
# ForexFactory 제목 → 설정의 match (제목 전체 일치, 대소문자 무시).
# 2026-12-02 주간 파일에서 직접 본 제목: Unemployment Claims, ISM Services PMI, ISM Manufacturing PMI,
# Non-Farm Employment Change, Unemployment Rate. 나머지는 같은 사이트의 통상 표기(해당 주가 오면 확인 필요).
_FF_TITLES: Dict[Tuple[str, str], List[str]] = {
    ("united states", "nonfarm payrolls"): ["Non-Farm Employment Change"],
    ("united states", "unemployment rate"): ["Unemployment Rate"],
    ("united states", "core cpi"): ["Core CPI m/m"],
    ("united states", "cpi"): ["CPI m/m"],
    ("united states", "core pce price index"): ["Core PCE Price Index m/m"],
    ("united states", "fed interest rate decision"): ["Federal Funds Rate"],
    ("united states", "gdp growth rate"): ["Advance GDP q/q", "Prelim GDP q/q", "Final GDP q/q"],
    ("united states", "ism manufacturing pmi"): ["ISM Manufacturing PMI"],
    ("united states", "ism services pmi"): ["ISM Services PMI"],
    ("united states", "retail sales"): ["Retail Sales m/m"],
    ("united states", "ppi"): ["PPI m/m"],
    ("united states", "initial jobless claims"): ["Unemployment Claims"],
}
# 설정에 없는 '영향 큼(High)' 미국 일정의 한글 표기(없으면 '미국 <원제목>').
_FF_KO = {
    "average hourly earnings m/m": "미 시간당 평균임금(전월비)",
    "fomc statement": "FOMC 성명",
    "fomc press conference": "FOMC 기자회견",
    "fomc economic projections": "FOMC 경제전망",
    "fomc meeting minutes": "FOMC 의사록",
    "core retail sales m/m": "미 근원 소매판매(전월비)",
    "cpi y/y": "미 CPI(전년비)",
    "adp non-farm employment change": "ADP 민간고용",
    "jolts job openings": "JOLTS 구인건수",
}


def _ff_titles(d: Dict[str, Any]) -> List[str]:
    t = d.get("ff")
    if isinstance(t, (list, tuple)):
        return [str(x) for x in t if x]
    if isinstance(t, str) and t:
        return [t]
    ms = _matches(d)
    if not ms:
        return []
    return _FF_TITLES.get((str(d.get("country") or "").lower(), ms[0].strip().lower()), [])


def parse_ff_time(s: Any) -> Optional[datetime]:
    """'2026-12-04T08:30:00-05:00' → UTC. 시간대가 없거나 모양이 다르면 None."""
    try:
        dt = datetime.fromisoformat(str(s).strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def trim_ff(payload: Any, currencies: Iterable[str] = ("USD",)) -> Optional[List[Dict[str, Any]]]:
    """주간 JSON → 캐시에 둘 최소 행 목록. 모양이 다르면 None."""
    if not isinstance(payload, list):
        return None
    want = {c.upper() for c in currencies}
    out: List[Dict[str, Any]] = []
    for e in payload:
        if not isinstance(e, dict) or str(e.get("country") or "").upper() not in want:
            continue
        title = clean_value(e.get("title"))
        if not title or parse_ff_time(e.get("date")) is None:
            continue
        out.append({"title": re.sub(r"\s+", " ", title), "country": str(e.get("country")).upper(), "date": str(e.get("date")).strip(),
                    "impact": clean_value(e.get("impact")) or "", "forecast": clean_value(e.get("forecast")),
                    "previous": clean_value(e.get("previous"))})
    return out


def ff_upcoming(events: Sequence[Dict[str, Any]], defs: Sequence[Dict[str, Any]], now: datetime, hours: float = 36.0,
                max_tier: int = 2, include_high: bool = True) -> List[Dict[str, Any]]:
    """ForexFactory 행 → macro_upcoming 과 같은 모양의 일정. 설정에 있는 지표는 설정의 이름·등급을 쓰고,
    설정에 없는 '영향 큼' 미국 일정은 2등급으로 넣는다(include_high)."""
    by_title: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for d in defs:
        ccy = _FF_CCY.get(str(d.get("country") or "").lower())
        if not ccy:
            continue
        for t in _ff_titles(d):
            by_title.setdefault((ccy, t.strip().lower()), d)
    horizon = now + timedelta(hours=hours)
    out: List[Dict[str, Any]] = []
    seen = set()
    for e in events or []:
        when = parse_ff_time(e.get("date"))
        title = str(e.get("title") or "").strip()
        ccy = str(e.get("country") or "").upper()
        if when is None or not title or when <= now - timedelta(minutes=5) or when > horizon:
            continue
        d = by_title.get((ccy, title.lower()))
        if d is not None:
            tier, label, country, key = int(d.get("tier", 2) or 2), d.get("label") or title, str(d.get("country")), def_key(d)
        elif include_high and ccy == "USD" and str(e.get("impact") or "").lower() == "high":
            tier, label, country, key = 2, _FF_KO.get(title.lower(), "미국 " + title), "United States", "ff|%s|%s" % (ccy, title)
        else:
            continue
        if tier > max_tier or (key, to_iso(when)) in seen:
            continue
        seen.add((key, to_iso(when)))
        out.append({
            "when_utc": to_iso(when), "label": label, "consensus": clean_value(e.get("forecast")),
            "previous": clean_value(e.get("previous")), "country": country, "tier": tier, "event": title,
            "et": _fmt(when, ET), "kst": _fmt(when, KST), "key": key, "source": "forexfactory",
        })
    out.sort(key=lambda u: (u["when_utc"], u["tier"], u["label"]))
    return out


def merge_upcoming(primary: Sequence[Dict[str, Any]], fallback: Sequence[Dict[str, Any]],
                   window_hours: float = 18.0) -> List[Dict[str, Any]]:
    """Nasdaq 일정(primary)에 ForexFactory 일정(fallback)을 합친다.

    같은 지표(key)가 window_hours 안에 양쪽에 있으면 Nasdaq 행을 남기고(서프라이즈 계산에 쓰는 예상치와 같게),
    비어 있는 예상·이전만 보조 출처로 채운다. Nasdaq 에 없는 일정은 그대로 더한다.
    """
    out = [dict(u) for u in primary]
    for f in fallback:
        try:
            fw = from_iso(f["when_utc"])
        except (KeyError, ValueError):
            continue
        hit = None
        for u in out:
            if u.get("key") != f.get("key") or u.get("source") == "forexfactory":
                continue
            try:
                if abs((from_iso(u["when_utc"]) - fw).total_seconds()) <= window_hours * 3600.0:
                    hit = u
                    break
            except (KeyError, ValueError):
                continue
        if hit is None:
            out.append(dict(f))
            continue
        for k in ("consensus", "previous"):
            if not hit.get(k) and f.get(k):
                hit[k] = f[k]
                hit[k + "_source"] = "forexfactory"
    out.sort(key=lambda u: (u["when_utc"], u["tier"], u["label"]))
    return out


def _upcoming_bits(u: Dict[str, Any]) -> str:
    bits = []
    if u.get("consensus"):
        bits.append("예상 %s" % u["consensus"])
    if u.get("previous"):
        bits.append("이전 %s" % u["previous"])
    return ("(%s)" % ", ".join(bits)) if bits else ""


def build_lookahead_item(upcoming: Sequence[Dict[str, Any]], now: datetime, day: str) -> Optional[Item]:
    if not upcoming:
        return None
    short = []
    for u in upcoming[:3]:
        when = from_iso(u["when_utc"])
        cons = ("(예상 %s)" % u["consensus"]) if u.get("consensus") else ""
        short.append("%s KST %s%s" % (_fmt(when, KST), u["label"], cons))
    title = "오늘/내일 주요 지표 일정: " + ", ".join(short)
    if len(upcoming) > 3:
        title += " 외 %d건" % (len(upcoming) - 3)
    lines = []
    for u in upcoming:
        when = from_iso(u["when_utc"])
        k = when.astimezone(KST)
        lines.append("%s ET / %s(%s) KST %s%s" % (_fmt(when, ET), k.strftime("%m/%d"), _WD_KO[k.weekday()] + " " + k.strftime("%H:%M"),
                                                  u["label"], _upcoming_bits(u)))
    publisher = "Nasdaq 경제 캘린더"
    if any(u.get("source") == "forexfactory" or u.get("consensus_source") or u.get("previous_source") for u in upcoming):
        publisher = "Nasdaq·ForexFactory 경제 캘린더"
    return Item(
        source="macro_calendar", kind=KIND_MACRO, title=title, url=NASDAQ_PAGE, published_at=now,
        summary=" · ".join(lines), lang="ko", tier=TIER_OFFICIAL, publisher=publisher,
        assets_hint=[], event_hint="macro_release", polarity_hint=None, magnitude_hint=0.1,
        extra={"lookahead": True, "upcoming": list(upcoming), "label": "지표 일정"}, uid="macro_upcoming:%s" % day,
    )


def _kv_delete(store: Any, key: str) -> None:
    try:
        store.db.execute("DELETE FROM kv WHERE key=?", (key,))
    except Exception:
        store.kv_set(key, [])


# ---------------------------------------------------------------------------
# A) 경제 캘린더 수집기
# ---------------------------------------------------------------------------
class MacroCalendarCollector(Collector):
    name = "macro_calendar"
    interval_min = 10

    def __init__(self, replay_days: int = 0):
        # replay_days: 스모크 테스트 전용. 최근 N일의 이미 발표된 행을 '방금 발표'처럼 다시 내보낸다.
        self.replay_days = int(replay_days)
        self.request_timeout = 12.0
        self.request_retries = 0

    # 네트워크 두 곳. 테스트에서는 이 메서드들을 바꿔 끼운다.
    def fetch_payload(self, query_date: str) -> Any:
        return net.get_json(NASDAQ_CAL % query_date, timeout=self.request_timeout, retries=self.request_retries,
                            headers={"Accept": "application/json"})

    def fetch_ff(self) -> Any:
        return net.get_json(FF_WEEK, timeout=10, retries=0, headers={"Accept": "application/json"})

    def _ff_events(self, ctx: RunContext, base: str) -> List[Dict[str, Any]]:
        """ForexFactory 주간 일정(캐시). 3시간에 한 번만 받고, 실패하면 저장분을 그대로 쓴다.

        이 호스트는 짧은 간격의 반복 요청에 429 를 준다(2026-12-02 실측: 약 20분 사이 세 번째 요청) → 429 면 6시간 쉰다.
        """
        cfg, store, now = ctx.cfg, ctx.store, ctx.now
        if not cfg.get(base + "ff_fallback", True):
            return []
        cache = store.kv_get("macro_ff", {}) or {}
        due = True
        if cache.get("next_try"):
            try:
                due = now >= from_iso(cache["next_try"]) - timedelta(seconds=45)
            except ValueError:
                due = True
        if due:
            every = timedelta(minutes=float(cfg.get(base + "ff_every_min", 180)))
            cache["tried_at"] = to_iso(now)
            cache["next_try"] = to_iso(now + every)
            try:
                ev = trim_ff(self.fetch_ff())
                if ev is None:
                    ctx.warn("ForexFactory 주간 일정의 형식이 예상과 다름 — 보조 일정 없이 진행")
                else:
                    cache["events"] = ev
                    cache["fetched_at"] = to_iso(now)
            except net.FetchError as e:
                if e.status == 429:
                    cache["next_try"] = to_iso(now + max(every, timedelta(hours=6)))
                why = ("HTTP %s" % e.status) if e.status else str(e.message)[:80]       # 본문(HTML)은 옮기지 않는다
                ctx.warn("ForexFactory 주간 일정 조회 실패(보조 출처, 저장분 사용): %s" % why)
            except ValueError as e:
                ctx.warn("ForexFactory 주간 일정 조회 실패(보조 출처, 저장분 사용): %s" % str(e)[:80])
            store.kv_set("macro_ff", cache)
        ev = cache.get("events")
        return ev if isinstance(ev, list) else []

    def _fetch_day(self, ctx: RunContext, real: date, shift: int, have_stored: bool) -> Optional[List[Dict[str, Any]]]:
        """실제 날짜 하루치 행. 실패·빈 응답은 None(저장분을 건드리지 않는다)."""
        q = query_date_for(real, shift)
        today = et_date(ctx.now)
        # 평일인데 비어 있으면 한 번 더(간헐적 빈 응답). 미래 날짜는 일정용이라 다음 실행·보조 출처에 맡긴다.
        tries = 2 if (real <= today and real.weekday() < 5 and not have_stored) else 1
        # 발표를 잡는 '오늘' 조회만 네트워크 오류 때 한 번 재시도한다.
        self.request_retries = 1 if real == today else 0
        for _ in range(tries):
            rows = parse_calendar(self.fetch_payload(q), q, shift)
            if rows is not None:
                return rows
        return None

    def collect(self, ctx: RunContext) -> List[Item]:
        cfg, store, now = ctx.cfg, ctx.store, ctx.now
        defs = [d for d in (cfg.macro_releases or []) if _matches(d) and d.get("country")]
        if not defs:
            return []
        base = "collectors.%s." % self.name
        shift = int(cfg.get(base + "date_shift_days", DATE_SHIFT_DAYS))
        wide_every_h = float(cfg.get(base + "lookahead_every_hours", 3))
        max_age_h = float(cfg.get("macro.max_age_hours", 30))
        min_abs_z = float(cfg.get("macro.min_abs_z", 0.5))
        look_h = float(cfg.get("macro.lookahead_hours", 36))
        look_tier = int(cfg.get("macro.lookahead_max_tier", 2))
        keep_days = int(cfg.get("macro.rows_keep_days", 45))
        backfill = int(cfg.get(base + "backfill_days", 0))
        far_days = max(2, int(cfg.get(base + "far_days", 5)))            # 하루 한 번 이 날짜까지 미리 본다
        kv_hours = max(look_h, float(cfg.get("macro.upcoming_kv_hours", 168)))
        budget = float(cfg.get(base + "time_budget_sec", 40))
        if self.replay_days > 0:
            max_age_h = max(max_age_h, self.replay_days * 24.0 + 30.0)
            budget = max(budget, 120.0)
        started = _monotonic()
        countries = {str(d["country"]).lower() for d in defs}

        state = store.kv_get("macro_cal_state", {}) or {}
        fired: Dict[str, Any] = store.kv_get("macro_fired", {}) or {}
        today = et_date(now)
        today_s = today.isoformat()

        # ---- 이번 실행에서 읽을 실제 날짜들 ----
        wanted: List[date] = [today]
        # 어제 저녁(미 동부) 한국 지표처럼 자정을 넘겨 값이 채워지는 행: 예정 시각이 지났는데 아직 비어 있으면 다시 본다.
        y = today - timedelta(days=1)
        y_rows = store.kv_get("macro_rows:" + y.isoformat())
        if y_rows:
            for d, row, _n in select_releases(y_rows, defs):
                when = release_time_utc(row["date"], row.get("time"))
                if row.get("actual") is None and when and timedelta(0) <= now - when <= timedelta(hours=12):
                    wanted.append(y)
                    break
        last_wide = state.get("last_wide")
        wide_due = True
        if last_wide and state.get("lookahead_date") == today_s:
            try:
                wide_due = now - from_iso(last_wide) >= timedelta(hours=wide_every_h) - timedelta(minutes=1)
            except ValueError:
                wide_due = True
        far_due = wide_due and state.get("far_date") != today_s
        if wide_due:
            wanted += [y, today + timedelta(days=1), today + timedelta(days=2)]
        if far_due:
            wanted += [today + timedelta(days=i) for i in range(3, far_days + 1)]
        first_run = not state
        if self.replay_days > 0:
            wanted += [today - timedelta(days=i) for i in range(1, self.replay_days + 1)]
        elif first_run and backfill > 0:
            wanted += [today - timedelta(days=i) for i in range(2, backfill + 2)]
        seen_dates: List[date] = []
        for d0 in wanted:
            if d0 not in seen_dates:
                seen_dates.append(d0)

        items: List[Item] = []
        recent: List[Dict[str, Any]] = store.kv_get("macro_recent", []) or []
        known_dates = set(state.get("dates") or [])
        failures: List[str] = []
        wide_ok = True
        skipped = 0

        for real in seen_dates:
            ds = real.isoformat()
            old_rows = store.kv_get("macro_rows:" + ds)
            if real != today and _monotonic() - started > budget:
                skipped += 1                  # 시간 예산 초과: '오늘'만 보고 나머지는 다음 실행으로 미룬다
                wide_ok = False
                continue
            try:
                all_rows = self._fetch_day(ctx, real, shift, bool(old_rows))
            except (net.FetchError, ValueError) as e:
                failures.append("%s(%s)" % (ds, str(e)[:80]))
                if real != today:
                    wide_ok = False
                continue
            if all_rows is None:
                continue                      # 기록 없음(주말) 또는 간헐적 빈 응답: 저장분 유지
            if real == today:
                self._check_shift(ctx, all_rows, now, state)
            rows = [r for r in all_rows if r["country"].lower() in countries]
            if not rows and old_rows:
                continue
            store.kv_set("macro_rows:" + ds, rows)
            known_dates.add(ds)

            old_by_def = {def_key(d): row for d, row, _n in select_releases(old_rows or [], defs)}
            for d, row, n_var in select_releases(rows, defs):
                if row.get("actual") is None:
                    continue
                uid = "macro:%s:%s:%s" % (row["country"], row["event"], row["date"])
                replay = self.replay_days > 0
                if uid in fired and not replay:
                    continue
                old = old_by_def.get(def_key(d))
                detected = "flip" if (old is not None and old.get("actual") is None) else ("catchup" if old is None else "seen")
                hkey = "macro_hist:" + def_key(d)
                hist: List[List[Any]] = store.kv_get(hkey, []) or []
                when = release_time_utc(row["date"], row.get("time"))
                age_h = (now - when).total_seconds() / 3600.0 if when else 0.0
                emit = age_h <= max_age_h
                it: Optional[Item] = None
                if emit:
                    try:
                        it = build_release_item(cfg, d, row, hist, now, n_var, detected)
                    except Exception as e:      # 한 행의 문제로 전체를 버리지 않는다
                        ctx.warn("지표 항목 생성 실패 %s: %s" % (row.get("event"), str(e)[:120]))
                        it = None
                    if it is not None:
                        items.append(it)
                        z = it.extra.get("surprise_z")
                        recent = [r for r in recent if r.get("uid") != uid]
                        recent.append({
                            "uid": uid, "when_utc": to_iso(when) if when else to_iso(now), "label": d.get("label") or row["event"],
                            "country": row["country"], "tier": int(d.get("tier", 2) or 2), "event": row["event"],
                            "actual": row.get("actual"), "consensus": row.get("consensus"), "previous": row.get("previous"),
                            "surprise_z": z, "raw_z": it.extra.get("raw_z"), "minor": (z is None or abs(z) < min_abs_z),
                            "title": it.title,
                        })
                # 이력: 날짜당 한 번
                a = parse_number(row.get("actual"))
                if a is not None and not any(h and h[0] == row["date"] for h in hist):
                    hist.append([row["date"], a, parse_number(row.get("consensus")), parse_number(row.get("previous"))])
                    hist.sort(key=lambda h: h[0])
                    store.kv_set(hkey, hist[-160:])
                fired[uid] = {"date": row["date"], "at": to_iso(now), "emitted": bool(emit and it is not None)}

        if failures:
            ctx.warn("경제 캘린더(Nasdaq) 조회 실패: " + "; ".join(failures[:3]))
        if skipped:
            ctx.warn("경제 캘린더(Nasdaq): 시간 예산 %.0f초 초과로 %d개 날짜 조회를 다음 실행으로 미룸" % (budget, skipped))

        # ---- 일정 ----
        # kv 'macro_upcoming' 에는 앞으로 kv_hours(기본 7일)치를 둔다(다이제스트가 자기 창으로 다시 거른다).
        # '오늘/내일 일정' 항목은 그중 look_h(기본 36시간) 안의 것만 쓴다.
        window: Dict[str, Sequence[Dict[str, Any]]] = {}
        for off in range(-1, far_days + 2):
            ds = (today + timedelta(days=off)).isoformat()
            rows = store.kv_get("macro_rows:" + ds)
            if rows:
                window[ds] = rows
        upcoming_all = build_upcoming(window, defs, now, kv_hours, look_tier)
        ff_events = self._ff_events(ctx, base)
        if ff_events:
            ff_up = ff_upcoming(ff_events, defs, now, kv_hours, look_tier, bool(cfg.get("macro.ff_include_high", True)))
            upcoming_all = merge_upcoming(upcoming_all, ff_up)
        store.kv_set("macro_upcoming", upcoming_all)
        look_until = to_iso(now + timedelta(hours=look_h))
        upcoming = [u for u in upcoming_all if u["when_utc"] <= look_until]
        if state.get("lookahead_sent") != today_s and upcoming and (wide_ok or not wide_due):
            la = build_lookahead_item(upcoming, now, today_s)
            if la is not None:
                items.append(la)
                state["lookahead_sent"] = today_s

        # ---- 상태 저장·정리 ----
        recent.sort(key=lambda r: r.get("when_utc", ""))
        store.kv_set("macro_recent", recent[-30:])
        cutoff = (today - timedelta(days=90)).isoformat()
        store.kv_set("macro_fired", {k: v for k, v in fired.items() if (v or {}).get("date", "9999") >= cutoff})
        old_cut = (today - timedelta(days=keep_days)).isoformat()
        for ds in sorted(known_dates):
            if ds < old_cut:
                _kv_delete(store, "macro_rows:" + ds)
                known_dates.discard(ds)
        state["dates"] = sorted(known_dates)
        if wide_due and wide_ok:
            state["last_wide"] = to_iso(now)
            state["lookahead_date"] = today_s
            if far_due:
                state["far_date"] = today_s
        state["last_poll"] = to_iso(now)
        store.kv_set("macro_cal_state", state)
        return items

    def _check_shift(self, ctx: RunContext, rows: Sequence[Dict[str, Any]], now: datetime, state: Dict[str, Any]) -> None:
        """날짜 밀림이 사라졌는지 감시: '오늘' 행인데 예정 시각이 3시간 넘게 지난 수치 행이 거의 다 비어 있으면 경고."""
        due = missing = 0
        for r in rows:
            if parse_number(r.get("previous")) is None:
                continue                          # 연설·휴일 등 수치가 없는 행
            when = release_time_utc(r["date"], r.get("time"))
            if when is None or now - when < timedelta(hours=3):
                continue
            due += 1
            if r.get("actual") is None:
                missing += 1
        day = et_date(now).isoformat()
        if due >= 8 and missing >= 0.9 * due and state.get("shift_warned") != day:
            state["shift_warned"] = day
            ctx.warn("경제 캘린더: 이미 지난 일정 %d건 중 %d건의 실제 값이 비어 있음 — Nasdaq 의 날짜 밀림(+1일)이 바뀌었을 수 있음. "
                     "collectors.macro_calendar.date_shift_days 확인 필요." % (due, missing))


# ---------------------------------------------------------------------------
# B) 관세청 수출입 현황(1~10일 / 1~20일 잠정치)
# ---------------------------------------------------------------------------
_KCS_ANCHOR = re.compile(r'data-id="(\d+)"\s+data-url="([0-9a-f]+)"\s+class="nttInfoBtn"\s+title="([^"]+)"')
_KCS_DATE = re.compile(r'<td data-table="date"[^>]*>\s*(\d{4})\.(\d{1,2})\.(\d{1,2})')
_KCS_FLASH = re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*1\s*일\s*[~∼\-–]\s*(?:\d{1,2}\s*월\s*)?(10|20)\s*일\s*수출입\s*현황")
_KCS_MONTH = re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*수출입\s*현황\s*\[\s*잠정치\s*\]")


def parse_kcs_list(page: str) -> List[Dict[str, Any]]:
    """게시판 목록 HTML → [{id, hash, title, date('YYYY-MM-DD' 또는 None)}] (게시 순서 그대로)."""
    out: List[Dict[str, Any]] = []
    for chunk in re.split(r"<tr[\s>]", page):
        m = _KCS_ANCHOR.search(chunk)
        if not m:
            continue
        dm = _KCS_DATE.search(chunk)
        ds = None
        if dm:
            try:
                ds = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))).isoformat()
            except ValueError:
                ds = None
        out.append({"id": m.group(1), "hash": m.group(2), "title": html.unescape(m.group(3)).strip(), "date": ds})
    return out


def classify_kcs_title(title: str) -> Optional[Dict[str, Any]]:
    """수출입 현황 잠정치 제목인지. {'kind': 'd10'|'d20'|'month', 'year', 'month', 'label'} 또는 None."""
    if "수출입" not in title or "현황" not in title:
        return None
    if any(x in title for x in ("확정치", "기업규모", "운송비용", "월간")):
        return None
    m = _KCS_FLASH.search(title)
    if m:
        mo, days = int(m.group(2)), m.group(3)
        return {"kind": "d" + days, "year": int(m.group(1)), "month": mo, "label": "%d월 1~%s일" % (mo, days)}
    m = _KCS_MONTH.search(title)
    if m:
        mo = int(m.group(2))
        return {"kind": "month", "year": int(m.group(1)), "month": mo, "label": "%d월" % mo}
    return None


def html_to_text(page: str) -> str:
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", page)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t).replace("\xa0", " ")
    return re.sub(r"\s+", " ", t).strip()


def _f(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _signed(v: Optional[float], word: str) -> Optional[float]:
    if v is None:
        return None
    return -v if word in ("감소", "적자") else v


def parse_kcs_detail(page_or_text: str) -> Dict[str, Optional[float]]:
    """상세 페이지(HTML 또는 텍스트) → 숫자. 못 찾은 항목은 None.

    금액은 억 달러, 증가율은 전년동기대비 %(감소는 음수).
    """
    text = html_to_text(page_or_text) if "<" in page_or_text else page_or_text
    a = text.find("상세보기")
    b = text.find("첨부파일", a if a >= 0 else 0)
    if a >= 0 and b > a:
        text = text[a:b]
    c = re.sub(r"\s+", "", text).replace("’", "'").replace("‘", "'")     # 한글 변환 HTML 은 숫자·낱말 사이에 공백이 끼어 있다
    out: Dict[str, Optional[float]] = {k: None for k in (
        "exports", "exports_yoy", "imports", "imports_yoy", "balance", "daily_avg", "daily_avg_prev_year",
        "daily_avg_yoy", "workdays", "workdays_prev_year", "semi", "semi_yoy")}

    m = re.search(r"수출은([\d,.]+)억달러로전년동기대비([\d.]+)%(증가|감소)", c)
    if m:
        out["exports"], out["exports_yoy"] = _f(m.group(1)), _signed(_f(m.group(2)), m.group(3))
    m2 = re.search(r"수출([\d,.]+)억달러,수입([\d,.]+)억달러로전년동기대비수출([\d.]+)%(?:\([^)]*\))?(증가|감소),수입([\d.]+)%(?:\([^)]*\))?(증가|감소)", c)
    if m2:
        if out["exports"] is None:
            out["exports"], out["exports_yoy"] = _f(m2.group(1)), _signed(_f(m2.group(3)), m2.group(4))
        out["imports"], out["imports_yoy"] = _f(m2.group(2)), _signed(_f(m2.group(5)), m2.group(6))
    if out["imports"] is None:
        m = re.search(r"수입은([\d,.]+)억달러로(?:전년동기대비)?([\d.]+)%(증가|감소)", c)
        if m:
            out["imports"], out["imports_yoy"] = _f(m.group(1)), _signed(_f(m.group(2)), m.group(3))
    m = re.search(r"무역수지는([\d,.]+)억달러(흑자|적자)", c)
    if m:
        out["balance"] = _signed(_f(m.group(1)), m.group(2))
    m = re.search(r"일평균수출액\[([^\]]*)\]([\d.]+)%(증가|감소)", c)
    if m:
        out["daily_avg_yoy"] = _signed(_f(m.group(2)), m.group(3))
        nums = re.findall(r"\)([\d.]+)", m.group(1))
        if len(nums) >= 2:
            out["daily_avg_prev_year"], out["daily_avg"] = _f(nums[0]), _f(nums[-1])
    m = re.search(r"조업일수\[\([^)]*\)([\d.]+)일,\([^)]*\)([\d.]+)일\]", c)
    if m:
        out["workdays_prev_year"], out["workdays"] = _f(m.group(1)), _f(m.group(2))
    m = re.search(r"반도체\(([\d,.]+)억달러", c)
    if m:
        out["semi"] = _f(m.group(1))
    # 반도체 증가율: 본문에 실리는 경우에만(예: '반도체(41.2%)', '반도체(385억달러,41.2%)', '반도체(△3.1%)').
    m = re.search(r"반도체\((?:[\d,.]+억달러,)?([△▼+\-−]?)([\d.]+)%", c)
    if m:
        v = _f(m.group(2))
        out["semi_yoy"] = (-v if (v is not None and m.group(1) in ("△", "▼", "-", "−")) else v)
    else:
        m = re.search(r"반도체(?:수출(?:은|이)?)?(?:[\d,.]+억달러로)?전년동기대비([\d.]+)%(증가|감소)", c)
        if m:
            out["semi_yoy"] = _signed(_f(m.group(1)), m.group(2))
    return out


def _pct(v: Optional[float]) -> str:
    return "%+.1f%%" % v if v is not None else "n/a"


def _amt_c(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return "{:,.0f}".format(v) if abs(v - round(v)) < 0.05 else "{:,.1f}".format(v)


def compare_prints(cur: Dict[str, Any], prev: Optional[Dict[str, Any]], margin_pp: float = 5.0) -> Tuple[float, str, Optional[str]]:
    """(극성, 비교 문장, 기준 지표). 반도체 증가율 → 일평균 증가율 → 총수출 증가율 순으로 둘 다 있는 지표를 쓴다."""
    if not prev:
        return 0.0, "직전 발표 기록이 없어 추세 비교는 다음 발표부터 제공합니다.", None
    for key, name in (("semi_yoy", "반도체 수출 증가율"), ("daily_avg_yoy", "일평균 수출 증가율"), ("exports_yoy", "수출 증가율")):
        a, b = cur.get(key), prev.get(key)
        if a is None or b is None:
            continue
        diff = a - b
        pol = 1.0 if diff >= margin_pp else (-1.0 if diff <= -margin_pp else 0.0)
        word = "개선" if pol > 0 else ("둔화" if pol < 0 else "비슷한 수준")
        txt = "직전 발표(%s) 대비 %s %s → %s (%+.1f%%p, %s)." % (prev.get("label", "이전"), name, _pct(b), _pct(a), diff, word)
        return pol, txt, key
    return 0.0, "직전 발표(%s)와 비교할 공통 지표를 찾지 못했습니다." % prev.get("label", "이전"), None


def build_exports_item(rec: Dict[str, Any], prev: Optional[Dict[str, Any]], now: datetime, margin_pp: float = 5.0) -> Item:
    label = rec.get("label") or ""
    url = KCS_DETAIL % (rec["id"], rec["hash"])
    try:
        d = date.fromisoformat(rec.get("date") or "")
        published = datetime(d.year, d.month, d.day, 9, 0, tzinfo=KST).astimezone(UTC)   # 통상 09:00 KST 게시(목록에는 날짜만 있다)
    except ValueError:
        published = now
    published = min(published, now)
    assets = ["semis", "memory", "005930", "000660", "usdkrw"]
    base_extra = {k: rec.get(k) for k in (
        "exports", "exports_yoy", "imports", "imports_yoy", "balance", "daily_avg", "daily_avg_yoy", "workdays",
        "workdays_prev_year", "semi", "semi_yoy", "kind", "year", "month")}
    base_extra.update({"ntt_id": rec["id"], "period": label, "label": "관세청 수출입 잠정치"})

    if rec.get("exports") is None:
        return Item(
            source="kr_customs", kind=KIND_MACRO, title="%s 수출입 현황 잠정치 발표 — 수치 자동 추출 실패, 원문 확인" % label,
            url=url, published_at=published, summary="관세청 보도자료 본문 형식이 달라 숫자를 읽지 못했습니다. 원문: %s" % rec.get("title", ""),
            lang="ko", tier=TIER_OFFICIAL, publisher="관세청", assets_hint=assets, event_hint="industry_data",
            polarity_hint=0.0, magnitude_hint=0.2, extra=dict(base_extra, parse_failed=True),
            uid="kcs:%s:unparsed" % rec["id"],       # 나중에 숫자를 읽으면 'kcs:<id>' 로 다시 낼 수 있게 uid 를 달리한다
        )

    pol, cmp_txt, basis = compare_prints(rec, prev, margin_pp)
    title = "%s 수출 %s억 달러(%s)" % (label, _amt_c(rec.get("exports")), _pct(rec.get("exports_yoy")))
    if rec.get("daily_avg_yoy") is not None:
        title += ", 일평균 %s" % _pct(rec["daily_avg_yoy"])
    if rec.get("semi") is not None:
        title += ", 반도체 %s억 달러" % _amt_c(rec["semi"])
        if rec.get("semi_yoy") is not None:
            title += "(%s)" % _pct(rec["semi_yoy"])

    s = ["관세청 %s 수출입 잠정치(전년동기대비): 수출 %s억 달러(%s)" % (label, _amt_c(rec.get("exports")), _pct(rec.get("exports_yoy")))]
    if rec.get("imports") is not None:
        s.append(", 수입 %s억 달러(%s)" % (_amt_c(rec["imports"]), _pct(rec.get("imports_yoy"))))
    if rec.get("balance") is not None:
        s.append(", 무역수지 %s억 달러 %s" % (_amt_c(abs(rec["balance"])), "흑자" if rec["balance"] >= 0 else "적자"))
    s.append(".")
    if rec.get("daily_avg_yoy") is not None:
        wd = ""
        if rec.get("workdays") is not None and rec.get("workdays_prev_year") is not None:
            wd = "조업일수 %g일(전년 %g일) 기준 " % (rec["workdays"], rec["workdays_prev_year"])
        da = (" %g억 달러" % rec["daily_avg"]) if rec.get("daily_avg") is not None else ""
        s.append(" %s일평균 수출%s(%s)." % (wd, da, _pct(rec["daily_avg_yoy"])))
    if rec.get("semi") is not None:
        bits = []
        if rec.get("exports"):
            bits.append("전체 수출의 %.1f%%" % (100.0 * rec["semi"] / rec["exports"]))
        if rec.get("semi_yoy") is not None:
            bits.append("전년동기대비 %s" % _pct(rec["semi_yoy"]))
        s.append(" 반도체 수출 %s억 달러%s." % (_amt_c(rec["semi"]), ("(%s)" % ", ".join(bits)) if bits else ""))
        if rec.get("semi_yoy") is None:
            s.append(" 반도체 증가율은 본문에 없어(첨부 문서에만 수록) 추세 비교는 일평균 수출 증가율로 합니다.")
    s.append(" " + cmp_txt)
    extra = dict(base_extra, basis=basis)
    if prev:
        extra["prev_period"] = prev.get("label")
        extra["prev_ntt_id"] = prev.get("id")
        for k in ("exports_yoy", "daily_avg_yoy", "semi_yoy", "semi", "exports"):
            extra["prev_" + k] = prev.get(k)
    if rec.get("semi") is not None and rec.get("exports"):
        extra["semi_share_pct"] = round(100.0 * rec["semi"] / rec["exports"], 1)
    return Item(
        source="kr_customs", kind=KIND_MACRO, title=title, url=url, published_at=published, summary="".join(s),
        lang="ko", tier=TIER_OFFICIAL, publisher="관세청", assets_hint=assets, event_hint="industry_data",
        polarity_hint=pol, magnitude_hint=0.45, extra=extra, uid="kcs:%s" % rec["id"],
    )


def _hist_sort_key(r: Dict[str, Any]) -> Tuple[str, int]:
    try:
        n = int(r.get("id") or 0)
    except ValueError:
        n = 0
    return (r.get("date") or "", n)


def previous_print(hist: Sequence[Dict[str, Any]], rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """rec 보다 먼저 게시된 가장 최근 발표(수치가 읽힌 것만)."""
    k = _hist_sort_key(rec)
    older = [h for h in hist if h.get("id") != rec.get("id") and _hist_sort_key(h) < k and h.get("exports") is not None]
    return max(older, key=_hist_sort_key) if older else None


class _BudgetExceeded(net.FetchError):
    """시간 예산을 넘겨 기다리기를 그만둔 요청."""


def call_bounded(fn: Callable[[], Any], seconds: float, what: str = "") -> Any:
    """fn() 을 seconds 초 안에서만 기다린다. 넘기면 _BudgetExceeded(FetchError)를 던진다.

    urllib 의 timeout 은 소켓 동작 하나하나의 한도라 천천히 흘러오는 응답(관세청 상세 200KB 에 9초)은 막지 못한다.
    그래서 요청을 데몬 스레드에서 돌리고 한도까지만 기다린다. 버려진 스레드는 소켓 timeout 이 되면 스스로 끝나고,
    그 결과는 쓰지 않는다(저장소는 건드리지 않는다).
    """
    box: Dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:      # noqa: BLE001 - 호출한 쪽에서 다시 던진다
            box["error"] = e

    th = threading.Thread(target=run, name="radar-bounded-fetch", daemon=True)
    th.start()
    th.join(max(0.05, seconds))
    if th.is_alive():
        raise _BudgetExceeded(what, None, "시간 예산 %.1f초 초과" % seconds)
    if "error" in box:
        raise box["error"]
    return box.get("value")


_KCS_REC_KEYS = ("id", "hash", "title", "date", "kind", "year", "month", "label")
_KCS_MIN_LIST_LEFT = 4.0        # 남은 예산이 이보다 적으면 목록 조회를 시작하지 않는다(초)
_KCS_MIN_DETAIL_LEFT = 2.0      # 상세 조회를 시작하는 최소 남은 예산(초)
_KCS_MIN_CALL_LEFT = 1.0        # 요청 하나를 시작하는 최소 남은 예산(초)
_KCS_FAST_FAIL = 3.0            # 이보다 빨리 난 연결 오류(TLS 끊김 등)는 예산 안에서 한 번 더 시도


class KrExportsCollector(Collector):
    name = "kr_exports"
    interval_min = 60

    def __init__(self, replay_days: int = 0):
        # replay_days: 스모크 테스트 전용. max_age_days 를 이만큼으로 늘려 지난 발표도 내보낸다(시간 예산·쪽수도 늘어난다).
        self.replay_days = int(replay_days)
        self.request_timeout = 12.0
        self.list_count = 50

    def interval(self, ctx: RunContext) -> int:
        """못 읽은 상세·목록이 남아 있으면 다음 실행(기본 10분 뒤)에 이어서 읽는다."""
        base = Collector.interval(self, ctx)
        try:
            state = ctx.store.kv_get("kr_exports_state", {}) or {}
        except Exception:
            return base
        if state.get("retry_soon"):
            return max(1, min(base, int(ctx.cfg.get("collectors.%s.retry_min" % self.name, 10))))
        return base

    # 네트워크 두 곳. 테스트에서는 이 메서드들을 바꿔 끼운다.
    def fetch_list(self, page: int = 1) -> str:
        url = KCS_LIST
        if self.list_count and self.list_count != 10:
            url += "&listCo=%d" % self.list_count        # 사이트가 주는 선택지: 10·20·30·40·50
        if page > 1:
            url += "&currPage=%d" % page
        return net.get_text(url, timeout=self.request_timeout, retries=0)

    def fetch_detail(self, ntt_id: str, ntt_hash: str) -> str:
        return net.get_text(KCS_DETAIL % (ntt_id, ntt_hash), timeout=self.request_timeout, retries=0)

    def _bounded(self, what: str, fn: Callable[[], Any], left: Callable[[], float]) -> Any:
        """남은 예산 안에서 fn 을 부른다. 연결이 곧바로 끊긴 경우에만(HTTP 오류·느린 실패 제외) 한 번 더 시도한다."""
        last: Optional[net.FetchError] = None
        for _attempt in (0, 1):
            remain = left()
            if remain < _KCS_MIN_CALL_LEFT:
                if last is not None:
                    raise last
                raise _BudgetExceeded(what, None, "시간 예산 소진")
            self.request_timeout = max(0.5, min(12.0, remain))
            t = _monotonic()
            try:
                return call_bounded(fn, remain, what)
            except _BudgetExceeded:
                raise
            except net.FetchError as e:
                last = e
                if e.status is not None or _monotonic() - t > _KCS_FAST_FAIL:
                    raise
        assert last is not None
        raise last

    def collect(self, ctx: RunContext) -> List[Item]:
        cfg, store, now = ctx.cfg, ctx.store, ctx.now
        base = "collectors.%s." % self.name
        replay = self.replay_days > 0
        max_age = float(cfg.get(base + "max_age_days", 4))
        budget = float(cfg.get(base + "time_budget_sec", 15))     # 평소 실행의 전체 한도(목록 1쪽 + 상세)
        pages = 1
        if replay:
            max_age = max(max_age, float(self.replay_days))
            budget = max(budget, float(cfg.get(base + "replay_budget_sec", 90)))
            pages = max(1, int(cfg.get(base + "replay_pages", 3)))
        include_monthly = bool(cfg.get(base + "include_monthly", False))
        margin = float(cfg.get(base + "meaningful_pp", 5.0))
        boot_prints = int(cfg.get(base + "bootstrap_prints", 1))
        hold = timedelta(hours=float(cfg.get(base + "hold_hours", 2)))
        reparse = timedelta(hours=float(cfg.get(base + "reparse_hours", 6)))
        max_tries = int(cfg.get(base + "detail_max_tries", 6))
        self.list_count = int(cfg.get(base + "list_count", 50))
        started = _monotonic()

        def left() -> float:
            return budget - (_monotonic() - started)

        hist: List[Dict[str, Any]] = store.kv_get("kr_exports_hist", []) or []
        by_id: Dict[str, Dict[str, Any]] = {str(h.get("id")): h for h in hist if h.get("id")}
        state = store.kv_get("kr_exports_state", {}) or {}
        today_kst = now.astimezone(KST).date()
        age_cut = (today_kst - timedelta(days=int(math.ceil(max_age)))).isoformat()
        queue: List[Dict[str, Any]] = [dict(q, title=str(q.get("title") or "")) for q in (state.get("queue") or [])
                                       if isinstance(q, dict) and q.get("id") and q.get("hash")]
        gave_up: Dict[str, str] = dict(state.get("gave_up") or {})
        changed = False
        budget_hit = False
        done = set()

        def read_details(entries: Sequence[Dict[str, Any]]) -> None:
            nonlocal changed, budget_hit
            for e in entries:
                if budget_hit or e["id"] in done:
                    continue
                if left() < _KCS_MIN_DETAIL_LEFT:
                    budget_hit = True
                    continue
                e["tries"] = int(e.get("tries") or 0) + 1
                try:
                    page = self._bounded("관세청 상세 %s" % e["id"], lambda e=e: self.fetch_detail(e["id"], e["hash"]), left)
                except _BudgetExceeded:
                    budget_hit = True
                    ctx.warn("관세청 '%s' 상세를 시간 예산(%.0f초) 안에 읽지 못함 — 다음 실행에서 이어서 읽음" % (e["title"][:30], budget))
                    continue
                except net.FetchError as ex:
                    ctx.warn("관세청 상세 조회 실패(%s): %s" % (e["title"][:30], str(ex)[:100]))
                    continue
                nums = parse_kcs_detail(page)
                old = by_id.get(e["id"]) or {}
                rec: Dict[str, Any] = {k: e.get(k) for k in _KCS_REC_KEYS}
                rec.update(nums)
                rec["parsed_at"] = to_iso(now)
                rec["first_seen"] = old.get("first_seen") or to_iso(now)
                if nums.get("exports") is None:
                    ctx.warn("관세청 '%s' 본문에서 수출액을 읽지 못함(형식 변경 가능)" % e["title"][:40])
                by_id[e["id"]] = rec
                done.add(e["id"])
                changed = True

        # ---- 1) 지난 실행에서 못 읽은 상세부터(목록을 다시 읽지 않아도 된다: 해시는 고정) ----
        read_details(queue)

        # ---- 2) 목록 1쪽 ----
        list_due = replay or not queue
        if not list_due:
            try:
                list_due = now - from_iso(state.get("last_list") or "") >= timedelta(minutes=Collector.interval(self, ctx)) - timedelta(minutes=1)
            except ValueError:
                list_due = True
        list_error: Optional[net.FetchError] = None
        list_skipped = False
        if list_due and (budget_hit or left() < _KCS_MIN_LIST_LEFT):
            list_skipped = True                       # 예산이 모자라면 목록은 다음 실행에서
        elif list_due:
            wanted: List[Dict[str, Any]] = []        # 최신순
            seen_ids = set()
            listed = False
            for p in range(1, pages + 1):
                try:
                    entries = parse_kcs_list(self._bounded("관세청 목록 %d쪽" % p, lambda p=p: self.fetch_list(p), left))
                except net.FetchError as e:
                    if p == 1:
                        list_error = e
                    else:
                        ctx.warn("관세청 목록 %d쪽 조회 실패: %s" % (p, str(e)[:100]))
                    break
                if not entries:
                    if p == 1:
                        ctx.warn("관세청 보도자료 목록에서 게시물을 찾지 못함(페이지 구조 변경 가능)")
                    break
                listed = True
                for e in entries:
                    info = classify_kcs_title(e["title"])
                    if not info or e["id"] in seen_ids:
                        continue
                    if info["kind"] == "month" and not include_monthly:
                        continue
                    seen_ids.add(e["id"])
                    wanted.append(dict(e, **info))
                dates = [e["date"] for e in entries if e.get("date")]
                oldest = min(dates) if dates else None
                if oldest is None or (oldest < age_cut and len(wanted) >= 1 + boot_prints):
                    break
            if listed:
                state["last_list"] = state["last_scan"] = to_iso(now)
                # 무엇을 읽을지: 새 발표(fresh), 그 직전 발표(비교 기준), 그리고 비교용 과거 발표가 모자랄 때 최근 것부터.
                bootstrap = sum(1 for h in by_id.values() if h.get("exports") is not None) < 1 + boot_prints
                fresh_idx = {n for n, e in enumerate(wanted) if e.get("date") and e["date"] >= age_cut}
                tries_by_id = {q["id"]: int(q.get("tries") or 0) for q in queue}
                plan: List[Dict[str, Any]] = []
                for n, e in enumerate(wanted):
                    rec = by_id.get(e["id"])
                    if rec is not None and rec.get("hash") != e["hash"]:
                        rec["hash"] = e["hash"]      # 상세 URL 에 쓰이는 값: 목록에서 새로 받은 것으로 맞춘다
                        changed = True
                    if rec is not None and rec.get("exports") is not None:
                        continue
                    fresh = n in fresh_idx
                    if rec is not None:
                        # 읽었지만 숫자를 못 뽑은 발표: 새 발표만, 그것도 가끔만 다시 읽는다(형식이 바뀌었을 때 사이트를 두드리지 않게).
                        try:
                            recent = now - from_iso(rec.get("parsed_at") or "") < reparse
                        except ValueError:
                            recent = False
                        if not fresh or recent:
                            continue
                    if not (fresh or (n - 1) in fresh_idx or (bootstrap and n <= boot_prints)):
                        continue                      # 오래된 발표는 비교용으로 필요한 만큼만 읽는다
                    try:
                        if now - from_iso(gave_up.get(e["id"]) or "") < reparse:
                            continue                  # 여러 번 실패해 잠시 포기한 발표: 한동안 다시 두드리지 않는다
                    except ValueError:
                        pass
                    plan.append(dict({k: e.get(k) for k in _KCS_REC_KEYS}, tries=tries_by_id.get(e["id"], 0), fresh=fresh))
                plan.sort(key=lambda q: 0 if q.get("fresh") else 1)      # 새 발표 먼저(같은 등급 안에서는 최신순 유지)
                queue = plan
                read_details(queue)

        # ---- 3) 저장·다음 실행 예약 ----
        leftover = [q for q in queue if q["id"] not in done and int(q.get("tries") or 0) < max_tries]
        for q in queue:
            if q["id"] not in done and int(q.get("tries") or 0) >= max_tries:
                gave_up[q["id"]] = to_iso(now)
        week_ago = to_iso(now - timedelta(days=7))
        state["gave_up"] = {k: v for k, v in gave_up.items() if isinstance(v, str) and v >= week_ago}
        hist = sorted(by_id.values(), key=_hist_sort_key)[-60:]
        if changed:
            store.kv_set("kr_exports_hist", hist)
        state["queue"] = leftover
        if leftover or list_error is not None or list_skipped:
            streak = int(state.get("fail_streak") or 0) + 1
            state["fail_streak"] = streak
            state["retry_soon"] = streak <= int(cfg.get(base + "max_quick_retries", 4))
        else:
            state["fail_streak"] = 0
            state["retry_soon"] = False
        state.pop("last_bootstrap", None)
        store.kv_set("kr_exports_state", state)

        # ---- 4) 항목 ----
        # 이미 낸 항목도 다시 만든다(네트워크 없음). 저장소가 uid 로 중복을 거르므로 실행이 중간에 끊겨도 놓치지 않는다.
        items: List[Item] = []
        for rec in sorted(hist, key=_hist_sort_key, reverse=True):
            if not rec.get("date") or rec["date"] < age_cut:
                continue
            if rec.get("kind") == "month" and not include_monthly:
                continue
            prev = previous_print(hist, rec)
            if prev is None and rec.get("exports") is not None and any(_hist_sort_key(q) < _hist_sort_key(rec) for q in leftover):
                # 비교 기준이 될 직전 발표를 아직 못 읽었다: 잠깐(hold_hours) 기다렸다가 비교 문장과 함께 낸다.
                try:
                    waiting = now - from_iso(rec.get("first_seen") or rec.get("parsed_at") or "") < hold
                except ValueError:
                    waiting = False
                if waiting:
                    continue
            items.append(build_exports_item(rec, prev, now, margin))
        if list_error is not None:
            if not items:
                raise list_error                      # 파이프라인이 수집기 오류로 기록한다(상태는 위에서 저장됨)
            ctx.warn("관세청 목록 조회 실패: %s" % str(list_error)[:100])
        return items
