import os
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from archive.worker import morning_slot, run


class MorningCheckTests(unittest.TestCase):
    def test_eastern_boundaries_and_daylight_saving(self):
        for instant, expected in [
            ("2026-12-01T10:29:59+00:00", None),
            ("2026-12-01T10:30:00+00:00", "2026-12-01"),
            ("2026-12-01T10:59:59+00:00", "2026-12-01"),
            ("2026-12-01T11:00:00+00:00", None),
            ("2026-11-29T18:48:53+00:00", None),
            ("2027-03-14T09:30:00+00:00", "2027-03-14"),
            ("2027-11-07T10:30:00+00:00", "2027-11-07"),
        ]:
            with self.subTest(instant=instant):
                self.assertEqual(morning_slot(datetime.fromisoformat(instant)), expected)

    def test_late_schedule_exits_before_state_or_network(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"), \
                patch("archive.worker.utcnow", return_value=datetime.fromisoformat("2026-11-29T18:48:53+00:00")), \
                patch("archive.worker.StateStore") as store:
            run("auto")
            store.assert_not_called()

    def test_stale_clock_request_cannot_claim_today(self):
        now = datetime.fromisoformat("2026-12-01T10:35:00+00:00")
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", CLOCK_MESSAGE="Morning archive check 2026-11-30"), \
                patch("archive.worker.utcnow", return_value=now), \
                patch("archive.worker.StateStore") as store:
            run("daily")
            store.assert_not_called()

    def test_all_daily_triggers_share_one_durable_claim(self):
        store = MagicMock()
        state = {}
        store.load.return_value = state
        now = datetime.fromisoformat("2026-12-01T10:35:00+00:00")
        with patch("archive.worker.StateStore", return_value=store), \
                patch("archive.worker.utcnow", return_value=now), \
                patch("archive.worker.admit", return_value=False) as admit:
            for event in ("push", "schedule", "workflow_dispatch"):
                with patch.dict(os.environ, GITHUB_EVENT_NAME=event, CLOCK_MESSAGE="Morning archive check 2026-12-01"):
                    run("daily")
        self.assertEqual(state["last_daily_check"]["date"], "2026-12-01")
        store.save.assert_called_once_with(state)
        admit.assert_called_once()
