"""영향도 점수.

텍스트 이벤트(뉴스·공시·내부자):
    강도 = 기본강도(이벤트 유형) × 관련도(노출 경로) × 신규성 × 출처 신뢰도 × 교차 확인(보도 매체 수)
           × 시장 반응 확인 × 시간 감쇠 × 종목 우선순위 × 분류 확신 보정
    점수 = 100 × min(1, 강도)
    방향 = 이벤트 극성 × 경로 부호
    예상 변동(%) = 방향 × 이벤트 유형의 전형적 변동폭 × 관련도 × (종목 변동성 / 기준 변동성)

정량 이벤트(팩터 충격·지표 서프라이즈):
    예상 변동(%) = Σ 베타(종목, 팩터) × 팩터 변동
    점수 = 100 × min(1, |예상 변동| / (k × 종목 일간 변동성)) × 베타 유의도 보정

모든 계수는 config/settings.json 의 scoring 절과 config/events.json 에 있다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set

from ..config import Config
from ..models import Impact, now_utc
from ..store import Store
from . import text as T
from .events import GENERAL
from .exposure import compute_exposures, describe_path

DEFAULT_SCORING: Dict[str, Any] = {
    "tier_credibility": {"1": 1.0, "2": 0.9, "3": 0.8, "4": 0.55, "5": 0.35},
    "rumor_penalty": 0.75,
    "corroboration_base": 0.85,      # 매체 1곳 0.85, 2곳 1.00, 4곳 1.15, 상한 1.25
    "corroboration_step": 0.15,
    "corroboration_max": 1.25,
    "denial_factor": 0.4,            # 회사가 부인한 보도
    "surprise_high": 1.25,           # '깜짝·사상 최대' 류
    "surprise_low": 0.6,             # '예상 부합' 류
    "novelty_floor": 0.2,
    "novelty_lookback_days": 3,
    "ref_sigma_pct": 2.5,            # 예상 변동폭의 기준 일간 변동성
    "factor_score_sigma_mult": 1.5,  # |예상 변동| 이 1.5σ 면 100점
    "factor_z_full": 4.0,            # 팩터 자체: 4σ 움직임이면 100점
    "beta_min_t": 2.0,
    "min_score_keep": 8.0,
}


@dataclass
class StoryContext:
    story_id: int
    kind: str
    title: str
    published_at: datetime
    n_publishers: int = 1
    best_tier: int = 4
    tokens: Set[str] = field(default_factory=set)
    entities: Dict[str, Dict[str, float]] = field(default_factory=dict)
    event_type: str = GENERAL
    type_certainty: float = 0.3
    polarity: float = 0.0
    polarity_confidence: float = 0.0
    rumor: bool = False
    magnitude_hint: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    reactions: Dict[str, float] = field(default_factory=dict)   # 자산별 발표 후 초과수익(σ 단위, 부호 있음)
    surprise: float = 0.0       # +1 깜짝, -1 예상 부합, 0 단서 없음
    denied: bool = False        # 당사자 부인·해명
    urgent: bool = False        # [속보]/[단독]/Exclusive


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


class Scorer:
    def __init__(self, cfg: Config, store: Store, sigma_fn: Optional[Callable[[str], float]] = None):
        self.cfg = cfg
        self.store = store
        self.p: Dict[str, Any] = dict(DEFAULT_SCORING)
        self.p.update(cfg.get("scoring", {}) or {})
        self._sigma_fn = sigma_fn
        self._sigma_cache: Dict[str, float] = {}
        self._betas: Optional[Dict[str, Dict[str, Any]]] = None

    # ---- 보조 데이터 ----
    def sigma(self, asset_id: str) -> float:
        if asset_id in self._sigma_cache:
            return self._sigma_cache[asset_id]
        s = 0.0
        a = self.cfg.assets.get(asset_id)
        if a and a.get("symbol"):
            if self._sigma_fn:
                s = self._sigma_fn(a["symbol"])
            else:
                from .betas import asset_sigma

                s = asset_sigma(self.store, a["symbol"])
        if not s or s <= 0:
            s = float(self.p["ref_sigma_pct"])
        self._sigma_cache[asset_id] = s
        return s

    def betas(self) -> Dict[str, Dict[str, Any]]:
        if self._betas is None:
            self._betas = {}
            for r in self.store.get_betas():
                self._betas.setdefault(r["asset"], {})[r["factor"]] = {
                    "beta": r["beta"], "t": r["tstat"], "r2": r["r2"], "n": r["n"],
                }
        return self._betas

    def novelty(self, ctx: StoryContext) -> float:
        """같은 유형·같은 주체의 지난 스토리와 제목이 겹칠수록 낮다(재탕 기사 할인).

        종목명처럼 비교 대상 대부분에 들어 있는 토큰은 빼고 비교한다.
        """
        import json

        since = now_utc() - timedelta(days=float(self.p["novelty_lookback_days"]))
        subjects = set(ctx.entities.get("assets", {})) | set(ctx.entities.get("sectors", {}))
        cands: List[Set[str]] = []
        for r in self.store.similar_past_stories(ctx.event_type, since, ctx.story_id):
            if r["id"] > ctx.story_id:
                continue
            try:
                ents = json.loads(r["entities"] or "{}")
            except ValueError:
                ents = {}
            other = set(ents.get("assets", {})) | set(ents.get("sectors", {}))
            if subjects and not (subjects & other):
                continue
            cands.append(set(r["tokens"].split()))
        if not cands:
            return 1.0
        df: Dict[str, int] = {}
        for c in cands:
            for t in c:
                df[t] = df.get(t, 0) + 1
        common = set(t for t, n in df.items() if len(cands) >= 4 and n / float(len(cands)) > 0.4)
        mine = ctx.tokens - common
        best = 0.0
        repeats = 0
        for c in cands:
            sim = T.jaccard(mine, c - common)
            best = max(best, sim)
            if sim >= 0.3:
                repeats += 1
        nov = 1.0 - 0.8 * _clip((best - 0.3) / 0.35)
        if repeats >= 3:
            nov *= 0.8
        return max(float(self.p["novelty_floor"]), nov)

    @staticmethod
    def market_multiplier(z: Optional[float]) -> float:
        """시장 반응 확인 배수. 반응 정보가 없으면 1.0(보류)."""
        if z is None:
            return 1.0
        a = abs(z)
        if a < 0.5:
            return 0.85
        if a < 1.0:
            return 1.0
        if a < 2.0:
            return 1.15
        if a < 3.0:
            return 1.3
        return 1.4

    # ---- 텍스트 이벤트 ----
    def score_text(self, ctx: StoryContext) -> List[Impact]:
        spec = self.cfg.event_types.get(ctx.event_type, {})
        base = float(spec.get("base", 0.2))
        if ctx.magnitude_hint is not None:
            base = float(ctx.magnitude_hint)
        move_pct = float(spec.get("move_pct", 1.5))
        half_life = float(spec.get("half_life_h", 48.0))

        exposures = compute_exposures(self.cfg, ctx.entities, ctx.event_type)
        if not exposures:
            return []

        cred = float(self.p["tier_credibility"].get(str(ctx.best_tier), 0.6))
        if ctx.rumor:
            cred *= float(self.p["rumor_penalty"])
        corr = min(
            float(self.p["corroboration_max"]),
            float(self.p["corroboration_base"]) + float(self.p["corroboration_step"]) * math.log2(max(1, ctx.n_publishers)),
        )
        if ctx.best_tier == 1:
            corr = max(corr, 1.0)       # 공식 문서는 단독이어도 할인하지 않는다
        if ctx.denied:
            corr = float(self.p["denial_factor"])
        if ctx.urgent and ctx.best_tier <= 2:
            base *= float(self.p.get("urgent_boost", 1.1))     # 통신사·공식 출처의 [속보]/[단독]
        if ctx.surprise > 0:
            base *= float(self.p["surprise_high"])
        elif ctx.surprise < 0:
            base *= float(self.p["surprise_low"])
        # 재탕 할인은 '기사'에만 적용한다. 공시·내부자 거래·시세·지표는 건마다 새로운 사실이다.
        nov = self.novelty(ctx) if ctx.kind == "news" else 1.0
        age_h = max(0.0, (now_utc() - ctx.published_at).total_seconds() / 3600.0)
        decay = 0.5 ** (age_h / half_life) if half_life > 0 else 1.0
        cert = 0.7 + 0.3 * _clip(ctx.type_certainty)

        out: List[Impact] = []
        for asset_id, exp in exposures.items():
            entry = self.cfg.assets.get(asset_id) or self.cfg.sectors.get(asset_id) or self.cfg.factors.get(asset_id)
            if entry is None or not entry.get("watch", True):
                continue
            direction = _clip(ctx.polarity * exp.sign, -1.0, 1.0)
            z = ctx.reactions.get(asset_id)
            mc = 1.0
            contra = False
            if z is not None and exp.dominant().channel != "member":
                mc = self.market_multiplier(z)
                if abs(direction) >= 0.25 and abs(z) >= 1.5 and (z > 0) != (direction > 0):
                    contra = True
                    direction *= 0.2       # 시장이 반대로 움직이면 방향은 '혼재'로 내리고 표시한다
            prio = self.cfg.priority(asset_id)
            # 특정 기업이 주체가 아닌 섹터 일반론 기사는 사건이라기보다 해설인 경우가 많다.
            generic = float(self.p.get("sector_only_factor", 0.7)) if not ctx.entities.get("assets") else 1.0
            strength = base * exp.relevance * nov * cred * corr * mc * decay * prio * cert * generic
            score = 100.0 * _clip(strength)
            if score < float(self.p["min_score_keep"]):
                continue

            vol_scale = _clip(self.sigma(asset_id) / float(self.p["ref_sigma_pct"]), 0.6, 1.5) if asset_id in self.cfg.assets else 1.0
            channel = exp.dominant().channel
            # 간접 경로(공급망·동종·섹터)의 전형적 반응은 당사자보다 작다.
            indirect = 1.0 if channel == "self" else 0.6
            expected_abs = move_pct * exp.relevance * vol_scale * indirect * nov * (float(self.p["rumor_penalty"]) if ctx.rumor else 1.0)
            expected = direction * expected_abs

            link = {"self": 1.0, "supplier": 0.8, "customer": 0.75, "peer": 0.75, "sector": 0.6, "member": 0.6}.get(exp.dominant().channel, 0.5)
            agree = 0.5 if z is None else (0.0 if contra else (1.0 if abs(z) >= 1.0 else 0.3))
            conf = (
                0.30 * cred + 0.20 * _clip((corr - 0.4) / 0.85) + 0.20 * link
                + 0.15 * _clip(0.3 + 0.7 * ctx.polarity_confidence) + 0.15 * agree
            )
            conf *= 0.75 + 0.25 * _clip(ctx.type_certainty)
            if ctx.rumor:
                conf *= 0.8
            out.append(
                Impact(
                    asset=asset_id,
                    score=round(score, 1),
                    direction=round(direction, 3),
                    expected_move_pct=round(expected, 2),
                    confidence=round(_clip(conf, 0.05, 0.95), 2),
                    path=describe_path(self.cfg, exp),
                    components={
                        "base": round(base, 3), "relevance": round(exp.relevance, 3), "novelty": round(nov, 3),
                        "credibility": round(cred, 3), "corroboration": round(corr, 3), "market_conf": round(mc, 3),
                        "decay": round(decay, 3), "priority": prio, "certainty": round(cert, 3),
                        "expected_abs": round(expected_abs, 2), "contra": 1.0 if contra else 0.0,
                        "denied": 1.0 if ctx.denied else 0.0, "pending": 1.0 if z is None else 0.0,
                        "reaction_z": round(z, 2) if z is not None else 0.0,
                    },
                )
            )
        out.sort(key=lambda im: -im.score)
        return out

    # ---- 정량 이벤트: 팩터 충격·지표 서프라이즈 ----
    def score_factor_moves(self, moves: Dict[str, float], z_by_factor: Optional[Dict[str, float]] = None, label: str = "", observed: bool = True) -> List[Impact]:
        """moves: {팩터 id: 변동(%, 금리는 bp)}. 각 관심 종목의 예상 변동을 베타로 합산한다."""
        z_by_factor = z_by_factor or {}
        out: List[Impact] = []
        # 팩터 자체
        for fid, mv in moves.items():
            f = self.cfg.factors.get(fid)
            if not f or not f.get("watch", True):
                continue
            z = z_by_factor.get(fid)
            if z is None:
                continue
            score = 100.0 * _clip(abs(z) / float(self.p["factor_z_full"])) * self.cfg.priority(fid)
            if score < float(self.p["min_score_keep"]):
                continue
            # 팩터의 예상 변동은 '관측된 변동' 그대로(금리는 bp 단위 — components.unit_bp 로 표시)
            out.append(
                Impact(
                    asset=fid, score=round(_clip(score, 0, 100), 1), direction=1.0 if mv > 0 else -1.0,
                    expected_move_pct=round(mv, 2), confidence=0.9 if observed else 0.55, path=label or "직접 관측",
                    components={"z": round(z, 2), "observed": 1.0 if observed else 0.0, "factor": 1.0,
                                "unit_bp": 1.0 if f.get("unit") == "bp" else 0.0},
                )
            )
        # 종목: 가장 영향이 큰 '한 팩터'의 베타 × 변동 (지수·금리·VIX 는 함께 움직이므로 합산하면 이중 계산이 된다)
        betas = self.betas()
        for a in self.cfg.watched_assets():
            aid = a["id"]
            best = None
            for fid, mv in moves.items():
                b = betas.get(aid, {}).get(fid)
                if not b or abs(b["t"]) < float(self.p["beta_min_t"]):
                    continue
                eff = b["beta"] * mv
                rank = abs(eff) * _clip(abs(b["t"]) / 4.0, 0.5, 1.0)
                if best is None or rank > best[0]:
                    best = (rank, fid, b, eff)
            if best is None:
                continue
            _, fid, b, total = best
            sig = self.sigma(aid)
            score = 100.0 * _clip(abs(total) / (float(self.p["factor_score_sigma_mult"]) * sig)) * _clip(abs(b["t"]) / 4.0, 0.5, 1.0) * self.cfg.priority(aid)
            if score < float(self.p["min_score_keep"]):
                continue
            unit = "bp" if self.cfg.factors.get(fid, {}).get("unit") == "bp" else "%"
            out.append(
                Impact(
                    asset=aid, score=round(_clip(score, 0, 100), 1), direction=1.0 if total > 0 else -1.0,
                    expected_move_pct=round(total, 2), confidence=round(min(0.8, 0.2 + 0.1 * abs(b["t"]) + 0.3 * max(0.0, b["r2"])), 2),
                    path="%s %+.2f%s × 민감도 %.2f (t=%.1f, R²=%.2f, %d일)" % (self.cfg.asset_name(fid), moves[fid], unit, b["beta"], b["t"], b["r2"], b["n"]),
                    components={"sigma": round(sig, 2), "tmax": round(abs(b["t"]), 2), "quant": 1.0},
                )
            )
        out.sort(key=lambda im: -im.score)
        return out

    def score(self, ctx: StoryContext) -> List[Impact]:
        fs = ctx.extra.get("factor_moves")
        if fs:
            quant = self.score_factor_moves(
                {k: float(v) for k, v in fs.items()},
                {k: float(v) for k, v in (ctx.extra.get("factor_z") or {}).items()},
                label=ctx.extra.get("label", ""),
                observed=not ctx.extra.get("expected_only", False),
            )
            # 지표 발표처럼 텍스트 주체가 있는 경우 텍스트 점수와 합친다(자산별 최고점 유지).
            if ctx.extra.get("quant_only", True):
                return quant
            best: Dict[str, Impact] = {im.asset: im for im in quant}
            for im in self.score_text(ctx):
                if im.asset not in best or im.score > best[im.asset].score:
                    best[im.asset] = im
            return sorted(best.values(), key=lambda im: -im.score)
        return self.score_text(ctx)
