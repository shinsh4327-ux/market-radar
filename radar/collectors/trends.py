"""관심도 급증(빠른 트렌드) 탐지 — 키 없이 쓸 수 있는 출처만 쓴다.

하위 출처(각각 try/except 로 격리, settings 의 collectors.trends.<이름> 으로 개별 on/off):
  apewisdom   레딧 언급 수 대리 지표(ApeWisdom). 24시간 전 대비 배율·순위 급상승.
  stocktwits  트렌딩 목록 '진입' + 종목별 게시 속도(같은 시간대 자기 평소 대비).
  yahoo       야후 파이낸스 트렌딩(US) 목록 '진입'.
  hackernews  해커뉴스(Algolia) 24시간 글 수(직전 14일 평균 대비) + 150점 이상 화제 글.
  coverage    우리 DB의 보도량 속도(최근 60분 기사 수 vs 지난 비슷한 날·시간대 중앙값). 네트워크 없음.
  naver       네이버 종목토론 속도·인기검색 순위. 기본 OFF — m.stock.naver.com 의 robots.txt 가
              'Disallow: /' 라서 본인이 판단해 켤 때만 요청한다. 그래서 국내 종목은 기본적으로 coverage 에 의존한다.

원칙
- 관심도는 방향이 아니다: polarity_hint 는 비워 둔다(Stocktwits 태그가 한쪽으로 뚜렷할 때만 약하게 ±0.3,
  남의 글 제목을 요약에 싣는 해커뉴스 화제 글은 어휘 사전이 방향을 지어내지 않도록 0.0 으로 고정).
- 게시글 본문·작성자 정보는 읽어서 저장하지도, 알림에 싣지도 않는다. 건수·시각·감성 태그 개수만 쓴다.
- 같은 종목·같은 출처·같은 UTC 날짜·같은 단계는 한 번만 낸다(kv 'trends:fired' + Item.uid).
  단계가 올라가면(예: 2배 → 3배) 다시 낸다. 내려갈 때는 내지 않는다.
- 서로 다른 출처 2곳 이상이 같은 종목에서 (이번 실행 또는 최근 combo_window_min 분 안에) 겹치면
  'trends:combo' 항목을 하나 더 낸다. 즉시 알림까지 올라갈 수 있는 것은 사실상 이 항목이다.

kv 키: trends:fired, trends:active, trends:fail, trends:last_stats, trends:ape:hist, trends:st:calls, trends:st:polled,
       trends:st:base, trends:st:trending, trends:yahoo:trending, trends:hn:base,
       trends:naver:base, trends:naver:polled, trends:naver:top
"""
from __future__ import annotations

import json
import math
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import net
from ..models import KIND_TREND, TIER_OFFICIAL, TIER_OTHER, TIER_SOCIAL, UTC, Item, clean_text, to_iso
from ..timeutil import ET, KST
from .base import Collector, RunContext
from .feeds import parse_date

APE_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/%d"
ST_TRENDING_URL = "https://api.stocktwits.com/api/2/trending/symbols.json"
ST_STREAM_URL = "https://api.stocktwits.com/api/2/streams/symbol/%s.json?limit=30"
YAHOO_TRENDING_URL = "https://query1.finance.yahoo.com/v1/finance/trending/US?count=25"
HN_URL = "https://hn.algolia.com/api/v1/search_by_date"
NAVER_DISCUSSION_URL = "https://m.stock.naver.com/front-api/discussion/list?discussionType=domesticStock&itemCode=%s&pageSize=100"
NAVER_SEARCHTOP_URL = "https://m.stock.naver.com/api/stocks/searchTop/all?page=1&pageSize=100"

# 해커뉴스 검색어: 기본은 회사 영문명(법인 꼬리말 제거)에서 만들고, 아래 표·설정(collectors.trends.hn_keywords)
# ·watchlist 의 hn_keyword 로 덮어쓴다. 빈 문자열이면 그 종목은 건너뛴다.
HN_KEYWORD_OVERRIDES: Dict[str, str] = {
    "NVDA": "nvidia",
    "MU": "micron",
    "TSM": "tsmc",
    "AMD": "amd",
    "005930": "samsung",
    "000660": "sk hynix",
    "GOOGL": "google",
    "META": "meta",
}
_NAME_TAIL = re.compile(
    r"\s+(inc\.?|corp\.?|corporation|co\.?|ltd\.?|plc|holdings?|group|technolog(y|ies)|platforms|electronics|semiconductors?)$",
    re.I,
)

# 결합 알림 제목에 쓰는 짧은 출처 이름
SUB_SHORT = {
    "apewisdom": "레딧",
    "stocktwits": "Stocktwits",
    "yahoo": "야후",
    "hackernews": "해커뉴스",
    "coverage": "보도량",
    "naver": "네이버",
}

SUB_LABEL = {
    "apewisdom": "ApeWisdom(Reddit)",
    "stocktwits": "Stocktwits",
    "yahoo": "Yahoo Trending",
    "hackernews": "Hacker News",
    "coverage": "보도량",
    "naver": "네이버 증권",
}


@dataclass
class Signal:
    """이번 실행에서 '조건이 참'인 관심 신호 하나. 게이트를 통과하면 Item 이 된다."""

    sub: str                 # 하위 출처 이름(설정 키와 같다)
    asset: str
    gate: str                # 게이트 구분(같은 출처 안의 신호 종류)
    level: int               # 단계(배율의 정수부 등). 올라갈 때만 다시 낸다.
    uid: str
    title: str
    summary: str
    url: str
    tier: int
    publisher: str
    mag: float               # 0.2..0.6
    short: str               # 결합 알림에 쓰는 짧은 문구
    polarity: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    daily: bool = True       # False 면 날짜와 무관하게 한 번만(예: 해커뉴스 글 하나)


# ------------------------------------------------------------------ 순수 계산 함수(테스트 대상)

def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def scale_mag(value: float, lo: float, hi: float, out_lo: float = 0.2, out_hi: float = 0.6) -> float:
    """value 가 lo 일 때 out_lo, hi 이상이면 out_hi (로그 스케일)."""
    if value <= lo or lo <= 0 or hi <= lo:
        return out_lo
    return round(out_lo + (out_hi - out_lo) * _clip(math.log(value / lo) / math.log(hi / lo)), 3)


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _dt(s: Any) -> Optional[datetime]:
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return parse_date(s)


def ape_eval(rows: List[Dict[str, Any]], ratio_min: float = 2.0, min_mentions: int = 30,
             rank_jump: int = 10, rank_top: int = 20) -> Optional[Dict[str, Any]]:
    """ApeWisdom 행(한 종목의 티커가 여럿이면 합산)으로 배율·순위 조건을 계산한다."""
    if not rows:
        return None
    mentions = sum(_int(r.get("mentions")) for r in rows)
    prev = sum(_int(r.get("mentions_24h_ago")) for r in rows)
    upvotes = sum(_int(r.get("upvotes")) for r in rows)
    ranks = [_int(r.get("rank")) for r in rows if _int(r.get("rank")) > 0]
    prev_ranks = [_int(r.get("rank_24h_ago")) for r in rows if _int(r.get("rank_24h_ago")) > 0]
    rank = min(ranks) if ranks else 0
    rank_prev = min(prev_ranks) if prev_ranks else 0      # 0 = 24시간 전에는 순위 밖(알 수 없음)
    ratio = mentions / float(max(prev, 10))
    by_ratio = ratio >= ratio_min and mentions >= min_mentions
    by_rank = rank_prev > 0 and rank > 0 and (rank_prev - rank) >= rank_jump and rank <= rank_top
    level = 0
    if by_ratio:
        level = max(2, min(9, int(ratio)))
    elif by_rank:
        level = 1
    return {
        "mentions": mentions, "mentions_24h_ago": prev, "upvotes": upvotes, "rank": rank, "rank_24h_ago": rank_prev,
        "ratio": round(ratio, 2), "by_ratio": by_ratio, "by_rank": by_rank, "level": level,
    }


