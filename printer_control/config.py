"""Loads config.toml (printer address, access code, connector settings). Copy config.example.toml."""
import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import procutil

def home(env=os.environ) -> Path:
    """Where config.toml and data/ live: PRINTWARDEN_HOME if set (a container's volume), else the
    project folder."""
    return Path(env["PRINTWARDEN_HOME"]).resolve() if env.get("PRINTWARDEN_HOME") else Path(__file__).resolve().parent.parent


log = logging.getLogger(__name__)
# Settings of alert features that were removed. An old config.toml may still carry them: they are ignored.
RETIRED = ("notify_url", "notify_mention", "hue_bridge_ip", "hue_username", "alert_room", "alert_color")
_noted: set = set()

ROOT = home()
CONFIG_PATH = ROOT / "config.toml"


@dataclass
class Config:
    # --- the printer ---
    printer_ip: str = ""             # the printer's address on your network (the setup page finds it)
    printer_serial: str = ""         # the printer's serial number (Settings, Device)
    access_code: str = ""            # the printer's access code (Settings, WLAN or LAN)
    printer_model: str = ""          # "A1" or "P1S" (the setup page sets it); empty = from the serial number, else A1
    start_url: str = "file:///sdcard/"   # where the printer looks for a file to print: leave as it is
    # --- the dashboard, the claude.ai connector and webcam ---
    public_url: str = ""             # the connector's public https address (e.g. Tailscale Funnel), no trailing slash
    password_hash: str = ""  # claude.ai connector (public internet): long password
    pin_hash: str = ""       # dashboard (home network / tailnet): 6-digit PIN
    remote_port: int = 8790          # the connector's local port (the public address forwards here)
    dashboard_port: int = 8080       # the dashboard's port on your network
    secure_url: str = ""     # the dashboard's https address (e.g. Tailscale Serve), for phone notifications
    webcam_device: str = ""  # e.g. "/dev/webcam"; empty = no USB webcam
    # --- watcher ---
    watch_enabled: bool = True       # false: the watcher starts switched off (the Watcher page has the switch)
    anthropic_api_key: str = ""      # empty = no Claude checks (detector only)
    bed_check: bool = True           # before a start, the judge looks at the cameras and says if the bed is empty
    judge: str = ""                  # "anthropic", "openai" (any OpenAI-compatible endpoint) or "none";
                                     # empty = anthropic if anthropic_api_key is set, else none
    judge_url: str = ""              # openai: base URL, e.g. "http://localhost:11434/v1" (Ollama)
    judge_api_key: str = ""          # openai: may be empty for a local server
    judge_model: str = ""            # openai: the model name the endpoint knows
    watch_model: str = "claude-opus-5-5"   # the Anthropic model that judges the pictures (judge = anthropic)
    watch_effort: str = "medium"           # how hard Claude thinks per look: low, medium or high
    # Claude's own looks (watcher.Schedule); the detector is the main watch and makes Claude look
    # at once when it is suspicious. Set all the minute values equal for a fixed interval.
    watch_per_print: float = 8       # about this many looks per print, spaced by its length...
    watch_min_minutes: float = 3     # ...no closer than this
    watch_max_minutes: float = 15    # ...and no further apart than this
    watch_minutes: float = 10        # when the print's length is unknown
    watch_early_minutes: float = 1.5 # during the first layers (adhesion)
    watch_early_layers: int = 10     # how many layers count as "the first layers"
    watch_blind_minutes: float = 5   # at most this far apart while the detector is off or silent
    verdict_keep_photos: int = 500   # pictures of this many recent unlabelled looks are kept (labelled ones always)
    watch_room_notes: str = ""       # what the cameras see that never moves (a cable, a lamp, a window), so the watcher knows it is not filament; see docs/watcher.md
    watch_expected: bool = True      # give Claude the slicer's toolpath so far, drawn from above (never shown)
    timelapse_mb: int = 2000         # disk for timelapse frames; the oldest jobs' go first
    watch_shots: int = 3             # webcam pictures per look, a few seconds apart
    detector_url: str = ""           # Obico ml_api, e.g. "http://127.0.0.1:3333"; empty = off
    detector_image_url: str = ""     # the picture the detector fetches, as seen from its container
    # --- slicing ---
    slicer_memory_gb: float | str = "auto"   # the most memory (GB) one Bambu Studio slice may use before it is stopped; "auto" = half this computer's memory (8 GB if that can't be read); 0 = no limit. Windows only
    # --- webhook (optional) ---
    webhook_url: str = ""            # JSON events (job started/ended, alerts, non-ok looks) are POSTed here
    webhook_secret: str = ""         # if set, each body is signed with HMAC-SHA256 in X-Printwarden-Signature


def load(path: Path = CONFIG_PATH) -> Config:
    if not path.exists():
        raise SystemExit(f"Missing {path.name}. Copy config.example.toml to config.toml and fill it in.")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for key in RETIRED:
        if key in raw and key not in _noted:
            _noted.add(key)
            log.warning("config.toml: %s is a retired setting and is ignored.", key)
    config = Config(**{k: v for k, v in raw.items() if k in Config.__dataclass_fields__})
    config.slicer_memory_gb = procutil.normalize_memory_setting(config.slicer_memory_gb)   # a number or "auto"
    return config


def save_value(key: str, value: str, path: Path = CONFIG_PATH) -> None:
    """Rewrite one `key = "..."` line in place, or append it (used by set-password)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.split("=")[0].strip() == key:
            lines[i] = f'{key} = "{value}"'
            break
    else:
        lines.append(f'{key} = "{value}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
