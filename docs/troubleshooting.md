# Troubleshooting

Start with the **dot at the top right** of the dashboard: it says whether the printer, each camera and
the watcher are working, in words. Tap it for the list. Logs: **View log** in the tray menu (the file is
`printwarden.log` in your data folder), `docker logs printwarden` or `docker compose logs printwarden`,
`journalctl -u printwarden -f` (system service) or `journalctl --user -u printwarden -f` (`install.sh --service`), or the
terminal you started it in.

## The printer

| Symptom | Likely cause and fix |
|---|---|
| "The printer isn't answering" | Printer off or off Wi-Fi; its address changed (check the router, give it a fixed address, then **Run setup again** in the tray menu, or `python -m printer_control setup` on a server); two other programs already hold connections (close the Bambu app or Studio). The supervisor asks a quiet printer for a report before calling it silent and reopens a silent connection by itself. |
| Setup says "Couldn't get a status" | Wrong access code or serial (the code is on the printer's screen: Settings, WLAN or LAN), wrong address, or a different network or VLAN (a separate part of the network, such as a guest Wi-Fi). |
| Works in the dashboard, pause/stop/start refused | The printer's firmware limits third-party control on newer versions ("authorization control"). Status, cameras and files still work. See [the next section](#pause-stop-or-start-is-refused-firmware) and [firmware.md](firmware.md). |
| File list is empty or errors | `curl` is missing (it is needed for the card), or the printer is printing and busy with another connection. |
| The error says a code such as `0300_8013` | That is one of Bambu's HMS codes (health messages from the printer): the dashboard shows Bambu's own text; the same code works on Bambu's wiki. A planned pause (nut, magnet) is not an error. |

## Pause, stop or start is refused (firmware)

The message says "The printer's firmware blocked 'pause' (authorization control)" (error 84033543), and the dashboard's
status dot shows a **Firmware** line. Nothing is broken in PrintWarden: Bambu's newer firmware refuses these three
commands from other software. You can either put the printer back on its last firmware without the control (A1
01.04.00.00, P1S 01.08.01.00; Bambu Handy keeps working), or turn on LAN-only mode with Developer Mode (Handy and the cloud
stop working). Both are explained step by step in **[firmware.md](firmware.md)**. A start that the printer ignores without
any answer gets the same advice. The warning is "may", not "will": PrintWarden cannot see whether Developer Mode is on.

## The P1S

The P1S is supported but has not been run on a real printer yet, so these are the places to look first:

- **A start fails to find the file ("the printer hasn't begun ... after 60 s", or it never leaves idle).** The start command
  tells the printer where the file is with `start_url` in `config.toml` (default `file:///sdcard/`, which is what the A1 uses).
  The P1S may want another form: community documentation also shows addresses that begin with `ftp://`. Try changing
  `start_url` (for example to `"ftp:///"`), restart PrintWarden and start again. This has not been confirmed on a P1S, so
  please report what worked.
- **A pause or start is refused:** firmware, see above. The P1S's boundary (01.08.02.00) comes from forum reports, not from Bambu.
- **The wrong model is picked.** The setup page reads it from the printer's announcement and serial number (a P1S serial
  starts with `01P`). If `printer_model` in `config.toml` says A1 for a P1S, PrintWarden refuses to start rather than run
  the A1's file checks on it; fix the line.
- **A file is refused with "It was sliced for ..., not a Bambu Lab P1S".** Slice for the **Bambu Lab P1S** with the right nozzle; a file for
  another printer (a P1P, an A1) is refused on purpose.
