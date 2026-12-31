"""Exercise peer identity with disposable images and mocked Authenticode results."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import winorigin
sys.path.pop(0)


class PeerIdentity(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve() / 'WorkBuddy'
        self.launcher = self.base / 'WorkBuddy.exe'
        self.image = self.base / 'versions/5.13.1/WorkBuddy-app.exe'
        self.image.parent.mkdir(parents=True)
        for path in (self.launcher, self.image):
            path.write_bytes(b'fixture')
        self.enterContext(patch.object(winorigin, '_last_signed', None))
        self.verify = self.enterContext(patch.object(winorigin, '_authenticode', return_value=0))

    def test_legacy_and_versioned_executables(self):
        self.assertEqual(winorigin._image_layout(self.launcher), 'legacy')
        self.assertEqual(winorigin._image_layout(self.image), 'versioned')
        revision = self.base / 'Versions/5.13.1.402/WORKBUDDY-APP.EXE'
        self.assertEqual(winorigin._image_layout(revision), 'versioned')
        for path in (self.launcher, self.image):
            self.verify.reset_mock()
            self.assertEqual(winorigin._signature_status(path), 'workbuddy')
            self.verify.assert_called_once_with(path)

    def test_unsupported_paths_never_reach_the_signer(self):
        for relative in ('node.exe', 'WorkBuddy-app.exe', 'bin/5.13.1/WorkBuddy-app.exe',
                         'versions/latest/WorkBuddy-app.exe', 'versions/5.13/WorkBuddy-app.exe',
                         'versions/5.13.1/Other-app.exe', 'versions/5.13.1/WorkBuddy-app.exe.bak'):
            with self.subTest(relative=relative):
                path = self.base / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                self.assertIsNone(winorigin._image_layout(path))
                self.assertEqual(winorigin._signature_status(path), 'image')
        self.verify.assert_not_called()

    def test_failure_is_never_trusted_or_cached_as_success(self):
        for code, reason in ((10, 'signature'), (11, 'publisher'), (12, 'product'), (99, 'verifier')):
            with self.subTest(code=code):
                self.verify.return_value = code
                self.verify.reset_mock()
                self.assertEqual(winorigin._signature_status(self.image), reason)
                self.assertEqual(winorigin._signature_status(self.image), reason)
                self.assertEqual(self.verify.call_count, 2)
        self.verify.return_value = 0
        self.assertEqual(winorigin._signature_status(self.image), 'workbuddy')

    def test_cached_success_is_bound_to_unchanged_image(self):
        self.assertEqual(winorigin._signature_status(self.image), 'workbuddy')
        self.verify.reset_mock()
        self.verify.return_value = 11
        self.assertEqual(winorigin._signature_status(self.image), 'workbuddy')
        self.verify.assert_not_called()
        self.image.write_bytes(b'different image')
        self.assertEqual(winorigin._signature_status(self.image), 'publisher')
        self.assertTrue(self.verify.called)
        self.assertEqual(winorigin._signature_status(self.launcher), 'publisher')

    def test_replacement_during_verification_is_rejected(self):
        def replace(path):
            path.write_bytes(b'replaced while verifying')
            return 0
        self.verify.side_effect = replace
        self.assertEqual(winorigin._signature_status(self.image), 'path')

    def test_unverified_peer_cannot_access_or_disclose_task_data(self):
        sid, rid = str(uuid4()), uuid4().hex
        folder = r'C:\Users\Example\Documents\PrivateProject'
        key = 'test-only-' + uuid4().hex
        handler = SimpleNamespace(allowed=lambda: True, server=SimpleNamespace(key=key))
        with patch.object(winorigin, '_manifest', side_effect=AssertionError('task access')):
            for status in ('publisher', 'image', 'unverified'):
                with self.subTest(status=status):
                    ok, path, message = winorigin.desktop_request(
                        sid, rid, folder, SimpleNamespace(h=handler), None, peer=lambda h: status,
                        root=None, manifests=None, secure=None, read=None)
                    self.assertFalse(ok)
                    self.assertIsNone(path)
                    self.assertTrue(message)
                    for private in (key, sid, rid, 'PrivateProject'):
                        self.assertNotIn(private, message)


if __name__ == '__main__':
    unittest.main()
