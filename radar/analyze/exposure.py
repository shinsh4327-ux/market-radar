"""노출 모델: 스토리의 주체(언급된 기업·섹터)로부터 내 관심 자산까지 영향이 전달되는 경로와 가중치.

경로 종류
  self      직접 언급
  supplier  주체가 고객사이고 대상이 그 공급사 (예: 엔비디아 뉴스 → SK하이닉스)
  customer  주체가 공급사이고 대상이 그 고객사 (예: TSMC 가격 인상 → 엔비디아)
  peer      동종·경쟁 (예: 마이크론 실적 → 삼성전자·SK하이닉스)
  sector    섹터 단위 뉴스 → 섹터 구성 종목

각 이벤트 유형은 경로별 '전달 계수(transmit)'를 가진다. 부호가 음수면 반대 방향으로 전달된다
(예: 경쟁사의 수주 성공은 peer 계수가 음수).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from ..config import Config

DEFAULT_TRANSMIT = {"self": 1.0, "supplier": 0.3, "customer": 0.15, "peer": 0.25, "sector": 0.3}
SECONDARY_SHARE = 0.3   # 가장 강한 경로 외 나머지 경로가 관련도에 더해지는 비율


@dataclass
class Contribution:
    weight: float      # 부호 있는 전달 가중치(극성 곱하기 전)
    channel: str
    via: str           # 주체 id
    note: str = ""
    mixed: bool = False    # 관련은 크지만 방향이 양면적(예: CapEx 를 늘린 당사자 — 성장 기대 vs 현금흐름 부담)


@dataclass
class Exposure:
    asset: str
    relevance: float           # 0..1
    sign: float                # -1..1 : 이벤트 극성이 +일 때 이 자산에 미치는 방향
    contributions: List[Contribution]

    def dominant(self) -> Contribution:
        return max(self.contributions, key=lambda c: abs(c.weight))


def _membership(asset: Dict[str, Any], sector: str) -> float:
    secs = asset.get("sectors", [])
    if isinstance(secs, dict):
        return float(secs.get(sector, 0.0))
    return 1.0 if sector in secs else 0.0


def compute_exposures(cfg: Config, entities: Dict[str, Dict[str, float]], event_type: str) -> Dict[str, Exposure]:
    spec = cfg.event_types.get(event_type, {})
    transmit = dict(DEFAULT_TRANSMIT)
    transmit.update(spec.get("transmit", {}))

    subjects: Dict[str, float] = entities.get("assets", {}) or {}
    sectors: Dict[str, float] = entities.get("sectors", {}) or {}
    factors: Dict[str, float] = entities.get("factors", {}) or {}

    contribs: Dict[str, List[Contribution]] = {}

    def add(target: str, c: Contribution) -> None:
        if abs(c.weight) < 1e-6:
            return
        contribs.setdefault(target, []).append(c)

    # 1) 직접 언급
    self_mixed = bool(spec.get("self_mixed", False))
    for s, m in subjects.items():
        add(s, Contribution(m * transmit["self"], "self", s, mixed=self_mixed))

    # 2) 관계 그래프 1단계 전파
    for s, m in subjects.items():
        for e in cfg.relations:
            if e["src"] != s and e["dst"] != s:
                continue
            other = e["dst"] if e["src"] == s else e["src"]
            w = float(e.get("weight", 0.5))
            esign = float(e.get("sign", 1.0))
            et = e["type"]
            if et == "customer_of":
                # src 가 dst 의 고객. 주체가 고객(src)이면 대상(dst)은 공급사.
                ch = "supplier" if e["src"] == s else "customer"
            elif et == "peer":
                ch = "peer"
            else:
                ch = et if et in transmit else "peer"
            coef = transmit.get(ch, 0.0)
            if esign < 0:
                # '경쟁자의 호재는 악재' 간선: 이벤트 유형의 peer 계수 부호와 무관하게 항상 주체와 반대 방향.
                weight = -m * w * abs(coef) * abs(esign)
            else:
                weight = m * w * esign * coef
            add(other, Contribution(weight, ch, s, e.get("note", "")))

    # 3) 섹터 단위 뉴스
    for sec, m in sectors.items():
        for a in cfg.assets.values():
            mem = _membership(a, sec)
            # 기사에 직접 등장한 기업은 섹터 경로를 타지 않는다(자기 뉴스가 우선).
            if mem > 0 and a["id"] not in subjects:
                add(a["id"], Contribution(m * mem * transmit["sector"], "sector", sec))
        # 섹터 자체도 관심 대상이면 노출. 강도는 이벤트 유형의 섹터 계수를 따른다
        # (업황 지표는 1.0, 통화정책 기사에 '반도체'가 언급된 정도는 0.35).
        if cfg.sectors.get(sec, {}).get("watch", True):
            add(sec, Contribution(m * max(abs(transmit["sector"]), 0.2) * (1 if transmit["sector"] >= 0 else -1), "self", sec))

    # 4) 종목 뉴스가 그 종목이 속한 섹터에 주는 영향(대표 종목일수록 큼)
    for s, m in subjects.items():
        a = cfg.assets.get(s, {})
        secs = a.get("sectors", [])
        for sec in (secs.keys() if isinstance(secs, dict) else secs):
            if sec in cfg.sectors and cfg.sectors[sec].get("watch", True):
                lead = float(a.get("sector_weight", 0.35))
                # 섹터로 번지는 정도는 이벤트 유형의 섹터 계수를 따른다(실적 0.5, 내부자 거래·자사주 0).
                add(sec, Contribution(m * lead * min(1.0, 2.0 * transmit["sector"]) if transmit["sector"] >= 0 else m * lead * max(-1.0, 2.0 * transmit["sector"]), "member", s, mixed=self_mixed))

    # 5) 매크로 팩터(환율·금리 등)를 다룬 기사 → 그 팩터 자체가 관심 대상
    for f, m in factors.items():
        if cfg.factors.get(f, {}).get("watch", True):
            add(f, Contribution(m * transmit["self"], "self", f))

    out: Dict[str, Exposure] = {}
    for target, cs in contribs.items():
        # 같은 (경로, 주체)는 가장 큰 것 하나만
        best: Dict[Tuple[str, str], Contribution] = {}
        for c in cs:
            k = (c.channel, c.via)
            if k not in best or abs(c.weight) > abs(best[k].weight):
                best[k] = c
        cs2 = sorted(best.values(), key=lambda c: -abs(c.weight))
        # 관련도 = 가장 강한 경로 + 나머지 경로의 일부(여러 경로로 동시에 걸리면 조금 더 높다).
        top = abs(cs2[0].weight)
        rest = sum(abs(c.weight) for c in cs2[1:])
        relevance = min(1.0, top + SECONDARY_SHARE * rest)
        gross = sum(abs(c.weight) for c in cs2)
        net = sum(c.weight for c in cs2 if not c.mixed)
        sign = net / gross if gross > 0 else 0.0
        out[target] = Exposure(target, relevance, sign, cs2)
    return out


CHANNEL_KO = {
    "self": "직접 언급",
    "supplier": "공급사로서 수혜/피해",
    "customer": "고객사로서 영향",
    "peer": "동종·경쟁 읽기",
    "sector": "섹터 뉴스",
    "member": "섹터 대표 종목 뉴스",
}


def describe_path(cfg: Config, exp: Exposure) -> str:
    c = exp.dominant()
    if c.channel == "self":
        return "직접 언급"
    via = cfg.asset_name(c.via)
    if c.channel == "supplier":
        s = "%s의 공급사" % via
    elif c.channel == "customer":
        s = "%s의 고객사" % via
    elif c.channel == "peer":
        s = "%s와 동종·경쟁" % via
    elif c.channel == "sector":
        s = "%s 섹터 뉴스" % via
    elif c.channel == "member":
        s = "구성 종목 %s 뉴스" % via
    else:
        s = "%s 경유" % via
    if c.note:
        s += " (%s)" % c.note
    return s
