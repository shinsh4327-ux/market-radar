"""뉴스 수집기: 일반 RSS, 구글 뉴스 RSS(종목·테마 검색), 야후 파이낸스 검색 JSON."""
from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from .. import net
from ..analyze.text import detect_lang, strip_html, strip_publisher_tail
from ..models import KIND_NEWS, UTC, Item, from_iso, to_iso
from .base import Collector, RunContext
from .feeds import parse_feed

_TIER_INDEX: Dict[int, Dict[str, int]] = {}


def publisher_tier(cfg: Any, publisher: str, url: str = "", lang: str = "en", default: Optional[int] = None) -> int:
    """매체명 또는 도메인으로 신뢰 등급(1..5)을 찾는다."""
    idx = getattr(cfg, "_tier_index", None)
    if idx is None:
        idx = {}
        for tier, names in (cfg.sources.get("publisher_tiers") or {}).items():
            for n in names:
                idx[n.strip().lower()] = int(tier)
        try:
            cfg._tier_index = idx
        except AttributeError:
            pass
    p = (publisher or "").strip().lower()
    if p in idx:
        return idx[p]
    host = ""
    if url:
        try:
            host = urllib.parse.urlsplit(url).netloc.lower()
        except ValueError:
            host = ""
        if host.startswith("www."):
            host = host[4:]
        if host in idx:
            return idx[host]
        parts = host.split(".")
        for i in range(1, max(1, len(parts) - 1)):
            if ".".join(parts[i:]) in idx:
                return idx[".".join(parts[i:])]
    if default is not None:
        return default
    return int((cfg.sources.get("default_tier") or {}).get(lang, 4))


