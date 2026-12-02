"""내부자 거래 강도 점수 — 미국(SEC Form 4)·한국(DART 소유상황보고) 공용의 결정적 규칙.

근거와 한계
- 문헌상 정보가치가 있는 것은 '장내 매수'이며(특히 여러 내부자의 동시 매수, CEO/CFO, 큰 금액),
  매도는 약하고, 사전계획(10b5-1·거래계획 사전공시) 매도는 거의 신호가 아니다.
- '연속거래(routine) 내부자' = 직전 3개 연도 모두 같은 달에 거래한 사람. 그 달의 거래는 정보가치가 낮다.
  '기회주의적(opportunistic) 내부자' = 직전 3개 연도 모두 거래 이력이 있으나 routine 이 아닌 사람.
  (Cohen·Malloy·Pomorski 2012 의 분류. 이력이 3년 미만이면 '미분류'.)
- 사용자의 자체 검증(stock-alerts)에서 내부자 매수 추종은 비용 후 단순보유를 이기지 못했다.
  그래서 이 점수는 '매매 신호'가 아니라 '맥락 정보의 중요도'다.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TOP_TITLES = (
    "ceo", "chief executive", "cfo", "chief financial", "chairman", "chair of the board", "president",
    "대표이사", "회장", "최고경영자", "최고재무책임자", "사장",
)


def is_top_exec(role: str) -> bool:
    r = (role or "").lower()
    if "vice president" in r and "president" in r and "chief" not in r:
        return False       # EVP/SVP 는 최고경영진으로 치지 않는다
    if "부사장" in r:
        return False
    return any(t in r for t in TOP_TITLES)


def classify_insider(history_dates: Iterable[str], tx_date: str) -> str:
    """'routine' | 'opportunistic' | 'unknown'. history_dates: 이 내부자의 과거 거래일(YYYY-MM-DD), 이번 거래 제외."""
    try:
        y, m = int(tx_date[:4]), int(tx_date[5:7])
    except (ValueError, IndexError):
        return "unknown"
    by_year: Dict[int, set] = {}
    for d in history_dates:
        try:
            yy, mm = int(d[:4]), int(d[5:7])
        except (ValueError, IndexError):
            continue
        if d >= tx_date:
            continue
        by_year.setdefault(yy, set()).add(mm)
    prev3 = [y - 1, y - 2, y - 3]
    if not all(py in by_year for py in prev3):
        return "unknown"
    if all(m in by_year[py] for py in prev3):
        return "routine"
    return "opportunistic"


def cluster_count(recent_trades: Iterable[Dict[str, Any]], side: str, filer: str) -> int:
    """최근 30일 안에 같은 방향으로 장내 거래한 서로 다른 내부자 수(이번 거래자 포함). 사전계획 거래는 세지 않는다."""
    names = {filer.strip().lower()}
    for t in recent_trades:
        if t.get("side") != side or t.get("planned"):
            continue
        n = (t.get("filer") or "").strip().lower()
        if n:
            names.add(n)
    return len(names)


def _size_factor(value_usd: float) -> float:
    if value_usd <= 0:
        return 0.7
    return max(0.7, min(1.5, 0.7 + 0.3 * math.log10(max(value_usd, 1.0) / 100000.0)))


def score_trade(
    side: str,
    value_usd: float,
    role: str = "",
    is_officer: bool = False,
    is_director: bool = False,
    is_ten_pct: bool = False,
    planned: bool = False,
    n_cluster: int = 1,
    classification: str = "unknown",
    pct_of_holdings: Optional[float] = None,
) -> Tuple[float, List[str]]:
    """(강도 0..1, 근거 문구 목록). side: 'buy' | 'sell'. pct_of_holdings: 거래 수량 / 거래 전 보유 수량."""
    reasons: List[str] = []
    top = is_top_exec(role)
    if side == "buy":
        base = 0.30
        if n_cluster >= 2:
            add = min(0.30, 0.10 * (n_cluster - 1))
            base += add
            reasons.append("30일 내 내부자 %d명 동시 매수" % n_cluster)
        if top:
            base += 0.10
            reasons.append("최고경영진 매수")
        elif is_officer:
            base += 0.03
        s = _size_factor(value_usd)
        if value_usd >= 1_000_000:
            reasons.append("매수 금액 $%.1fM" % (value_usd / 1e6))
        if classification == "opportunistic":
            s *= 1.15
            reasons.append("기회주의적 내부자(평소 패턴과 다른 시점)")
        elif classification == "routine":
            s *= 0.5
            reasons.append("연속거래 내부자(매년 같은 달 거래 — 정보가치 낮음)")
        if pct_of_holdings is not None and pct_of_holdings >= 0.10:
            s *= 1.15
            reasons.append("보유 지분 %.0f%% 확대" % (pct_of_holdings * 100))
        if planned:
            s *= 0.5
            reasons.append("사전계획 거래")
        if is_ten_pct and not (is_officer or is_director):
            s *= 0.8
            reasons.append("10% 주주(임원 아님)")
    else:
        base = 0.25
        if top:
            base += 0.05
        if planned:
            s = 0.4
            reasons.append("사전계획 매도(10b5-1·거래계획) — 정보가치 낮음")
        else:
            if n_cluster >= 2:
                base += min(0.15, 0.05 * (n_cluster - 1))
                reasons.append("30일 내 내부자 %d명 동시 매도(비계획)" % n_cluster)
            # 매도는 금액만으로 강도를 올리지 않는다(대형주 임원의 수천만 달러 매도는 흔하다).
            # 보유 지분의 큰 부분을 처분했을 때만 금액 가중을 그대로 쓴다.
            s = _size_factor(value_usd)
            if not (pct_of_holdings is not None and pct_of_holdings >= 0.25):
                s = min(s, 1.0)
            if classification == "opportunistic":
                s *= 1.15
                reasons.append("기회주의적 내부자")
            elif classification == "routine":
                s *= 0.5
                reasons.append("연속거래 내부자(정기 매도)")
            if pct_of_holdings is not None and pct_of_holdings >= 0.25:
                s *= 1.3
                reasons.append("보유 지분의 %.0f%% 처분" % (pct_of_holdings * 100))
            if value_usd >= 10_000_000:
                reasons.append("매도 금액 $%.0fM" % (value_usd / 1e6))
    if value_usd < 10_000:
        s *= 0.5
        reasons.append("소액 거래($1만 미만)" if value_usd > 0 else "거래 금액 미상")
    return max(0.03, min(1.0, base * s)), reasons


def labels(classification: str, planned: bool, n_cluster: int, top: bool) -> List[str]:
    """밸리식 꼬리표: 클러스터링 거래 / 기회주의적 / 연속거래 / 최고 경영진 / 사전계획."""
    out: List[str] = []
    if n_cluster >= 2:
        out.append("클러스터링 거래")
    if top:
        out.append("최고 경영진")
    if classification == "opportunistic":
        out.append("기회주의적 내부자")
    elif classification == "routine":
        out.append("연속거래 내부자")
    if planned:
        out.append("사전계획")
    return out