def stream_stats(messages: List[Dict[str, Any]], now: datetime, window_min: float = 60.0) -> Dict[str, Any]:
    """Stocktwits 메시지 목록 → 분당 게시 속도와 감성 태그 개수. 본문·작성자는 보지 않는다.

    바쁜 종목(30건이 window 안에 다 들어옴): 속도 = (n-1) / (최신-최고참 사이 분).
    한산한 종목: 속도 = 최근 window 분 안의 건수 / window.
    """
    times: List[datetime] = []
    bull = bear = 0
    for m in messages or []:
        t = _dt(m.get("created_at"))
        if t is None:
            continue
        times.append(t)
        basic = (((m.get("entities") or {}).get("sentiment") or {}).get("basic") or "")
        if basic == "Bullish":
            bull += 1
        elif basic == "Bearish":
            bear += 1
    n = len(times)
    out: Dict[str, Any] = {"n": n, "bull": bull, "bear": bear, "velocity": 0.0, "span_min": 0.0, "newest_age_min": None}
    tagged = bull + bear
    out["bull_ratio"] = round(bull / float(tagged), 3) if tagged else None
    if n == 0:
        return out
    newest, oldest = max(times), min(times)
    end = max(now, newest)
    span = (newest - oldest).total_seconds() / 60.0
    out["span_min"] = round(span, 2)
    out["newest_age_min"] = round((end - newest).total_seconds() / 60.0, 1)
    if n >= 2 and (end - oldest).total_seconds() / 60.0 <= window_min:
        out["velocity"] = round((n - 1) / max(span, 0.5), 4)
    else:
        cutoff = end - timedelta(minutes=window_min)
        out["velocity"] = round(sum(1 for t in times if t >= cutoff) / window_min, 4)
    return out


def hour_bucket(now: datetime, tz: Any) -> str:
    """같은 시간대 비교용 버킷: 평일/주말 구분 + 현지 시(예: 'w13', 'e02')."""
    local = now.astimezone(tz)
    return "%s%02d" % ("w" if local.weekday() < 5 else "e", local.hour)


def baseline_update(base: Dict[str, Any], bucket: str, value: float, min_samples: int = 6,
                    alpha: float = 0.2, clip_mult: float = 3.0) -> Tuple[Optional[float], int]:
    """버킷의 EWMA 기준선을 갱신하고 (갱신 전 기준선, 갱신 전 표본 수)를 돌려준다.

    표본이 min_samples 에 못 미치면 기준선 None(아직 비교 불가). 급증 표본이 기준선을 오염시키지 않도록
    준비가 끝난 뒤에는 기준선의 clip_mult 배까지만 반영한다.
    """
    rec = base.get(bucket) or [0.0, 0]
    ewma, n = float(rec[0]), int(rec[1])
    prior = ewma if n >= min_samples else None
    sample = value
    if n >= min_samples and ewma > 0:
        sample = min(value, ewma * clip_mult)
    a = max(alpha, 1.0 / (n + 1))       # 처음 몇 개는 단순 평균처럼
    base[bucket] = [round(ewma + a * (sample - ewma), 5), n + 1]
    return prior, n


def hn_keyword(asset: Dict[str, Any], overrides: Optional[Dict[str, str]] = None) -> str:
    aid = asset.get("id", "")
    if overrides and aid in overrides:
        return (overrides[aid] or "").strip().lower()
    if asset.get("hn_keyword") is not None:
        return str(asset.get("hn_keyword") or "").strip().lower()
    if aid in HN_KEYWORD_OVERRIDES:
        return HN_KEYWORD_OVERRIDES[aid]
    name = clean_text(asset.get("name", ""))
    for _ in range(2):
        name = _NAME_TAIL.sub("", name)
    return name.strip().lower()


def keyword_in_title(keyword: str, title: str) -> bool:
    """검색어가 제목에 온전한 단어로 들어 있는가('amd' 가 'amd64' 에 걸리지 않게)."""
    if not keyword or not title:
        return False
    esc = re.escape(keyword).replace(r"\ ", r"\s+")
    return re.search(r"(?<![A-Za-z0-9])" + esc + r"(?![A-Za-z0-9])", title, re.I) is not None


def median(xs: List[float]) -> float:
    s = sorted(xs)
    if not s:
        return 0.0
    m = len(s) // 2
    return float(s[m]) if len(s) % 2 else (s[m - 1] + s[m]) / 2.0


def _fmt_n(n: float) -> str:
    return "{:,}".format(int(round(n)))


_DIGIT_BAE = re.compile(r"(?<=\d)배")


def neutral_text(s: str) -> str:
    """'3.3배' → '3.3 배'.

    점수기의 '깜짝' 표지(config/events.json surprise.high)에 '2배'·'3배' 가 부분 문자열로 들어 있어서,
    배율의 끝자리가 우연히 2·3 이면(예: 3.3배, 4.2배) 기본 강도가 1.25배로 부풀고 그렇지 않으면 그대로다.
    배율은 이미 magnitude_hint 에 반영했으므로 숫자와 '배' 를 띄어 써서 그 우연을 없앤다(띄어 쓰는 쪽이 원칙이기도 하다).
    """
    return _DIGIT_BAE.sub(" 배", s or "")


# ------------------------------------------------------------------ 수집기