class RssCollector(Collector):
    """config/sources.json 의 rss_feeds 전부. 피드별 interval_min 을 따로 지킨다."""

    name = "rss"
    interval_min = 5

    def collect(self, ctx: RunContext) -> List[Item]:
        out: List[Item] = []
        max_age = timedelta(days=float(ctx.cfg.get("ingest.max_age_days", 5)))
        failures = 0
        for feed in ctx.cfg.sources.get("rss_feeds", []):
            fid = feed["id"]
            every = int(feed.get("interval_min", self.interval_min))
            last = ctx.store.kv_get("feed_last:" + fid)
            if last and every > self.interval_min:
                try:
                    if ctx.now - from_iso(last) < timedelta(minutes=every) - timedelta(seconds=45):
                        continue
                except ValueError:
                    pass
            try:
                resp = net.fetch(feed["url"], timeout=15, retries=1)
                entries = parse_feed(resp.body, feed.get("naive_tz", "UTC"))
            except Exception as e:  # 피드 하나의 실패는 넘어간다
                failures += 1
                ctx.store.kv_set("feed_error:" + fid, "%s %s" % (to_iso(ctx.now), str(e)[:200]))
                continue
            ctx.store.kv_set("feed_last:" + fid, to_iso(ctx.now))
            ctx.store.kv_set("feed_error:" + fid, "")
            for e in entries:
                pub_at = e["published"]
                if pub_at is None or ctx.now - pub_at > max_age:
                    continue
                title = strip_html(e["title"])
                lang = feed.get("lang") or detect_lang(title)
                publisher = feed.get("publisher", "")
                out.append(Item(
                    source="rss:" + fid, kind=KIND_NEWS, title=title, url=e["link"] or e["id"], published_at=pub_at,
                    summary=strip_html(e["summary"])[:600], lang=lang,
                    tier=int(feed.get("tier") or publisher_tier(ctx.cfg, publisher, e["link"], lang)),
                    publisher=publisher, assets_hint=list(feed.get("hints", [])), event_hint=feed.get("event_hint", ""),
                    uid=e["id"] or e["link"],
                ))
        total = len(ctx.cfg.sources.get("rss_feeds", []))
        if total and failures >= max(3, total // 2):
            ctx.warn("RSS 피드 %d/%d개 실패" % (failures, total))
        return out


class GoogleNewsCollector(Collector):
    """구글 뉴스 RSS 검색. 관심 종목별(제목 일치) + 테마 질의. 보도 매체 수 집계의 주 원천."""

    name = "google_news"
    interval_min = 10
    BASE = "https://news.google.com/rss/search"

    def _queries(self, ctx: RunContext) -> List[Dict[str, Any]]:
        g = ctx.cfg.sources.get("google_news", {})
        qs: List[Dict[str, Any]] = []
        if g.get("per_asset", True):
            for a in ctx.cfg.watched_assets():
                nq = a.get("news_queries", {})
                en = nq.get("en") or ('intitle:"%s"' % a["name"] if a.get("name") else "")
                ko = nq.get("ko") or ("intitle:%s" % a["name_ko"].replace(" ", "") if a.get("name_ko") else "")
                if en:
                    qs.append({"q": en, "lang": "en", "hints": [a["id"]], "asset": a["id"]})
                if ko and a.get("name_ko") != a.get("name"):
                    qs.append({"q": ko, "lang": "ko", "hints": [a["id"]], "asset": a["id"]})
        qs.extend(g.get("theme_queries", []))
        return qs

    def collect(self, ctx: RunContext) -> List[Item]:
        g = ctx.cfg.sources.get("google_news", {})
        window = g.get("window", "1d")
        max_age = timedelta(hours=float(ctx.cfg.get("collectors.google_news.max_age_hours", 30)))
        out: List[Item] = []
        failures = 0
        queries = self._queries(ctx)
        for q in queries:
            lang = q.get("lang", "en")
            params = {"q": "%s when:%s" % (q["q"], window)}
            if lang == "ko":
                params.update({"hl": "ko", "gl": "KR", "ceid": "KR:ko"})
            else:
                params.update({"hl": "en-US", "gl": "US", "ceid": "US:en"})
            url = self.BASE + "?" + urllib.parse.urlencode(params)
            try:
                entries = parse_feed(net.fetch(url, timeout=15, retries=1).body)
            except net.FetchError as e:
                failures += 1
                if e.status in (429, 503):
                    ctx.warn("구글 뉴스가 요청을 제한함(HTTP %s) — 이번 주기는 중단" % e.status)
                    break
                continue
            except Exception:
                failures += 1
                continue
            for e in entries:
                pub_at = e["published"]
                if pub_at is None or ctx.now - pub_at > max_age:
                    continue
                publisher = q.get("publisher") or e.get("source") or ""
                title = strip_publisher_tail(strip_html(e["title"]), e.get("source") or "")
                if not publisher and " - " in title:
                    title, publisher = title.rsplit(" - ", 1)
                tier = int(q.get("tier") or publisher_tier(ctx.cfg, publisher, e.get("source_url", ""), lang))
                out.append(Item(
                    source="google_news", kind=KIND_NEWS, title=title, url=e["link"], published_at=pub_at,
                    summary="", lang=lang, tier=tier, publisher=publisher, assets_hint=list(q.get("hints", [])),
                    uid=e["id"] or e["link"],
                ))
        if queries and failures >= max(3, len(queries) // 2):
            ctx.warn("구글 뉴스 질의 %d/%d개 실패" % (failures, len(queries)))
        return out


class YahooNewsCollector(Collector):
    """야후 파이낸스 검색 JSON의 뉴스 블록. 매체명과 relatedTickers 가 붙어 미국 종목에 좋다."""

    name = "yahoo_news"
    interval_min = 5
    URL = "https://query1.finance.yahoo.com/v1/finance/search"

    def collect(self, ctx: RunContext) -> List[Item]:
        out: List[Item] = []
        max_age = timedelta(hours=float(ctx.cfg.get("collectors.yahoo_news.max_age_hours", 48)))
        overrides = (ctx.cfg.sources.get("yahoo_news") or {}).get("queries", {})
        failures = 0
        assets = ctx.cfg.watched_assets()
        for a in assets:
            if a.get("market") not in ("US", "KR"):
                continue
            q = overrides.get(a["id"]) or (a.get("symbol") if a.get("market") == "US" else a.get("name"))
            if not q:
                continue
            url = self.URL + "?" + urllib.parse.urlencode({"q": q, "newsCount": 20, "quotesCount": 0})
            try:
                j = net.get_json(url, timeout=15, retries=1)
            except net.FetchError as e:
                failures += 1
                if e.status == 429:
                    ctx.warn("야후 뉴스가 요청을 제한함(429) — 이번 주기는 중단")
                    break
                continue
            except Exception:
                failures += 1
                continue
            sym = a.get("symbol", "")
            for n in j.get("news", []) or []:
                ts = n.get("providerPublishTime")
                if not ts or n.get("type") not in (None, "STORY"):
                    continue
                pub_at = datetime.fromtimestamp(int(ts), UTC)
                if ctx.now - pub_at > max_age:
                    continue
                related = n.get("relatedTickers") or []
                hints = [a["id"]] if (sym and sym in related) else []
                # 관련 티커에 든 다른 관심 종목도 힌트로
                for b in assets:
                    if b["id"] != a["id"] and b.get("symbol") in related and b["id"] not in hints:
                        hints.append(b["id"])
                publisher = n.get("publisher") or ""
                out.append(Item(
                    source="yahoo_news", kind=KIND_NEWS, title=n.get("title", ""), url=n.get("link", ""), published_at=pub_at,
                    lang="en", tier=publisher_tier(ctx.cfg, publisher, n.get("link", ""), "en"), publisher=publisher,
                    assets_hint=hints, uid=n.get("uuid", "") or n.get("link", ""),
                ))
        if assets and failures >= max(3, len(assets) // 2):
            ctx.warn("야후 뉴스 질의 %d개 실패" % failures)
        return out
