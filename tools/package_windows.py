"""Build the Windows trial ZIP from the installer's allowlist."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import runpy
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'windows'
DEST = ROOT / 'packages'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def sync_launchers(source, actions, *, write=False):
    template = (source / '01-Setup.cmd').read_bytes()
    marker = b'set "WB_ACTION=setup"'
    if template.count(marker) != 1:
        raise ValueError('Expected exactly one WB_ACTION in 01-Setup.cmd')
    for entry in actions:
        if entry in ('01-Setup', '06-Uninstall'):
            continue
        action = entry.split('-', 1)[1].lower().encode('ascii')
        body = template.replace(marker, b'set "WB_ACTION=' + action + b'"')
        path = source / (entry + '.cmd')
        if path.is_symlink():
            raise ValueError('Invalid launcher: ' + path.name)
        if not path.exists() or path.read_bytes() != body:
            if not write:
                raise ValueError('Stale launcher: ' + path.name + '. Run package_windows.py --sync-launchers')
            path.write_bytes(body)


def build(*, regenerate=False):
    runpy.run_path(str(ROOT / 'tools/sync_core.py'))['sync']()
    installer = runpy.run_path(str(SRC / 'app/install.py'))
    sync_launchers(SRC, installer['ACTIONS'], write=regenerate)
    files = {name: (SRC / name).read_bytes() for name in sorted(installer['FILES'])}
    version = re.search(rb"VERSION='WB-LIVE-([0-9]+)-WIN'", files['app/engine.py']).group(1).decode()
    name = f'WorkBuddy-ClaudeCode-Windows-x64-{version}.zip'
    manifest = {path: sha(data) for path, data in files.items()}
    files['manifest.json'] = json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True).encode()
    (SRC / 'manifest.json').write_bytes(files['manifest.json'])
    installer['review'](SRC)
    archive = DEST / name
    with ZipFile(archive, 'w') as z:
        for path, data in sorted(files.items()):
            entry = ZipInfo('WorkBuddy-Windows/' + path)
            entry.create_system = 0
            entry.external_attr = 0x20
            z.writestr(entry, data, compress_type=ZIP_DEFLATED)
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
    args.add_argument("--sync-launchers", action="store_true", help="Regenerate launchers 02-05 before packaging")
    options = args.parse_args()
    build(regenerate=options.sync_launchers)
