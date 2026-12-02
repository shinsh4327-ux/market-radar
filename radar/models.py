"""공용 데이터 모델. 모든 시각은 UTC aware datetime."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

UTC = timezone.utc

# 항목 종류
KIND_NEWS = "news"          # 기사·보도자료
KIND_FILING = "filing"      # 공시(8-K, DART 주요사항 등)
KIND_INSIDER = "insider"    # 내부자 거래
KIND_MACRO = "macro"        # 경제지표 발표·정책
KIND_MARKET = "market"      # 가격·거래량·교차자산 이상 징후
KIND_TREND = "trend"        # 관심도 급증(소셜·검색·보도량)

# 출처 신뢰도 등급
TIER_OFFICIAL = 1   # 공시·정부·중앙은행·회사 보도자료
TIER_WIRE = 2       # 통신사·주요 경제지
TIER_MAJOR = 3      # 일반 주요 매체
TIER_OTHER = 4      # 기타 매체·블로그
TIER_SOCIAL = 5     # 소셜·커뮤니티


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


_ws = re.compile(r"\s+")


def clean_text(s: Optional[str]) -> str:
    if not s:
        return ""
    return _ws.sub(" ", s).strip()


@dataclass
class Item:
    """수집기가 내놓는 하나의 원시 항목."""

    source: str                 # 예: "google_news", "sec_form4", "yahoo_rss"
    kind: str                   # KIND_*
    title: str
    url: str
    published_at: datetime
    summary: str = ""
    lang: str = "en"            # "en" | "ko"
    tier: int = TIER_OTHER
    publisher: str = ""         # 매체명(있으면)
    assets_hint: List[str] = field(default_factory=list)  # 수집기가 이미 아는 관련 자산 id
    event_hint: str = ""        # 수집기가 이미 아는 이벤트 유형(예: insider_buy)
    polarity_hint: Optional[float] = None  # -1..1, 수집기가 방향을 아는 경우
    magnitude_hint: Optional[float] = None  # 0..1.5, 수집기가 강도를 계산한 경우(내부자·매크로·시장)
    extra: Dict[str, Any] = field(default_factory=dict)
    uid: str = ""               # 출처 고유 id(없으면 url+title 해시)

    def fingerprint(self) -> str:
        base = self.uid or (canonical_url(self.url) + "|" + clean_text(self.title).lower())
        return hashlib.sha1((self.source + "|" + base).encode("utf-8")).hexdigest()


_TRACKING = re.compile(r"^(utm_[a-z]+|fbclid|gclid|ocid|cmpid|ref|ref_src|guccounter|guce_referrer(_sig)?|\.tsrc|tsrc)$", re.I)


def canonical_url(url: str) -> str:
    """추적 파라미터와 프래그먼트를 제거한 URL."""
    import urllib.parse as up

    if not url or not url.strip():
        return ""
    try:
        p = up.urlsplit(url.strip())
    except ValueError:
        return url.strip()
    q = [(k, v) for k, v in up.parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    netloc = p.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return up.urlunsplit((p.scheme.lower() or "https", netloc, p.path.rstrip("/"), up.urlencode(q), ""))


@dataclass
class Impact:
    """한 스토리가 한 자산(종목·섹터)에 미치는 영향 추정."""

    asset: str
    score: float                # 0..100
    direction: float            # -1..1 (부호=방향, 크기=방향 확신)
    expected_move_pct: float    # 예상 초과수익률 크기(%, 부호 포함), 대략치
    confidence: float           # 0..1
    path: str                   # 영향 경로 설명 (예: "NVDA → 고객사 → 000660")
    components: Dict[str, float] = field(default_factory=dict)

    @property
    def direction_label(self) -> str:
        if self.direction >= 0.25:
            return "긍정"
        if self.direction <= -0.25:
            return "부정"
        return "혼재"
