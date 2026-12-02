"""매크로 팩터 베타: 각 종목 일간 수익률을 (시장, 팩터) 에 회귀한다. 순수 파이썬 OLS.

- 수익률 단위는 %, 금리 팩터 단위는 bp.
- 한국 종목 대 미국 팩터는 '직전 미국 거래일' 값과 맞춘다(한국장이 먼저 닫히므로).
- 유의하지 않은 베타(|t|<2)는 영향 계산에 쓰지 않는다.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..store import Store


def pct_returns(series: Sequence[Tuple[str, float]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for i in range(1, len(series)):
        d, c = series[i]
        p = series[i - 1][1]
        if p and p > 0 and c > 0:
            out[d] = (c / p - 1.0) * 100.0
    return out


def level_changes(series: Sequence[Tuple[str, float]], scale: float = 1.0) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for i in range(1, len(series)):
        d, c = series[i]
        out[d] = (c - series[i - 1][1]) * scale
    return out


def factor_moves(cfg: Config, store: Store, factor_id: str, limit: int = 400) -> Dict[str, float]:
    f = cfg.factors[factor_id]
    ser = [(d, c) for d, c, _ in store.price_series(f["symbol"], limit)]
    if f.get("unit") == "bp":
        return level_changes(ser, float(f.get("bp_scale", 100.0)))  # 수익률 지수(%) → bp
    return pct_returns(ser)


def stdev(xs: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def ols(y: Sequence[float], xs: Sequence[Sequence[float]]) -> Optional[Tuple[List[float], List[float], float]]:
    """y = a + Σ b_k x_k. (계수[절편 포함], t값, R²). 표본이 모자라거나 특이행렬이면 None."""
    n = len(y)
    k = len(xs) + 1
    if n < k + 8:
        return None
    X = [[1.0] + [xs[j][i] for j in range(len(xs))] for i in range(n)]
    # 정규방정식 (X'X) b = X'y
    A = [[sum(X[i][r] * X[i][c] for i in range(n)) for c in range(k)] for r in range(k)]
    b = [sum(X[i][r] * y[i] for i in range(n)) for r in range(k)]
    inv = _invert(A)
    if inv is None:
        return None
    coef = [sum(inv[r][c] * b[c] for c in range(k)) for r in range(k)]
    resid = [y[i] - sum(coef[c] * X[i][c] for c in range(k)) for i in range(n)]
    sse = sum(e * e for e in resid)
    ym = sum(y) / n
    sst = sum((v - ym) ** 2 for v in y)
    r2 = 1.0 - sse / sst if sst > 0 else 0.0
    dof = n - k
    s2 = sse / dof if dof > 0 else 0.0
    tstats = []
    for c in range(k):
        se = math.sqrt(max(s2 * inv[c][c], 0.0))
        tstats.append(coef[c] / se if se > 0 else 0.0)
    return coef, tstats, r2


def _invert(A: List[List[float]]) -> Optional[List[List[float]]]:
    n = len(A)
    M = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        p = M[col][col]
        M[col] = [v / p for v in M[col]]
        for r in range(n):
            if r != col and M[r][col] != 0.0:
                f = M[r][col]
                M[r] = [v - f * w for v, w in zip(M[r], M[col])]
    return [row[n:] for row in M]


def _align(asset_ret: Dict[str, float], factor: Dict[str, float], lag_prev: bool) -> Dict[str, float]:
    """자산 날짜 기준으로 팩터 값을 맞춘다. lag_prev=True 면 그 날짜보다 앞선 가장 최근 팩터 값을 쓴다."""
    if not lag_prev:
        return {d: factor[d] for d in asset_ret if d in factor}
    fdates = sorted(factor)
    out: Dict[str, float] = {}
    j = -1
    for d in sorted(asset_ret):
        while j + 1 < len(fdates) and fdates[j + 1] < d:
            j += 1
        if j >= 0:
            out[d] = factor[fdates[j]]
    return out


def asset_sigma(store: Store, symbol: str, window: int = 60) -> float:
    """최근 window 거래일 일간 수익률 표준편차(%). 데이터가 없으면 0."""
    ser = [(d, c) for d, c, _ in store.price_series(symbol, window + 5)]
    rets = list(pct_returns(ser).values())[-window:]
    return stdev(rets)


def estimate_betas(cfg: Config, store: Store, window: Optional[int] = None) -> Dict[str, int]:
    """관심 종목 × 팩터 베타를 추정해 저장한다. 반환: 종목별 저장된 팩터 수."""
    window = int(window or cfg.get("betas.window_days", 120))
    saved: Dict[str, int] = {}
    fmoves = {fid: factor_moves(cfg, store, fid) for fid in cfg.factors}
    for a in cfg.assets.values():
        sym = a.get("symbol")
        if not sym:
            continue
        ser = [(d, c) for d, c, _ in store.price_series(sym, window + 40)]
        ret = pct_returns(ser)
        if len(ret) < 40:
            continue
        market_factor = a.get("market_factor") or ("kospi" if a.get("market") == "KR" else "spx")
        rows = []
        mkt_region = cfg.factors.get(market_factor, {}).get("region", "US")
        mkt = _align(ret, fmoves.get(market_factor, {}), lag_prev=(a.get("market") == "KR" and mkt_region == "US"))
        for fid, f in cfg.factors.items():
            fm = fmoves.get(fid) or {}
            lag = a.get("market") == "KR" and f.get("region", "US") == "US"
            fa = _align(ret, fm, lag_prev=lag)
            # (1) 단변량 베타: 팩터가 움직일 때 종목의 '총' 반응 — 충격 알림의 예상 변동 계산에 쓴다.
            dates = sorted(d for d in ret if d in fa)[-window:]
            res = ols([ret[d] for d in dates], [[fa[d] for d in dates]])
            if res:
                coef, t, r2 = res
                rows.append((fid, coef[1], t[1], r2, len(dates)))
            if fid == market_factor or f.get("role") == "market":
                continue
            # (2) 시장 통제 베타: 시장 전체 움직임을 빼고도 남는 고유 민감도 — 리포트 참고용.
            dates = sorted(d for d in ret if d in fa and d in mkt)[-window:]
            res = ols([ret[d] for d in dates], [[mkt[d] for d in dates], [fa[d] for d in dates]])
            if res:
                coef, t, r2 = res
                rows.append((fid + "|mkt", coef[2], t[2], r2, len(dates)))
        if rows:
            store.save_betas(a["id"], rows)
            saved[a["id"]] = len(rows)
    store.commit()
    return saved
