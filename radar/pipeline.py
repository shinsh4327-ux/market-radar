"""한 번의 실행: 수집 → 중복 제거·스토리 묶기 → 영향도 분석 → 알림 결정 → 발송.

멱등성: 같은 항목을 다시 봐도 알림이 다시 나가지 않는다(items.fingerprint, alerts.dedup_key).
"""
from __future__ import annotations

import json
import logging
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import secrets
from .analyze.cluster import StoryClusterer
from .analyze.entities import EntityMatcher, merge_entities
from .analyze.events import GENERAL, EventClassifier
from .analyze.impact import Scorer, StoryContext
from .analyze import text as T
from .collectors.base import Collector, RunContext
from .config import Config
from .models import KIND_NEWS, Impact, Item, from_iso, now_utc, to_iso
from .store import Store, row_item_extra
from .timeutil import in_quiet_hours

log = logging.getLogger("radar")

TIER_INSTANT = "instant"
TIER_DIGEST = "digest"


@dataclass
class StoryAlert:
    """발송 단위: 스토리 하나 + 그 스토리가 영향을 주는 내 자산들."""

    story_id: int
    tier: str
    kind: str
    title: str
    url: str
    lang: str
    event_type: str
    event_label: str
    published_at: datetime
    n_publishers: int
    best_tier: int
    rumor: bool
    polarity: float
    impacts: List[Impact]
    sources: List[Tuple[str, str]] = field(default_factory=list)   # (매체, url)
    summary: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)
    commentary: str = ""    # LLM 보강 해설(있으면)
    n_publishers_override: int = 0
    denied: bool = False
    urgent: bool = False
    note: str = ""          # 이벤트 유형에 붙는 주의 문구(예: 내부자 신호의 한계)

    def __post_init__(self) -> None:
        if self.n_publishers_override > self.n_publishers:
            self.n_publishers = self.n_publishers_override

    @property
    def top(self) -> Impact:
        return self.impacts[0]


def load_collectors(cfg: Config) -> List[Collector]:
    from .collectors import ALL_COLLECTORS

    return [cls() for cls in ALL_COLLECTORS]


def _due(store: Store, c: Collector, ctx: RunContext, force: bool) -> bool:
    if force:
        return True
    last = store.kv_get("last_run:" + c.name)
    if not last:
        return True
    try:
        return ctx.now - from_iso(last) >= timedelta(minutes=c.interval(ctx)) - timedelta(seconds=45)
    except ValueError:
        return True


