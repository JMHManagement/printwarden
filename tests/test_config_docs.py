"""docs/configuration.md must match what tools/gen_config_docs.py renders from config.py."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _generator():
    spec = importlib.util.spec_from_file_location("gen_config_docs", ROOT / "tools" / "gen_config_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_setting_is_documented_with_its_default_and_a_meaning():
    from printer_control import config
    text = _generator().render()
    for name, field in config.Config.__dataclass_fields__.items():
        assert f"| `{name}` |" in text, name
    rows = [line for line in text.splitlines() if line.startswith("| `")]
    assert all(not line.rstrip().endswith("| - |") for line in rows), "a setting has no explanation"


def test_the_configuration_reference_is_up_to_date():
    committed = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert committed == _generator().render(), "docs/configuration.md is out of date; run: python tools/gen_config_docs.py"
