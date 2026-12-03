"""클라우드 연쇄 실행 감시(radar/cloudwatch.py)와 요약 '보낸 것으로 표시' 테스트. 네트워크·gh 를 실제로 부르지 않는다."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import types
import unittest
from datetime import timedelta
from typing import Any, List
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import NOON, RadarTestCase  # noqa: E402
from radar import __main__ as M  # noqa: E402
from radar import cloudwatch as CW  # noqa: E402
from radar.models import to_iso  # noqa: E402


def run_row(minutes_ago: float, status: str = "completed") -> dict:
    return {"createdAt": to_iso(NOON - timedelta(minutes=minutes_ago)), "status": status}


class NeedsRestartTests(unittest.TestCase):
    def test_no_runs_at_all(self) -> None:
        self.assertTrue(CW.needs_restart([], NOON, 75))

    def test_recent_completed_run_is_alive(self) -> None:
        self.assertFalse(CW.needs_restart([run_row(40), run_row(70)], NOON, 75))
        self.assertFalse(CW.needs_restart([run_row(75)], NOON, 75))          # 경계 포함

    def test_old_completed_runs_mean_broken(self) -> None:
        self.assertTrue(CW.needs_restart([run_row(76), run_row(110)], NOON, 75))

    def test_any_unfinished_run_means_alive(self) -> None:
        for status in ("waiting", "queued", "in_progress", "pending", "requested"):
            self.assertFalse(CW.needs_restart([run_row(600, status), run_row(700)], NOON, 75), status)

    def test_unparseable_dates_are_ignored(self) -> None:
        self.assertTrue(CW.needs_restart([{"createdAt": "?", "status": "completed"}], NOON, 75))


class FakeGh:
    """gh 호출을 기록하고 정해 둔 결과를 돌려준다."""

    def __init__(self, runs: List[dict], list_rc: int = 0, start_rc: int = 0):
        self.runs, self.list_rc, self.start_rc = runs, list_rc, start_rc
        self.calls: List[List[str]] = []

    def __call__(self, args: List[str], **kw: Any) -> Any:
        self.calls.append(args[1:])
        if args[1:3] == ["run", "list"]:
            return types.SimpleNamespace(returncode=self.list_rc, stdout=json.dumps(self.runs), stderr="boom")
        return types.SimpleNamespace(returncode=self.start_rc, stdout="", stderr="denied")

    def started(self) -> int:
        return sum(1 for c in self.calls if c[:2] == ["workflow", "run"])


class CheckTests(RadarTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set("cloud.repo", "owner/repo")
        p = mock.patch.object(CW, "find_gh", lambda cfg: "/fake/gh")
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GITHUB_ACTIONS", None)

    def test_off_without_repo_or_inside_actions(self) -> None:
        gh = FakeGh([])
        self.set("cloud.repo", "")
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON), "off")
        self.set("cloud.repo", "owner/repo")
        os.environ["GITHUB_ACTIONS"] = "true"
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON), "off")
        self.assertEqual(gh.calls, [])

    def test_alive_chain_is_left_alone(self) -> None:
        gh = FakeGh([run_row(5, "waiting"), run_row(35)])
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON), "ok")
        self.assertEqual(gh.started(), 0)
        self.assertIn("--repo", gh.calls[0])
        self.assertIn("owner/repo", gh.calls[0])

    def test_broken_chain_is_restarted_once_and_throttled(self) -> None:
        gh = FakeGh([run_row(200), run_row(230)])
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON), "restarted")
        self.assertEqual(gh.started(), 1)
        self.assertEqual(gh.calls[-1], ["workflow", "run", "radar.yml", "--repo", "owner/repo"])
        # 10분 뒤 실행에서는 다시 묻지 않는다(30분에 한 번)
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON + timedelta(minutes=10)), "skipped")
        self.assertEqual(gh.started(), 1)
        # 30분이 지나면 다시 확인한다
        gh.runs = [run_row(-20, "waiting")]
        self.assertEqual(CW.check(self.cfg, self.store, gh, NOON + timedelta(minutes=31)), "ok")
        self.assertEqual(gh.started(), 1)

    def test_failures_are_reported_not_raised(self) -> None:
        self.assertTrue(CW.check(self.cfg, self.store, FakeGh([], list_rc=1), NOON).startswith("error:목록 조회 실패"))
        self.store.kv_set("cloud_watch_at", "")
        gh = FakeGh([run_row(500)], start_rc=1)
        self.assertTrue(CW.check(self.cfg, self.store, gh, NOON).startswith("error:재시작 실패"))

        def boom(args: List[str], **kw: Any) -> Any:
            raise OSError("no such file")

        self.store.kv_set("cloud_watch_at", "")
        self.assertTrue(CW.check(self.cfg, self.store, boom, NOON).startswith("error:"))

    def test_missing_gh(self) -> None:
        with mock.patch.object(CW, "find_gh", lambda cfg: None):
            self.assertEqual(CW.check(self.cfg, self.store, FakeGh([]), NOON), "error:gh 없음")


class MarkSentTests(RadarTestCase):
    def test_digest_mark_sent_sets_the_clock_without_sending(self) -> None:
        self.assertIsNone(self.store.kv_get("last_digest_at"))
        self.store.close()
        args = argparse.Namespace(dry_run=False, hours=None, title=None, mark_sent=True)
        out = io.StringIO()
        with mock.patch("radar.notify.Notifier", side_effect=AssertionError("발송하면 안 된다")), contextlib.redirect_stdout(out):
            self.assertEqual(M.cmd_digest(args, self.cfg), 0)
        self.assertIn("보낸 것으로 표시", out.getvalue())
        from radar.store import Store

        store = Store(self.cfg.db_path)
        self.addCleanup(store.close)
        self.assertIsNotNone(store.kv_get("last_digest_at"))


if __name__ == "__main__":
    unittest.main()
