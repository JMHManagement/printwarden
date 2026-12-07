# The dashboard and what it keeps

The dashboard is one web page served by the same process as everything else, on port 8080 of the
machine you installed it on. Looking at it is open to anyone on your network; every control (pause,
start, delete, settings) needs a 6-digit PIN that you choose on the first visit. This page describes
every part of it, what it stores and where, and the extras around it (backup, health, files,
integrations). Install steps are in [install.md](install.md); every setting is in
[configuration.md](configuration.md).

## What each tab does

- **Now** is the one to keep open during a print: how long is left, the live pictures from the printer's camera, a 3D
  picture of the layer being printed, the buttons to pause, resume or stop it and to switch the light, and what the
  watcher last thought of it.
- **Files** is where a print starts. It lists what is on the printer's SD card, lets you upload a model or paste a link,
  slices it, shows a preview and sends it. Starting always shows the checks first.
- **History** lists every print with how it ended, a timelapse video if you want one, a "print again" button and some
  statistics.
- **Printer** is everything else: print speed and fan, the light, the AMS panel (only when the printer reports an AMS), your filament spools, maintenance reminders and
  **Settings** (phone notifications, keeping the screen awake, the lock, the Claude connector's address and password).

The colour dot at the top right says whether the printer, the cameras and the watcher are all working; tap it for the
list. Anything that changes the printer asks for your 6-digit PIN.

## Overview

- One service runs both the dashboard (port 8080, local network) and the Claude connector (port 8790, bound to this machine only; put your https front end, such as Tailscale Funnel, in front of it and set `public_url`; see [claude.md](using-claude.md)).
- The dashboard has four tabs:
  **Now** (time left and done-at, both cameras, a 3D view of the job's toolpath, a timeline you can
  drag back through the snapshots or ahead through the layers, pause/resume/stop/light,
  temperatures, the watcher's last verdict; Details and Watcher one tap away), **Files** (the queue,
  the SD card's files with plate pictures, New job: upload or link → slice → preview → send),
  **History** (every job, with a timelapse flipbook, MP4 download, print
  again, and Stats) and **Printer** (speed level, part fan, light, preheat/cool down when idle,
  Filament spools, Maintenance by print hours, Settings: notifications, keep awake, lock, connector).
  The nozzle in the 3D view
  is a simulation (tagged "Nozzle · est."): the printer doesn't report where its nozzle is,
  so it is paced by the layer's estimated time (from the G-code, scaled to the slicer's own total)
  from when the service saw the layer start, and never leaves the layer the printer reports. Just
  after a service restart that start is unknown, so the nozzle waits at the layer's first point
  until the next layer change. Green is only ever that live layer; the part takes the loaded
  spool's colour. Every control needs a 6-digit PIN, set on the page's first visit (`pin_hash` in
  `config.toml`; clear it to choose a new one). Deleting `session_secret` signs every browser out.
- The claude.ai connector has its own long password (`password_hash`), because it is on the
  public internet where a 6-digit PIN could be guessed over time. Set it, and the connector's public address, on the dashboard once
  signed in (Printer → Settings → Claude connector). Both are refused while a print is running, because saving restarts
  the program. (There is also `python -m printer_control set-password`; on Windows see
  [the exact form](install.md#running-a-command-on-windows).)
- On an iPhone, open the dashboard in Safari and use Share -> Add to Home Screen to get it as a
  full-screen app. Notifications and the claude.ai connector need an https address (for example a
  Tailscale `https://<your-tailnet>.ts.net:8443` address).
- USB webcam (optional, Linux only for now: it reads the camera through ffmpeg's `v4l2` input, which Windows doesn't
  have): set `webcam_device` in `config.toml` to its device path (for example `/dev/webcam`). Not yet seen working.
- `config.toml` holds the access code and password hash; keep it out of version control.
- What the dashboard keeps, all under `data/`: `journal/` (`journal.py`: each job's
  start, end, result, grams and slicer time, plate picture, end photo, timelapse frames (see below),
  and the photos of the last 24 watcher looks, which are the very
  pictures Claude judged), `library.json` (`library.py`: spools, maintenance reminders, the queue,
  settings), `push.json` (`push.py`: the VAPID key and the devices signed up for
  notifications), `thumbs/` (plate pictures of SD-card files, fetched once).
- Timelapse: a webcam frame is taken once per layer (every nth layer above 300 layers; every 2 min
  if the printer reports no layer), no faster than every 5 s, and shrunk to 960 px wide. The
  project never moves the toolhead or changes a print for a timelapse, so there is no head parking
  and the picture is steadier or shakier as the head happens to sit; the printer's own timelapse
  stays off. Frames are kept within a disk budget, `timelapse_mb` (default 2000), by dropping the
  oldest finished jobs' frames first; the running job's frames and every end photo always stay.
  The MP4's frame rate follows the frame count (8 to 30 fps). A finished job's page has a Delete
  timelapse button (tap twice) that removes its frames and video. Not yet seen on a real print.
- Spools are deducted when a job ends, by the slicer's grams (times the progress reached, for a job
  that didn't finish), from the spool marked loaded. Costs show only when a spool has a price per kg.
  **With an AMS** each spool also has a slot ("A1" to "D4", or "Ext", the external spool, which is what "loaded"
  means). A slot holds one spool. A job started from AMS slots is charged filament by filament to the spool in each
  slot that fed it (the slicer's grams per filament, scaled by progress for a job that didn't finish), and its cost uses
  each spool's own price per kg. A job started from the printer's screen, or with no slot record, is charged to the loaded
  spool as before. The Filament page lists the spools in the AMS apart from the shelf, and where a spool can be put on the
  printer there is a slot choice (Ext, plus A1 to D4 when the printer has an AMS). A spool's page can record which slot it
  is in; that only keeps your records, it does not change what the printer thinks is in the slot.
- **The AMS panel** (Printer page, shown only when the printer reports an AMS): one block per unit with its humidity, a
  row per slot (colour, type and name, percent left or "?" when the printer does not know, "Empty"), a marker on the slot
  feeding the printer, and a line for the external spool. Not yet seen on a real P1S with an AMS.
  Maintenance counts recorded print hours plus "hours the printer had before" (Maintenance page).
- **Scan a spool** (Printer, Filament): photograph the spool's label with the phone camera. The same
  vision model as the bed check (`judges.make_label`, so it needs the watcher's judge on; with it off the form
  is filled by hand) reads type, colour name, brand, weight, diameter and the printed nozzle and bed
  temperature ranges into a form (`/api/spool/scan`, JPEG or PNG up to 10 MB, nothing is saved). The colour is
  the model's guess from its name, so check it. "Add spool" (`/api/spool/add`) stores the spool; with
  "Loaded now" and "Set on printer" ticked it also sets the printer's external spool (type, colour, nozzle
  range) with `ams_filament_setting` and reads the printer's state back to confirm. If the printer step fails
  the spool is still added and the message says so; setting the printer is refused while a print is running.
  "Set on printer" / "Load on printer" on an existing spool does the same from its stored fields (an old
  free-text material like "PLA+" is treated as PLA). The A1 and P1S take 1.75 mm only, so any other diameter is
  refused. The `ams_filament_setting` message (ams_id 255 / tray_id 254) was confirmed on an A1 with firmware 01.04.
- Starting a print from the dashboard: the page takes a fresh photo from each camera
  (`/api/bed-check`), you tick "the bed is empty", and `/api/start` then runs the connector's
  own `start_print` with all its checks. The photo's token is good for 3 minutes and one start. The
  queue never starts anything by itself. On a printer with an AMS the sheet first asks the server which filaments the file
  uses (`/api/ams/plan`) and shows one picker for each, with the filament's colour and type, listing the slots that hold that
  type; the server's pick is preselected and its notes or problems are shown. Start stays off while a filament has no slot
  chosen, no slot holds its type, the external spool is mixed with AMS slots, or two different filaments share a slot, and
  the slots chosen go to `/api/start` as `slots` (the server checks them again). The sheet also has three switches: bed leveling (on by
  default), flow calibration and the printer's own timelapse (off by default) (see [safety.md](safety.md)).
- Printer controls (`controls.py`): speed level and part fan any time during a print (the page asks
  before changing a running print); preheat (PLA 220/55, PETG 250/70, TPU 225/35, inside
  `preflight.py`'s ranges) and cool down only while idle. The G-code lines are fixed in the server.
- Error codes are shown with Bambu's own text (`hms_en.json`, from
  https://e.bambulab.com/query.php?lang=en; refresh it the same way) and, for HMS codes, a link to
  Bambu's wiki page.
- Notifications (Web Push, `push.py` + `static/sw.js`): finished or failed, paused, the watcher
  worried, a planned filament change 2 layers away, new printer alerts. An iPhone only allows them
  for the Home Screen app opened from the https Tailscale address, iOS 16.4 or later; at the plain
  http address the Settings page explains this. Not yet seen arriving on a real iPhone.
- The page itself is sent with `no-store`; files under `printer_control/static/` (fonts, icons) are
  cached for a week, so a changed static file needs a new file name.
- To try dashboard changes against the live printer without deploying:
  `python tools/dev_preview.py COPY_OF_current.3mf` serves the local page, static
  files and toolpaths on port 8766 and forwards other GETs to the running service (POSTs refused, so
  the start sheet's bed photo, slicing and every control can't be tried there).
  Open `/?fake=LAYER` there to pretend the job is printing from LAYER (for watching the nozzle);
  `/dev/fake?pause=1`, `?pause=0`, `?forget=1`, `?next=1` and `?off=1` steer it. Dev tool only.

## Health

A small dot at the top right of every page (words and a red or amber dot when something is wrong;
tap it for the list) says whether the printer is connected, each camera works and the watcher is
still running (`health.py`, `/api/health`). A supervisor checks every 15 s:

- A printer that has been quiet for a minute is asked for a full report first: an idle A1 can stay
  silent for minutes, so silence alone is not a failure. If it is still silent after 150 s the MQTT
  connection is reopened (at most once a minute).
- During a print only, one alert (webhook, same words as other alerts) when the printer
  can't be reached for 3 minutes, when a camera has failed for 3 minutes ("the watcher is partly
  blind"), or when the watcher stopped checking; and one when each is back.
- A watcher whose loop thread died is restarted. One stuck inside a call (its heartbeat is over 5
  minutes old, while a Claude look takes about 10 s) can't be restarted from outside: it is
  reported, and restarting the service is the fix.

## Backup and restore

Settings, under **Printer, Settings, Backup** (PIN-protected): **Download backup** gives one zip with
your settings and spools (`library.json`), job history (`journal/journal.json`) and the verdict
database with your Right/Wrong ratings. Tick *Include pictures* to add the journal and verdict photos
(large; timelapse videos are left out, they are rebuilt from the frames). It never holds `config.toml`,
the access code, API keys, password hashes or session secrets (`backup.py`).

**Restore from a backup** takes such a zip. It checks the whole file first (only the expected files,
plain names, a size cap, valid JSON, a SQLite integrity check) and changes nothing if anything is
wrong; then saves a copy of the current data in `data/backups/pre-restore-*.zip` (the last five are
kept), replaces the files and restarts the service (systemd or Docker brings it straight back).
It is refused while a print is on, or when the printer can't be reached to check, because the restart
would interrupt the watcher. A data-only backup brings no pictures; the ones already on disk are kept (they just stop being
shown). A backup with pictures also tidies pictures its history doesn't use, never timelapse videos.
Files are replaced all-or-nothing: a failure part-way puts the old ones back. The printing check runs
again right before anything changes, since a print may start during a long upload. To move to a new machine: install, restore the zip, then enter
the printer settings in `config.toml`.

## Integrations and file management

- **Webhook** (`webhook_url`, optional `webhook_secret`; `webhook.py`): one JSON POST per event, for
  Home Assistant, n8n or a script. Events: `job_started` and `job_ended` (`job`: id, name, result,
  layers, progress, started, ended, error, material), `alert` (`text`, the same words you
  get: a pause, a failed print, a finish) and `look` (a watcher look that was not "ok": verdict,
  confidence, reason, failure mode, trigger, job, layer). With a secret, each body carries
  `X-Printwarden-Signature: sha256=<HMAC-SHA256 of the body>`. Sending never blocks the watcher; a
  receiver that is down is simply skipped.
- **Files on the printer's card** (Files page, PIN-protected): Rename and Delete next to each file.
  Only plain printable names (`.3mf`, `.gcode`, `.gcode.3mf`), only files the printer lists, never
  the file being printed, preparing or paused, and a rename keeps the file's kind and never
  overwrites another file (the card ignores capital letters, and so do these checks). Delete asks for a
  second tap. While a job can't be matched to a file on the card, nothing is changed. File changes wait
  for a start from the dashboard to finish; a start from Bambu Handy or the connector at the same
  instant is not covered. Not tried on a real card yet. Deleting
  is not available through the claude.ai connector, by design.

## Tips

- **Put it on your phone's Home Screen.** On an iPhone open the dashboard in Safari, Share, Add to Home
  Screen. Notifications and the connector need an https address; a Tailscale address works well.
- **Reserve the printer's address in your router.** The dashboard (and everything else) finds the printer
  by its address; if the router hands it a new one, the dot at the top right turns amber.
- **A second pair of eyes.** The Health dot is the quickest way to see that the printer, both cameras and
  the watcher are all working before you leave a print.
- **Backups before big changes.** Download a backup before changing model or prompt, or moving machines:
  restoring one also saves a copy of what it replaces.

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
