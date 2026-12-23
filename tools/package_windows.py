"""Build the Windows trial ZIP from the installer's allowlist."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import runpy
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'windows'
DEST = ROOT / 'packages'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def offline_files(archive, directory=None):
    """Reuse verified wheels in the release, or import original files from the build directory."""
    wheels = runpy.run_path(str(SRC / 'app/media.py'))['WHEELS']
    files = {}
    for name, expected in wheels.items():
        path = 'offline/' + name
        if directory:
            data = (directory / name).read_bytes()
        elif archive.exists():
            with ZipFile(archive) as old:
                data = old.read('WorkBuddy-Windows/' + path)
        else:
            raise SystemExit('Provide --wheels <directory> with the exact wheels listed in windows/app/media.py')
        if sha(data) != expected:
            raise ValueError('Unverified wheel: ' + name)
        files[path] = data
        with ZipFile(BytesIO(data)) as wheel:
            licenses = [n for n in wheel.namelist() if n.endswith('.dist-info/licenses/LICENSE')]
            if len(licenses) != 1:
                raise ValueError('Missing license: '+name)
            license_name = 'offline/' + name.split('-')[0] + '-LICENSE.txt'
            license_text = wheel.read(licenses[0])
            if files.setdefault(license_name, license_text) != license_text:
                raise ValueError('Different license terms across wheels')
    return files


def build(directory=None):
    installer = runpy.run_path(str(SRC / 'app/install.py'))
    files = {name: (SRC / name).read_bytes() for name in sorted(installer['FILES'])}
    version = re.search(rb"VERSION='WB-LIVE-([0-9]+)-WIN'", files['app/engine.py']).group(1).decode()
    name = f'WorkBuddy-ClaudeCode-Windows-x64-{version}.zip'
    manifest = {path: sha(data) for path, data in files.items()}
    files['manifest.json'] = json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True).encode()
    (SRC / 'manifest.json').write_bytes(files['manifest.json'])
    installer['review'](SRC)
    archive = DEST / name
    files.update(offline_files(archive, directory))
    with ZipFile(archive, 'w') as z:
        for path, data in sorted(files.items()):
            entry = ZipInfo('WorkBuddy-Windows/' + path)
            entry.create_system = 0
            entry.external_attr = 0x20
            z.writestr(entry, data, compress_type=ZIP_STORED if path.endswith('.whl') else ZIP_DEFLATED)
    with ZipFile(archive) as z:
        assert z.testzip() is None and len(z.infolist()) == len(files)
        for path, data in files.items():
            assert z.read('WorkBuddy-Windows/' + path) == data
    sums = DEST / 'SHA256SUMS'
    current = f'{sha(archive.read_bytes())}  {name}'
    others = [s for s in sums.read_text(encoding='utf-8').splitlines()
              if '  WorkBuddy-ClaudeCode-Windows-x64-' not in s]
    sums.write_bytes(('\n'.join([current, *others])+'\n').encode())
    print(current)


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    args.add_argument("--wheels", type=Path)
    build(args.parse_args().wheels)
