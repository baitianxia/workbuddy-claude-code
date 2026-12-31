"""Use one engine path across imported fixtures, with fresh globals per suite."""
from pathlib import Path
import sys
from types import ModuleType


# Only consume the optional engine argument once. Leave unittest flags and
# test names intact, including when a suite imports multiple other fixtures.
ENGINE = (Path(sys.argv.pop(1)) if len(sys.argv) > 1 and sys.argv[1].endswith('.command')
          else Path(__file__).resolve().parents[2] / 'outputs/workbuddy-live.command').resolve(strict=True)


def load_engine():
    module = ModuleType('workbuddy_test_engine')
    module.__file__ = str(ENGINE)
    exec(compile(ENGINE.read_bytes(), module.__file__, 'exec'), vars(module))
    return module
