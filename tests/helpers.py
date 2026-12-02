"""테스트 공용 도구 (표준 라이브러리만, 네트워크·키체인·실제 data/ 디렉터리 접근 없음).

- make_cfg(): 저장소의 config/*.json 을 그대로 읽는 실제 Config. data_dir 만 임시 디렉터리로 돌리고,
  개인 덮어쓰기(config/settings.local.json)가 있더라도 무시해 결과가 기기마다 달라지지 않게 한다.
- freeze_time(): radar 패키지 안의 모든 now_utc 참조를 고정한다(모듈마다 이름으로 import 해 쓰기 때문).
- RadarTestCase: 임시 sqlite + Config + 비밀값 격리(secrets.get 이 키체인을 건드리지 않게)를 묶은 기반 클래스.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from radar import secrets as radar_secrets  # noqa: E402
from radar.analyze.events import GENERAL  # noqa: E402
from radar.analyze.impact import StoryContext  # noqa: E402
from radar.config import Config, _deep_merge  # noqa: E402
from radar.models import KIND_NEWS, TIER_WIRE, Item  # noqa: E402
from radar.store import Store  # noqa: E402

UTC = timezone.utc
CONFIG_DIR = os.path.join(REPO, "config")

# 2026-11-18(수) 15:00 UTC = 10:00 ET(조용한 시간 아님, 미국 정규장 중) = 11/19 00:00 KST
NOON = datetime(2026, 11, 18, 15, 0, 0, tzinfo=UTC)


def base_settings() -> Dict[str, Any]:
    with open(os.path.join(CONFIG_DIR, "settings.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def make_cfg(data_dir: str, overrides: Optional[Dict[str, Any]] = None) -> Config:
    cfg = Config(config_dir=CONFIG_DIR, data_dir=data_dir)
    settings = base_settings()          # settings.local.json 의 개인 설정은 테스트에서 쓰지 않는다
    if overrides:
        settings = _deep_merge(settings, overrides)
    cfg.settings = copy.deepcopy(settings)
    return cfg


@contextlib.contextmanager
def freeze_time(dt: datetime) -> Iterator[None]:
    """radar.* 모듈에 들어 있는 now_utc 를 모두 dt 로 고정."""
    with contextlib.ExitStack() as stack:
        for name, mod in list(sys.modules.items()):
            if mod is None or not (name == "radar" or name.startswith("radar.")):
                continue
            if "now_utc" in getattr(mod, "__dict__", {}):
                stack.enter_context(mock.patch.object(mod, "now_utc", lambda: dt))
        yield


class FakeSecrets:
    """secrets.get 대체: 딕셔너리에서만 읽는다(환경변수·키체인·파일을 보지 않는다)."""

    def __init__(self, values: Optional[Dict[str, str]] = None):
        self.values: Dict[str, str] = dict(values or {})

    def get(self, name: str) -> Optional[str]:
        return self.values.get(name)


class RadarTestCase(unittest.TestCase):
    """임시 디렉터리 + 실제 Config + 임시 sqlite Store + 비밀값 격리."""

    settings_overrides: Dict[str, Any] = {}

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="radar-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = make_cfg(self.tmp, self.settings_overrides)
        self.store = Store(os.path.join(self.tmp, "radar.sqlite"))
        self.addCleanup(self._close_store)
        self.secrets = FakeSecrets()
        p = mock.patch.object(radar_secrets, "get", self.secrets.get)
        p.start()
        self.addCleanup(p.stop)

    def _close_store(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass

    def set(self, dotted: str, value: Any) -> None:
        """cfg.settings 의 점 표기 키를 테스트 안에서 바꾼다."""
        cur = self.cfg.settings
        parts = dotted.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = value


_seq = [0]


def news(
    title: str,
    publisher: str = "Reuters",
    source: str = "rss",
    url: Optional[str] = None,
    at: Optional[datetime] = None,
    lang: Optional[str] = None,
    tier: int = TIER_WIRE,
    summary: str = "",
    hints: Sequence[str] = (),
    kind: str = KIND_NEWS,
    **kw: Any
) -> Item:
    """뉴스 Item 을 만든다. url 을 안 주면 매체별 고유 URL 을 지어낸다."""
    _seq[0] += 1
    if lang is None:
        lang = "ko" if any("가" <= ch <= "힣" for ch in title) else "en"
    if url is None:
        url = "https://%s.example.com/a/%d" % ("".join(ch for ch in publisher.lower() if ch.isalnum()) or "pub", _seq[0])
    return Item(
        source=source, kind=kind, title=title, url=url, published_at=at or datetime.now(UTC),
        summary=summary, lang=lang, tier=tier, publisher=publisher, assets_hint=list(hints), **kw
    )


def story_ctx(story_id: int = 1, title: str = "t", published_at: Optional[datetime] = None, **kw: Any) -> StoryContext:
    kw.setdefault("kind", KIND_NEWS)
    kw.setdefault("event_type", GENERAL)
    kw.setdefault("type_certainty", 1.0)
    kw.setdefault("polarity", 1.0)
    kw.setdefault("polarity_confidence", 0.8)
    kw.setdefault("entities", {"assets": {}, "sectors": {}, "factors": {}})
    return StoryContext(story_id=story_id, title=title, published_at=published_at or datetime.now(UTC), **kw)


def ents(assets: Optional[Dict[str, float]] = None, sectors: Optional[Dict[str, float]] = None, factors: Optional[Dict[str, float]] = None) -> Dict[str, Dict[str, float]]:
    return {"assets": dict(assets or {}), "sectors": dict(sectors or {}), "factors": dict(factors or {})}


class FakeNotifier:
    """Pipeline.dispatch_instant 가 부르는 send_instant 만 흉내 낸다."""

    def __init__(self, channels: Sequence[str] = ("email",)):
        self.channels = list(channels)
        self.sent: List[Any] = []

    def send_instant(self, sa: Any) -> List[str]:
        self.sent.append(sa)
        return list(self.channels)

    @property
    def titles(self) -> List[str]:
        return [sa.title for sa in self.sent]


def business_days(n: int, end: date = date(2026, 11, 17)) -> List[str]:
    """end 를 마지막 날로 하는 n 개의 평일(YYYY-MM-DD, 오름차순)."""
    out: List[str] = []
    d = end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return list(reversed(out))


def closes_from_returns(rets_pct: Sequence[float], start: float = 100.0) -> List[float]:
    """일간 수익률(%) n 개 → 종가 n+1 개."""
    out = [start]
    for r in rets_pct:
        out.append(out[-1] * (1.0 + r / 100.0))
    return out


def insert_series(store: Store, symbol: str, dates: Sequence[str], closes: Sequence[float]) -> None:
    assert len(dates) == len(closes), (len(dates), len(closes))
    store.upsert_prices(symbol, [(d, float(c), None) for d, c in zip(dates, closes)])
    store.commit()


def gauss_series(seed: int, n: int, sd: float = 1.0) -> List[float]:
    rnd = random.Random(seed)
    return [rnd.gauss(0.0, sd) for _ in range(n)]


def fmt_table(rows: Sequence[Sequence[Any]], header: Sequence[str]) -> str:
    cols = [list(map(str, c)) for c in zip(*([header] + [list(r) for r in rows]))]
    widths = [max(_disp_len(x) for x in c) for c in cols]
    lines = []
    for r in [header] + [list(r) for r in rows]:
        lines.append(" | ".join(str(x) + " " * (w - _disp_len(str(x))) for x, w in zip(r, widths)))
        if r is header or r == list(header):
            lines.append("-+-".join("-" * w for w in widths))
    return "\n".join(lines)


def _disp_len(s: str) -> int:
    # 한글은 터미널에서 두 칸
    return sum(2 if "ᄀ" <= ch <= "힣" or "＀" <= ch <= "￯" else 1 for ch in str(s))


# ---------------------------------------------------------------------------
# 파이프라인·알림 테스트용 조립 도구
# ---------------------------------------------------------------------------
from radar.models import Impact  # noqa: E402


def cycle(pipe: Any, items: Sequence[Item], notifier: Any = None, seeding: bool = False,
          reactions: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """ingest → analyze → decide → (notifier 가 있으면) dispatch_instant 한 바퀴."""
    touched = pipe.ingest(list(items))
    analyzed = pipe.analyze(touched, reactions)
    instant = pipe.decide(analyzed, seeding=seeding)
    out: Dict[str, Any] = {"touched": touched, "analyzed": analyzed, "instant": instant, "dispatch": None}
    if notifier is not None:
        out["dispatch"] = pipe.dispatch_instant(notifier)
    return out


def alert_rows(store: Store, story_id: Optional[int] = None) -> List[Dict[str, Any]]:
    q = "SELECT * FROM alerts"
    args: Tuple[Any, ...] = ()
    if story_id is not None:
        q += " WHERE story_id=?"
        args = (story_id,)
    return [dict(r) for r in store.db.execute(q + " ORDER BY story_id, score DESC, asset", args).fetchall()]


def alert_for(store: Store, story_id: int, asset: str) -> Optional[Dict[str, Any]]:
    r = store.get_alert("%d:%s" % (story_id, asset))
    return dict(r) if r is not None else None


def make_impact(asset: str, score: float, direction: float = 1.0, move: float = 2.0, conf: float = 0.8,
                path: str = "직접 언급", **components: float) -> Impact:
    comp = {"base": 0.7, "relevance": 1.0, "novelty": 1.0, "credibility": 0.9, "corroboration": 1.0,
            "market_conf": 1.0, "decay": 1.0, "pending": 1.0}
    comp.update(components)
    return Impact(asset=asset, score=score, direction=direction, expected_move_pct=move, confidence=conf, path=path, components=comp)


def make_story_alert(title: str, impacts: Sequence[Impact], tier: str = "instant", **kw: Any) -> Any:
    from radar.pipeline import StoryAlert

    kw.setdefault("story_id", 1)
    kw.setdefault("kind", KIND_NEWS)
    kw.setdefault("url", "https://example.com/a/1")
    kw.setdefault("lang", "ko")
    kw.setdefault("event_type", "earnings")
    kw.setdefault("event_label", "실적 발표")
    kw.setdefault("published_at", NOON - timedelta(minutes=30))
    kw.setdefault("n_publishers", 3)
    kw.setdefault("best_tier", 2)
    kw.setdefault("rumor", False)
    kw.setdefault("polarity", 1.0)
    kw.setdefault("sources", [("Reuters", "https://example.com/a/1")])
    return StoryAlert(title=title, tier=tier, impacts=list(impacts), **kw)
