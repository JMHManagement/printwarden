"""docs/watcher-guidelines.md must match what tools/gen_guidelines.py renders from the code."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _generator():
    spec = importlib.util.spec_from_file_location("gen_guidelines", ROOT / "tools" / "gen_guidelines.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_guidelines_are_up_to_date():
    committed = (ROOT / "docs" / "watcher-guidelines.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert committed == _generator().render(), (
        "docs/watcher-guidelines.md is out of date; run: python tools/gen_guidelines.py")
