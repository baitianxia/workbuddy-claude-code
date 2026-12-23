"""Check the released media payload and exercise it without a PyPI connection."""
from hashlib import sha256
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'windows/app'))
import install
import media
sys.path.pop(0)


def package():
    checks = (ROOT / 'packages/SHA256SUMS').read_text(encoding='utf-8').splitlines()
    (name,) = [row.split('  ')[1] for row in checks if '  WorkBuddy-ClaudeCode-Windows-x64-' in row]
    return ROOT / 'packages' / name


def text_pdf():
    # A complete one-page document, including real offsets for strict PdfReader.
    content = b'BT /F1 12 Tf 16 96 Td (WB-PDF-4913) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] '
        b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length %d >>\nstream\n%s\nendstream' % (len(content), content),
    ]
    doc = bytearray(b'%PDF-1.4\n')
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(doc))
        doc.extend(b'%d 0 obj\n%s\nendobj\n' % (number, obj))
    start = len(doc)
    doc.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets:
        doc.extend(b'%010d 00000 n \n' % offset)
    doc.extend(b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % start)
    return bytes(doc)


def image_fixture(directory, fmt):
    # Unload native DLLs before Windows deletes this temporary installation.
    code = """
from io import BytesIO
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from PIL import Image
assert Path(Image.__file__).is_relative_to(Path(sys.argv[1]))
image = Image.new('RGB', (64, 64), 'white')
image.paste('black', (16, 16, 48, 48))
buf = BytesIO()
image.save(buf, format=sys.argv[2], quality=100)
sys.stdout.buffer.write(buf.getvalue())
"""
    return subprocess.check_output([sys.executable, '-I', '-B', '-X', 'utf8', '-c',
                                    code, str(directory), fmt], timeout=20)


class OfflineMedia(TestCase):
    def unpack(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        with ZipFile(package()) as archive:
            archive.extractall(root)
        folder = root / 'WorkBuddy-Windows'
        self.enterContext(patch.object(install, 'BUNDLE', folder))
        self.enterContext(patch('builtins.input', side_effect=AssertionError('unexpected prompt')))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network access')))
        return folder, install.mkdir(root / '离线 安装')

    def test_shipped_hashes_and_licenses(self):
        prefix = 'WorkBuddy-Windows/offline/'
        self.assertEqual(len(media.WHEELS), 4)
        for abi in ('cp312', 'cp313', 'cp314'):
            self.assertTrue(any(name.endswith(f'-{abi}-{abi}-win_amd64.whl')
                                for name in media.WHEELS if name.startswith('pillow-')))
        with ZipFile(package()) as archive:
            for name, digest in media.WHEELS.items():
                with self.subTest(wheel=name):
                    payload = archive.read(prefix + name)
                    self.assertEqual(sha256(payload).hexdigest(), digest)
                    project = name.split('-')[0]
                    with ZipFile(BytesIO(payload)) as wheel:
                        (license_file,) = [n for n in wheel.namelist() if n.endswith('.dist-info/licenses/LICENSE')]
                        license_text = wheel.read(license_file)
                        self.assertIn(b'Copyright', license_text)
                        self.assertEqual(archive.read(prefix + project + '-LICENSE.txt'), license_text)

    def test_corrupt_wheel_does_not_block_activation_or_start_a_download(self):
        folder, home = self.unpack()
        release, _ = install.prepare('setup', home)
        (pdf,) = [n for n in media.WHEELS if n.startswith('pypdf-')]
        wheel = folder / 'offline' / pdf
        with wheel.open('r+b') as stream:
            # Leave the ZIP readable. A byte change still has to fail SHA-256.
            stream.seek(10)
            first = stream.read(1)[0]
            stream.seek(10)
            stream.write(bytes([first ^ 1]))
        pillow = next(name for name in media.WHEELS if name.startswith('pillow-'))
        # Reach the actual integrity check even on macOS. No wheel code executes.
        output = StringIO()
        with patch.object(media, 'compatible', return_value=[pillow, pdf]), redirect_stdout(output), \
                patch('subprocess.Popen', side_effect=AssertionError('unexpected installer')):
            self.assertIs(install.addons(home), False)
        self.assertIn('校验失败', output.getvalue())
        self.assertFalse(media.available(home))
        install.activate(home, release)
        self.assertEqual(install.selected(home, install.settings(home)), release)

    @skipUnless(os.name == 'nt' and sys.implementation.cache_tag in
                ('cpython-312', 'cpython-313', 'cpython-314'), 'requires native Windows CPython')
    def test_install_and_decode_with_bundled_wheels(self):
        _, home = self.unpack()
        release, _ = install.prepare('setup', home)
        with patch.dict(os.environ, {'PIP_NO_INDEX': '1', 'PIP_DISABLE_PIP_VERSION_CHECK': '1',
                                     'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1'}):
            self.assertIs(install.addons(home), True)
        installed = install.verified_module(release, release.name, 'media')
        self.assertTrue(installed.available(home))
        library = installed.lib(home)
        self.assertTrue((library / 'pypdf/__init__.py').is_file())
        for fmt in ('PNG', 'JPEG'):
            with self.subTest(format=fmt):
                result = installed.analyze(image_fixture(library, fmt))
                self.assertEqual((result['width'], result['height']), (64, 64))
                self.assertEqual(result['shape'], '正方形')
        pdf = installed.analyze(text_pdf())
        self.assertEqual(pdf['pages'], 1)
        self.assertIn('WB-PDF-4913', pdf['pdf'])
