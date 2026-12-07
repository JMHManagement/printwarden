# Configuration reference

Every setting in `config.toml`, with its default. **You rarely need to touch this file**: the setup page (**Run setup again** in the tray menu, or `python -m printer_control setup`) writes the printer settings for you, and the PIN and the connector address and password are set from the dashboard (the tray menu's **Open settings folder** opens the folder that holds this file). A setting that is missing takes the default below. `config.example.toml` is a commented starting point.

This page is generated from `printer_control/config.py`; run `python tools/gen_config_docs.py` after changing a setting there.

## The printer

The setup page fills these in. Find the access code and serial number on the printer's screen.

| Setting | Default | What it does |
|---|---|---|
| `printer_ip` | `""` | the printer's address on your network (the setup page finds it) |
| `printer_serial` | `""` | the printer's serial number (Settings, Device) |
| `access_code` | `""` | the printer's access code (Settings, WLAN or LAN) |
| `printer_model` | `""` | "A1" or "P1S" (the setup page sets it); empty = from the serial number, else A1 |
| `start_url` | `"file:///sdcard/"` | where the printer looks for a file to print: leave as it is |

## The dashboard, the claude.ai connector and webcam

The PIN and the connector password are set from the dashboard (Printer, Settings) and stored as hashes; never put them in by hand.

| Setting | Default | What it does |
|---|---|---|
| `public_url` | `""` | the connector's public https address (e.g. Tailscale Funnel), no trailing slash |
| `password_hash` | `""` | claude.ai connector (public internet): long password |
| `pin_hash` | `""` | dashboard (home network / tailnet): 6-digit PIN |
| `remote_port` | `8790` | the connector's local port (the public address forwards here) |
| `dashboard_port` | `8080` | the dashboard's port on your network |
| `secure_url` | `""` | the dashboard's https address (e.g. Tailscale Serve), for phone notifications |
| `webcam_device` | `""` | e.g. "/dev/webcam"; empty = no USB webcam |

## Watcher

How the failure watcher judges prints and how often it looks. The detector is the main watch and makes Claude look at once when it is suspicious; the `watch_*` minute settings are Claude's own backup schedule (about `watch_per_print` looks per print, spaced by its length). Set all the minute values equal for a fixed interval. See [watcher.md](watcher.md) for what each part does and the trade-offs.

| Setting | Default | What it does |
|---|---|---|
| `watch_enabled` | `true` | false: the watcher starts switched off (the Watcher page has the switch) |
| `anthropic_api_key` | `""` | empty = no Claude checks (detector only) |
| `bed_check` | `true` | before a start, the judge looks at the cameras and says if the bed is empty |
| `judge` | `""` | "anthropic", "openai" (any OpenAI-compatible endpoint) or "none"; empty = anthropic if anthropic_api_key is set, else none |
| `judge_url` | `""` | openai: base URL, e.g. "http://localhost:11434/v1" (Ollama) |
| `judge_api_key` | `""` | openai: may be empty for a local server |
| `judge_model` | `""` | openai: the model name the endpoint knows |
| `watch_model` | `"claude-opus-5-5"` | the Anthropic model that judges the pictures (judge = anthropic) |
| `watch_effort` | `"medium"` | how hard Claude thinks per look: low, medium or high |
| `watch_per_print` | `8` | about this many looks per print, spaced by its length... |
| `watch_min_minutes` | `3` | ...no closer than this |
| `watch_max_minutes` | `15` | ...and no further apart than this |
| `watch_minutes` | `10` | when the print's length is unknown |
| `watch_early_minutes` | `1.5` | during the first layers (adhesion) |
| `watch_early_layers` | `10` | how many layers count as "the first layers" |
| `watch_blind_minutes` | `5` | at most this far apart while the detector is off or silent |
| `verdict_keep_photos` | `500` | pictures of this many recent unlabelled looks are kept (labelled ones always) |
| `watch_room_notes` | `""` | what the cameras see that never moves (a cable, a lamp, a window), so the watcher knows it is not filament; see docs/watcher.md |
| `watch_expected` | `true` | give Claude the slicer's toolpath so far, drawn from above (never shown) |
| `timelapse_mb` | `2000` | disk for timelapse frames; the oldest jobs' go first |
| `watch_shots` | `3` | webcam pictures per look, a few seconds apart |
| `detector_url` | `""` | Obico ml_api, e.g. "http://127.0.0.1:3333"; empty = off |
| `detector_image_url` | `""` | the picture the detector fetches, as seen from its container |

## Slicing

| Setting | Default | What it does |
|---|---|---|
| `slicer_memory_gb` | `"auto"` | the most memory (GB) one Bambu Studio slice may use before it is stopped; "auto" = half this computer's memory (8 GB if that can't be read); 0 = no limit. Windows only |

## Webhook (optional)

One JSON POST per event, for other tools (Home Assistant, n8n, a script). Phone notifications are set up from the dashboard, not here.

| Setting | Default | What it does |
|---|---|---|
| `webhook_url` | `""` | JSON events (job started/ended, alerts, non-ok looks) are POSTed here |
| `webhook_secret` | `""` | if set, each body is signed with HMAC-SHA256 in X-Printwarden-Signature |

## Where things live

`config.toml` and the `data/` folder (history, ratings, models, sliced files, timelapse frames) are in the project folder, or in the folder named by the `PRINTWARDEN_HOME` environment variable (the Docker image sets it to `/data`). `config.toml` holds secrets (the access code and API keys): it is readable only by its owner and is never part of a backup.
