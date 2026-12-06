# Changelog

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
