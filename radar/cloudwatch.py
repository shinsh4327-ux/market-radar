"""클라우드 연쇄 실행 감시(맥 쪽).

클라우드 워크플로는 실행이 끝날 때마다 다음 실행을 스스로 걸어 둔다(.github/workflows/radar.yml).
그 고리가 끊기면(다음 실행을 거는 호출이 실패하는 등) 아무도 다시 시작해 주지 않으므로, 맥이 깨어 있을 때
가끔 들여다보고 끊겨 있으면 한 번 수동 실행을 건다. 맥이 자는 동안에는 워크플로의 보조 예약(schedule)이 같은 일을 한다.

- settings 의 cloud.repo("소유자/저장소")가 비어 있으면 아무것도 하지 않는다.
- GitHub CLI(gh)가 로그인된 상태여야 한다. 없거나 실패하면 조용히 넘어간다(레이더 실행에는 영향 없음).
- GitHub Actions 안에서는 돌지 않는다(워크플로가 직접 한다).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from typing import Any, Callable, List, Optional, Sequence

from .models import from_iso, now_utc, to_iso

log = logging.getLogger("radar.cloudwatch")


def find_gh(cfg: Any) -> Optional[str]:
    local = os.path.join(cfg.root, "tools", "gh")
    if os.access(local, os.X_OK):
        return local
    return shutil.which("gh")


def needs_restart(runs: Sequence[dict], now: datetime, max_gap_minutes: float) -> bool:
    """최근 실행 목록을 보고 연쇄가 끊겼는지 판단한다.

    끝나지 않은 실행(대기·실행 중)이 하나라도 있으면 살아 있는 것이다. 모두 끝났는데 가장 최근 실행이
    max_gap_minutes 보다 오래됐으면(또는 실행이 하나도 없으면) 끊긴 것으로 본다.
    """
    newest: Optional[datetime] = None
    for r in runs:
        if r.get("status") != "completed":
            return False
        try:
            t = from_iso(str(r.get("createdAt", "")))
        except ValueError:
            continue
        if newest is None or t > newest:
            newest = t
    if newest is None:
        return True
    return now - newest > timedelta(minutes=max_gap_minutes)


def check(cfg: Any, store: Any, run_cmd: Optional[Callable[..., Any]] = None, now: Optional[datetime] = None) -> str:
    """'off' | 'skipped' | 'ok' | 'restarted' | 'error:<이유>' 를 돌려준다."""
    repo = (cfg.get("cloud.repo", "") or "").strip()
    if not repo or os.environ.get("GITHUB_ACTIONS"):
        return "off"
    now = now or now_utc()
    last = store.kv_get("cloud_watch_at")
    every = float(cfg.get("cloud.check_every_minutes", 30))
    if last:
        try:
            if now - from_iso(last) < timedelta(minutes=every):
                return "skipped"
        except ValueError:
            pass
    gh = find_gh(cfg)
    if not gh:
        return "error:gh 없음"
    run_cmd = run_cmd or subprocess.run
    workflow = cfg.get("cloud.workflow", "radar.yml")
    store.kv_set("cloud_watch_at", to_iso(now))
    try:
        r = run_cmd([gh, "run", "list", "--repo", repo, "--workflow", workflow, "--limit", "10", "--json", "createdAt,status"],
                    capture_output=True, text=True, timeout=25)
        if r.returncode != 0:
            return "error:목록 조회 실패(%s)" % (r.stderr or "").strip()[:120]
        runs: List[dict] = json.loads(r.stdout or "[]")
        if not needs_restart(runs, now, float(cfg.get("cloud.max_gap_minutes", 75))):
            return "ok"
        r = run_cmd([gh, "workflow", "run", workflow, "--repo", repo], capture_output=True, text=True, timeout=25)
        if r.returncode != 0:
            return "error:재시작 실패(%s)" % (r.stderr or "").strip()[:120]
        store.kv_set("cloud_restarted_at", to_iso(now))
        log.warning("cloud chain was broken; restarted %s on %s", workflow, repo)
        return "restarted"
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return "error:%s" % str(e)[:120]