- **A filament with an AMS fitted:** on a P1S the AMS slots are used when the file's filaments match them (see
  [the AMS](safety.md#the-ams)). A start that is refused lists which filament has no slot or several, and says to choose slots
  in the start dialog (or `slots` in `start_print`). On an A1 only the external spool is used, and a file that needs several
  filaments is refused. The dashboard shows no AMS panel when the printer reports none: check the Printer page and that the AMS is powered.
- **Watcher verdicts look off.** Its P1S wording has not been checked on real P1S pictures. Rate the looks Right/Wrong and read the scorecard.

## Cameras

- **Printer camera "unavailable":** it is a single stream; another program (the Bambu app) may hold it.
  Close it, then reload.
- **Webcam shows nothing:** a USB webcam works on **Linux only for now**. It needs `ffmpeg` and the right device path (`/dev/video0`; in Docker add the `devices` line). On Windows use the printer's own camera.
- **Black first picture for a couple of seconds:** the feed opens only when something looks at it; "Connecting…" shows meanwhile.

## The watcher

- **It never looks:** no API key (the dot says "no judge"), the watcher is switched off, or no print is
  running. *Check now* on the Watcher page asks for a look during a print.
- **A look says "No verdict":** the judge failed (API down, key rejected, a model that couldn't follow the
  answer format). The dashboard's Watcher page and the log show the error; a failed look never pauses a print.
- **False pause:** the judge was sure twice, 30 s apart. Rate the looks Right/Wrong, then read the scorecard.
  Common causes: black parts on the dark plate, glare from the lamp, a hand in the frame.
- **It missed a failure:** the free detector only sees spaghetti; Claude's schedule is sparse on long prints
  (see the trade-off in [watcher.md](watcher.md)). Lower `watch_max_minutes` for a tighter safety net.
- **"The camera sees something on the bed" but it is empty:** tick the box and start anyway. Glare and a lamp-lit
  plate can fool it. Turn the check off with `bed_check = false` if it keeps getting in the way.

## Dashboard and phone

- **Forgot the PIN:** clear `pin_hash` in `config.toml` and restart; you choose a new one on the next visit.
- **Sign everyone out:** delete `session_secret` in the data folder and restart.
- **No notifications on iPhone:** needs iOS 16.4 or later, the dashboard added to the Home Screen, opened from
  its **https** address. The Settings page explains it if it can't work where you are.
- **The page looks stale after an update:** the page is never cached, but a Home Screen app may need closing
  and reopening.

## The desktop app (tray icon)

- **No icon near the clock:** click the `^` arrow in the taskbar; Windows hides new icons there. On Linux the
  installer says if the system tray library is missing; PrintWarden still runs, without an icon (see
  [install](install.md#linux-desktop)).
- **The icon says it stopped unexpectedly:** it restarts by itself, waiting longer each time. **View log** shows why,
  usually the printer being off or on another address, or port 8080 being used by another program (an older
  PrintWarden still running in a window, for example).
- **Nothing happens when I start it a second time:** that is by design, it opens the dashboard of the one already running.
- **No tray icon on Linux:** the icon needs a system library (AppIndicator) that depends on your desktop, and GNOME hides
  tray icons without its *AppIndicator and KStatusNotifierItem Support* extension. PrintWarden keeps running without the
  icon. Open the dashboard in a browser and quit with `.venv/bin/python -m printer_control tray --stop`; the package to
  install is in [install](install.md#linux-desktop). The Linux tray has not been tested on a real desktop.
- **It didn't start after I logged in:** open the tray menu and check **Start when I log in**, or look in the Startup
  folder (`shell:startup` in the Windows Run box) for a PrintWarden shortcut.

## Slicing and timelapse

- **"Bambu Studio isn't installed":** slicing needs Bambu Studio's command line on this computer; see
  [where it is looked for](slicing.md#finding-bambu-studio). Otherwise slice in Bambu Studio and upload the
  `.gcode.3mf` with New job. Restart PrintWarden after installing it.
- **"The slicer used more than N GB and was stopped":** the slice hit `slicer_memory_gb` (default `auto`: half this computer's memory; Windows only) and
  was killed, so nothing was sliced or sent. Use a simpler model or one filament, or raise `slicer_memory_gb` in
  `config.toml`; `0` turns the cap off. See [the memory cap](slicing.md#the-slicers-memory-cap).
- **No timelapse video:** needs `ffmpeg`; frames are kept per layer within `timelapse_mb`. A print with no layer
  number from the printer falls back to one frame every two minutes.

## Backup and restore

- **"A print is on, or the printer can't be reached":** restore only when idle; it restarts the service.
- **"That isn't a Printwarden backup" / "from a newer version":** use a zip downloaded from this dashboard, from
  this version or older.
- **Restore went wrong:** the copy of the previous data is in `data/backups/pre-restore-*.zip`; restore that.

## Still stuck

Collect: the log lines around the problem, the dot's list, your firmware version, and the output of
`python -m printer_control status` (on the Windows app, the exact form is in [install](install.md#running-a-command-on-windows)). Never paste `config.toml`: it holds your access code and keys.