class Pipeline:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.matcher = EntityMatcher(cfg)
        self.classifier = EventClassifier(cfg)
        self.scorer = Scorer(cfg, store)

    # ------------------------------------------------------------------ 수집
    def collect(self, ctx: RunContext, only: Optional[Set[str]] = None, force: bool = False) -> Tuple[List[Item], Dict[str, Any]]:
        from . import net

        items: List[Item] = []
        stats: Dict[str, Any] = {}
        # (수집기 이름, 항목들, 이 수집기의 첫 성공 수집인가) — 첫 수집분은 기준선으로만 저장하고 알림하지 않는다.
        self.batches: List[Tuple[str, List[Item], bool]] = []
        for c in load_collectors(self.cfg):
            if only and c.name not in only:
                continue
            if net.budget_left() < 8.0:
                stats[c.name] = "skipped: 실행 시간 예산 소진"     # last_run 을 건드리지 않으므로 다음 실행에서 돈다
                continue
            if not c.enabled(ctx):
                stats[c.name] = "disabled"
                continue
            if not _due(self.store, c, ctx, force or bool(only)):
                continue
            first_time = self.store.kv_get("seeded:" + c.name) is None and self.store.kv_get("last_ok:" + c.name) is None
            try:
                got = c.collect(ctx) or []
                items.extend(got)
                self.batches.append((c.name, got, first_time))
                self.store.kv_set("seeded:" + c.name, to_iso(ctx.now))
                stats[c.name] = len(got)
                self.store.kv_set("last_run:" + c.name, to_iso(ctx.now))
                self.store.kv_set("last_ok:" + c.name, to_iso(ctx.now))
                self.store.kv_set("last_error:" + c.name, "")
            except Exception as e:  # 수집기 하나의 실패가 전체를 막지 않게 한다
                log.error("collector %s failed: %s\n%s", c.name, e, traceback.format_exc())
                stats[c.name] = "error: %s" % (str(e)[:160],)
                self.store.kv_set("last_run:" + c.name, to_iso(ctx.now))
                self.store.kv_set("last_error:" + c.name, "%s %s" % (to_iso(ctx.now), str(e)[:300]))
            self.store.commit()
        return items, stats

    # ------------------------------------------------------------------ 적재
    def ingest(self, items: Iterable[Item]) -> Set[int]:
        clusterer = StoryClusterer(
            self.store,
            threshold=float(self.cfg.get("cluster.similarity", 0.55)),
            window_hours=int(self.cfg.get("cluster.window_hours", 48)),
            entity_fn=lambda title: frozenset(self.matcher.match(title)["assets"]),
        )
        max_age = timedelta(days=float(self.cfg.get("ingest.max_age_days", 5)))
        touched: Set[int] = set()
        now = now_utc()
        for it in sorted(items, key=lambda i: i.published_at):
            if it.published_at > now + timedelta(minutes=10):
                it.published_at = now      # 미래 시각으로 찍힌 피드 항목 보정
            if now - it.published_at > max_age and it.kind == KIND_NEWS:
                continue
            it.title = T.normalize(T.strip_html(it.title))
            it.summary = T.normalize(T.strip_html(it.summary))[:1200]
            if not it.title:
                continue
            if it.kind == KIND_NEWS:
                # 내 관심 종목·섹터·팩터와 무관한 기사는 저장하지 않는다(피드 대부분이 여기서 걸러진다).
                ents = self.matcher.match(it.title, it.summary, it.assets_hint)
                if not (ents["assets"] or ents["sectors"] or ents["factors"]):
                    continue
            item_id = self.store.add_item(it)
            if item_id is None:
                continue
            sid, _new = clusterer.assign(it, item_id)
            touched.add(sid)
        self.store.commit()
        return touched

    # ------------------------------------------------------------------ 분석
    def build_context(self, story_id: int, reactions: Optional[Dict[str, float]] = None) -> Optional[StoryContext]:
        story = self.store.get_story(story_id)
        if story is None:
            return None
        rows = self.store.story_items(story_id)
        if not rows:
            return None
        ents: Dict[str, Dict[str, float]] = {"assets": {}, "sectors": {}, "factors": {}}
        event_hint = ""
        pol_hint: Optional[float] = None
        mag_hint: Optional[float] = None
        extra: Dict[str, Any] = {}
        for r in rows[:12]:
            ex = row_item_extra(r)
            ents = merge_entities(ents, self.matcher.match(r["title"], r["summary"], ex.get("assets_hint", [])))
            if not event_hint and ex.get("event_hint"):
                event_hint = ex["event_hint"]
            if pol_hint is None and ex.get("polarity_hint") is not None:
                pol_hint = float(ex["polarity_hint"])
            if ex.get("magnitude_hint") is not None:
                mag_hint = max(mag_hint or 0.0, float(ex["magnitude_hint"]))
            if not extra:
                extra = {k: v for k, v in ex.items() if k not in ("assets_hint", "event_hint", "polarity_hint", "magnitude_hint")}
        lead = rows[0]
        # 분류는 대표 항목 + 다른 매체 제목 몇 개를 요약에 보태서 한다(표현이 다른 제목이 단서가 된다).
        # 제목 사이에 구분자를 넣어, 한 제목의 끝과 다음 제목의 시작이 이어져 패턴에 걸리는 일을 막는다
        # (실제 사례: '...Lost Revenue' + 'Outlook outage...' → 'Revenue Outlook' 가 가이던스로 오인됨).
        other_titles = " || ".join(r["title"] for r in rows[1:6])
        summary = " || ".join(x for x in (lead["summary"], other_titles) if x)
        etype, cert = self.classifier.classify(lead["title"], summary, event_hint)
        pol, pconf = self.classifier.polarity(etype, lead["title"], summary, pol_hint)
        rumor = self.classifier.is_rumor(lead["title"], lead["summary"]) and story["best_tier"] > 1
        all_titles = [r["title"] for r in rows[:12]]
        denied = any(self.classifier.is_denial(t) for t in all_titles)
        urgent = any(T.urgency_flag(t) for t in all_titles)
        coverage = max([int(row_item_extra(r).get("coverage", 0) or 0) for r in rows[:12]] + [story["n_publishers"]])
        return StoryContext(
            story_id=story_id,
            kind=story["kind"],
            title=story["title"],
            published_at=from_iso(story["published_at"]),
            n_publishers=coverage,
            best_tier=story["best_tier"],
            tokens=set(story["tokens"].split()),
            surprise=self.classifier.surprise(lead["title"], lead["summary"]),
            denied=denied,
            urgent=urgent,
            entities=ents,
            event_type=etype,
            type_certainty=cert,
            polarity=pol,
            polarity_confidence=pconf,
            rumor=rumor,
            magnitude_hint=mag_hint,
            extra=extra,
            reactions=reactions or {},
        )

    def analyze(self, story_ids: Iterable[int], reactions: Optional[Dict[str, float]] = None) -> Dict[int, Tuple[StoryContext, List[Impact]]]:
        out: Dict[int, Tuple[StoryContext, List[Impact]]] = {}
        for sid in sorted(story_ids):
            ctx = self.build_context(sid, reactions)
            if ctx is None:
                continue
            impacts = self.scorer.score(ctx)
            self.store.save_impacts(sid, impacts)
            self.store.update_story_analysis(
                sid, ctx.event_type, ctx.polarity, ctx.entities, impacts[0].score if impacts else 0.0,
                {"rumor": ctx.rumor, "denied": ctx.denied, "urgent": ctx.urgent, "coverage": ctx.n_publishers,
                 "type_certainty": ctx.type_certainty, "polarity_confidence": ctx.polarity_confidence},
            )
            out[sid] = (ctx, impacts)
        self.store.commit()
        return out

    # ------------------------------------------------------------------ 알림 결정
    def decide(self, analyzed: Dict[int, Tuple[StoryContext, List[Impact]]], seeding: bool = False,
               seeding_ids: Optional[Set[int]] = None) -> List[int]:
        """자산별 알림 행을 만들거나 승격한다. 즉시 발송 대상 스토리 id 목록을 돌려준다.

        즉시 = 점수 ≥ 기준 AND 충분히 최근 AND (신뢰도 ≥ 기준 OR 공식 출처) AND 부인된 보도가 아님.
        미확인(루머) 보도는 시장 반응(|z| ≥ 2)이 확인될 때만 즉시로 올린다.
        """
        t_instant = float(self.cfg.get("alerts.instant_threshold", 65))
        t_digest = float(self.cfg.get("alerts.digest_threshold", 30))
        min_conf = float(self.cfg.get("alerts.instant_min_confidence", 0.5))
        max_age_h = float(self.cfg.get("alerts.instant_max_age_hours", 8))
        escalate_delta = float(self.cfg.get("alerts.escalate_delta", 15))
        now = now_utc()
        instant_stories: List[int] = []
        seed_all = seeding
        for sid, (ctx, impacts) in analyzed.items():
            seeding = seed_all or bool(seeding_ids and sid in seeding_ids)
            # 이미 즉시 알림으로 나간 스토리는 다른 자산이 뒤늦게 기준을 넘어도 다시 보내지 않는다(스토리당 1회).
            already_sent = self.store.story_sent_instant(sid)
            spec = self.cfg.event_types.get(ctx.event_type, {})
            floor_tier = spec.get("min_tier", "")
            age_h = (now - ctx.published_at).total_seconds() / 3600.0
            story_instant = False
            for im in impacts:
                can_instant = (
                    im.score >= t_instant and age_h <= max_age_h and not ctx.denied
                    and (im.confidence >= min_conf or ctx.best_tier == 1)
                    and (not ctx.rumor or abs(im.components.get("reaction_z", 0.0)) >= 2.0)
                )
                tier = ""
                if can_instant and not already_sent:
                    tier = TIER_INSTANT
                elif im.score >= t_digest:
                    tier = TIER_DIGEST
                elif floor_tier and im.components.get("relevance", 0.0) >= 0.9 and im.score >= 15:
                    tier = TIER_DIGEST
                key = "%d:%s" % (sid, im.asset)
                existing = self.store.get_alert(key)
                # 아직 보내지 않은 즉시 알림이 더는 즉시 기준에 맞지 않으면(부인됨·점수 하락·너무 오래됨) 거둔다:
                # 요약 기준은 넘으면 요약으로, 그마저 못 넘으면 만료 처리.
                if (existing is not None and existing["tier"] == TIER_INSTANT
                        and existing["status"] in ("pending", "held") and not can_instant):
                    self.store.update_alert(
                        existing["id"], tier=TIER_DIGEST, status="queued" if im.score >= t_digest else "expired",
                        score=im.score, direction=im.direction, expected_move_pct=im.expected_move_pct,
                    )
                    continue
                if not tier:
                    continue
                if seeding:
                    tier = TIER_DIGEST      # 기준선은 항상 요약 등급으로 둔다(나중에 크게 오르면 승격될 수 있게)
                status = "seeded" if seeding else ("pending" if tier == TIER_INSTANT else "queued")
                if existing is None:
                    ref_price, ref_bench = self._ref_prices(im.asset)
                    self.store.add_alert(
                        key, story_id=sid, asset=im.asset, tier=tier, score=im.score, direction=im.direction,
                        expected_move_pct=im.expected_move_pct, event_type=ctx.event_type, status=status,
                        title=ctx.title[:300], body=im.path[:300], ref_price=ref_price, ref_bench=ref_bench,
                    )
                    if tier == TIER_INSTANT and not seeding:
                        story_instant = True
                    continue
                # 이미 있는 행: 점수 갱신. 다이제스트 대기 중이던 것이 즉시 기준을 넘으면 승격한다.
                # (이미 보낸 즉시 알림은 같은 스토리로 다시 보내지 않는다.)
                fields: Dict[str, Any] = {"direction": im.direction, "expected_move_pct": im.expected_move_pct}
                # 요약에 실렸거나 기준선으로 저장된 행의 점수는 '그때 점수'로 묶어 둔다. 승격은 그 점수 대비 상승폭으로 판단하므로,
                # 여기서 계속 올려 버리면 조금씩 여러 번 오른 스토리가 끝내 승격되지 못한다.
                if existing["status"] not in ("digested", "seeded"):
                    fields["score"] = max(im.score, existing["score"])
                # 승격: 대기 중(queued)이면 기준만 넘으면, 이미 요약에 실렸거나(digested) 기준선으로 저장된(seeded)
                # 행은 점수가 escalate_delta 이상 올랐을 때만.
                promotable = existing["status"] == "queued" or (
                    existing["status"] in ("digested", "seeded") and im.score >= existing["score"] + escalate_delta
                )
                if tier == TIER_INSTANT and existing["tier"] != TIER_INSTANT and promotable and not seeding:
                    fields.update({"tier": TIER_INSTANT, "status": "pending", "score": im.score})
                    story_instant = True
                self.store.update_alert(existing["id"], **fields)
            # 재채점 결과 이 스토리에서 아예 빠진 자산(점수가 기록 기준 아래로 떨어짐)의 '보내지 않은 즉시 알림'도 거둔다.
            scored_assets = set(im.asset for im in impacts)
            for row in self.store.story_alerts(sid):
                if row["tier"] == TIER_INSTANT and row["status"] in ("pending", "held") and row["asset"] not in scored_assets:
                    self.store.update_alert(row["id"], tier=TIER_DIGEST, status="expired", score=0.0)
            if story_instant:
                instant_stories.append(sid)
        self.store.commit()
        return instant_stories

    # ------------------------------------------------------------------ 발송 단위 조립
    def story_alert(self, story_id: int, tier: str, min_score: Optional[float] = None) -> Optional[StoryAlert]:
        story = self.store.get_story(story_id)
        if story is None:
            return None
        impacts = self.store.story_impacts(story_id)
        floor = float(self.cfg.get("alerts.show_min_score", 20)) if min_score is None else min_score
        shown = [im for im in impacts if im.score >= floor] or impacts[:1]
        if not shown:
            return None
        rows = self.store.story_items(story_id)
        seen: Set[str] = set()
        sources: List[Tuple[str, str]] = []
        for r in rows:
            pub = (r["publisher"] or r["source"]).strip()
            if pub.lower() in seen:
                continue
            seen.add(pub.lower())
            sources.append((pub, r["url"]))
        try:
            analysis = json.loads(story["analysis"] or "{}")
        except ValueError:
            analysis = {}
        spec = self.cfg.event_types.get(story["event_type"], {})
        lead_extra = row_item_extra(rows[0]) if rows else {}
        return StoryAlert(
            story_id=story_id, tier=tier, kind=story["kind"], title=story["title"], url=story["url"], lang=story["lang"],
            event_type=story["event_type"], event_label=spec.get("label", "일반 뉴스"),
            published_at=from_iso(story["published_at"]), n_publishers=story["n_publishers"], best_tier=story["best_tier"],
            rumor=bool(analysis.get("rumor")), polarity=story["polarity"], impacts=shown, sources=sources[:8],
            n_publishers_override=int(analysis.get("coverage", 0) or 0), denied=bool(analysis.get("denied")),
            urgent=bool(analysis.get("urgent")), note=spec.get("note", ""),
            summary=rows[0]["summary"] if rows else "", extra=lead_extra, commentary=analysis.get("commentary", ""),
        )

    # ------------------------------------------------------------------ 즉시 알림 발송
    def dispatch_instant(self, notifier: Any, dry_run: bool = False) -> Dict[str, Any]:
        """pending/held 상태의 즉시 알림을 스토리 단위로 묶어 보낸다. 조용한 시간·쿨다운·일일 한도를 적용."""
        now = now_utc()
        quiet = in_quiet_hours(self.cfg, now)
        override = float(self.cfg.get("alerts.quiet_override_score", 90))
        cooldown_h = float(self.cfg.get("alerts.cooldown_hours", 1.5))
        escalate_delta = float(self.cfg.get("alerts.escalate_delta", 15))
        daily_cap = int(self.cfg.get("alerts.instant_daily_cap", 12))
        hold_max_h = float(self.cfg.get("alerts.hold_max_hours", 14))

        rows = list(self.store.alerts_by_status("pending", TIER_INSTANT)) + list(self.store.alerts_by_status("held", TIER_INSTANT))
        by_story: Dict[int, List[Any]] = {}
        for r in rows:
            by_story.setdefault(r["story_id"], []).append(r)

        result = {"sent": 0, "held": 0, "downgraded": 0, "failed": 0}
        sent_story_ids = set(
            r["story_id"] for r in self.store.alerts_between(now - timedelta(hours=24), now + timedelta(minutes=1), TIER_INSTANT, "sent")
        )
        sent_stories_today = len(sent_story_ids)

        # 점수 높은 스토리부터
        order = sorted(by_story.items(), key=lambda kv: -max(r["score"] for r in kv[1]))
        for sid, arows in order:
            try:
                self._dispatch_one(sid, arows, notifier, dry_run, now, quiet, override, cooldown_h, escalate_delta,
                                   daily_cap, hold_max_h, sent_story_ids, result)
            except Exception as e:      # 스토리 하나의 실패가 나머지 발송을 막지 않게 한다
                log.error("dispatch story %s failed: %s", sid, e)
                result["failed"] += 1
            self.store.commit()
        self.store.commit()
        return result

    def _dispatch_one(self, sid: int, arows: List[Any], notifier: Any, dry_run: bool, now: datetime, quiet: bool,
                      override: float, cooldown_h: float, escalate_delta: float, daily_cap: int, hold_max_h: float,
                      sent_story_ids: Set[int], result: Dict[str, Any]) -> None:
        sent_stories_today = len(sent_story_ids)
        for _once in (0,):
            top = max(arows, key=lambda r: r["score"])
            created = min(from_iso(r["created_at"]) for r in arows)
            if now - created > timedelta(hours=hold_max_h):
                for r in arows:
                    self.store.update_alert(r["id"], tier=TIER_DIGEST, status="queued")
                result["downgraded"] += 1
                return
            if quiet and top["score"] < override:
                for r in arows:
                    if r["status"] != "held":
                        self.store.update_alert(r["id"], status="held")
                result["held"] += 1
                return
            # 쿨다운: 같은 자산·같은 이벤트 유형으로 최근에 보냈고 점수가 크게 오르지 않았으면 다이제스트로.
            recent = self.store.last_sent(top["asset"], top["event_type"], now - timedelta(hours=cooldown_h))
            if recent is not None and recent["story_id"] != sid and top["score"] < recent["score"] + escalate_delta:
                for r in arows:
                    self.store.update_alert(r["id"], tier=TIER_DIGEST, status="queued")
                result["downgraded"] += 1
                return
            if sent_stories_today >= daily_cap and top["score"] < override:
                for r in arows:
                    self.store.update_alert(r["id"], tier=TIER_DIGEST, status="queued")
                result["downgraded"] += 1
                return
            sa = self.story_alert(sid, TIER_INSTANT)
            if sa is None:
                return
            if not dry_run and not sa.commentary:
                sa.commentary = self._commentary(sa)
            if dry_run:
                result.setdefault("preview", []).append(sa)
                return
            channels = notifier.send_instant(sa)
            if channels:
                for r in arows:
                    self.store.mark_alert(r["id"], "sent", ",".join(channels))
                result["sent"] += 1
                sent_story_ids.add(sid)
            else:
                result["failed"] += 1

    def _commentary(self, sa: StoryAlert) -> str:
        """선택형 LLM 해설(꺼져 있으면 빈 문자열). 실패해도 알림은 그대로 나간다."""
        try:
            from .enrich import Enricher

            text = Enricher(self.cfg, self.store).commentary(sa)
        except Exception as e:
            log.warning("enrich failed: %s", e)
            return ""
        if text:
            st = self.store.get_story(sa.story_id)
            try:
                analysis = json.loads(st["analysis"] or "{}") if st else {}
            except ValueError:
                analysis = {}
            analysis["commentary"] = text
            self.store.db.execute("UPDATE stories SET analysis=? WHERE id=?", (json.dumps(analysis, ensure_ascii=False), sa.story_id))
        return text

    # ------------------------------------------------------------------ 전체 실행
    def run(self, notifier: Any = None, only: Optional[Set[str]] = None, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
        run_id = self.store.start_run()
        ctx = RunContext(self.cfg, self.store, secrets=secrets.get)
        # 첫 실행(전역 기준선 없음)이면 전부 기준선으로만 저장한다. --only 실행은 전역 기준선으로 치지 않는다.
        seeding = self.store.kv_get("seeded") is None and not only
        items, stats = self.collect(ctx, only=only, force=force)
        # 수집기별로 적재해, '이번이 첫 수집인 수집기'에서만 나온 스토리는 알림 없이 기준선으로 둔다.
        touched: Set[int] = set()
        seed_ids: Set[int] = set()
        normal_ids: Set[int] = set()
        for _name, batch, first_time in getattr(self, "batches", [("", items, False)]):
            ids = self.ingest(batch)
            touched |= ids
            (seed_ids if first_time else normal_ids).update(ids)
        seeding_ids = seed_ids - normal_ids
        # 직전 실행이 수집 뒤 분석 전에 중단됐다면 채점 안 된 스토리가 남아 있다 → 함께 분석한다.
        orphan = set(self.store.unscored_story_ids(now_utc() - timedelta(days=2))) - touched
        reactions = self.current_reactions()
        analyzed = self.analyze(touched | orphan, reactions)
        instant = self.decide(analyzed, seeding=seeding, seeding_ids=seeding_ids)
        summary: Dict[str, Any] = {
            "collected": len(items), "stories_touched": len(touched), "collectors": stats,
            "instant_candidates": len(instant), "seeding": seeding, "notes": ctx.notes,
            "recovered_unscored": len(orphan), "baseline_only_stories": len(seeding_ids),
        }
        if seeding:
            self.store.kv_set("seeded", to_iso(now_utc()))
        if notifier is not None or dry_run:
            summary["dispatch"] = self.dispatch_instant(notifier, dry_run=dry_run)
            if dry_run:
                summary["dispatch"]["preview"] = [sa.title for sa in summary["dispatch"].get("preview", [])]
        self.store.finish_run(run_id, summary)
        return summary

    def _ref_prices(self, asset_id: str) -> Tuple[Optional[float], Optional[float]]:
        """알림을 만드는 시점의 종목·벤치마크 시세(사후 점검의 기준가). 시세가 없으면 None."""
        a = self.cfg.assets.get(asset_id)
        if not a:
            return None, None
        quotes = self.store.kv_get("quotes", {}) or {}
        q, b = quotes.get(a.get("symbol", "")) or {}, quotes.get(a.get("bench", "")) or {}
        try:
            fresh = now_utc() - from_iso(q["ts"]) <= timedelta(minutes=30)
        except (KeyError, ValueError):
            fresh = False
        if not fresh:
            return None, None
        return q.get("price"), b.get("price")

    def current_reactions(self) -> Dict[str, float]:
        """자산별 '오늘 초과수익 / 일간 변동성' (σ 단위). 시세 수집기가 kv 'quotes' 에 남긴 값으로 계산."""
        quotes = self.store.kv_get("quotes", {}) or {}
        out: Dict[str, float] = {}
        max_age = timedelta(minutes=float(self.cfg.get("reactions.max_quote_age_min", 90)))
        now = now_utc()
        for a in self.cfg.watched_assets():
            q = quotes.get(a.get("symbol", ""))
            if not q or q.get("change_pct") is None:
                continue
            try:
                if now - from_iso(q["ts"]) > max_age:
                    continue
            except (KeyError, ValueError):
                continue
            bench = quotes.get(a.get("bench", ""), {})
            abn = float(q["change_pct"]) - float(bench.get("change_pct") or 0.0)
            sig = self.scorer.sigma(a["id"])
            if sig > 0:
                out[a["id"]] = abn / sig
        return out
