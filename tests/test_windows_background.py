"""Launch the panel without coupling it to cmd.exe, and keep rollback usable."""
import contextlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

WINDOWS = Path(__file__).resolve().parents[1] / 'windows'
sys.path.insert(0, str(WINDOWS / 'app'))
import install, instance
sys.path.pop(0)


class Shutdown(unittest.TestCase):
    """Use native user-local events in Windows CI and a kernel stub elsewhere."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        if os.name != 'nt':
            self.stub_events()

    def stub_events(self):
        events = {}

        def opened(event, home, action, create=False):
            key = (home, action)
            event.owner = create and key not in events
            event.handle = key if create or key in events else None
            if event.handle:
                events.setdefault(key, [0, False])[0] += 1

        def close(event):
            if event.handle:
                item = events[event.handle]
                item[0] -= 1
                if not item[0]:
                    del events[event.handle]
                event.handle = None

        def signal(event):
            events[event.handle][1] = True

        def requested(event):
            item = events[event.handle]
            flag, item[1] = item[1], False
            return flag

        self.addCleanup(self.assertEqual, events, {})
        self.enterContext(patch.multiple(instance._Event, __init__=opened,
                                         close=close, signal=signal, requested=requested))

    def test_stop_only_our_panel_then_wait_for_port_and_block_new_launches(self):
        with instance.PanelEvent(self.home, create=True) as current, \
                instance.PanelEvent(self.home/'other', create=True) as other:
            self.assertTrue(current.owner and other.owner)
            def exit_after_signal(_):
                if current.handle:
                    self.assertTrue(current.stop_requested())
                    self.assertFalse(current.requested())
                    current.close()
            def port_free():
                self.assertFalse(current.handle)
                return next(port)
            port = iter((False, True))
            with patch.object(instance.time, 'sleep', side_effect=exit_after_signal) as wait, \
                    instance.shutdown(self.home, port_free):
                self.assertEqual(wait.call_count, 2)
                with instance.PanelEvent(self.home, create=True) as duplicate:
                    self.assertFalse(duplicate.owner)
                with self.assertRaisesRegex(RuntimeError, '安装或卸载窗口'):
                    with instance.shutdown(self.home, lambda: True):
                        self.fail('second uninstaller was allowed to run')
            self.assertFalse(other.stop_requested())
            self.assertFalse(other.requested())
            self.assertFalse(instance.existing(self.home))

    def test_missing_stop_event_prevents_uninstall_without_signalling_panel(self):
        with instance._Event(self.home, 'Panel', create=True) as legacy:
            with self.assertRaisesRegex(RuntimeError, '退出信号'):
                with instance.shutdown(self.home, lambda: True, timeout=0):
                    self.fail('legacy panel was treated as stopped')
            self.assertFalse(legacy.requested())
            self.assertTrue(instance.existing(self.home, show=False))

    def test_unresponsive_panel_timeout_prevents_cleanup(self):
        with instance.PanelEvent(self.home, create=True) as current:
            with self.assertRaisesRegex(RuntimeError, '退出超时'):
                with instance.shutdown(self.home, lambda: True, timeout=0):
                    self.fail('panel is still running')
            self.assertTrue(current.stop_requested())
            self.assertTrue(instance.existing(self.home))
            self.assertTrue(current.requested())

    def test_unrelated_listener_prevents_cleanup_and_releases_guard(self):
        with self.assertRaisesRegex(RuntimeError, '18468'):
            with instance.shutdown(self.home, lambda: False, timeout=0):
                self.fail('another listener owns the port')
        self.assertFalse(instance.existing(self.home))
        with instance.PanelEvent(self.home, create=True) as panel:
            self.assertTrue(panel.owner)

    def test_failed_cleanup_allows_retry(self):
        with self.assertRaises(PermissionError):
            with instance.shutdown(self.home, lambda: True):
                raise PermissionError('simulated locked file')
        with instance.shutdown(self.home, lambda: True):
            self.assertTrue(instance.existing(self.home, show=False))
        self.assertFalse(instance.existing(self.home))

    def test_rollback_rechecks_panel_port_and_selection_after_consent(self):
        release = self.home/'releases'/'previous'
        data = dict(previous='previous', active='current')
        for race in ('panel', 'maintenance', 'port', 'selection', None):
            bridge = Mock()
            bridge.port_free.return_value = True
            panel = None
            with self.subTest(race=race), patch.object(install, 'yes') as confirm, \
                    patch.object(install, 'settings', return_value=data) as settings, \
                    patch.object(install, 'activate') as switch, contextlib.ExitStack() as stack:
                def consent(*_):
                    nonlocal panel
                    if race == 'panel':
                        panel = stack.enter_context(instance.PanelEvent(self.home, create=True))
                        self.assertTrue(panel.owner)
                    elif race == 'maintenance':
                        stack.enter_context(instance.maintenance(self.home))
                    elif race == 'port':
                        bridge.port_free.return_value = False
                    elif race == 'selection':
                        settings.return_value = dict(active='changed', previous='current')
                    return True
                confirm.side_effect = consent
                def switch_locked(home, target):
                    self.assertEqual(target, release)
                    self.assertTrue(instance.existing(home, show=False))
                    with self.assertRaises(RuntimeError), instance.maintenance(home):
                        self.fail('concurrent maintenance during rollback')
                switch.side_effect = switch_locked
                if race:
                    with self.assertRaises(RuntimeError):
                        install.rollback(self.home, release, data, instance, bridge)
                    switch.assert_not_called()
                    if race == 'panel':
                        self.assertFalse(panel.stop_requested())
                else:
                    install.rollback(self.home, release, data, instance, bridge)
                    switch.assert_called_once()
                confirm.assert_called_once()

    def upgrade(self, bridge):
        with instance.maintenance(self.home):
            return install.setup(self.home, self.home/'new', instance, bridge)

    def test_removal_guard_is_not_a_live_panel(self):
        with instance.shutdown(self.home, lambda: True), patch('builtins.input') as prompt:
            # A legacy installer would interpret this event as a running panel.
            self.assertTrue(instance.existing(self.home, show=False))
            with self.assertRaisesRegex(RuntimeError, '安装或卸载窗口'):
                self.upgrade(Mock())
            prompt.assert_not_called()
        self.assertFalse(instance.existing(self.home, show=False))

    def test_upgrade_requires_consent_and_checks_cli_before_stopping(self):
        bridge = Mock()
        with instance.PanelEvent(self.home, create=True) as current, \
                patch.object(install,'packages') as packages, patch.object(install,'activate') as activate:
            for answer in ('', 'N', '1'):
                with patch('builtins.input', return_value=answer):
                    self.assertFalse(self.upgrade(bridge))
                self.assertFalse(current.stop_requested())
                self.assertFalse(current.requested())
            packages.assert_not_called()
            bridge.offline.side_effect = RuntimeError('CLI offline check failed')
            with patch('builtins.input', return_value='Y'), self.assertRaisesRegex(RuntimeError, 'CLI offline'):
                self.upgrade(bridge)
            self.assertFalse(current.stop_requested())
            activate.assert_not_called()

    def test_upgrade_waits_for_hidden_panel_and_port_before_activation(self):
        bridge = Mock()
        bridge.port_free.side_effect = [False, True]
        with instance.PanelEvent(self.home, create=True) as current:
            def step(_):
                if current.handle:
                    bridge.offline.assert_called_once_with(self.home)
                    self.assertTrue(current.stop_requested())
                    current.close()
            def activate(home, release):
                self.assertEqual(bridge.port_free.call_count, 2)
                self.assertTrue(instance.existing(home, show=False))
            with patch.object(instance.time,'sleep',side_effect=step), patch('builtins.input',return_value='y'), \
                    patch.object(install,'packages'), \
                    patch.object(install,'activate',side_effect=activate) as switch:
                self.assertTrue(self.upgrade(bridge))
                switch.assert_called_once()
        self.assertFalse(instance.existing(self.home, show=False))

    def test_no_prompt_for_clean_install_or_after_uninstall(self):
        bridge = Mock()
        with patch('builtins.input') as prompt, patch.object(install,'packages'), \
                patch.object(install,'activate') as activate:
            self.assertTrue(self.upgrade(bridge))
            with instance.shutdown(self.home, lambda: True):
                pass
            self.assertTrue(self.upgrade(bridge))
            self.assertEqual(activate.call_count,2)
            prompt.assert_not_called()

    def test_unknown_listener_never_signalled_by_installer(self):
        bridge = Mock()
        bridge.port_free.return_value = False
        with patch('builtins.input') as prompt, patch.object(instance._Event,'signal') as signal, \
                self.assertRaisesRegex(RuntimeError,'18468'):
            self.upgrade(bridge)
        prompt.assert_not_called()
        signal.assert_not_called()
        self.assertFalse(instance.existing(self.home,show=False))

    def test_missing_stop_event_aborts_setup_without_guessing_consent(self):
        with instance._Event(self.home, 'Panel', create=True) as panel, instance.maintenance(self.home):
            with self.assertRaisesRegex(RuntimeError, '退出信号'):
                with instance.pause_panel(self.home, lambda: True, timeout=0, before_stop=self.fail):
                    self.fail('panel without a stop event was ignored')
            self.assertFalse(panel.requested())

    def test_launchers_are_reproducible_without_overwriting_uninstall(self):
        sync = runpy.run_path(str(WINDOWS.parent/'tools/package_windows.py'))['sync_launchers']
        sync(WINDOWS, install.ACTIONS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'01-Setup.cmd').write_bytes((WINDOWS/'01-Setup.cmd').read_bytes())
            (root/'06-Uninstall.cmd').write_bytes(b'independent')
            (root/'02-Start.cmd').write_bytes(b'stale')
            with self.assertRaisesRegex(ValueError, '02-Start'):
                sync(root, install.ACTIONS)
            self.assertEqual((root/'02-Start.cmd').read_bytes(), b'stale')
            sync(root, install.ACTIONS, write=True)
            for entry in install.ACTIONS[:-1]:
                path = entry + '.cmd'
                self.assertEqual((root/path).read_bytes(), (WINDOWS/path).read_bytes())
            self.assertEqual((root/'06-Uninstall.cmd').read_bytes(), b'independent')


class Background(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = install.mkdir(Path(temp.name).resolve()/'后台测试')
        self.release = install.stage(WINDOWS, self.home)

    def test_launch_uses_checked_app_without_console_or_stdio(self):
        for hidden in (False, True):
            with patch.object(instance.subprocess, 'CREATE_NO_WINDOW', 0x8000000, create=True), \
                    patch.object(instance.subprocess, 'Popen') as start:
                instance.launch(self.home, self.release, hidden)
            (cmd,), options = start.call_args
            self.assertEqual(cmd[-2:], [str(self.release/'app/install.py'), 'start'])
            self.assertEqual(options['creationflags'], 0x8000000)
            self.assertTrue(options['close_fds'])
            for stream in ('stdin','stdout','stderr'):
                self.assertEqual(options[stream], instance.subprocess.DEVNULL)
            self.assertEqual(options['env']['WB_PANEL_HIDDEN'], str(int(hidden)))
            self.assertEqual(options['env']['WB_PANEL_RELEASE'], self.release.name)

    @unittest.skipUnless(os.name == 'nt', 'requires native events')
    def test_one_owner_and_wakeup_per_user_directory(self):
        self.assertFalse(instance.existing(self.home))
        with instance.PanelEvent(self.home, create=True) as first:
            self.assertTrue(first.owner)
            self.assertTrue(instance.existing(self.home, show=False))
            self.assertFalse(first.requested())
            with instance.PanelEvent(self.home, create=True) as second:
                self.assertFalse(second.owner)
                second.show()
            self.assertTrue(first.requested())
            self.assertFalse(first.requested())
            self.assertFalse(instance.existing(self.home/'different'))
        self.assertFalse(instance.existing(self.home))

    def test_retired_layouts_are_not_eligible_for_activation_or_rollback(self):
        install.activate(self.home, self.release)
        active = install.settings(self.home)
        omitted = {'app/uninstall.py', '06-Uninstall.cmd'}
        for missing in (omitted, omitted | {'app/instance.py', 'app/tray.py', '05-Background.cmd'}):
            with self.subTest(missing=missing):
                manifest = {name: install.digest((self.release/name).read_bytes())
                            for name in sorted(install.FILES - missing)}
                payload = json.dumps(manifest).encode()
                legacy = install.mkdir(self.release.parent/install.digest(payload)[:16])
                install.mkdir(legacy/'app')
                for name in manifest:
                    (legacy/name).write_bytes((self.release/name).read_bytes())
                (legacy/'manifest.json').write_bytes(payload)
                with self.assertRaisesRegex(ValueError, '文件清单不完整'):
                    install.activate(self.home, legacy)
                with self.assertRaisesRegex(ValueError, '文件清单不完整'):
                    install.selected(self.home, dict(active=active['active'], previous=legacy.name), True)
                self.assertEqual(install.settings(self.home), active)
