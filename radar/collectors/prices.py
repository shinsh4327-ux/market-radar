"""시세 수집과 가격·거래량·교차자산 이상 징후 탐지 (야후 파이낸스 무키 엔드포인트).

- DailyPricesCollector: 일봉 1년치 → prices 테이블, 그 뒤 팩터 베타 재추정. 하루 몇 번이면 충분.
- QuotesCollector: spark 배치(≤20심볼)로 현재가·등락률·거래량 → kv 'quotes'. 그리고
    · 팩터 충격(금리·환율·지수·VIX·유가가 평소 변동의 2σ 이상)
    · 종목 급등락(자기 변동성 대비, 섹터 벤치마크 대비 초과분)
    · 거래량 급증, 52주 신고가/신저가
  를 KIND_MARKET 항목으로 내놓는다. 같은 날 같은 단계(2σ,3σ,…)는 한 번만.
"""
from __future__ import annotations

import math
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .. import net
from ..analyze.betas import estimate_betas, factor_moves, pct_returns, stdev
from ..models import KIND_MARKET, TIER_OFFICIAL, UTC, Item, to_iso
from ..timeutil import ET, KST
from .base import Collector, RunContext

CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
SPARK = "https://query1.finance.yahoo.com/v7/finance/spark"


def all_symbols(cfg: Any, watched_only: bool = False) -> List[str]:
    syms: List[str] = []
    for a in cfg.assets.values():
        if a.get("symbol") and (a.get("watch", True) or not watched_only):
            syms.append(a["symbol"])
            if a.get("bench"):
                syms.append(a["bench"])
    for f in cfg.factors.values():
        if f.get("symbol"):
            syms.append(f["symbol"])
    for s in cfg.sectors.values():
        if s.get("bench"):
            syms.append(s["bench"])
    for b in (cfg.settings.get("benchmarks") or []):
        syms.append(b)
    seen, out = set(), []
    for s in syms:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def fetch_daily(symbol: str, rng: str = "1y") -> List[Tuple[str, float, Optional[float]]]:
    """일봉 (YYYY-MM-DD(거래소 현지 날짜), 종가, 거래량). 종가가 비어 있는 봉은 버린다."""
    url = CHART + urllib.parse.quote(symbol, safe="") + "?interval=1d&range=" + rng
    j = net.get_json(url, timeout=20, retries=2)
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return []
    r = res[0]
    off = int((r.get("meta") or {}).get("gmtoffset") or 0)
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    closes = q.get("close") or []
    vols = q.get("volume") or []
    out: List[Tuple[str, float, Optional[float]]] = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        if c is None or c <= 0:
            continue
        d = datetime.fromtimestamp(t + off, UTC).strftime("%Y-%m-%d")
        v = vols[i] if i < len(vols) else None
        if out and out[-1][0] == d:
            out[-1] = (d, float(c), float(v) if v is not None else None)
        else:
            out.append((d, float(c), float(v) if v is not None else None))
    return out


