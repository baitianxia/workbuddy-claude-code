"""Exercise the real resident host and its private store without starting Claude."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import host, winproc
sys.path.pop(0)


class IdleHost(unittest.TestCase):
    def setUp(self):
        # Manager compiles each revision in its own module, as in the launcher.
        self.enterContext(patch.object(sys, 'path', [str(APP), *sys.path]))
        self.enterContext(patch.object(host, 'QUIET', 0))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = root / 'engine.py'
        self.source = host.ENGINE.read_bytes()
        self.path.write_bytes(self.source)
        project = root / 'project'
        project.mkdir(mode=0o700)
        self.manager = host.Manager(self.path, root, project, 'unused', None, winproc.CLI)
        self.addCleanup(self.manager.close)
        self.old = self.manager.one
        self.state = self.manager.store.state(self.old, 'chat', None)
        self.state.session = str(uuid4())
        self.old.states['chat'] = self.state
        self.channel = Mock(spec=['close'])
        self.old.live_sessions[self.state] = self.channel

    def test_service_shutdown_retires_idle_channel_before_unlocking_store(self):
        order = []
        self.channel.close.side_effect = lambda: order.append(
            (self.old.closed, self.manager.store.fd is not None))
        self.manager.close()
        self.manager.close()
        self.assertEqual(order, [(True, True)])
        self.assertFalse(self.old.live_sessions)
        self.assertIsNone(self.manager.store.fd)

    def test_close_failure_does_not_strand_another_process_or_disclose_details(self):
        other = self.manager.store.state(self.old, 'other', None)
        self.old.states['other'] = other
        second = Mock(spec=['close'])
        self.old.live_sessions[other] = second
        self.channel.close.side_effect = OSError('private fixture path')
        self.manager.close()
        self.channel.close.assert_called_once_with()
        second.close.assert_called_once_with()
        self.assertFalse(self.old.live_sessions)
        self.assertIsNone(self.manager.store.fd)
        log = (self.manager.store.root / 'events.jsonl').read_text(encoding='utf-8')
        self.assertIn('OSError', log)
        self.assertNotIn('private fixture path', log)

    def test_reload_waits_for_request_and_card_then_retires_only_old_process(self):
        sink=self.old.activity_notify=Mock()
        self.path.write_bytes(self.source + b'\n# valid hot reload\n')
        self.assertFalse(self.manager.scan())
        with self.manager.serving():
            self.assertFalse(self.manager.scan())
        with self.state.lock:
            self.assertFalse(self.manager.scan())
        # A final output awaiting card pickup also pins the old engine.
        self.state.current = SimpleNamespace(thread=threading.Thread(), cancel=threading.Event(),
                                             shown_tool=object())
        self.assertFalse(self.manager.scan())
        self.channel.close.assert_not_called()
        self.state.current = None
        self.channel.background_controls={'pending'}
        self.assertFalse(self.manager.scan())
        self.channel.close.assert_not_called()
        self.channel.background_controls.clear()
        self.assertTrue(self.manager.scan())
        self.channel.close.assert_called_once_with()
        self.assertFalse(self.old.live_sessions)
        fresh = self.manager.one
        self.assertIsNot(fresh, self.old)
        self.assertFalse(fresh.live_sessions)
        self.assertEqual(fresh.states['chat'].session, self.state.session)
        self.assertIs(fresh.activity_notify,sink)
        self.assertIs(fresh.states['chat'].activity,self.state.activity)
        self.assertFalse(fresh.closed)

    def test_one_deleted_project_does_not_hold_back_an_update(self):
        folder = self.path.parent / 'home'
        folder.mkdir(mode=0o700)
        gone = folder / 'gone'
        gone.mkdir(mode=0o700)
        engine, store = self.manager.current, self.manager.store
        find = patch.object(engine.winorigin, 'project_root',
                            side_effect=lambda meta, *_: Path(meta) if Path(meta).is_dir() else None)
        with find:
            task = store.state(self.old, 'gone', str(gone))
            task.origin, task.pin = gone, engine._identity(gone)
            self.old.states['gone'] = task
            store.save(task)
            gone.rmdir()
            self.path.write_bytes(self.source + b'\n# valid hot reload\n')
            self.assertFalse(self.manager.scan())
            self.assertTrue(self.manager.scan())
            fresh = self.manager.one
            self.assertIsNot(fresh, self.old)
            self.assertEqual(set(fresh.states), {'chat'})
            # The task itself still reports the missing folder and keeps its record.
            with self.assertRaisesRegex(Exception, '原项目目录已改变'):
                store.state(fresh, 'gone', str(gone))
            self.assertTrue((task.base / 'ledger.json').is_file())

    def test_update_which_cannot_restore_a_usable_task_is_still_rejected(self):
        self.path.write_bytes(self.source + b'\n# valid hot reload\n')
        self.assertFalse(self.manager.scan())
        with patch.object(self.manager.store, 'state', side_effect=ValueError('fixture')):
            self.assertFalse(self.manager.scan())
        self.assertIsNotNone(self.manager.rejected)
        self.assertIs(self.manager.one, self.old)
        self.channel.close.assert_not_called()

    def test_rejected_reload_preserves_live_channel(self):
        self.path.write_bytes(b'broken(')
        self.assertFalse(self.manager.scan())
        self.assertFalse(self.manager.scan())
        self.assertIsNotNone(self.manager.rejected)
        self.assertIs(self.manager.one, self.old)
        self.assertIs(self.old.live_sessions[self.state], self.channel)
        self.channel.close.assert_not_called()

    def test_standalone_reload_copies_state_without_copying_transport(self):
        # The standalone host copies State in memory, without a persistent ledger.
        mgr = host.Manager(self.path, self.path.parent, self.manager.project,
                           'unused', None, winproc.CLI, acceptance=False)
        self.addCleanup(mgr.close)
        state = mgr.current.State(mgr.one, None)
        state.session = str(uuid4())
        mgr.one.states['chat'] = state
        idle = Mock(spec=['close'])
        mgr.one.live_sessions[state] = idle
        self.path.write_bytes(self.source + b'\n# standalone reload\n')
        self.assertFalse(mgr.scan())
        self.assertTrue(mgr.scan())
        self.assertIsNot(mgr.one.states['chat'], state)
        self.assertEqual(mgr.one.states['chat'].session, state.session)
        self.assertFalse(mgr.one.live_sessions)
        idle.close.assert_called_once_with()
        self.channel.close.assert_not_called()

    def test_reload_keeps_a_fork_selected_from_a_blank_chat(self):
        source = self.state.session
        self.state.session = None
        self.state.pending_fork = [source, None, '副本']
        self.old.live_sessions.clear()
        self.path.write_bytes(self.source + b'\n# new engine\n')
        self.assertFalse(self.manager.scan())
        self.assertTrue(self.manager.scan())
        fresh = self.manager.one
        fresh._adopt_store()
        self.assertIsNone(fresh.states['chat'].session)
        self.assertEqual(fresh.states['chat'].pending_fork, [source, None, '副本'])


if __name__ == '__main__':
    unittest.main()
