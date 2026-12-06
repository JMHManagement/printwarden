"""Render docs/configuration.md from printer_control/config.py (the defaults and the comment beside
each setting), so the reference cannot drift from the code.

    python tools/gen_config_docs.py           write the file
    python tools/gen_config_docs.py --check   exit 1 if the committed file differs
"""
import dataclasses
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "configuration.md"
sys.path.insert(0, str(ROOT))

from printer_control import config  # noqa: E402

FIELD = re.compile(r"^    (\w+): [\w\[\], |]+ = (.+?)(?:\s+#\s*(.*))?$")
SECTION = re.compile(r"^    # --- (.+?) ---\s*$")
CONTINUATION = re.compile(r"^\s{20,}#\s*(.*)$")
NOTE = re.compile(r"^    #\s+(?!---)(.*)$")

INTRO = {
    "the printer": "The setup page fills these in. Find the access code and serial number on the printer's screen.",
    "the dashboard, the claude.ai connector and webcam": "The PIN and the connector password are set from the dashboard (Printer, Settings) and stored as hashes; never put them in by hand.",
    "watcher": ("How the failure watcher judges prints and how often it looks. The detector is the main watch and "
                "makes Claude look at once when it is suspicious; the `watch_*` minute settings are Claude's own backup "
                "schedule (about `watch_per_print` looks per print, spaced by its length). Set all the minute values "
                "equal for a fixed interval. See [watcher.md](watcher.md) for what each part does and the trade-offs."),
    "webhook (optional)": "One JSON POST per event, for other tools (Home Assistant, n8n, a script). Phone notifications are set up from the dashboard, not here.",
}


def parse() -> list:
    """[(section title, [(name, default text, meaning)])] in the order of the source."""
    lines = (ROOT / "printer_control" / "config.py").read_text(encoding="utf-8").splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("class Config"))
    sections, current, notes = [], None, []
    last = None
    for line in lines[start + 1:]:
        if line.startswith("def ") or (line and not line.startswith(" ")):
            break
        if (m := SECTION.match(line)):
            current = (m.group(1), [])
            sections.append(current)
            notes = []
        elif (m := FIELD.match(line)):
            if current is None:
                current = ("settings", [])
                sections.append(current)
            meaning = " ".join(notes + ([m.group(3)] if m.group(3) else []))
            last = [m.group(1), m.group(2).strip(), meaning]
            current[1].append(last)
            notes = []
        elif (m := CONTINUATION.match(line)) and last is not None:
            last[2] = (last[2] + " " + m.group(1)).strip()
        # (a comment block on its own lines is for readers of the source: the intro below says it)
    return sections


def literal(default: str) -> str:
    """A default as it would be written in config.toml."""
    d = default.strip()
    if d in ("True", "False"):
        return d.lower()
    return d.replace("'", '"')


def render() -> str:
    fields = set(config.Config.__dataclass_fields__)
    seen = set()
    out = ["# Configuration reference", "",
           "Every setting in `config.toml`, with its default. **You rarely need to touch this file**: the setup page "
           "(**Run setup again** in the tray menu, or `python -m printer_control setup`) writes the printer settings "
           "for you, and the PIN and the connector address and password are set from the dashboard (the tray menu's "
           "**Open settings folder** opens the folder that holds this file). A setting that is missing takes the default below. "
           "`config.example.toml` is a commented starting point.", "",
           "This page is generated from `printer_control/config.py`; run `python tools/gen_config_docs.py` after "
           "changing a setting there.", ""]
    for title, rows in parse():
        out += [f"## {title[0].upper() + title[1:]}", ""]
        if title in INTRO:
            out += [INTRO[title], ""]
        out += ["| Setting | Default | What it does |", "|---|---|---|"]
        for name, default, meaning in rows:
            seen.add(name)
            out.append(f"| `{name}` | `{literal(default)}` | {meaning.replace('|', '/') or '-'} |")
        out.append("")
    missing = fields - seen
    assert not missing, f"settings the parser did not find: {sorted(missing)}"
    out += ["## Where things live", "",
            "`config.toml` and the `data/` folder (history, ratings, models, sliced files, timelapse frames) are in "
            "the project folder, or in the folder named by the `PRINTWARDEN_HOME` environment variable "
            "(the Docker image sets it to `/data`). `config.toml` holds secrets (the access code and API keys): it "
            "is readable only by its owner and is never part of a backup.", ""]
    return "\n".join(out)


if __name__ == "__main__":
    text = render()
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8").replace("\r\n", "\n") if OUT.exists() else ""
        if current != text:
            print("docs/configuration.md is out of date; run: python tools/gen_config_docs.py")
            raise SystemExit(1)
        print("docs/configuration.md is up to date")
    else:
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {OUT}")