class DailyPricesCollector(Collector):
    name = "daily_prices"
    interval_min = 360

    def collect(self, ctx: RunContext) -> List[Item]:
        failures = 0
        syms = all_symbols(ctx.cfg)
        for sym in syms:
            try:
                rows = fetch_daily(sym)
            except Exception:
                failures += 1
                continue
            if rows:
                ctx.store.upsert_prices(sym, rows)
        ctx.store.commit()
        if failures >= max(3, len(syms) // 3):
            ctx.warn("일봉 수집 실패 %d/%d" % (failures, len(syms)))
        saved = estimate_betas(ctx.cfg, ctx.store)
        ctx.store.kv_set("betas_asof", {"at": to_iso(ctx.now), "assets": len(saved)})
        return []


def fetch_spark(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(symbols), 20):
        chunk = symbols[i:i + 20]
        url = SPARK + "?" + urllib.parse.urlencode({"symbols": ",".join(chunk), "range": "1d", "interval": "5m"})
        j = net.get_json(url, timeout=20, retries=1)
        for r in ((j.get("spark") or {}).get("result") or []):
            try:      # 원소 하나가 깨져도 나머지 시세는 살린다
                resp = (r.get("response") or [{}])[0] or {}
                m = resp.get("meta") or {}
                price = m.get("regularMarketPrice")
                t = int(m.get("regularMarketTime") or 0)
                if price is None or not t:
                    continue      # 시각이 없는 시세는 신선도를 알 수 없으므로 쓰지 않는다
                out[r.get("symbol", "")] = {
                    "price": float(price),
                    "change_pct": float(m["regularMarketChangePercent"]) if m.get("regularMarketChangePercent") is not None else None,
                    "volume": float(m.get("regularMarketVolume") or 0),
                    "time": t,
                    "gmtoffset": int(m.get("gmtoffset") or 0),
                    "hi52": m.get("fiftyTwoWeekHigh"),
                    "lo52": m.get("fiftyTwoWeekLow"),
                    "day_high": m.get("regularMarketDayHigh"),
                    "day_low": m.get("regularMarketDayLow"),
                }
            except (TypeError, ValueError, AttributeError, IndexError):
                continue
    return out


def _session_fraction(market: str, when: datetime) -> float:
    """정규장이 얼마나 지났는가(0..1). 거래량 환산용 근사."""
    if market == "KR":
        l = when.astimezone(KST)
        start, end = l.replace(hour=9, minute=0, second=0, microsecond=0), l.replace(hour=15, minute=30, second=0, microsecond=0)
    else:
        l = when.astimezone(ET)
        start, end = l.replace(hour=9, minute=30, second=0, microsecond=0), l.replace(hour=16, minute=0, second=0, microsecond=0)
    if l <= start:
        return 0.0
    if l >= end:
        return 1.0
    return (l - start).total_seconds() / (end - start).total_seconds()


class QuotesCollector(Collector):
    name = "quotes"
    interval_min = 5

    def collect(self, ctx: RunContext) -> List[Item]:
        cfg, store = ctx.cfg, ctx.store
        syms = all_symbols(cfg, watched_only=True)
        raw = fetch_spark(syms)
        if not raw:
            ctx.warn("시세(spark) 응답이 비어 있음")
            return []
        quotes: Dict[str, Dict[str, Any]] = {}
        for sym, q in raw.items():
            ts = datetime.fromtimestamp(q["time"], UTC) if q["time"] else ctx.now
            quotes[sym] = dict(q, ts=to_iso(ts), session_date=datetime.fromtimestamp(q["time"] + q["gmtoffset"], UTC).strftime("%Y-%m-%d") if q["time"] else "")
        store.kv_set("quotes", quotes)

        fresh = timedelta(minutes=float(cfg.get("collectors.quotes.fresh_minutes", 45)))
        items: List[Item] = []
        items += self._factor_shocks(ctx, quotes, fresh)
        items += self._asset_moves(ctx, quotes, fresh)
        return items

    # ---- 팩터 충격 ----
    def _factor_shocks(self, ctx: RunContext, quotes: Dict[str, Dict[str, Any]], fresh: timedelta) -> List[Item]:
        cfg, store = ctx.cfg, ctx.store
        z_min = float(cfg.get("market.factor_z_min", 2.0))
        moves: Dict[str, float] = {}
        zs: Dict[str, float] = {}
        parts: List[str] = []
        session = ""
        for fid, f in cfg.factors.items():
            q = quotes.get(f.get("symbol", ""))
            if not q or q.get("change_pct") is None:
                continue
            if ctx.now - datetime.strptime(q["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) > fresh:
                continue
            chg = float(q["change_pct"])
            if f.get("unit") == "bp":
                prev = q["price"] / (1.0 + chg / 100.0) if chg > -100 else q["price"]
                move = (q["price"] - prev) * float(f.get("bp_scale", 100.0))
            else:
                move = chg
            hist = list(factor_moves(cfg, store, fid, 80).values())[-60:]
            sd = stdev(hist)
            if sd <= 0 or len(hist) < 30:
                continue
            z = move / sd
            if abs(z) < z_min:
                continue
            moves[fid] = round(move, 3)
            zs[fid] = round(z, 2)
            unit = "bp" if f.get("unit") == "bp" else "%"
            parts.append((abs(z), "%s %+.2f%s(%.1fσ)" % (f.get("name_ko", fid), move, unit, abs(z))))
            session = max(session, q.get("session_date", ""))
        if not moves:
            return []
        parts.sort(reverse=True)
        level = int(max(abs(z) for z in zs.values()))
        title = "교차자산 급변: " + ", ".join(p for _, p in parts[:4])
        uid = "shock:%s:%s:L%d" % (session, "+".join(sorted(moves)), level)
        return [Item(
            source="market", kind=KIND_MARKET, title=title, url="https://finance.yahoo.com/markets/", published_at=ctx.now,
            summary="평소 일간 변동(최근 60거래일 표준편차) 대비 %.1fσ 수준의 움직임. 종목별 예상 변동은 과거 120거래일 민감도(베타) 기준." % max(abs(z) for z in zs.values()),
            lang="ko", tier=TIER_OFFICIAL, publisher="시장 데이터", event_hint="factor_shock",
            extra={"factor_moves": moves, "factor_z": zs, "quant_only": True, "label": "관측된 시장 변동"}, uid=uid,
        )]

    # ---- 종목 급등락·거래량·신고가 ----
    def _asset_moves(self, ctx: RunContext, quotes: Dict[str, Dict[str, Any]], fresh: timedelta) -> List[Item]:
        cfg, store = ctx.cfg, ctx.store
        z_min = float(cfg.get("market.asset_z_min", 2.0))
        rvol_min = float(cfg.get("market.rvol_min", 2.5))
        out: List[Item] = []
        for a in cfg.watched_assets():
            sym = a.get("symbol")
            q = quotes.get(sym or "")
            if not q or q.get("change_pct") is None:
                continue
            ts = datetime.strptime(q["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if ctx.now - ts > fresh:
                continue
            ser = store.price_series(sym, 300)
            session = q.get("session_date", "")
            hist = [(d, c) for d, c, _ in ser if d < session] if session else [(d, c) for d, c, _ in ser]
            rets = list(pct_returns(hist).values())[-60:]
            sd = stdev(rets)
            if sd <= 0 or len(rets) < 30:
                continue
            chg = float(q["change_pct"])
            bq = quotes.get(a.get("bench", "")) or {}
            bchg = float(bq["change_pct"]) if bq.get("change_pct") is not None else 0.0
            abn = chg - bchg
            z = chg / sd
            z_abn = abn / sd
            name = cfg.asset_name(a["id"])
            url = "https://finance.yahoo.com/quote/%s" % urllib.parse.quote(sym, safe="")

            if abs(z) >= z_min:
                level = int(abs(z))
                kind_label = "종목 고유 움직임" if abs(z_abn) >= 0.6 * abs(z) else "섹터·시장 동반 움직임"
                verb = "급등" if chg > 0 else "급락"
                out.append(Item(
                    source="market", kind=KIND_MARKET,
                    title="%s %+.1f%% %s (%.1fσ, 벤치마크 대비 %+.1f%%p)" % (name, chg, verb, abs(z), abn),
                    url=url, published_at=ctx.now,
                    summary="%s. 최근 60거래일 일간 변동성 %.1f%% 기준. 벤치마크(%s) %+.1f%%." % (kind_label, sd, a.get("bench", "-"), bchg),
                    lang="ko", tier=TIER_OFFICIAL, publisher="시장 데이터", assets_hint=[a["id"]], event_hint="price_move",
                    polarity_hint=1.0 if chg > 0 else -1.0, magnitude_hint=min(1.0, 0.25 * abs(z)),
                    extra={"ret": chg, "bench_ret": bchg, "z": round(z, 2), "z_abn": round(z_abn, 2), "label": kind_label},
                    uid="move:%s:%s:L%d:%s" % (a["id"], session, level, "u" if chg > 0 else "d"),
                ))

            # 거래량 급증: 정규장 25% 이상 진행된 뒤에만 환산
            vols = [v for d, _, v in ser if v and d < session][-20:]
            frac = _session_fraction(a.get("market", "US"), ts)
            if len(vols) >= 15 and q.get("volume") and frac >= 0.25:
                adv = sum(vols) / len(vols)
                # 장 초반·마감에 거래가 몰리는 U자형을 감안해 선형 환산보다 보수적으로 본다.
                proj = q["volume"] / max(frac ** 0.8, 0.25)
                rvol = proj / adv if adv > 0 else 0.0
                if rvol >= rvol_min:
                    out.append(Item(
                        source="market", kind=KIND_MARKET,
                        title="%s 거래량 급증: 평소의 %.1f배 (주가 %+.1f%%)" % (name, rvol, chg),
                        url=url, published_at=ctx.now,
                        summary="20일 평균 거래량 대비 환산치. 뉴스가 없는데 거래량이 터지면 정보가 앞서 움직이는 신호일 수 있다.",
                        lang="ko", tier=TIER_OFFICIAL, publisher="시장 데이터", assets_hint=[a["id"]], event_hint="volume_spike",
                        polarity_hint=(1.0 if chg > 0.5 else (-1.0 if chg < -0.5 else 0.0)),
                        magnitude_hint=min(0.8, 0.2 + 0.1 * rvol),
                        extra={"rvol": round(rvol, 2), "ret": chg}, uid="rvol:%s:%s:L%d" % (a["id"], session, int(rvol)),
                    ))

            # 52주 신고가/신저가 (하루 한 번)
            closes = [c for _, c in hist][-251:]
            if len(closes) >= 200:
                hi, lo = max(closes), min(closes)
                if q["price"] > hi * 1.0005 or q["price"] < lo * 0.9995:
                    up = q["price"] > hi
                    out.append(Item(
                        source="market", kind=KIND_MARKET,
                        title="%s 52주 %s 경신 (%s, %+.1f%%)" % (name, "신고가" if up else "신저가", _fmt_price(q["price"]), chg),
                        url=url, published_at=ctx.now, summary="최근 1년 종가 기준 %s 돌파." % ("최고치" if up else "최저치"),
                        lang="ko", tier=TIER_OFFICIAL, publisher="시장 데이터", assets_hint=[a["id"]], event_hint="level_break",
                        polarity_hint=1.0 if up else -1.0, extra={"ret": chg}, uid="lvl:%s:%s:%s" % (a["id"], session, "hi" if up else "lo"),
                    ))
        return out


def _fmt_price(p: float) -> str:
    return ("%.0f" % p) if p >= 1000 else ("%.2f" % p)


def snapshot(cfg: Any, store: Any) -> List[Dict[str, Any]]:
    """다이제스트 상단에 넣을 시세 요약(팩터 + 관심 종목)."""
    quotes = store.kv_get("quotes", {}) or {}
    rows: List[Dict[str, Any]] = []

    def add(name: str, sym: str, is_yield: bool = False) -> None:
        q = quotes.get(sym)
        if not q:
            return
        chg = q.get("change_pct")
        price_s = ("%.3f%%" % q["price"]) if is_yield else _fmt_price(q["price"])
        rows.append({"name": name, "price_s": price_s, "change_pct": chg, "change_s": ("%+.2f%%" % chg) if chg is not None else ""})

    for fid, f in cfg.factors.items():
        add(f.get("name_ko", fid), f.get("symbol", ""), f.get("unit") == "bp")
    for a in cfg.watched_assets():
        add(cfg.asset_name(a["id"]), a.get("symbol", ""))
    return rows
