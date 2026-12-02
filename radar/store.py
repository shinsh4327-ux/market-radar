"""SQLite 상태 저장소. 실행은 멱등이어야 하므로 모든 중복 판단을 여기서 한다."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .models import Impact, Item, from_iso, now_utc, to_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    tier INTEGER NOT NULL,
    publisher TEXT NOT NULL DEFAULT '',
    lang TEXT NOT NULL DEFAULT 'en',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}',
    story_id INTEGER
);
CREATE INDEX IF NOT EXISTS items_story ON items(story_id);
CREATE INDEX IF NOT EXISTS items_published ON items(published_at);

CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT 'en',
    tokens TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    published_at TEXT NOT NULL,
    n_items INTEGER NOT NULL DEFAULT 1,
    n_publishers INTEGER NOT NULL DEFAULT 1,
    best_tier INTEGER NOT NULL DEFAULT 4,
    event_type TEXT NOT NULL DEFAULT '',
    polarity REAL NOT NULL DEFAULT 0,
    entities TEXT NOT NULL DEFAULT '{}',
    max_score REAL NOT NULL DEFAULT 0,
    scored_at TEXT,
    analysis TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS stories_last_seen ON stories(last_seen);

CREATE TABLE IF NOT EXISTS impacts (
    story_id INTEGER NOT NULL,
    asset TEXT NOT NULL,
    score REAL NOT NULL,
    direction REAL NOT NULL,
    expected_move_pct REAL NOT NULL,
    confidence REAL NOT NULL,
    path TEXT NOT NULL,
    components TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (story_id, asset)
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    story_id INTEGER,
    asset TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0,
    direction REAL NOT NULL DEFAULT 0,
    expected_move_pct REAL NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at TEXT,
    channels TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    ref_price REAL,
    ref_bench REAL
);
CREATE INDEX IF NOT EXISTS alerts_created ON alerts(created_at);

CREATE TABLE IF NOT EXISTS outcomes (
    alert_id INTEGER NOT NULL,
    horizon_days INTEGER NOT NULL,
    ret REAL,
    bench_ret REAL,
    abn_ret REAL,
    measured_at TEXT NOT NULL,
    PRIMARY KEY (alert_id, horizon_days)
);

CREATE TABLE IF NOT EXISTS insider_tx (
    id INTEGER PRIMARY KEY,
    tx_key TEXT NOT NULL UNIQUE,
    market TEXT NOT NULL,
    asset TEXT NOT NULL,
    filer TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    is_officer INTEGER NOT NULL DEFAULT 0,
    is_director INTEGER NOT NULL DEFAULT 0,
    is_ten_pct INTEGER NOT NULL DEFAULT 0,
    tx_date TEXT NOT NULL,
    filed_at TEXT NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    shares REAL NOT NULL DEFAULT 0,
    price REAL NOT NULL DEFAULT 0,
    value REAL NOT NULL DEFAULT 0,
    holdings_after REAL,
    planned INTEGER NOT NULL DEFAULT 0,
    url TEXT NOT NULL DEFAULT '',
    extra TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS insider_asset_date ON insider_tx(asset, tx_date);

CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    close REAL NOT NULL,
    volume REAL,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS betas (
    asset TEXT NOT NULL,
    factor TEXT NOT NULL,
    beta REAL NOT NULL,
    tstat REAL NOT NULL,
    r2 REAL NOT NULL,
    n INTEGER NOT NULL,
    asof TEXT NOT NULL,
    PRIMARY KEY (asset, factor)
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary TEXT NOT NULL DEFAULT '{}'
);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def commit(self) -> None:
        self.db.commit()

    # ---- kv ----
    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), to_iso(now_utc())),
        )
        # 바로 커밋: 수집기가 긴 네트워크 작업 중에 쓰기 잠금을 쥐고 있지 않게 한다.
        self.db.commit()

    # ---- items ----
    def add_item(self, item: Item) -> Optional[int]:
        """새 항목이면 id, 이미 본 항목이면 None."""
        item.publisher = item.publisher or ""
        item.url = item.url or ""
        item.summary = item.summary or ""
        item.title = item.title or ""
        try:
            cur = self.db.execute(
                "INSERT INTO items(fingerprint,source,kind,tier,publisher,lang,title,summary,url,published_at,fetched_at,extra) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item.fingerprint(), item.source, item.kind, item.tier, item.publisher, item.lang,
                    item.title, item.summary, item.url, to_iso(item.published_at), to_iso(now_utc()),
                    json.dumps(_item_extra(item), ensure_ascii=False, default=str),
                ),
            )
        except sqlite3.IntegrityError as e:
            if "fingerprint" not in str(e):
                raise
            return None
        return int(cur.lastrowid)

    def set_item_story(self, item_id: int, story_id: int) -> None:
        self.db.execute("UPDATE items SET story_id=? WHERE id=?", (story_id, item_id))

    def story_items(self, story_id: int) -> List[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM items WHERE story_id=? ORDER BY tier ASC, published_at ASC", (story_id,)
        ).fetchall()

    # ---- stories ----
    def create_story(self, item: Item, tokens: Sequence[str]) -> int:
        now = to_iso(now_utc())
        cur = self.db.execute(
            "INSERT INTO stories(kind,title,lang,tokens,url,first_seen,last_seen,published_at,best_tier) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (item.kind, item.title, item.lang, " ".join(tokens), item.url, now, now, to_iso(item.published_at), item.tier),
        )
        return int(cur.lastrowid)

    def recent_stories(self, since: datetime, kind: Optional[str] = None) -> List[sqlite3.Row]:
        if kind:
            return self.db.execute(
                "SELECT * FROM stories WHERE last_seen>=? AND kind=? ORDER BY id DESC", (to_iso(since), kind)
            ).fetchall()
        return self.db.execute("SELECT * FROM stories WHERE last_seen>=? ORDER BY id DESC", (to_iso(since),)).fetchall()

    def get_story(self, story_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()

    def refresh_story_counts(self, story_id: int) -> None:
        """스토리에 묶인 항목 수·매체 수·최고 신뢰 등급을 다시 센다. 대표 제목은 가장 신뢰도 높은 최초 항목."""
        rows = self.db.execute(
            "SELECT title,url,tier,publisher,source,published_at,lang FROM items WHERE story_id=? ORDER BY tier ASC, published_at ASC",
            (story_id,),
        ).fetchall()
        if not rows:
            return
        pubs = set((r["publisher"] or r["source"]).strip().lower() for r in rows)
        best = rows[0]
        earliest = min(r["published_at"] for r in rows)
        self.db.execute(
            "UPDATE stories SET n_items=?, n_publishers=?, best_tier=?, title=?, url=?, lang=?, published_at=?, last_seen=? WHERE id=?",
            (len(rows), len(pubs), best["tier"], best["title"], best["url"], best["lang"], earliest, to_iso(now_utc()), story_id),
        )

    def update_story_analysis(
        self, story_id: int, event_type: str, polarity: float, entities: Dict[str, Any], max_score: float, analysis: Dict[str, Any]
    ) -> None:
        self.db.execute(
            "UPDATE stories SET event_type=?, polarity=?, entities=?, max_score=?, scored_at=?, analysis=? WHERE id=?",
            (
                event_type, polarity, json.dumps(entities, ensure_ascii=False), max_score, to_iso(now_utc()),
                json.dumps(analysis, ensure_ascii=False, default=str), story_id,
            ),
        )

    def similar_past_stories(self, event_type: str, since: datetime, exclude_id: int) -> List[sqlite3.Row]:
        return self.db.execute(
            "SELECT id,title,tokens,entities,first_seen,max_score FROM stories WHERE event_type=? AND first_seen>=? AND id<>? AND scored_at IS NOT NULL",
            (event_type, to_iso(since), exclude_id),
        ).fetchall()

    # ---- impacts ----
    def save_impacts(self, story_id: int, impacts: Iterable[Impact]) -> None:
        now = to_iso(now_utc())
        self.db.execute("DELETE FROM impacts WHERE story_id=?", (story_id,))
        for im in impacts:
            self.db.execute(
                "INSERT INTO impacts(story_id,asset,score,direction,expected_move_pct,confidence,path,components,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (story_id, im.asset, im.score, im.direction, im.expected_move_pct, im.confidence, im.path,
                 json.dumps(im.components, ensure_ascii=False), now),
            )

    def story_impacts(self, story_id: int) -> List[Impact]:
        rows = self.db.execute("SELECT * FROM impacts WHERE story_id=? ORDER BY score DESC", (story_id,)).fetchall()
        return [
            Impact(r["asset"], r["score"], r["direction"], r["expected_move_pct"], r["confidence"], r["path"], json.loads(r["components"]))
            for r in rows
        ]

    # ---- alerts ----
    def alert_exists(self, dedup_key: str) -> bool:
        return self.db.execute("SELECT 1 FROM alerts WHERE dedup_key=?", (dedup_key,)).fetchone() is not None

    def add_alert(self, dedup_key: str, **f: Any) -> Optional[int]:
        cols = ["dedup_key", "created_at"] + list(f.keys())
        vals = [dedup_key, to_iso(now_utc())] + list(f.values())
        try:
            cur = self.db.execute(
                "INSERT INTO alerts(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), vals
            )
        except sqlite3.IntegrityError:
            return None
        return int(cur.lastrowid)

    def get_alert(self, dedup_key: str) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM alerts WHERE dedup_key=?", (dedup_key,)).fetchone()

    def update_alert(self, alert_id: int, **f: Any) -> None:
        if not f:
            return
        sets = ",".join("%s=?" % k for k in f)
        self.db.execute("UPDATE alerts SET %s WHERE id=?" % sets, list(f.values()) + [alert_id])

    def alerts_by_status(self, status: str, tier: Optional[str] = None) -> List[sqlite3.Row]:
        if tier:
            return self.db.execute(
                "SELECT * FROM alerts WHERE status=? AND tier=? ORDER BY score DESC", (status, tier)
            ).fetchall()
        return self.db.execute("SELECT * FROM alerts WHERE status=? ORDER BY score DESC", (status,)).fetchall()

    def story_alerts(self, story_id: int) -> List[sqlite3.Row]:
        return self.db.execute("SELECT * FROM alerts WHERE story_id=? ORDER BY score DESC", (story_id,)).fetchall()

    def mark_alert(self, alert_id: int, status: str, channels: str = "") -> None:
        self.db.execute(
            "UPDATE alerts SET status=?, channels=?, sent_at=? WHERE id=?", (status, channels, to_iso(now_utc()), alert_id)
        )

    def alerts_between(self, start: datetime, end: datetime, tier: Optional[str] = None, status: Optional[str] = None) -> List[sqlite3.Row]:
        q = "SELECT * FROM alerts WHERE created_at>=? AND created_at<?"
        args: List[Any] = [to_iso(start), to_iso(end)]
        if tier:
            q += " AND tier=?"
            args.append(tier)
        if status:
            q += " AND status=?"
            args.append(status)
        return self.db.execute(q + " ORDER BY score DESC", args).fetchall()

    def count_sent_since(self, since: datetime, tier: str, asset: Optional[str] = None) -> int:
        q = "SELECT COUNT(*) c FROM alerts WHERE tier=? AND status='sent' AND sent_at>=?"
        args: List[Any] = [tier, to_iso(since)]
        if asset is not None:
            q += " AND asset=?"
            args.append(asset)
        return int(self.db.execute(q, args).fetchone()["c"])

    def last_sent(self, asset: str, event_type: str, since: datetime) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM alerts WHERE asset=? AND event_type=? AND status='sent' AND sent_at>=? ORDER BY sent_at DESC LIMIT 1",
            (asset, event_type, to_iso(since)),
        ).fetchone()

    # ---- insider ----
    def add_insider_tx(self, tx_key: str, **f: Any) -> bool:
        cols = ["tx_key"] + list(f.keys())
        vals = [tx_key] + [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in f.values()]
        try:
            self.db.execute(
                "INSERT INTO insider_tx(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), vals
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def insider_history(self, asset: str, since_date: str, filer: Optional[str] = None) -> List[sqlite3.Row]:
        q = "SELECT * FROM insider_tx WHERE asset=? AND tx_date>=?"
        args: List[Any] = [asset, since_date]
        if filer:
            q += " AND filer=?"
            args.append(filer)
        return self.db.execute(q + " ORDER BY tx_date ASC", args).fetchall()

    # ---- prices ----
    def upsert_prices(self, symbol: str, rows: Iterable[Tuple[str, float, Optional[float]]]) -> int:
        n = 0
        for d, close, vol in rows:
            self.db.execute(
                "INSERT INTO prices(symbol,date,close,volume) VALUES(?,?,?,?) "
                "ON CONFLICT(symbol,date) DO UPDATE SET close=excluded.close, volume=excluded.volume",
                (symbol, d, close, vol),
            )
            n += 1
        return n

    def price_series(self, symbol: str, limit: int = 400) -> List[Tuple[str, float, Optional[float]]]:
        rows = self.db.execute(
            "SELECT date,close,volume FROM prices WHERE symbol=? ORDER BY date DESC LIMIT ?", (symbol, limit)
        ).fetchall()
        return [(r["date"], r["close"], r["volume"]) for r in reversed(rows)]

    def price_on_or_after(self, symbol: str, date: str) -> Optional[Tuple[str, float]]:
        r = self.db.execute(
            "SELECT date,close FROM prices WHERE symbol=? AND date>=? ORDER BY date ASC LIMIT 1", (symbol, date)
        ).fetchone()
        return (r["date"], r["close"]) if r else None

    # ---- betas ----
    def save_betas(self, asset: str, rows: Iterable[Tuple[str, float, float, float, int]]) -> None:
        now = to_iso(now_utc())
        for factor, beta, tstat, r2, n in rows:
            self.db.execute(
                "INSERT INTO betas(asset,factor,beta,tstat,r2,n,asof) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(asset,factor) DO UPDATE SET beta=excluded.beta,tstat=excluded.tstat,r2=excluded.r2,n=excluded.n,asof=excluded.asof",
                (asset, factor, beta, tstat, r2, n, now),
            )

    def get_betas(self, asset: Optional[str] = None) -> List[sqlite3.Row]:
        if asset:
            return self.db.execute("SELECT * FROM betas WHERE asset=?", (asset,)).fetchall()
        return self.db.execute("SELECT * FROM betas").fetchall()

    # ---- runs / housekeeping ----
    def start_run(self) -> int:
        cur = self.db.execute("INSERT INTO runs(started_at) VALUES(?)", (to_iso(now_utc()),))
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, summary: Dict[str, Any]) -> None:
        self.db.execute(
            "UPDATE runs SET finished_at=?, summary=? WHERE id=?",
            (to_iso(now_utc()), json.dumps(summary, ensure_ascii=False, default=str), run_id),
        )
        self.db.commit()

    def unscored_story_ids(self, since: datetime, limit: int = 800) -> List[int]:
        """항목은 들어왔는데 아직 채점되지 않은 스토리(직전 실행이 수집 뒤 분석 전에 중단된 경우)."""
        rows = self.db.execute(
            "SELECT id FROM stories WHERE last_seen>=? AND scored_at IS NULL ORDER BY id DESC LIMIT ?", (to_iso(since), limit)
        ).fetchall()
        return [r["id"] for r in rows]

    def story_sent_instant(self, story_id: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM alerts WHERE story_id=? AND tier='instant' AND status='sent' LIMIT 1", (story_id,)
        ).fetchone() is not None

    def prune(self, keep_days: int = 120) -> None:
        """오래된 기사·스토리·실행 기록·일회성 kv 를 지운다. 발송된 알림과 그 스토리, 내부자 거래 이력은 남긴다."""
        cutoff = to_iso(now_utc() - timedelta(days=keep_days))
        keep = "SELECT story_id FROM alerts WHERE status='sent' AND story_id IS NOT NULL"
        self.db.execute("DELETE FROM items WHERE fetched_at<? AND (story_id IS NULL OR story_id NOT IN (%s))" % keep, (cutoff,))
        self.db.execute("DELETE FROM impacts WHERE story_id IN (SELECT id FROM stories WHERE last_seen<? AND id NOT IN (%s))" % keep, (cutoff,))
        self.db.execute("DELETE FROM alerts WHERE created_at<? AND status<>'sent'", (cutoff,))
        self.db.execute("DELETE FROM stories WHERE last_seen<? AND id NOT IN (%s)" % keep, (cutoff,))
        self.db.execute("DELETE FROM runs WHERE started_at<?", (cutoff,))
        self.db.execute(
            "DELETE FROM kv WHERE updated_at<? AND (key LIKE 'llm_calls:%' OR key LIKE 'feed_error:%' OR key LIKE 'notify_error:%')", (cutoff,)
        )
        self.db.commit()
        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        self.kv_set("last_prune_at", to_iso(now_utc()))


def _item_extra(item: Item) -> Dict[str, Any]:
    d = dict(item.extra)
    if item.assets_hint:
        d["assets_hint"] = list(item.assets_hint)
    if item.event_hint:
        d["event_hint"] = item.event_hint
    if item.polarity_hint is not None:
        d["polarity_hint"] = item.polarity_hint
    if item.magnitude_hint is not None:
        d["magnitude_hint"] = item.magnitude_hint
    return d


def row_item_extra(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        return json.loads(row["extra"])
    except ValueError:
        return {}


__all__ = ["Store", "row_item_extra", "from_iso"]
