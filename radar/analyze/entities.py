"""기사 텍스트에서 종목·섹터·매크로 팩터 언급을 찾는다."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Pattern, Tuple

from ..config import Config
from .text import normalize

TITLE_W = 1.0     # 제목에 언급
SUMMARY_W = 0.55  # 본문 요약에만 언급
HINT_W = 0.4      # 수집기 힌트(종목별 피드)만 있고 본문 언급 없음


def _is_korean(s: str) -> bool:
    return any("가" <= ch <= "힣" for ch in s)


def _alias_pattern(alias: str) -> Pattern[str]:
    a = normalize(alias)
    if _is_korean(a):
        # 한글 별칭은 뒤에 조사가 붙으므로 뒤쪽 경계는 두지 않는다. 다만 2글자 이하의 짧은 별칭은
        # 앞 글자가 한글이면 다른 낱말의 일부로 본다('파인애플'은 애플이 아니다).
        if len(a) <= 2:
            return re.compile("(?<![\uac00-\ud7a3])" + re.escape(a))
        return re.compile(re.escape(a))
    esc = re.escape(a).replace(r"\ ", r"\s+")
    return re.compile(r"(?<![A-Za-z0-9])" + esc + r"(?![A-Za-z0-9])", re.I)


def _ticker_pattern(ticker: str) -> Pattern[str]:
    # 티커는 대문자 그대로만. '$NVDA', '(NVDA)', 'NASDAQ:NVDA' 모두 잡힌다.
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(ticker) + r"(?![A-Za-z0-9])")


class EntityMatcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.asset_pats: List[Tuple[str, Pattern[str]]] = []
        self.sector_pats: List[Tuple[str, Pattern[str]]] = []
        self.factor_pats: List[Tuple[str, Pattern[str]]] = []
        # 자산별 제외 표현(예: 'Samsung Biologics' 는 삼성전자가 아니다) — 매칭 전에 지운다.
        self.excludes: List[Pattern[str]] = []
        for a in cfg.assets.values():
            for ex in a.get("exclude", []):
                self.excludes.append(re.compile(ex, re.I))
        for a in cfg.assets.values():
            names: List[str] = [a.get("name", ""), a.get("name_ko", "")] + list(a.get("aliases", []))
            for n in names:
                if n:
                    self.asset_pats.append((a["id"], _alias_pattern(n)))
            for t in a.get("tickers", []):
                self.asset_pats.append((a["id"], _ticker_pattern(t)))
        for s in cfg.sectors.values():
            for n in s.get("aliases", []):
                self.sector_pats.append((s["id"], _alias_pattern(n)))
        for f in cfg.factors.values():
            for n in f.get("aliases", []):
                self.factor_pats.append((f["id"], _alias_pattern(n)))

    @staticmethod
    def _scan(pats: Iterable[Tuple[str, Pattern[str]]], title: str, summary: str) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for key, pat in pats:
            w = 0.0
            if pat.search(title):
                w = TITLE_W
            elif summary and pat.search(summary):
                w = SUMMARY_W
            if w > out.get(key, 0.0):
                out[key] = w
        return out

    def match(self, title: str, summary: str = "", hints: Iterable[str] = ()) -> Dict[str, Dict[str, float]]:
        """{'assets': {id: w}, 'sectors': {id: w}, 'factors': {id: w}} 를 돌려준다."""
        t = normalize(title)
        s = normalize(summary)
        ta, sa = t, s
        for ex in self.excludes:
            ta = ex.sub(" ", ta)
            sa = ex.sub(" ", sa)
        assets = self._scan(self.asset_pats, ta, sa)
        for h in hints:
            if h in self.cfg.assets and h not in assets:
                assets[h] = HINT_W
        # 회사 이름 안에 섹터·팩터 별칭이 든 경우(한미'반도체', Taiwan 'Semiconductor')를 섹터 언급으로 세지 않도록
        # 종목 별칭이 걸린 자리를 지운 글에서 섹터·팩터를 찾는다.
        ts, ss = ta, sa
        for key, pat in self.asset_pats:
            if key in assets:
                ts = pat.sub(" ", ts)
                ss = pat.sub(" ", ss)
        sectors = self._scan(self.sector_pats, ts, ss)
        factors = self._scan(self.factor_pats, ts, ss)
        for h in hints:
            if h in self.cfg.sectors and h not in sectors:
                sectors[h] = TITLE_W
            if h in self.cfg.factors and h not in factors:
                factors[h] = TITLE_W
        return {"assets": assets, "sectors": sectors, "factors": factors}


def merge_entities(a: Dict[str, Dict[str, float]], b: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {"assets": {}, "sectors": {}, "factors": {}}
    for grp in out:
        for src in (a, b):
            for k, w in (src.get(grp) or {}).items():
                if w > out[grp].get(k, 0.0):
                    out[grp][k] = w
    return out


def describe(cfg: Config, ents: Dict[str, Any]) -> str:
    parts = [cfg.asset_name(k) for k in ents.get("assets", {})]
    parts += [cfg.asset_name(k) for k in ents.get("sectors", {})]
    return ", ".join(parts)
