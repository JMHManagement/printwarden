"""Plain-English text for the printer's error codes, from Bambu's own list (hms_en.json, fetched
from https://e.bambulab.com/query.php?lang=en, the list Bambu Studio shows; refresh it the same
way). HMS codes also get a link to Bambu's wiki page for the code."""
import json
from functools import lru_cache
from pathlib import Path

TABLE = Path(__file__).with_name("hms_en.json")
WIKI = "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/"


@lru_cache(maxsize=1)
def _table() -> dict:
    try:
        return json.loads(TABLE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hms": {}, "error": {}}


def explain(code: str | None) -> dict | None:
    """{"code", "text", "url"} for an HMS code (HMS_0300_0100_0001_0001) or a print error code
    (0300_8013); text is None when Bambu's list doesn't have it."""
    if not code:
        return None
    code = str(code)
    if code.startswith("HMS_"):
        parts = code[4:]
        return {"code": code, "text": _table()["hms"].get(parts.replace("_", "").upper()), "url": WIKI + parts}
    return {"code": code, "text": _table()["error"].get(code.replace("_", "").upper()), "url": None}


def describe(code: str | None) -> str:
    """One line for a notification: the text if known, else the code."""
    found = explain(code)
    if not found:
        return ""
    return f"{found['text']} ({code})" if found["text"] else f"Printer code {code}"
