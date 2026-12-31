"""Build the self-contained terminal package from the macOS regression inventory."""
import hashlib
from io import BytesIO
from pathlib import Path
import re
import runpy
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'macos'
ARCHIVE = ROOT / 'packages/WorkBuddy-18468-终端测试版.zip'


def build():
    runpy.run_path(str(ROOT / 'tools/sync_core.py'))['sync']()
    check = 'work/native41/check_all.py'
    suite = runpy.run_path(str(SRC / check))
    names = {check, '使用说明.md', 'work/native32/fake_cli.py', 'work/native32/engine_fixture.py', suite['ENGINE'], suite['WATCH']}
    names.update(rel for _, rel in suite['TESTS'])
    files = {}
    for name in sorted(names):
        source = SRC / name
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError('Invalid release source: ' + name)
        files[name] = source.read_bytes()
    version = re.search(rb"VERSION='WB-LIVE-([0-9]+)'", files[suite['ENGINE']]).group(1).decode()
    prefix = 'WorkBuddy-18468-v' + version + '/'
    buf = BytesIO()
    with ZipFile(buf, 'w') as z:
        for name, data in files.items():
            entry = ZipInfo(prefix + name)
            entry.create_system = 3
            entry.external_attr = (0o100755 if name.endswith('.command') else 0o100644) << 16
            z.writestr(entry, data, compress_type=ZIP_DEFLATED)
    with ZipFile(buf) as z:
        if z.testzip() or any(z.read(prefix + n) != data for n, data in files.items()):
            raise ValueError('Invalid macOS archive')
    data = buf.getvalue()
    ARCHIVE.write_bytes(data)
    sums = ARCHIVE.parent / 'SHA256SUMS'
    current = hashlib.sha256(data).hexdigest() + '  ' + ARCHIVE.name
    others = [s for s in sums.read_text(encoding='utf-8').splitlines()
              if not s.endswith('  ' + ARCHIVE.name)]
    sums.write_bytes(('\n'.join([*others, current])+'\n').encode())
    print(current)


if __name__ == '__main__':
    build()
