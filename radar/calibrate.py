"""사후 점검: 알림 이후 실제로 주가가 추정 방향으로 움직였는가.

측정 방법(단순·정직하게):
- 기준가는 알림을 만든 순간의 시세(alerts.ref_price). 거기서 알림 날짜 '다음' 거래일 종가(1일), 5번째 거래일 종가(5일)까지의
  수익률을 잰다. 알림 전에 이미 일어난 움직임은 포함하지 않는다(급등락 알림이 자기 자신을 적중시키는 것을 막는다).
  기준가가 없는 알림(시세가 오래됐던 경우)은 알림 날짜 종가를 기준으로 삼는다.
- 종목 수익률에서 벤치마크(섹터 ETF) 수익률을 뺀 초과수익으로 본다.
- 방향이 '혼재'인 알림은 적중률에서 뺀다. 표본 30건 미만은 '표본 부족'으로 표시한다.
- 결과는 보고만 한다. 점수표(events.json)는 자동으로 바꾸지 않는다 — 조정은 사람이 한다.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from .models import from_iso, now_utc, to_iso
from .timeutil import local_date

HORIZONS = (1, 5)


def _ret(series: List[Tuple[str, float]], alert_date: str, h: int, ref: Optional[float] = None,
         include_alert_day: bool = False) -> Optional[float]:
    """알림 날짜 이후 h번째 거래일 종가까지의 수익률(%). ref 가 없으면 알림 날짜(또는 그 직전) 종가가 기준.

    include_alert_day=True (개장 전 알림): 알림 날짜의 장이 곧 뉴스에 반응한 첫 장이므로, 그날을 1번째 거래일로 세고
    기준은 그 전 마지막 종가로 한다.
    """
    dates = [d for d, _ in series]
    if include_alert_day:
        after = next((i for i, d in enumerate(dates) if d >= alert_date), None)
    else:
        after = next((i for i, d in enumerate(dates) if d > alert_date), None)
    if after is None:
        return None
    j = after + h - 1
    if j >= len(series):
        return None
    base = ref
    if not base or base <= 0:
        if after == 0:
            return None
        base = series[after - 1][1]
    return (series[j][1] / base - 1.0) * 100.0 if base > 0 else None


def _before_open(market: str, when: Any) -> bool:
    """알림 시각이 그 시장의 정규장 개장 전인가(미국 09:30 ET, 한국 09:00 KST)."""
    from .timeutil import ET, KST

    l = when.astimezone(KST if market == "KR" else ET)
    return (l.hour, l.minute) < ((9, 0) if market == "KR" else (9, 30))


def measure(cfg: Any, store: Any) -> int:
    """아직 측정하지 않은 알림의 사후 수익률을 계산해 outcomes 에 저장. 새로 저장한 건수."""
    n = 0
    now = now_utc()
    rows = store.db.execute(
        "SELECT a.* FROM alerts a WHERE a.created_at<? AND a.asset<>''", (to_iso(now - timedelta(days=1)),)
    ).fetchall()
    cache: Dict[str, List[Tuple[str, float]]] = {}

    def series(sym: str) -> List[Tuple[str, float]]:
        if sym not in cache:
            cache[sym] = [(d, c) for d, c, _ in store.price_series(sym, 400)]
        return cache[sym]

    for r in rows:
        a = cfg.assets.get(r["asset"])
        if not a or not a.get("symbol"):
            continue
        created = from_iso(r["created_at"])
        t0 = local_date(a.get("market", "US"), created)
        pre_open = _before_open(a.get("market", "US"), created) and not r["ref_price"]
        for h in HORIZONS:
            done = store.db.execute(
                "SELECT 1 FROM outcomes WHERE alert_id=? AND horizon_days=?", (r["id"], h)
            ).fetchone()
            if done:
                continue
            ret = _ret(series(a["symbol"]), t0, h, r["ref_price"], pre_open)
            if ret is None:
                continue
            bret = _ret(series(a["bench"]), t0, h, r["ref_bench"] if r["ref_price"] else None, pre_open) if a.get("bench") else None
            abn = ret - bret if bret is not None else ret
            store.db.execute(
                "INSERT OR REPLACE INTO outcomes(alert_id,horizon_days,ret,bench_ret,abn_ret,measured_at) VALUES(?,?,?,?,?,?)",
                (r["id"], h, ret, bret, abn, to_iso(now)),
            )
            n += 1
    store.commit()
    return n


def wilson(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, mid - half), min(1.0, mid + half))


def report(cfg: Any, store: Any, horizon: int = 1) -> str:
    rows = store.db.execute(
        "SELECT a.event_type, a.tier, a.direction, a.score, o.abn_ret FROM alerts a JOIN outcomes o ON o.alert_id=a.id "
        "WHERE o.horizon_days=? AND o.abn_ret IS NOT NULL", (horizon,)
    ).fetchall()
    if not rows:
        return "사후 측정된 알림이 아직 없습니다(알림 후 최소 1~5거래일이 지나야 합니다)."
    groups: Dict[str, List[Any]] = {}
    for r in rows:
        groups.setdefault(r["event_type"] or "general", []).append(r)
    lines = ["[사후 점검 · %d거래일 초과수익 기준]" % horizon,
             "%-18s %5s %9s %14s %12s" % ("이벤트 유형", "건수", "적중률", "95% 구간", "평균 |초과|")]
    for et, lst in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        directional = [r for r in lst if abs(r["direction"]) >= 0.25]
        hits = sum(1 for r in directional if (r["abn_ret"] > 0) == (r["direction"] > 0))
        n = len(directional)
        lo, hi = wilson(hits, n)
        mean_abs = sum(abs(r["abn_ret"]) for r in lst) / len(lst)
        label = cfg.event_types.get(et, {}).get("label", et)
        if n == 0:
            hr = "   -   "
            ci = "      -      "
        else:
            hr = "%5.0f%%" % (100.0 * hits / n)
            ci = "%3.0f%%~%3.0f%%" % (lo * 100, hi * 100)
        flag = "" if n >= 30 else "  (표본 부족)"
        lines.append("%-18s %5d %9s %14s %11.2f%%%s" % (label[:18], len(lst), hr, ci, mean_abs, flag))
    lines.append("")
    lines.append("해석: 적중률 구간이 50%를 포함하면 방향 추정에 근거가 없다는 뜻입니다. 평균 |초과|가 큰 유형일수록 '중요한 사건'을 잘 골랐다는 뜻입니다.")
    return "\n".join(lines)
