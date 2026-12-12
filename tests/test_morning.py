"""The former morning trigger no longer imposes an execution window."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from archive import worker
from archive.budget import admit, has_room
from archive.core import ArchiveError, read_config, reserve


def recording(uid, day):
    return dict(id=uid, date=day, started_at=day+'T04:00:00+00:00', status='discovered', attempts=0)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = read_config()
        self.store = Mock()
        self.state = {'pilot_verified':True, 'vods':{}, 'last_check':{}}
        self.store.load.return_value = self.state
        self.youtube = Mock()
        self.rows = [recording('first','2026-10-20'),recording('second','2026-10-21')]

    def simulate(self, rows, mode='auto', vod_id=None):
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, GITHUB_EVENT_NAME='schedule', GITHUB_RUN_ID='456', GITHUB_RUN_ATTEMPT='1'), \
             patch('archive.worker.StateStore',return_value=self.store), \
             patch('archive.worker.YouTube',return_value=self.youtube) as login, \
             patch('archive.worker.discover',return_value=rows) as discover, \
             patch('archive.worker.transfer') as transfer, \
             patch('archive.worker.Path',return_value=Path(folder)/'report.json'), \
             patch('archive.worker.signal') as signals:
            worker.run(mode, vod_id)
            return login,discover,transfer

    def test_no_calendar_lock_and_no_youtube_access_for_idle_poll(self):
        self.state['last_daily_check']={'date':worker.utcnow().date().isoformat()}
        login,discover,transfer=self.simulate([],mode='daily')
        discover.assert_called_once()
        login.assert_not_called()
        transfer.assert_not_called()
        self.assertEqual(self.state['last_check']['eligible'],0)

    def test_ready_recordings_drain_oldest_first_with_one_login(self):
        login,_,transfer=self.simulate(self.rows[::-1])
        self.assertEqual([c.args[0]['id'] for c in transfer.call_args_list],['first','second'])
        login.assert_called_once()
        self.youtube.verify_channel.assert_called_once()

    def test_exact_request_does_not_drain_other_recordings(self):
        _,_,transfer=self.simulate(self.rows,vod_id='second')
        self.assertEqual([c.args[0]['id'] for c in transfer.call_args_list],['second'])

    def test_manual_pause_stays_in_force(self):
        self.state['budget_pause']={'reason':'hold'}
        login,discover,transfer=self.simulate(self.rows)
        for call in [login,discover,transfer]:
            call.assert_not_called()

    def test_uncapped_job_skips_usage_sweep_but_logs_runtime(self):
        with patch('archive.budget.sync_usage') as sync:
            self.assertTrue(admit(self.store,self.state,self.cfg))
            self.assertTrue(has_room(50000,self.cfg))
            sync.assert_not_called()
        month=reserve(self.state,'run',45,None)
        self.assertEqual(self.state['budget'][month]['run'],45)
        with self.assertRaises(ArchiveError):
            reserve(self.state,'run',45,None)

    def drain(self,remaining=2000):
        worker.drain(self.rows,self.rows,'auto',self.cfg,self.state,self.store,
                     self.youtube,lambda:None,time.monotonic()+remaining)

    def test_no_partial_start_near_deadline(self):
        with patch('archive.worker.transfer') as action:
            self.drain(99)
            action.assert_not_called()

    def test_local_source_error_does_not_starve_next_vod(self):
        self.youtube.recent_match.side_effect=[None,'already_there']
        with patch('archive.worker.read_kick_source',side_effect=ArchiveError('expired')), \
             self.assertRaisesRegex(ArchiveError,'1 source attempt'):
            self.drain()
        self.assertEqual(self.rows[0]['status'],'retry')
        self.assertEqual(self.rows[1]['status'],'existing_archive')
        self.youtube.upload.assert_not_called()

    def test_unconfirmed_upload_and_stale_state_stop_the_run(self):
        self.rows[0]['status']='retry'
        self.youtube.recent_match.side_effect=ArchiveError('API failure')
        with self.assertRaisesRegex(ArchiveError,'API failure'):
            self.drain()
        self.youtube.recent_match.assert_called_once()
        self.youtube.upload.assert_not_called()

    def test_ambiguous_outcome_reconciled_without_duplicate(self):
        self.rows[0].update(status='upload_unknown')
        self.state['vods']['first']=self.rows[0]
        self.youtube.recent_match.return_value=None
        _,_,transfer=self.simulate(self.rows)
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.args[0]['id'],'second')
        self.assertEqual(self.rows[0]['status'],'upload_unknown')
