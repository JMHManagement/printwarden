# Changelog

## 1.1.0 (2026-12-06)

**AMS (P1S)**
- The dashboard's Printer page shows each AMS unit and slot: colour, type, name, how much is left (or "?"), humidity, which
  slot is feeding the printer, and the external spool. Nothing changes for a printer with no AMS.
- A print can be started from AMS slots, with one or several colours. `start_print` and the dashboard's start dialog pick a
  slot for each filament by type and exact colour, say which slot feeds which filament, and ask you to choose when it is
  not clear. Mixing the external spool with AMS slots, a missing or wrong-type slot, and a bed the used types cannot share
  are refused with the reason. The A1 and a P1S without an AMS are unchanged (same start command, same checks).
- Temperature checks understand a multi-filament file: each filament against its own type, flush-block temperatures against
  their own table, and bed temperatures against what the used types share.
- Spools can be recorded in a slot ("A1" to "D4", or "Ext"), set on a slot from the dashboard or with
  `set_spool_on_printer` / `add_spool` (`slot`), and a job's grams are deducted from the spool in each slot that fed it.
  Costs use each spool's own price.
- **Not yet tried on a P1S with an AMS**: built against fakes and hand-built test files, not a real multi-colour slice. See [status](docs/status.md).

**Slicer**
- The slicer is stopped if it uses more than `slicer_memory_gb` on Windows. The default is `auto`: half this computer's memory (8 GB if that can't be read); a number sets it exactly and `0` turns the cap off.

## 1.0.0 (2026-12-06)

The first public release.

**Printers**
- Bambu Lab **A1** (tested on real hardware) and **P1S** (supported, not yet run on a real printer). One external spool;
  the AMS is not supported. A printer-model table (`printers.py`) drives the file checks, slicing profiles, the start
  command and the watcher's wording.
- **Firmware warnings.** PrintWarden reads the printer's firmware version and warns on the dashboard and in the setup test
  when it is at or past the first version with Bambu's authorization control. A refused start, pause or stop explains the two
  ways out (older firmware, or LAN-only mode with Developer Mode). New guide: [docs/firmware.md](docs/firmware.md).

**Install**
- **Windows:** `Install PrintWarden.cmd` makes a Start Menu app with a tray icon (open dashboard, start at login, view log,
  quit). No administrator rights.
- **Linux:** `install.sh --desktop` (launcher and tray icon), `--service` (systemd user service), a system-wide systemd unit,
  and `--uninstall`.
- **Docker:** `ghcr.io/jmhmanagement/printwarden`, amd64 and arm64, with a one-line install.
- A **setup page** that finds the printer, tests the connection and writes the configuration.

**Dashboard**
- Time left, live cameras, a 3D toolpath view, pause, resume, stop, light, speed, fan and preheat, the printer's files
  (rename, delete), the queue, job history with timelapse video, spools (add one by photographing its label),
  maintenance reminders, statistics, and push notifications.
- A health indicator with automatic reconnects, backup and restore, and a 6-digit PIN for every control.

**Failure watcher**
- A free detector (Obico) as the main watch, and Claude (or another vision model) looking at both cameras when the detector is
  suspicious and on a sparse schedule. A pause needs two confident, agreeing verdicts; it only ever pauses.
- A dedicated first-layer look, a bed-clear camera check before each start, a *Check now* button, and a scorecard from your
  Right/Wrong ratings. Prompts are written for the connected printer (A1 or P1S).
- Other vision models through any OpenAI-compatible server.

**Claude connector**
- A remote MCP server with its own one-user OAuth sign-in: status, cameras, bed check, history, spools, pause, resume, stop,
  light, slicing, model links, starting a print, and editing a model (cut, delete parts). See [docs/using-claude.md](docs/using-claude.md).

**Slicing and models**
- Bambu Studio's command line with Bambu's own profiles, for Printables links, direct file links and uploads (MakerWorld with
  your own sign-in).

**Alerts and integrations**
- A signed generic JSON webhook for your other tools, alongside the dashboard's phone push notifications.

**Safety**
- Every start is checked against the printer and the file (model, nozzle, plate, filament, temperatures, start G-code) and a
  look at the bed. The watcher never cancels and nothing starts a print on its own.
