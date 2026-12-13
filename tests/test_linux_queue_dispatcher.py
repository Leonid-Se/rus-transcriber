"""Synthetic dispatcher checks; no real tasks or data are launched."""
import contextlib
import unittest
from unittest import mock

import linux_queue_dispatcher as dispatcher
import buildinfo
from pathlib import Path


class DispatcherTests(unittest.TestCase):
    def test_mismatched_data_directory_is_refused_before_queue_access(self):
        with mock.patch.object(buildinfo, 'verify_application_start'), \
             mock.patch.object(buildinfo, 'application_data_directory', return_value=Path('expected')), \
             mock.patch.object(dispatcher.linux_queue_fs, 'open_queue') as opened:
            with self.assertRaises(ValueError):
                dispatcher.serve('other', 'other/jobs')
        opened.assert_not_called()

    def test_limit_read_and_dispatch_are_inside_allocation_lock(self):
        held = []
        @contextlib.contextmanager
        def lock():
            held.append(True)
            try:
                yield
            finally:
                held.pop()
        def load():
            self.assertTrue(held)
            return {'max_heavy_jobs': 3}
        def dispatch(*args):
            self.assertTrue(held)
            self.assertEqual(args[1], 3)
            return 'synthetic'
        with mock.patch.object(dispatcher, 'dispatch_once', side_effect=dispatch):
            self.assertEqual(dispatcher.schedule_once('journal', '/data', '/jobs', load, lock()), 'synthetic')
        self.assertEqual(held, [])

    def test_finished_runner_abandons_only_unstarted_claim(self):
        journal = mock.Mock()
        alive = mock.Mock()
        alive.poll.return_value = None
        finished = mock.Mock()
        finished.poll.return_value = 1
        self.assertEqual(dispatcher.collect_children(journal, [('a', 'one', alive), ('b', 'two', finished)]),
                         [('a', 'one', alive)])
        journal.abandon_unstarted.assert_called_once_with('b', 'two')

    def test_unreadable_finished_child_does_not_stop_dispatcher(self):
        journal = mock.Mock()
        journal.abandon_unstarted.side_effect = ValueError('synthetic corruption')
        child = mock.Mock()
        child.poll.return_value = 1
        self.assertEqual(dispatcher.collect_children(journal, [('bad', 'token', child)]), [])

    def test_idle_release_checks_work_under_journal_lock(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal.has_work_locked.return_value = True
        with mock.patch.object(dispatcher.os, 'close') as close:
            self.assertFalse(dispatcher.release_if_idle(journal, 42))
            close.assert_not_called()
            journal.has_work_locked.return_value = False
            self.assertTrue(dispatcher.release_if_idle(journal, 42))
            close.assert_called_once_with(42)

    def test_limit_no_claim_means_no_process(self):
        journal = mock.Mock()
        journal.claim_next.return_value = None
        spawn = mock.Mock()
        self.assertIsNone(dispatcher.dispatch_once(journal, 1, '/data', '/data/jobs', spawn))
        spawn.assert_not_called()

    def test_runner_receives_claim_token_at_process_creation(self):
        journal = mock.Mock(fd=42)
        with mock.patch.object(dispatcher.linux_queue_fs, 'create_new_file'), \
             mock.patch.object(dispatcher.linux_queue_fs, 'open_existing_file', return_value=43), \
             mock.patch.object(dispatcher.os, 'close'), \
             mock.patch.object(dispatcher.subprocess, 'Popen') as spawn:
            dispatcher._start_runner(journal, 'job', 'secret-test-token', '/data', '/data/jobs')
        self.assertEqual(spawn.call_args.kwargs['env']['RUS_TRANSCRIBER_QUEUE_TOKEN'], 'secret-test-token')

    def test_claim_starts_one_process_and_spawn_failure_is_interrupted(self):
        journal = mock.Mock()
        journal.claim_next.return_value = ('job', {'state': 'starting'})
        spawn = mock.Mock(return_value='synthetic-process')
        job_id, token, child = dispatcher.dispatch_once(journal, 2, '/data', '/data/jobs', spawn)
        self.assertEqual((job_id, child), ('job', 'synthetic-process'))
        self.assertEqual(token, journal.claim_next.call_args.args[0])
        spawn.assert_called_once_with(journal, 'job', token, '/data', '/data/jobs')
        spawn.side_effect = OSError('synthetic')
        with self.assertRaises(OSError):
            dispatcher.dispatch_once(journal, 2, '/data', '/data/jobs', spawn)
        self.assertEqual(journal.abandon_unstarted.call_args.args[0], 'job')

    def test_reconcile_requires_empty_group_and_uses_matching_token(self):
        journal = mock.Mock()
        journal.fd = 42
        journal.states.return_value = iter([('job', {'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'})])
        with mock.patch.object(dispatcher, '_group_active', return_value=False), \
             mock.patch.object(dispatcher, 'read_status', return_value='done'):
            dispatcher.reconcile(journal)
        journal.transition.assert_called_once_with('job', {'kind': 'finish', 'token': 'a', 'result': 'done'})

    def test_inaccessible_process_snapshot_is_unknown(self):
        with mock.patch.object(dispatcher.linux_processes, 'read_stat', side_effect=FileNotFoundError()), \
             mock.patch.object(dispatcher.linux_processes, 'group_snapshot', side_effect=PermissionError('synthetic')):
            self.assertIsNone(dispatcher._group_active(12, 34))

    def test_unknown_group_never_finishes(self):
        journal = mock.Mock()
        journal.states.return_value = iter([('job', {'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'})])
        with mock.patch.object(dispatcher, '_group_active', return_value=None):
            dispatcher.reconcile(journal)
        journal.transition.assert_not_called()

    def test_recovery_continues_if_one_journal_changes_after_snapshot(self):
        journal = mock.Mock()
        journal.states.return_value = iter([('bad', {'state': 'starting', 'token': 'a'}),
                                            ('next', {'state': 'starting', 'token': 'b'})])
        journal.abandon_unstarted.side_effect = [ValueError('synthetic corruption'), None]
        dispatcher.recover_unstarted(journal)
        self.assertEqual([call.args[0] for call in journal.abandon_unstarted.call_args_list], ['bad', 'next'])

    def test_restart_invalidates_only_unstarted_claims(self):
        journal = mock.Mock()
        journal.states.return_value = iter([('a', {'state': 'starting', 'token': 'a'}),
                                            ('b', {'state': 'running', 'token': 'b', 'pid': 2})])
        dispatcher.recover_unstarted(journal)
        journal.abandon_unstarted.assert_called_once_with('a', 'a')


if __name__ == '__main__':
    unittest.main()
