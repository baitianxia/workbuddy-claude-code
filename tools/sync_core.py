"""Embed shared source in the two self-contained, hot-reloadable launchers."""
import argparse
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
ENGINES = (ROOT/'windows/app/engine.py', ROOT/'macos/outputs/workbuddy-live.command')
BLOCK = re.compile(r'^# BEGIN shared/([a-z_]+[.]py)\n.*?^# END shared/\1$', re.M | re.S)


def render(source):
    names = []
    def embed(match):
        name = match[1]
        names.append(name)
        body = (ROOT/'shared'/name).read_text(encoding='utf-8').rstrip()
        return f'# BEGIN shared/{name}\n{body}\n# END shared/{name}'
    result = BLOCK.sub(embed, source)
    expected = sorted(p.name for p in (ROOT/'shared').glob('*.py'))
    if not expected or sorted(names) != expected:
        raise ValueError('Each shared module must be embedded exactly once')
    return result


def sync(check=True):
    for path in ENGINES:
        before = path.read_text(encoding='utf-8')
        after = render(before)
        compile(after, str(path), 'exec')
        if before != after:
            if check:
                raise SystemExit(f'Stale shared code in {path.name}. Run python3 tools/sync_core.py')
            path.write_bytes(after.encode('utf-8'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    sync(parser.parse_args().check)
