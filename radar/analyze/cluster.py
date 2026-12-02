"""같은 사건을 다룬 여러 기사를 하나의 '스토리'로 묶는다. 묶인 매체 수가 곧 보도 속도 신호다.

방법(실측 근거: docs/research/news.json): 제목 특징(영어 단어, 한글 2-그램)에 IDF 가중치를 준
자카드 유사도 ≥ 0.30 이면 같은 스토리. IDF 는 최근 스토리 제목들로 계산하므로 '삼성전자', 'nvidia'
같은 흔한 토큰은 저절로 가벼워진다. 가중 없는 자카드는 종목명이 지배해서 엉뚱한 시황 기사를 묶는다.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from ..models import KIND_NEWS, Item, canonical_url, from_iso, now_utc
from ..store import Store
from . import text as T

SIM_THRESHOLD = 0.30
WINDOW_HOURS = 12
IDF_WINDOW_HOURS = 48
MAX_MEMBERS = 8     # 스토리당 비교에 쓰는 구성 기사 수 상한


class StoryClusterer:
    def __init__(self, store: Store, threshold: float = SIM_THRESHOLD, window_hours: float = WINDOW_HOURS,
                 entity_fn: Optional[Callable[[str], FrozenSet[str]]] = None):
        # entity_fn: 제목 → 언급된 종목 id 집합. 주면, 양쪽 모두 종목이 있는데 겹치는 종목이 하나도 없는 기사끼리는
        # 제목 틀이 같아도 묶지 않는다('삼성전자 3분기 실적 발표' ≠ 'SK하이닉스 3분기 실적 발표').
        self.entity_fn = entity_fn
        self._ents: Dict[int, Set[str]] = {}
        self.store = store
        self.threshold = threshold
        self.window = timedelta(hours=window_hours)
        now = now_utc()
        # [story_id, lang, [구성 기사별 특징 집합...], {url...}, last_seen]
        # 스토리의 어느 한 기사와라도 충분히 비슷하면 같은 스토리로 본다(단일 연결). 매체마다 제목 표현이
        # 달라서, 첫 기사 하나와만 비교하면 같은 사건이 둘로 갈라진다.
        self._recent: List[list] = []
        self._df: Dict[str, int] = {}
        self._n = 0
        since = now - timedelta(hours=IDF_WINDOW_HOURS)
        members: Dict[int, List[Tuple[Set[str], str]]] = {}
        for it in store.db.execute(
            "SELECT i.story_id, i.title, i.url FROM items i JOIN stories s ON s.id=i.story_id "
            "WHERE s.kind=? AND s.last_seen>=? ORDER BY i.id", (KIND_NEWS, since.strftime("%Y-%m-%dT%H:%M:%SZ")),
        ).fetchall():
            lst = members.setdefault(it["story_id"], [])
            if len(lst) < MAX_MEMBERS:
                lst.append((set(T.features(it["title"])), canonical_url(it["url"])))
                if self.entity_fn:
                    self._ents.setdefault(it["story_id"], set()).update(self.entity_fn(it["title"]))
        for r in store.recent_stories(since, KIND_NEWS):
            mem = members.get(r["id"]) or [(set(r["tokens"].split()), canonical_url(r["url"]))]
            self._add_df(mem[0][0])
            self._recent.append([r["id"], r["lang"], [m[0] for m in mem], set(m[1] for m in mem), from_iso(r["last_seen"])])

    def _add_df(self, feats: Set[str]) -> None:
        self._n += 1
        for f in feats:
            self._df[f] = self._df.get(f, 0) + 1

    def _idf(self, tok: str) -> float:
        return math.log(1.0 + (self._n + 1.0) / (1.0 + self._df.get(tok, 0)))

    def assign(self, item: Item, item_id: int) -> Tuple[int, bool]:
        """항목을 스토리에 배정. (story_id, 새 스토리 여부)."""
        feats = set(T.features(item.title))
        if item.kind != KIND_NEWS:
            # 공시·내부자·매크로·시장 항목은 수집기가 이미 고유하게 만든다 → 항목 하나가 스토리 하나.
            sid = self.store.create_story(item, sorted(feats))
            self.store.set_item_story(item_id, sid)
            return sid, True
        now = now_utc()
        curl = canonical_url(item.url)
        best: Optional[list] = None
        best_sim = 0.0
        mine = set(self.entity_fn(item.title)) if self.entity_fn else set()
        for rec in self._recent:
            sid, lang, member_feats, urls, last_seen = rec
            if curl and len(curl) > 12 and curl in urls:
                best, best_sim = rec, 1.0
                break
            if lang != item.lang or now - last_seen > self.window:
                continue
            theirs = self._ents.get(sid)
            if mine and theirs and not (mine & theirs):
                continue
            sim = 0.0
            for sfeats in member_feats:
                if len(feats) < 3 or len(sfeats) < 3:
                    v = 1.0 if feats and feats == sfeats else 0.0
                else:
                    v = T.weighted_jaccard(feats, sfeats, self._idf)
                if v > sim:
                    sim = v
            if sim > best_sim:
                best, best_sim = rec, sim
        if best is not None and best_sim >= self.threshold:
            self.store.set_item_story(item_id, best[0])
            self.store.refresh_story_counts(best[0])
            if len(best[2]) < MAX_MEMBERS:
                best[2].append(feats)
                best[3].add(curl)
            if mine:
                self._ents.setdefault(best[0], set()).update(mine)
            best[4] = now
            return best[0], False
        sid = self.store.create_story(item, sorted(feats))
        self.store.set_item_story(item_id, sid)
        self._add_df(feats)
        self._recent.insert(0, [sid, item.lang, [feats], {curl}, now])
        if mine:
            self._ents[sid] = set(mine)
        return sid, True
