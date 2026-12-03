"""다이제스트(요약 메일): 지난 다이제스트 이후 기준 점수를 넘은 스토리를 점수순으로 묶어 보낸다.

예약 시각(기본 07:00, 17:30 현지)은 실행 때마다 확인한다. 맥이 자고 있어 놓친 경우 깨어난 뒤 첫 실행에서 보낸다.
"""
from __future__ import annotations

import html
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .collectors.prices import snapshot
from .models import from_iso, now_utc, to_iso
from .pipeline import TIER_DIGEST, TIER_INSTANT, Pipeline, StoryAlert
from .timeutil import KST, fmt_local, user_tz


def due_slot(cfg: Any, store: Any, now: Optional[datetime] = None) -> Optional[str]:
    """지금 보내야 할 다이제스트가 있으면 그 이름('07:00' 등), 없으면 None."""
    now = now or now_utc()
    tz = user_tz(cfg)
    local = now.astimezone(tz)
    last = store.kv_get("last_digest_at")
    last_dt = from_iso(last) if last else None
    times = cfg.get("digest.times", ["07:00", "17:30"])
    best: Optional[Tuple[datetime, str]] = None
    for t in times:
        h, m = t.split(":")
        slot = local.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        if slot > local:
            slot -= timedelta(days=1)
        if best is None or slot > best[0]:
            best = (slot, t)
    if best is None:
        return None
    slot_dt, name = best
    if last_dt is not None and last_dt >= slot_dt:
        return None
    # 놓친 슬롯은 깨어난 뒤 첫 실행에서 보낸다. 기본 14시간이면 다음 슬롯이 올 때까지(최대 13.5시간) 항상 유효하다.
    # 그보다 오래된 슬롯만 건너뛴다(값을 줄이면 늦은 요약을 생략하고 다음 슬롯에서 한꺼번에 보낸다).
    if local - slot_dt > timedelta(hours=float(cfg.get("digest.max_late_hours", 14))):
        return None
    return name


def next_slot(cfg: Any, now: Optional[datetime] = None) -> Optional[Tuple[datetime, str]]:
    """다가오는 가장 가까운 예약 시각 (시각, 이름). 예약이 없으면 None.

    클라우드는 약 30분에 한 번만 돌기 때문에, 예약 시각 직전의 실행이 이 값을 보고 그 시각까지 기다렸다가
    한 번 더 돈다(__main__.cmd_wait_slot). 그러지 않으면 요약이 최대 30분 늦게 나간다.
    """
    now = now or now_utc()
    local = now.astimezone(user_tz(cfg))
    best: Optional[Tuple[datetime, str]] = None
    for t in cfg.get("digest.times", ["07:00", "17:30"]):
        h, m = t.split(":")
        slot = local.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        if slot <= local:
            slot += timedelta(days=1)
        if best is None or slot < best[0]:
            best = (slot, t)
    return best


def collect_alerts(pipe: Pipeline, since: datetime, until: datetime) -> List[StoryAlert]:
    cfg, store = pipe.cfg, pipe.store
    rows = store.db.execute(
        "SELECT * FROM alerts WHERE created_at>=? AND created_at<? AND status IN ('queued','sent','seeded','held','pending') ORDER BY score DESC",
        (to_iso(since), to_iso(until)),
    ).fetchall()
    by_story: Dict[int, List[Any]] = {}
    for r in rows:
        if r["story_id"] is not None:
            by_story.setdefault(r["story_id"], []).append(r)
    max_items = int(cfg.get("alerts.digest_max_items", 12))
    max_per_asset = int(cfg.get("alerts.digest_max_per_asset", 3))
    scored: List[Tuple[float, StoryAlert]] = []
    for sid, arows in by_story.items():
        tier = TIER_INSTANT if any(r["tier"] == TIER_INSTANT and r["status"] == "sent" for r in arows) else TIER_DIGEST
        sa = pipe.story_alert(sid, tier)
        if sa is None:
            continue
        spec = cfg.event_types.get(sa.event_type, {})
        hl = float(spec.get("half_life_h", 48.0))
        age_h = max(0.0, (until - sa.published_at).total_seconds() / 3600.0)
        rank = sa.top.score * (0.5 ** (age_h / hl))
        scored.append((rank, sa))
    scored.sort(key=lambda t: -t[0])
    out: List[StoryAlert] = []
    per_asset: Dict[str, int] = {}
    for _, sa in scored:
        a = sa.top.asset
        if per_asset.get(a, 0) >= max_per_asset:
            continue
        per_asset[a] = per_asset.get(a, 0) + 1
        out.append(sa)
        if len(out) >= max_items:
            break
    return out


