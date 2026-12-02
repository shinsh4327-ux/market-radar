"""이벤트 유형 분류와 방향(극성) 판정 — 규칙 기반. LLM 보강이 있으면 그 결과가 덮어쓴다."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Pattern, Tuple

from ..config import Config
from .text import normalize

GENERAL = "general"


def _compile(patterns: List[str]) -> List[Pattern[str]]:
    out = []
    for p in patterns:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            out.append(re.compile(re.escape(p), re.I))
    return out


def _count(pats: List[Pattern[str]], text: str) -> int:
    return sum(1 for p in pats if p.search(text))


class EventClassifier:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.types: Dict[str, Dict[str, Any]] = {}
        for name, spec in cfg.event_types.items():
            pats: List[Pattern[str]] = []
            for lang in ("en", "ko"):
                pats += _compile(spec.get("patterns", {}).get(lang, []))
            self.types[name] = {
                "pats": pats,
                "pos": _compile(spec.get("pos_patterns", [])),
                "neg": _compile(spec.get("neg_patterns", [])),
                "prior": float(spec.get("prior", 1.0)),
                "default_polarity": float(spec.get("default_polarity", 0.0)),
                "neg_overrides": bool(spec.get("neg_overrides", False)),
            }
        lex = cfg.polarity_lexicon
        self.pos = _compile(lex.get("pos", {}).get("en", []) + lex.get("pos", {}).get("ko", []))
        self.neg = _compile(lex.get("neg", {}).get("en", []) + lex.get("neg", {}).get("ko", []))
        self.rumor = _compile(cfg.rumor_markers.get("en", []) + cfg.rumor_markers.get("ko", []))
        self.surprise_high = _compile(cfg.surprise_markers.get("high", []))
        self.surprise_low = _compile(cfg.surprise_markers.get("low", []))
        self.denial = _compile(cfg.denial_markers)

    def classify(self, title: str, summary: str = "", hint: str = "") -> Tuple[str, float]:
        """(이벤트 유형, 분류 확신 0..1)."""
        if hint and hint in self.cfg.event_types:
            return hint, 1.0
        t = normalize(title)
        s = normalize(summary)
        scores: List[Tuple[float, str]] = []
        for name, spec in self.types.items():
            if not spec["pats"]:
                continue
            sc = (2.0 * _count(spec["pats"], t) + 1.0 * _count(spec["pats"], s)) * spec["prior"]
            if sc > 0:
                scores.append((sc, name))
        if not scores:
            return GENERAL, 0.3
        scores.sort(reverse=True)
        top, name = scores[0]
        second = scores[1][0] if len(scores) > 1 else 0.0
        certainty = min(1.0, 0.45 + 0.2 * top) * (top / (top + 0.5 * second))
        return name, max(0.3, min(1.0, certainty))

    def polarity(self, event_type: str, title: str, summary: str = "", hint: Optional[float] = None) -> Tuple[float, float]:
        """(극성 -1..1, 극성 확신 0..1). 이벤트 고유 패턴 > 일반 어휘 > 기본값 순."""
        if hint is not None:
            return max(-1.0, min(1.0, float(hint))), 1.0
        t = normalize(title)
        s = normalize(summary)
        spec = self.types.get(event_type)
        if spec and (spec["pos"] or spec["neg"]):
            p = 2 * _count(spec["pos"], t) + _count(spec["pos"], s)
            n = 2 * _count(spec["neg"], t) + _count(spec["neg"], s)
            if n and spec["neg_overrides"]:
                # '출시 지연', '수주 취소'처럼 긍정 낱말(출시·수주)을 부정 낱말이 뒤집는 유형
                return -1.0, min(1.0, 0.5 + 0.15 * n)
            if p or n:
                return (p - n) / float(p + n), min(1.0, 0.5 + 0.15 * (p + n)) * (abs(p - n) / float(p + n))
        if spec and spec["default_polarity"]:
            # 유형 자체가 방향을 갖는 경우(증자=부정, 자사주=긍정)는 일반 어휘보다 기본값이 우선한다.
            # ('to raise $2bn' 의 raise 가 긍정으로 읽히는 것을 막는다.)
            return spec["default_polarity"], 0.5
        p = 2 * _count(self.pos, t) + _count(self.pos, s)
        n = 2 * _count(self.neg, t) + _count(self.neg, s)
        if p or n:
            pol = (p - n) / float(p + n)
            conf = min(0.85, 0.35 + 0.12 * (p + n)) * abs(pol)
            return pol, conf
        return 0.0, 0.0

    def is_rumor(self, title: str, summary: str = "") -> bool:
        t = normalize(title)
        return _count(self.rumor, t) > 0 or _count(self.rumor, normalize(summary)[:200]) > 1

    def surprise(self, title: str, summary: str = "") -> float:
        """놀라움 배수의 방향: +1(깜짝·사상 최대), -1(예상 부합), 0(단서 없음)."""
        t = normalize(title)
        s = normalize(summary)[:300]
        if _count(self.surprise_high, t) or _count(self.surprise_high, s) > 1:
            return 1.0
        if _count(self.surprise_low, t):
            return -1.0
        return 0.0

    def is_denial(self, title: str) -> bool:
        return _count(self.denial, normalize(title)) > 0
