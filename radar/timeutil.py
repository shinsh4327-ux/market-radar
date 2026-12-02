"""시간대·장 시간·조용한 시간."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Optional, Tuple
from zoneinfo import ZoneInfo

from .models import UTC

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")


def user_tz(cfg: Any) -> ZoneInfo:
    try:
        return ZoneInfo(cfg.get("timezone", "America/New_York"))
    except Exception:
        return ET


def _parse_hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def in_quiet_hours(cfg: Any, now: datetime) -> bool:
    q = cfg.get("alerts.quiet_hours", None)
    if not q or not q.get("enabled", True):
        return False
    local = now.astimezone(user_tz(cfg)).time()
    start, end = _parse_hm(q.get("start", "00:30")), _parse_hm(q.get("end", "07:00"))
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def fmt_local(cfg: Any, dt: datetime, with_kst: bool = True) -> str:
    """'11/27 14:05 ET (11/28 04:05 KST)'"""
    tz = user_tz(cfg)
    a = dt.astimezone(tz)
    s = "%s %s" % (a.strftime("%m/%d %H:%M"), a.tzname() or "")
    if with_kst and str(tz) != "Asia/Seoul":
        k = dt.astimezone(KST)
        s += " (%s KST)" % k.strftime("%m/%d %H:%M")
    return s.strip()


def ago(dt: datetime, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(UTC)
    sec = max(0, int((now - dt).total_seconds()))
    if sec < 90:
        return "방금"
    if sec < 3600:
        return "%d분 전" % (sec // 60)
    if sec < 86400:
        return "%d시간 전" % (sec // 3600)
    return "%d일 전" % (sec // 86400)


def market_open(market: str, now: Optional[datetime] = None) -> bool:
    """정규장 여부(공휴일은 반영하지 않는 근사). 'US' 09:30-16:00 ET, 'KR' 09:00-15:30 KST."""
    now = now or datetime.now(UTC)
    if market == "KR":
        l = now.astimezone(KST)
        return l.weekday() < 5 and time(9, 0) <= l.time() < time(15, 30)
    l = now.astimezone(ET)
    return l.weekday() < 5 and time(9, 30) <= l.time() < time(16, 0)


def us_extended_open(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(UTC)
    l = now.astimezone(ET)
    return l.weekday() < 5 and time(4, 0) <= l.time() < time(20, 0)


def local_date(market: str, dt: datetime) -> str:
    return dt.astimezone(KST if market == "KR" else ET).strftime("%Y-%m-%d")