def upcoming_html(cfg: Any, store: Any) -> str:
    """매크로 수집기가 kv 'macro_upcoming' 에 남긴 일정."""
    ups = store.kv_get("macro_upcoming", []) or []
    now = now_utc()
    rows = []
    for u in ups:
        try:
            when = from_iso(u["when_utc"])
        except (KeyError, ValueError):
            continue
        if when < now - timedelta(hours=1) or when > now + timedelta(hours=40):
            continue
        rows.append(
            '<tr><td style="padding:3px 8px;white-space:nowrap;color:#57606a;">%s</td><td style="padding:3px 8px;">%s</td>'
            '<td style="padding:3px 8px;color:#57606a;">예상 %s · 이전 %s</td></tr>'
            % (html.escape(fmt_local(cfg, when)), html.escape(str(u.get("label", ""))),
               html.escape(str(u.get("consensus") or "-")), html.escape(str(u.get("previous") or "-")))
        )
    if not rows:
        return ""
    return (
        '<div style="font-size:14px;font-weight:700;margin:4px 0 6px;">다가오는 주요 지표</div>'
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;font-size:12px;margin:0 0 16px;">%s</table>' % "".join(rows[:10])
    )


def health_notes(cfg: Any, store: Any) -> List[str]:
    notes: List[str] = []
    now = now_utc()
    for r in store.db.execute("SELECT key,value FROM kv WHERE key LIKE 'last_error:%'").fetchall():
        v = (r["value"] or "").strip('"')
        if v:
            notes.append("%s 오류: %s" % (r["key"].split(":", 1)[1], v[:90]))
    if store.kv_get("kakao_needs_login"):
        notes.append("카카오 재로그인 필요: python3 -m radar setup-kakao")
    return notes


def send_digest(pipe: Pipeline, notifier: Any, title: Optional[str] = None, hours: Optional[float] = None, dry_run: bool = False) -> Dict[str, Any]:
    cfg, store = pipe.cfg, pipe.store
    now = now_utc()
    last = store.kv_get("last_digest_at")
    if hours is not None:
        since = now - timedelta(hours=hours)
    elif last:
        since = max(from_iso(last), now - timedelta(hours=36))
    else:
        since = now - timedelta(hours=24)
    alerts = collect_alerts(pipe, since, now)
    if title is None:
        local = now.astimezone(user_tz(cfg))
        part = "아침" if local.hour < 12 else "저녁"
        title = "마켓 레이더 %s 요약 (%s)" % (part, local.strftime("%m/%d"))
    snap = snapshot(cfg, store)
    notes = health_notes(cfg, store)
    extra = upcoming_html(cfg, store)
    result: Dict[str, Any] = {"title": title, "stories": len(alerts), "since": to_iso(since)}
    if dry_run:
        from .notify import render

        subject, body, text = render.digest_email(cfg, title, alerts, snap, notes, extra)
        result.update({"subject": subject, "html": body, "text": text})
        return result
    channels = notifier.send_digest(title, alerts, snap, notes, extra)
    result["channels"] = channels
    if channels:
        store.kv_set("last_digest_at", to_iso(now))
        store.db.execute(
            "UPDATE alerts SET status='digested' WHERE status IN ('queued','seeded') AND created_at<?", (to_iso(now),)
        )
        store.commit()
    return result