class TrendsCollector(Collector):
    name = "trends"
    interval_min = 30

    def __init__(self) -> None:
        self.stats: Dict[str, Any] = {}

    # ---- 설정 접근 ----
    @staticmethod
    def _on(ctx: RunContext, key: str, default: bool = True) -> bool:
        v = ctx.cfg.get("collectors.trends." + key, default)
        if isinstance(v, dict):
            return bool(v.get("enabled", default))
        return bool(v)

    @staticmethod
    def _f(ctx: RunContext, key: str, default: float) -> float:
        try:
            return float(ctx.cfg.get("collectors.trends." + key, default))
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _us_assets(ctx: RunContext) -> List[Dict[str, Any]]:
        return [a for a in ctx.cfg.watched_assets() if a.get("market") == "US" and a.get("symbol")]

    @staticmethod
    def _kr_assets(ctx: RunContext) -> List[Dict[str, Any]]:
        return [a for a in ctx.cfg.watched_assets() if a.get("market") == "KR"]

    @staticmethod
    def _tickers(a: Dict[str, Any]) -> List[str]:
        out = [str(t).upper() for t in (a.get("tickers") or [])]
        sym = str(a.get("symbol") or "").upper()
        if sym and sym not in out:
            out.append(sym)
        return out

    # ---- 실행 ----
    def collect(self, ctx: RunContext) -> List[Item]:
        self.stats = {}
        subs: List[Tuple[str, bool, Callable[[RunContext], List[Signal]]]] = [
            ("apewisdom", True, self._apewisdom),
            ("stocktwits", True, self._stocktwits),
            ("yahoo", True, self._yahoo),
            ("hackernews", True, self._hackernews),
            ("coverage", True, self._coverage),
            # 네이버는 robots.txt 가 전체 경로를 막아 두었으므로 기본으로는 요청하지 않는다(위 모듈 설명 참고).
            ("naver", False, self._naver),
        ]
        fails: Dict[str, int] = dict(ctx.store.kv_get("trends:fail", {}) or {})
        signals: List[Signal] = []
        for key, default, fn in subs:
            if not self._on(ctx, key, default):
                self.stats[key] = "off"
                continue
            try:
                signals.extend(fn(ctx))
                fails[key] = 0
            except Exception as e:  # 하위 출처 하나의 실패가 나머지를 막지 않는다
                fails[key] = int(fails.get(key, 0)) + 1
                self.stats[key] = {"error": str(e)[:200]}
                if fails[key] == 3:     # 무료 서비스의 일시 장애는 흔하다 — 연속 3회째에만 알린다
                    ctx.warn("trends: %s 연속 3회 실패 — %s" % (SUB_LABEL.get(key, key), str(e)[:160]))
        ctx.store.kv_set("trends:fail", fails)

        items = self._emit(ctx, signals)
        try:
            ctx.store.kv_set("trends:last_stats", {"at": to_iso(ctx.now), "stats": self.stats})
        except (TypeError, ValueError):
            pass
        return items

    # ---- 게이트·결합 ----
    def _gate(self, ctx: RunContext, fired: Dict[str, Any], key: str, level: int, daily: bool = True) -> bool:
        """같은 날·같은 단계는 한 번만. 단계가 오르면 다시. 날짜가 바뀌어도 refire_hours 안에서는 같은 일로 본다."""
        today = ctx.now.strftime("%Y-%m-%d")
        prev = fired.get(key)
        if prev:
            plevel = _int(prev.get("level"))
            if not daily:
                if plevel >= level:
                    return False
            else:
                at = _dt(prev.get("at"))
                within = at is not None and (ctx.now - at) < timedelta(hours=self._f(ctx, "refire_hours", 12))
                same_day = prev.get("date") == today
                if level > plevel and (same_day or within):
                    pass                                    # 단계 상승
                elif not same_day and not within:
                    pass                                    # 새 날의 새 사건
                else:
                    return False
        fired[key] = {"date": today, "level": level, "at": to_iso(ctx.now)}
        return True

    def _emit(self, ctx: RunContext, signals: List[Signal]) -> List[Item]:
        cfg, store, now = ctx.cfg, ctx.store, ctx.now
        today = now.strftime("%Y-%m-%d")
        fired: Dict[str, Any] = dict(store.kv_get("trends:fired", {}) or {})
        # 오래된 게이트 기록 정리
        old = (now - timedelta(days=14)).strftime("%Y-%m-%d")
        for k in [k for k, v in fired.items() if str((v or {}).get("date", "")) < old]:
            del fired[k]

        items: List[Item] = []
        for s in signals:
            if not self._gate(ctx, fired, "%s|%s|%s" % (s.sub, s.asset, s.gate), s.level, s.daily):
                continue
            extra = dict(s.extra)
            extra.setdefault("sub", s.sub)
            extra.setdefault("level", s.level)
            extra.setdefault("label", s.short)
            items.append(Item(
                source="trends:" + s.sub, kind=KIND_TREND, title=neutral_text(s.title), url=s.url, published_at=now,
                summary=neutral_text(s.summary), lang="ko", tier=s.tier, publisher=s.publisher, assets_hint=[s.asset],
                event_hint="trend_spike", polarity_hint=s.polarity, magnitude_hint=round(_clip(s.mag, 0.2, 0.6), 3),
                extra=extra, uid=s.uid,
            ))

        # 결합: 출처별 최근 신호 기억(이번 실행에서 참인 것 + combo_window_min 안에 참이었던 것)
        window = timedelta(minutes=self._f(ctx, "combo_window_min", 120))
        active: Dict[str, Dict[str, Any]] = {}
        for aid, subs in (store.kv_get("trends:active", {}) or {}).items():
            keep = {}
            for sub, rec in (subs or {}).items():
                at = _dt((rec or {}).get("at"))
                if at is not None and now - at <= window:
                    keep[sub] = rec
            if keep:
                active[aid] = keep
        current: Dict[str, Dict[str, Signal]] = {}
        for s in signals:
            best = current.setdefault(s.asset, {}).get(s.sub)
            if best is None or s.mag > best.mag:
                current[s.asset][s.sub] = s
        for aid, by_sub in current.items():
            for sub, s in by_sub.items():
                active.setdefault(aid, {})[sub] = {
                    "at": to_iso(now), "short": s.short, "mag": round(s.mag, 3), "tier": s.tier, "url": s.url,
                    "coverage": _int(s.extra.get("coverage")),
                }
        store.kv_set("trends:active", active)

        combos: List[Item] = []
        if self._on(ctx, "combo", True):
            for aid in sorted(current):          # 이번 실행에서 새로 참인 신호가 있는 종목만
                live = active.get(aid) or {}
                if len(live) < 2:
                    continue
                if not self._gate(ctx, fired, "combo|%s|n" % aid, len(live)):
                    continue
                order = sorted(live.items(), key=lambda kv: -float(kv[1].get("mag", 0)))
                shorts = [rec.get("short", sub) for sub, rec in order]
                max_mag = float(order[0][1].get("mag", 0.2))
                mag = min(0.75, max_mag + 0.15 * (len(live) - 1))
                best_tier = min(_int(rec.get("tier")) or TIER_SOCIAL for _, rec in order)
                # 서로 독립인 출처가 겹치면 한 단계 더 믿는다(소셜 5+5 → 4, 해커뉴스 4+소셜 → 3, 보도량 포함 → 1).
                tier = best_tier if best_tier <= 1 else best_tier - 1
                name = cfg.asset_name(aid)
                n_cov = max([len(live)] + [_int(rec.get("coverage")) for _, rec in order])
                # 제목에는 구성 신호의 문구·숫자를 되풀이하지 않는다(숫자는 요약에 있다). 점수기의 신규성 판정이
                # 같은 종목·같은 유형의 최근 제목과 겹치는 만큼 깎기 때문에, 구성 신호와 닮은 제목이면
                # 결합 알림이 '자기 재료의 재탕'으로 할인된다(실측: 닮은 제목 0.70배, 이 제목 0.83~1.0배).
                combos.append(Item(
                    source="trends:combo", kind=KIND_TREND,
                    title="%s 관심 쏠림: %s %d곳에서 동시 포착" % (
                        name, "·".join(SUB_SHORT.get(sub, sub) for sub, _ in order[:4]), len(live)),
                    url=order[0][1].get("url", ""), published_at=now,
                    summary=neutral_text(
                        "서로 다른 출처 %d곳(%s)에서 최근 %d분 안에 관심 급증이 겹쳤다: %s. "
                        "한 곳의 잡음일 가능성은 줄지만, 관심 쏠림만으로 주가 방향을 알 수는 없다."
                        % (len(live), ", ".join(SUB_LABEL.get(sub, sub) for sub, _ in order),
                           int(window.total_seconds() // 60), "; ".join(shorts))
                    ),
                    lang="ko", tier=tier, publisher="관심도 종합", assets_hint=[aid], event_hint="trend_spike",
                    polarity_hint=None, magnitude_hint=round(mag, 3),
                    extra={"sub": "combo", "sources": [sub for sub, _ in order], "coverage": n_cov,
                           "components": [{"sub": sub, "short": rec.get("short", ""), "mag": rec.get("mag")} for sub, rec in order],
                           "label": "관심도 동시 급증(출처 %d곳)" % len(live)},
                    uid="combo:%s:%s:n%d" % (aid, today, len(live)),
                ))
        store.kv_set("trends:fired", fired)
        # 결합 항목을 앞에 둔다: 발행 시각이 같으면 파이프라인이 이 순서대로 스토리 번호를 주고 번호순으로 채점하는데,
        # 신규성 판정은 '먼저 채점된' 비슷한 스토리만 본다. 결합이 먼저여야 같은 실행의 구성 신호 때문에 깎이지 않는다.
        return combos + items

    # ---- '목록 진입' 공통 로직 ----
    def _entered(self, ctx: RunContext, key: str, present: List[str]) -> List[str]:
        """present(지금 목록에 있는 관심 종목 id) 중 '지난 24시간 폴링 동안 없다가 새로 들어온' 것.

        첫 실행·오랜 공백 뒤에는 '없었다'고 말할 근거가 없으므로 내지 않는다:
        직전 폴링이 trending_fresh_hours 안에 있고, 연속 기록이 trending_min_history_hours 이상일 때만 낸다.
        """
        now = ctx.now
        st = ctx.store.kv_get(key, {}) or {}
        last_poll = _dt(st.get("last_poll"))
        start = _dt(st.get("start"))
        seen: Dict[str, str] = dict(st.get("seen") or {})
        reset = last_poll is None or start is None or (now - last_poll) > timedelta(hours=24)
        if reset:
            start = now
        fresh = timedelta(hours=self._f(ctx, "trending_fresh_hours", 3))
        min_hist = timedelta(hours=self._f(ctx, "trending_min_history_hours", 6))
        can_fire = (not reset) and last_poll is not None and (now - last_poll) <= fresh and (now - start) >= min_hist
        entered: List[str] = []
        for aid in present:
            ls = _dt(seen.get(aid))
            if can_fire and (ls is None or (now - ls) > timedelta(hours=24)):
                entered.append(aid)
            seen[aid] = to_iso(now)
        for aid in list(seen):
            ts = _dt(seen[aid])
            if ts is None or (now - ts) > timedelta(hours=48):
                del seen[aid]
        ctx.store.kv_set(key, {"start": to_iso(start or now), "last_poll": to_iso(now), "seen": seen})
        return entered

    # ------------------------------------------------------------------ 1. ApeWisdom
    def _apewisdom(self, ctx: RunContext) -> List[Signal]:
        assets = self._us_assets(ctx)
        stats: Dict[str, Any] = {}
        self.stats["apewisdom"] = stats
        if not assets:
            return []
        rows: Dict[str, Dict[str, Any]] = {}
        pages = int(self._f(ctx, "apewisdom_pages", 2))
        for p in range(1, pages + 1):
            try:
                j = net.get_json(APE_URL % p, timeout=20, retries=1)
            except Exception:
                if p == 1:
                    raise
                break       # 1쪽만으로도 상위 100개는 본다
            for r in (j.get("results") or []):
                t = str(r.get("ticker") or "").upper()
                if t and t not in rows:
                    rows[t] = r
            if p >= _int(j.get("pages") or 1):
                break
        ratio_min = self._f(ctx, "apewisdom_ratio_min", 2.0)
        min_mentions = int(self._f(ctx, "apewisdom_min_mentions", 30))
        # '24시간 전 대비'만 보면 휴일·주말 다음 날마다 여러 종목이 한꺼번에 걸린다(실측: 추수감사절 다음 날
        # 관심 12종목 중 3종목). 그래서 우리가 쌓은 날짜별 최대 언급 수의 중앙값(평소)도 함께 넘어야 한다.
        # 기록이 typical_min_days 일 미만이면 이 조건은 쓰지 않는다.
        typ_mult = self._f(ctx, "apewisdom_typical_mult", 1.5)
        typ_min_days = int(self._f(ctx, "apewisdom_typical_min_days", 5))
        hist: Dict[str, Dict[str, int]] = dict(ctx.store.kv_get("trends:ape:hist", {}) or {})
        today = ctx.now.strftime("%Y-%m-%d")
        keep_from = (ctx.now - timedelta(days=21)).strftime("%Y-%m-%d")
        out: List[Signal] = []
        for a in assets:
            ev = ape_eval([rows[t] for t in self._tickers(a) if t in rows], ratio_min, min_mentions)
            if ev is None:
                continue
            h = {d: _int(v) for d, v in (hist.get(a["id"]) or {}).items() if d >= keep_from}
            prior = [float(v) for d, v in sorted(h.items()) if d < today][-14:]
            typical = median(prior) if len(prior) >= typ_min_days else None
            h[today] = max(h.get(today, 0), ev["mentions"])
            hist[a["id"]] = h
            stats[a["id"]] = {k: ev[k] for k in ("mentions", "mentions_24h_ago", "ratio", "rank", "rank_24h_ago", "level")}
            stats[a["id"]]["typical"] = typical
            if ev["level"] and typical is not None and typ_mult > 0 and ev["mentions"] < typ_mult * typical:
                stats[a["id"]]["below_typical"] = True
                continue
            if not ev["level"]:
                continue
            name = ctx.cfg.asset_name(a["id"])
            m, prev, rank, rank_prev = ev["mentions"], ev["mentions_24h_ago"], ev["rank"], ev["rank_24h_ago"]
            rank_txt = "순위 %d위" % rank + ("(24시간 전 %d위)" % rank_prev if rank_prev else "(24시간 전 순위 밖)")
            if ev["by_ratio"]:
                if prev >= 10:
                    title = "%s 레딧 언급 급증: 24시간 전 대비 %.1f배 (%s건, 순위 %d위)" % (name, ev["ratio"], _fmt_n(m), rank)
                    short = "레딧 언급 %.1f배" % ev["ratio"]
                else:
                    title = "%s 레딧 언급 급증: 24시간 전 %d건 → %s건 (순위 %d위)" % (name, prev, _fmt_n(m), rank)
                    short = "레딧 언급 %d→%s건" % (prev, _fmt_n(m))
                mag = scale_mag(ev["ratio"], 2.0, 8.0)
            else:
                title = "%s 레딧 언급 순위 %d위 → %d위 (%s건, 24시간 전 %s건)" % (name, rank_prev, rank, _fmt_n(m), _fmt_n(prev))
                short = "레딧 순위 %d→%d위" % (rank_prev, rank)
                mag = scale_mag(float(rank_prev - rank), 10.0, 50.0, 0.2, 0.4)
            typ_txt = " 우리 기록 최근 %d일의 하루 최대치 중앙값은 %s건." % (len(prior), _fmt_n(typical)) if typical is not None else ""
            summary = (
                "ApeWisdom 집계(레딧 주식 게시판, 최근 약 24시간): 언급 %s건(24시간 전 %s건), 추천 %s개, %s.%s "
                "개인 투자자의 관심이 평소보다 빠르게 몰린다는 뜻일 뿐, 매수·매도 방향이나 내용의 사실 여부는 알려 주지 않는다."
                % (_fmt_n(m), _fmt_n(prev), _fmt_n(ev["upvotes"]), rank_txt, typ_txt)
            )
            out.append(Signal(
                sub="apewisdom", asset=a["id"], gate="mentions", level=ev["level"],
                uid="apewisdom:%s:%s:L%d" % (a["id"], today, ev["level"]),
                title=title, summary=summary,
                url="https://apewisdom.io/stocks/%s/" % urllib.parse.quote(self._tickers(a)[0], safe=""),
                tier=TIER_SOCIAL, publisher=SUB_LABEL["apewisdom"], mag=mag, short=short,
                extra={"mentions": m, "mentions_24h_ago": prev, "ratio": ev["ratio"], "rank": rank, "rank_24h_ago": rank_prev,
                       "typical": typical},
            ))
        ctx.store.kv_set("trends:ape:hist", hist)
        return out

    # ------------------------------------------------------------------ 2. Stocktwits
    def _st_budget(self, ctx: RunContext) -> Tuple[List[float], int]:
        now_ts = ctx.now.timestamp()
        calls = [float(t) for t in (ctx.store.kv_get("trends:st:calls", []) or []) if now_ts - float(t) < 3600.0]
        return calls, int(self._f(ctx, "stocktwits_calls_per_hour", 40))

    def _stocktwits(self, ctx: RunContext) -> List[Signal]:
        assets = self._us_assets(ctx)
        stats: Dict[str, Any] = {"trending": {}, "streams": {}}
        self.stats["stocktwits"] = stats
        if not assets:
            return []
        store, now = ctx.store, ctx.now
        today = now.strftime("%Y-%m-%d")
        calls, budget = self._st_budget(ctx)
        out: List[Signal] = []
        errors: List[Exception] = []

        def spend() -> bool:
            if len(calls) >= budget:
                return False
            calls.append(now.timestamp())
            return True

        try:
            # (a) 트렌딩 목록 진입
            if spend():
                try:
                    j = net.get_json(ST_TRENDING_URL, timeout=20, retries=1)
                    syms = j.get("symbols") or []
                    by_sym = {str(s.get("symbol") or "").upper(): s for s in syms}
                    present: Dict[str, Dict[str, Any]] = {}
                    for a in assets:
                        for t in self._tickers(a):
                            if t in by_sym:
                                present[a["id"]] = by_sym[t]
                                break
                    stats["trending"] = {"n": len(syms), "watched_present": sorted(present)}
                    for aid in self._entered(ctx, "trends:st:trending", sorted(present)):
                        s = present[aid]
                        name = ctx.cfg.asset_name(aid)
                        rank = _int(s.get("rank"))
                        score = s.get("trending_score")
                        bits = ["지난 24시간 동안 목록에 없다가 새로 들어왔다"]
                        if isinstance(score, (int, float)):
                            bits.append("트렌딩 점수 %.1f" % score)
                        if _int(s.get("watchlist_count")):
                            bits.append("관심목록 등록 %s명" % _fmt_n(_int(s.get("watchlist_count"))))
                        out.append(Signal(
                            sub="stocktwits", asset=aid, gate="trending", level=1,
                            uid="stocktwits:trending:%s:%s" % (aid, today),
                            title="%s Stocktwits 트렌딩 진입 (%d개 중 %d위)" % (name, len(syms), rank) if rank else "%s Stocktwits 트렌딩 진입" % name,
                            summary=", ".join(bits) + ". 개인 투자자 단기 관심이 쏠린다는 신호일 뿐 방향은 알 수 없다.",
                            url="https://stocktwits.com/symbol/%s" % urllib.parse.quote(str(s.get("symbol") or ""), safe=""),
                            tier=TIER_SOCIAL, publisher=SUB_LABEL["stocktwits"], mag=0.3, short="Stocktwits 트렌딩 진입",
                            extra={"rank": rank, "trending_score": score},
                        ))
                except Exception as e:
                    errors.append(e)

            # (b) 종목별 게시 속도 — 가장 오래 안 본 종목부터, 시간당 호출 예산 안에서
            polled: Dict[str, str] = dict(store.kv_get("trends:st:polled", {}) or {})
            base: Dict[str, Dict[str, Any]] = dict(store.kv_get("trends:st:base", {}) or {})
            min_gap = timedelta(minutes=self._f(ctx, "stocktwits_min_gap_min", 10))
            min_samples = int(self._f(ctx, "stocktwits_min_samples", 6))
            ratio_min = self._f(ctx, "stocktwits_ratio_min", 3.0)
            min_velocity = self._f(ctx, "stocktwits_min_velocity", 0.2)     # 분당 건수 하한(한산한 종목의 잡음 방지)
            bucket = hour_bucket(now, ET)
            order = sorted(assets, key=lambda a: polled.get(a["symbol"], ""))
            skipped_budget = 0
            for a in order:
                sym = str(a["symbol"]).upper()
                last = _dt(polled.get(a["symbol"]))
                if last is not None and timedelta(0) <= (now - last) < min_gap:
                    continue        # 방금 본 종목(강제 재실행 등) — 기준선 표본이 중복되지 않게 건너뛴다
                if not spend():
                    skipped_budget += 1
                    continue
                try:
                    j = net.get_json(ST_STREAM_URL % urllib.parse.quote(sym, safe=""), timeout=20, retries=1)
                except net.FetchError as e:
                    errors.append(e)
                    if e.status == 429:
                        ctx.warn("trends: Stocktwits 가 요청을 제한함(429) — 이번 주기는 중단")
                        break
                    continue
                except Exception as e:
                    errors.append(e)
                    continue
                polled[a["symbol"]] = to_iso(now)
                ss = stream_stats(j.get("messages") or [], now, self._f(ctx, "stocktwits_window_min", 60))
                if ss["n"] == 0:
                    continue
                sym_base = base.setdefault(sym, {})
                prior, n_prior = baseline_update(sym_base, bucket, ss["velocity"], min_samples)
                ratio = (ss["velocity"] / prior) if prior and prior > 0 else None
                stats["streams"][a["id"]] = {
                    "velocity_per_min": ss["velocity"], "n": ss["n"], "span_min": ss["span_min"],
                    "newest_age_min": ss["newest_age_min"], "bull": ss["bull"], "bear": ss["bear"],
                    "bull_ratio": ss["bull_ratio"], "baseline": prior, "samples": n_prior, "bucket": bucket,
                    "ratio": round(ratio, 2) if ratio is not None else None,
                }
                if ratio is None or ratio < ratio_min or ss["velocity"] < min_velocity:
                    continue
                level = max(1, min(9, int(ratio)))
                tagged = ss["bull"] + ss["bear"]
                pol: Optional[float] = None
                if tagged >= 10 and ss["bull_ratio"] is not None:
                    if ss["bull_ratio"] >= 0.7:
                        pol = 0.3
                    elif ss["bull_ratio"] <= 0.3:
                        pol = -0.3
                name = ctx.cfg.asset_name(a["id"])
                tag_txt = (
                    "낙관 태그 %d건·비관 태그 %d건(낙관 비율 %d%%)" % (ss["bull"], ss["bear"], round(100 * ss["bull_ratio"]))
                    if tagged else "낙관·비관 태그 없음"
                )
                out.append(Signal(
                    sub="stocktwits", asset=a["id"], gate="velocity", level=level,
                    uid="stocktwits:velocity:%s:%s:L%d" % (a["id"], today, level),
                    title="%s Stocktwits 게시 속도 급증: 평소 같은 시간대의 %.1f배 (분당 %.1f건)" % (name, ratio, ss["velocity"]),
                    summary=(
                        "최근 게시 속도 분당 %.2f건, 같은 시간대 평소 분당 %.2f건(자체 기록 %d회 기준). 최근 %d건 중 %s. "
                        "건수와 태그 개수만 집계하고 글 내용은 보지 않는다 — 단기 관심 신호이며 방향 근거로는 약하다."
                        % (ss["velocity"], prior, n_prior, ss["n"], tag_txt)
                    ),
                    url="https://stocktwits.com/symbol/%s" % urllib.parse.quote(sym, safe=""),
                    tier=TIER_SOCIAL, publisher=SUB_LABEL["stocktwits"], mag=scale_mag(ratio, 3.0, 12.0),
                    short="Stocktwits 게시 속도 %.1f배" % ratio, polarity=pol,
                    extra={"velocity_per_min": ss["velocity"], "baseline_per_min": prior, "ratio": round(ratio, 2),
                           "bull": ss["bull"], "bear": ss["bear"], "bull_ratio": ss["bull_ratio"]},
                ))
            if skipped_budget:
                stats["skipped_for_budget"] = skipped_budget
            store.kv_set("trends:st:polled", polled)
            store.kv_set("trends:st:base", base)
        finally:
            store.kv_set("trends:st:calls", calls)
        stats["calls_last_hour"] = len(calls)
        if errors and not out and not stats["streams"] and not stats["trending"]:
            raise errors[0]      # 전부 실패했을 때만 출처 실패로 센다
        if errors:
            stats["errors"] = len(errors)
        return out

    # ------------------------------------------------------------------ 3. Yahoo trending
    def _yahoo(self, ctx: RunContext) -> List[Signal]:
        assets = self._us_assets(ctx)
        stats: Dict[str, Any] = {}
        self.stats["yahoo"] = stats
        if not assets:
            return []
        j = net.get_json(YAHOO_TRENDING_URL, timeout=20, retries=1)
        res = ((j.get("finance") or {}).get("result") or [{}])[0] or {}
        syms = [str(q.get("symbol") or "").upper() for q in (res.get("quotes") or [])]
        pos = {s: i + 1 for i, s in enumerate(syms) if s}
        present: Dict[str, int] = {}
        for a in assets:
            ranks = [pos[t] for t in self._tickers(a) if t in pos]
            if ranks:
                present[a["id"]] = min(ranks)
        stats.update({"n": len(syms), "watched_present": sorted(present)})
        today = ctx.now.strftime("%Y-%m-%d")
        out: List[Signal] = []
        for aid in self._entered(ctx, "trends:yahoo:trending", sorted(present)):
            name = ctx.cfg.asset_name(aid)
            out.append(Signal(
                sub="yahoo", asset=aid, gate="trending", level=1, uid="yahoo:trending:%s:%s" % (aid, today),
                title="%s 야후 파이낸스 트렌딩 진입 (%d개 중 %d위)" % (name, len(syms), present[aid]),
                summary=(
                    "지난 24시간 동안 야후 파이낸스 미국 트렌딩 목록에 없다가 새로 들어왔다(목록은 약 1시간마다 갱신). "
                    "조회·검색이 몰린다는 신호일 뿐 방향은 알 수 없다."
                ),
                url="https://finance.yahoo.com/markets/stocks/trending/", tier=TIER_SOCIAL, publisher=SUB_LABEL["yahoo"],
                mag=0.3, short="야후 트렌딩 진입", extra={"rank": present[aid], "list_size": len(syms)},
            ))
        return out

    # ------------------------------------------------------------------ 4. Hacker News (Algolia)
    @staticmethod
    def _hn_query(kw: str, since: int, until: Optional[int] = None, min_points: Optional[int] = None, hits: int = 0) -> Dict[str, Any]:
        nf = ["created_at_i>%d" % since]
        if until is not None:
            nf.append("created_at_i<%d" % until)
        if min_points is not None:
            nf.append("points>=%d" % min_points)
        params = {
            "query": kw, "tags": "story", "numericFilters": ",".join(nf), "hitsPerPage": hits,
            # 제목에 온전한 단어로 든 것만('amd' → 'amd64', 'meta' → 'metadata' 를 막는다. 실측: amd 280건 → 1건)
            "restrictSearchableAttributes": "title", "typoTolerance": "false", "queryType": "prefixNone",
        }
        return net.get_json(HN_URL + "?" + urllib.parse.urlencode(params), timeout=20, retries=1)

    def _hackernews(self, ctx: RunContext) -> List[Signal]:
        stats: Dict[str, Any] = {}
        self.stats["hackernews"] = stats
        store, now = ctx.store, ctx.now
        today = now.strftime("%Y-%m-%d")
        now_ts = int(now.timestamp())
        overrides = ctx.cfg.get("collectors.trends.hn_keywords", None) or {}
        base: Dict[str, Any] = dict(store.kv_get("trends:hn:base", {}) or {})
        ratio_min = self._f(ctx, "hn_ratio_min", 3.0)
        min_count = int(self._f(ctx, "hn_min_count", 5))
        hot_points = int(self._f(ctx, "hn_hot_points", 150))
        hot_hours = self._f(ctx, "hn_hot_hours", 12)
        out: List[Signal] = []
        failures = 0
        tried = 0
        for a in ctx.cfg.watched_assets():
            kw = hn_keyword(a, overrides)
            if not kw:
                continue
            aid = a["id"]
            tried += 1
            try:
                # 직전 14일(오늘 24시간 제외) 하루 평균 — 종목당 하루 한 번만 다시 센다
                b = base.get(aid) or {}
                if b.get("date") != today or b.get("kw") != kw:
                    n14 = _int(self._hn_query(kw, now_ts - 15 * 86400, until=now_ts - 86400).get("nbHits"))
                    b = {"date": today, "kw": kw, "mean": round(n14 / 14.0, 3), "n14": n14}
                    base[aid] = b
                mean = float(b.get("mean") or 0.0)
                count = _int(self._hn_query(kw, now_ts - 86400).get("nbHits"))
                hot = self._hn_query(kw, now_ts - int(hot_hours * 3600), min_points=hot_points, hits=5).get("hits") or []
            except Exception:
                failures += 1
                continue
            name = ctx.cfg.asset_name(aid)
            ratio = count / max(mean, 1.0)
            stats[aid] = {"kw": kw, "count_24h": count, "mean_14d": mean, "ratio": round(ratio, 2), "hot": 0}
            search_url = "https://hn.algolia.com/?" + urllib.parse.urlencode({"query": kw, "dateRange": "last24h", "type": "story", "sort": "byDate"})
            if count >= min_count and count >= ratio_min * mean:
                level = max(1, min(9, int(ratio)))
                out.append(Signal(
                    sub="hackernews", asset=aid, gate="count", level=level,
                    uid="hackernews:count:%s:%s:L%d" % (aid, today, level),
                    title=(
                        "%s 해커뉴스 글 급증: 24시간 %d건 (14일 평균 하루 %.1f건의 %.1f배)" % (name, count, mean, ratio)
                        if mean >= 1.0 else "%s 해커뉴스 글 급증: 24시간 %d건 (14일 평균 하루 %.1f건)" % (name, count, mean)
                    ),
                    summary=(
                        "제목에 '%s' 가 든 해커뉴스 글이 최근 24시간 %d건, 직전 14일 평균은 하루 %.1f건. "
                        "개발자·기술 커뮤니티의 관심 신호이며 건수가 작아 잡음이 크고, 주가 방향을 뜻하지 않는다." % (kw, count, mean)
                    ),
                    url=search_url, tier=TIER_OTHER, publisher=SUB_LABEL["hackernews"], mag=scale_mag(ratio, 3.0, 12.0),
                    short="해커뉴스 글 %d건(평소 하루 %.1f건)" % (count, mean),
                    extra={"keyword": kw, "count_24h": count, "mean_14d": mean, "ratio": round(ratio, 2)},
                ))
            hot_ok = []
            hot_since = now_ts - int(hot_hours * 3600)
            for h in hot:
                title = clean_text(h.get("title"))
                # 서버 필터(시간·점수)를 그대로 믿지 않고 한 번 더 확인한다(필터가 무시돼도 옛 글이 알림으로 나가지 않게).
                if h.get("created_at_i") is not None and _int(h.get("created_at_i")) < hot_since:
                    continue
                if _int(h.get("points")) >= hot_points and h.get("objectID") and keyword_in_title(kw, title):
                    hot_ok.append(h)
            hot_ok.sort(key=lambda h: -_int(h.get("points")))
            stats[aid]["hot"] = len(hot_ok)
            for h in hot_ok[:2]:
                oid = str(h.get("objectID"))
                pts, ncom = _int(h.get("points")), _int(h.get("num_comments"))
                title = clean_text(h.get("title"))[:140]
                link = "https://news.ycombinator.com/item?id=%s" % urllib.parse.quote(oid, safe="")
                age_h = max(0.0, (now_ts - _int(h.get("created_at_i"))) / 3600.0) if h.get("created_at_i") else None
                out.append(Signal(
                    sub="hackernews", asset=aid, gate="hot:" + oid, level=1, daily=False,
                    uid="hackernews:hot:%s:%s" % (aid, oid),
                    title="%s 해커뉴스 화제 글: %d점·댓글 %d개" % (name, pts, ncom),
                    summary=(
                        "해커뉴스에서 %d점을 받은 글%s. 기술 커뮤니티의 관심 신호이며 주가 방향이나 내용의 사실 여부를 뜻하지 않는다. "
                        "글 제목: 「%s」 %s" % (pts, "(게시 %.0f시간 전)" % age_h if age_h is not None else "", title, link)
                    ),
                    url=link, tier=TIER_OTHER, publisher=SUB_LABEL["hackernews"],
                    mag=scale_mag(float(pts), float(hot_points), float(hot_points) * 8.0, 0.25, 0.6),
                    short="해커뉴스 화제 글 %d점" % pts,
                    # 요약에 남의 글 제목이 들어가므로 방향을 0 으로 못박는다. 비워 두면 점수기의 어휘 사전이
                    # 그 제목의 'plunge'·'record' 같은 단어로 방향을 지어낸다(관심도는 방향이 아니다).
                    polarity=0.0,
                    extra={"keyword": kw, "points": pts, "num_comments": ncom, "story_title": title, "story_id": oid},
                ))
        store.kv_set("trends:hn:base", base)
        if tried and failures >= tried:
            raise net.FetchError(HN_URL, None, "해커뉴스 질의 %d개 모두 실패" % failures)
        if failures:
            stats["_failures"] = failures
        return out

    # ------------------------------------------------------------------ 5. 보도량 속도(우리 DB)
    def _coverage(self, ctx: RunContext) -> List[Signal]:
        """최근 60분에 발행된(우리 DB에 저장된) 종목 관련 기사 수 vs 지난 비슷한 날·같은 시간대 중앙값.

        - 발행 시각(published_at) 기준으로 센다. 저장 시각으로 세면 맥이 자다 깨어 밀린 기사를 한꺼번에
          받을 때 가짜 급증이 생긴다.
        - 비교 창: 같은 부류의 날(평일↔평일, 주말↔주말; 미국 종목은 뉴욕, 국내 종목은 서울 기준)
          최근 coverage_days(3)일의 같은 시각 ±1시간 → 최대 9개. 그 시간대에 실제로 수집이 돌았던
          창(runs 기록)만 쓴다. 쓸 수 있는 창이 coverage_min_windows(3)개 미만이면 판단하지 않는다.
        - 같은 매체가 같은 제목으로 여러 경로(RSS·구글·야후)에 잡힌 것은 한 건으로 센다.
        """
        stats: Dict[str, Any] = {}
        self.stats["coverage"] = stats
        db, now = ctx.store.db, ctx.now
        window = timedelta(minutes=self._f(ctx, "coverage_window_min", 60))
        n_days = int(self._f(ctx, "coverage_days", 3))
        min_windows = int(self._f(ctx, "coverage_min_windows", 3))
        ratio_min = self._f(ctx, "coverage_ratio_min", 3.0)
        min_items = int(self._f(ctx, "coverage_min_items", 8))
        min_weight = self._f(ctx, "coverage_min_entity_weight", 0.5)
        grace = timedelta(hours=self._f(ctx, "coverage_run_grace_hours", 3))
        lookback = timedelta(days=7, hours=2) + window
        today = now.strftime("%Y-%m-%d")

        runs = sorted(
            t for t in (_dt(r["started_at"]) for r in db.execute(
                "SELECT started_at FROM runs WHERE started_at>=?", (to_iso(now - lookback),)
            ).fetchall()) if t is not None
        )

        def collected(ws: datetime, we: datetime) -> bool:
            return any(ws <= t <= we + grace for t in runs)

        rows = db.execute(
            "SELECT i.title AS title, i.publisher AS publisher, i.source AS source, i.published_at AS published_at, "
            "i.story_id AS story_id, s.entities AS entities, s.title AS story_title, s.url AS story_url "
            "FROM items i JOIN stories s ON s.id = i.story_id "
            "WHERE i.kind='news' AND i.published_at>=? AND i.published_at<=?",
            (to_iso(now - lookback), to_iso(now + timedelta(minutes=10))),
        ).fetchall()
        ent_cache: Dict[int, Dict[str, float]] = {}
        per_asset: Dict[str, List[Tuple[datetime, str, str, int, str, str]]] = {}
        watched = set(ctx.cfg.watched_ids())
        for r in rows:
            sid = r["story_id"]
            ents = ent_cache.get(sid)
            if ents is None:
                try:
                    ents = (json.loads(r["entities"] or "{}").get("assets") or {})
                except ValueError:
                    ents = {}
                ent_cache[sid] = ents
            t = _dt(r["published_at"])
            if t is None:
                continue
            pub = (r["publisher"] or r["source"] or "").strip().lower()
            key = pub + "|" + clean_text(r["title"]).lower()
            for aid, w in ents.items():
                try:
                    ok = aid in watched and float(w) >= min_weight
                except (TypeError, ValueError):
                    ok = False
                if ok:
                    per_asset.setdefault(aid, []).append((t, key, pub, sid, r["story_title"] or "", r["story_url"] or ""))

        out: List[Signal] = []
        for a in ctx.cfg.watched_assets():
            aid = a["id"]
            recs = per_asset.get(aid) or []
            tz = KST if a.get("market") == "KR" else ET
            cur = [x for x in recs if now - window < x[0] <= now + timedelta(minutes=10)]
            count = len(set(x[1] for x in cur))
            # 비교 창
            is_weekday = now.astimezone(tz).weekday() < 5
            base_counts: List[int] = []
            days_used = 0
            for d in range(1, 8):
                if days_used >= n_days:
                    break
                day_end = now - timedelta(days=d)
                if (day_end.astimezone(tz).weekday() < 5) != is_weekday:
                    continue
                days_used += 1
                for off in (-1, 0, 1):
                    we = day_end + timedelta(hours=off)
                    ws = we - window
                    if not collected(ws, we):
                        continue
                    base_counts.append(len(set(x[1] for x in recs if ws < x[0] <= we)))
            med = median([float(c) for c in base_counts])
            ratio = count / max(med, 1.0)
            if count or base_counts:
                stats[aid] = {"count_60m": count, "baseline_median": med, "windows": len(base_counts), "ratio": round(ratio, 2)}
            if len(base_counts) < min_windows or count < min_items or ratio < ratio_min:
                continue
            pubs = set(x[2] for x in cur if x[2])
            by_story: Dict[int, List[Tuple[datetime, str, str, int, str, str]]] = {}
            for x in cur:
                by_story.setdefault(x[3], []).append(x)
            top = sorted(by_story.values(), key=lambda xs: -len(set(x[1] for x in xs)))
            top_titles = [{"title": xs[0][4][:160], "url": xs[0][5], "items": len(set(x[1] for x in xs))} for xs in top[:3]]
            level = max(1, min(9, int(ratio)))
            name = ctx.cfg.asset_name(aid)
            base_txt = "%.1f건" % med if med != int(med) else "%d건" % int(med)
            out.append(Signal(
                sub="coverage", asset=aid, gate="velocity", level=level,
                uid="coverage:%s:%s:L%d" % (aid, today, level),
                title="%s 보도량 급증: 최근 1시간 %d건, 평소 같은 시간대의 %.1f배 (매체 %d곳)" % (name, count, ratio, len(pubs)),
                summary=(
                    "최근 %d분 동안 발행돼 수집된 %s 관련 기사 %d건(매체 %d곳, 스토리 %d개). 비교 기준은 지난 %d일 같은 시간대 %d개 구간의 중앙값 %s. "
                    "여러 매체가 한꺼번에 쓰기 시작했다는 신호이며, 무슨 내용인지와 방향은 해당 기사 알림에서 확인해야 한다."
                    % (int(window.total_seconds() // 60), name, count, len(pubs), len(by_story), days_used, len(base_counts), base_txt)
                ),
                url=(top_titles[0]["url"] if top_titles and top_titles[0]["url"] else ""),
                tier=TIER_OFFICIAL, publisher=SUB_LABEL["coverage"], mag=scale_mag(ratio, 3.0, 12.0),
                short="보도량 %.1f배(1시간 %d건)" % (ratio, count),
                # 대표 기사 제목은 요약문에 넣지 않는다: 요약문은 종목·방향 판정에 쓰이므로 남의 제목이 섞이면 오염된다.
                extra={"count_60m": count, "baseline_median": med, "ratio": round(ratio, 2), "publishers": len(pubs),
                       "stories": len(by_story), "coverage": len(pubs), "top_titles": top_titles},
            ))
        return out

    # ------------------------------------------------------------------ (선택) 네이버 — 기본 OFF
    def _naver(self, ctx: RunContext) -> List[Signal]:
        """네이버 종목토론 글 속도 + 인기검색 10위권 진입.

        m.stock.naver.com 의 robots.txt 는 'User-agent: * / Disallow: /' 다. 그래서 이 경로는
        collectors.trends.naver 를 사용자가 직접 true 로 바꿨을 때만 실행된다(기본 false).
        글 제목·본문·닉네임은 읽지 않고 작성 시각만 쓴다.
        """
        assets = self._kr_assets(ctx)
        stats: Dict[str, Any] = {"discussion": {}, "searchtop": {}}
        self.stats["naver"] = stats
        if not assets:
            return []
        store, now = ctx.store, ctx.now
        today = now.strftime("%Y-%m-%d")
        out: List[Signal] = []
        errors: List[Exception] = []
        attempts = 0

        # (a) 인기검색 순위 진입
        top_n = int(self._f(ctx, "naver_top_n", 10))
        attempts += 1
        try:
            j = net.get_json(NAVER_SEARCHTOP_URL, timeout=20, retries=1)
            stocks = j.get("stocks") or []
            rank = {str(s.get("itemCode") or ""): i + 1 for i, s in enumerate(stocks)}
            present = {a["id"]: rank[a["id"]] for a in assets if rank.get(a["id"], 999) <= top_n}
            stats["searchtop"] = {a["id"]: rank.get(a["id"]) for a in assets}
            for aid in self._entered(ctx, "trends:naver:top", sorted(present)):
                name = ctx.cfg.asset_name(aid)
                out.append(Signal(
                    sub="naver", asset=aid, gate="searchtop", level=1, uid="naver:searchtop:%s:%s" % (aid, today),
                    title="%s 네이버 인기검색 %d위권 진입 (현재 %d위)" % (name, top_n, present[aid]),
                    summary="지난 24시간 동안 네이버 증권 인기검색 %d위 밖에 있다가 들어왔다. 국내 개인 투자자의 검색이 몰린다는 신호일 뿐 방향은 알 수 없다." % top_n,
                    url="https://stock.naver.com/domestic/stock/%s" % urllib.parse.quote(aid, safe=""),
                    tier=TIER_SOCIAL, publisher="네이버 인기검색", mag=0.3, short="네이버 인기검색 %d위" % present[aid],
                    extra={"rank": present[aid]},
                ))
        except Exception as e:
            errors.append(e)

        # (b) 종목토론 글 속도(시간당) — 같은 시간대(서울) 자기 평소 대비
        polled: Dict[str, str] = dict(store.kv_get("trends:naver:polled", {}) or {})
        base: Dict[str, Dict[str, Any]] = dict(store.kv_get("trends:naver:base", {}) or {})
        min_gap = timedelta(minutes=self._f(ctx, "naver_min_gap_min", 25))
        min_samples = int(self._f(ctx, "naver_min_samples", 6))
        ratio_min = self._f(ctx, "naver_ratio_min", 3.0)
        min_rate = self._f(ctx, "naver_min_posts_per_hour", 30)
        bucket = hour_bucket(now, KST)
        for a in assets:
            aid = a["id"]
            last = _dt(polled.get(aid))
            if last is not None and timedelta(0) <= (now - last) < min_gap:
                continue
            attempts += 1
            try:
                j = net.get_json(NAVER_DISCUSSION_URL % urllib.parse.quote(aid, safe=""), timeout=20, retries=1)
            except Exception as e:
                errors.append(e)
                continue
            polled[aid] = to_iso(now)
            times = [t for t in (parse_date(p.get("writtenAt"), "Asia/Seoul") for p in ((j.get("result") or {}).get("posts") or [])) if t]
            if len(times) < 2:
                continue
            hours = max((max(times) - min(times)).total_seconds() / 3600.0, 1.0 / 60.0)
            rate = (len(times) - 1) / hours
            prior, n_prior = baseline_update(base.setdefault(aid, {}), bucket, rate, min_samples)
            ratio = (rate / prior) if prior and prior > 0 else None
            stats["discussion"][aid] = {"posts_per_hour": round(rate, 1), "n": len(times), "baseline": prior, "samples": n_prior,
                                        "ratio": round(ratio, 2) if ratio is not None else None}
            if ratio is None or ratio < ratio_min or rate < min_rate:
                continue
            level = max(1, min(9, int(ratio)))
            name = ctx.cfg.asset_name(aid)
            out.append(Signal(
                sub="naver", asset=aid, gate="discussion", level=level, uid="naver:discussion:%s:%s:L%d" % (aid, today, level),
                title="%s 네이버 종목토론 글 급증: 평소 같은 시간대의 %.1f배 (시간당 %d건)" % (name, ratio, round(rate)),
                summary=(
                    "최근 %d건이 %.0f분 사이에 올라왔다(시간당 %d건, 같은 시간대 평소 시간당 %d건). "
                    "글 내용은 보지 않고 건수만 센다 — 국내 개인 투자자 관심 신호이며 방향 근거는 아니다."
                    % (len(times), hours * 60.0, round(rate), round(prior))
                ),
                url="https://stock.naver.com/domestic/stock/%s/discussion" % urllib.parse.quote(aid, safe=""),
                tier=TIER_SOCIAL, publisher="네이버 종목토론", mag=scale_mag(ratio, 3.0, 12.0),
                short="네이버 종목토론 %.1f배" % ratio,
                extra={"posts_per_hour": round(rate, 1), "baseline_per_hour": prior, "ratio": round(ratio, 2)},
            ))
        store.kv_set("trends:naver:polled", polled)
        store.kv_set("trends:naver:base", base)
        if errors and len(errors) >= attempts:
            raise errors[0]
        if errors:
            stats["errors"] = len(errors)
        return out
