"""Launch the panel without coupling it to cmd.exe, and keep rollback usable."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

WINDOWS = Path(__file__).resolve().parents[1] / 'windows'
sys.path.insert(0, str(WINDOWS / 'app'))
import install, instance
sys.path.pop(0)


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

    def test_rollback_accepts_only_complete_legacy_layout(self):
        old = self.home/'releases'/'old'
        install.mkdir(old)
        install.mkdir(old/'app')
        manifest = {}
        for name in sorted(install.OLD_FILES):
            data = (self.release/name).read_bytes()
            (old/name).write_bytes(data)
            manifest[name] = install.digest(data)
        payload = json.dumps(manifest).encode()
        (old/'manifest.json').write_bytes(payload)
        legacy = old.rename(old.with_name(install.digest(payload)[:16]))
        with self.assertRaises(ValueError):
            install.review(legacy)
        install.activate(self.home, legacy)
        install.activate(self.home, self.release)
        self.assertEqual(install.prepare('rollback', self.home)[0], legacy)
        install.activate(self.home, legacy)
        self.assertEqual(install.selected(self.home, install.settings(self.home)), legacy)
        (legacy/'app/engine.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            install.selected(self.home, install.settings(self.home))
