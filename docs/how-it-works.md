# How it works

A map of the program for anyone who wants to understand it, fix it or extend it, with the reasons
behind the design. For what each feature does, see [dashboard.md](dashboard.md) and
[watcher.md](watcher.md).

## One process, a few threads

`python -m printer_control` runs everything in a single process, so there is exactly one connection to
the printer (an A1 or P1S accepts only a few, and the Bambu app and Bambu Studio each take one).

```
printer ──MQTT 8883──►  Printer.state (merged reports)  ──►  dashboard · watcher · journal · health · push
        ◄── commands ──  pause / resume / stop / light / start / gcode
        ── camera 6000 ─►  CameraFeed (printer camera, on demand)
        ── FTPS 990  ──►  curl (list, upload, download, delete, rename)
USB webcam ─ffmpeg─►  CameraFeed (webcam, on demand)
```

| Thread / server | Runs | Does |
|---|---|---|
| uvicorn, port 8080 | `dashboard.py` | the web page and its API (looking is open, controls need the PIN) |
| uvicorn, port 8790 (local only) | `remote.py`, `tools.py` | the claude.ai connector (MCP over OAuth) |
| MQTT loop (paho) | `bambu.py` | receives the printer's reports, reconnects by itself |
| watcher loop, every 10 s | `watcher.py` | decides when to look, judges, pauses, alerts |
| health supervisor, every 15 s | `health.py` | reconnects a silent printer, proves requests still get answered (fresh MQTT session if not), restarts a dead watcher, alerts |
| journal loop, every 5 s | `journal.py` | records jobs, timelapse frames, the watcher's pictures |
| webhook worker | `webhook.py` | sends JSON events to your other tools |
| camera feeds | `camera.py` | open a camera only while something is looking at it |

## The modules

| File | Role |
|---|---|
| `bambu.py` | The printer: MQTT status and commands, the camera stream, FTPS through `curl` |
| `state.py` | Turns the printer's raw reports into one readable status; knows the job states |
| `controls.py` | Speed, fan, preheat, and renaming/deleting files, each with its checks and fixed G-code |
| `preflight.py` | Reads a sliced file and refuses one that isn't safe for this printer (see [safety.md](safety.md)) |
| `slicer.py`, `models.py` | Bambu Studio's command line, and fetching model files from links (fenced) |
| `job.py`, `toolpath.py` | What the sliced file says is printing; the toolpath for the 3D view and the expected picture |
| `watcher.py`, `judges.py` | The watcher's decisions and the judge backends (Claude, OpenAI-compatible) |
| `verdicts.py` | The SQLite database of every look and your Right/Wrong labels; the scorecard |
| `health.py` | The picture of what is working, and the supervisor that keeps it working |
| `journal.py`, `library.py`, `push.py` | History and timelapse; spools, queue, maintenance; Web Push |
| `dashboard.py` + `dashboard.html` | The web server and the single-page app |
| `remote.py`, `tools.py` | The Claude connector: a one-user OAuth server and the tools it offers (see [claude.md](using-claude.md)) |
| `printers.py` | The printer-model table (A1, P1S): Bambu's ids, start G-code line, profile names, nozzles, capabilities (the P1S has an AMS, the A1 row does not) |
| `ams.py` | The AMS rules, pure: which slot feeds each filament a plate uses, and the `ams_mapping` for the start command |
| `setup.py`, `discover.py` | First-run setup page and finding the printer |
| `tray.py`, `desktop.py` | The desktop app: a tray icon that runs the program as a supervised child process, and the Start Menu / launcher / start-at-login entries |
| `backup.py`, `webhook.py` | Backup/restore, JSON webhook |

## Where data lives

`config.toml` and the `data/` folder are in the project folder, or in `PRINTWARDEN_HOME` (the Docker
image uses `/data`). The tray app (`python -m printer_control tray`) sets `PRINTWARDEN_HOME` for the program it
runs to a per-user folder (`%APPDATA%\PrintWarden`, `~/.local/share/printwarden`), unless the project folder
already holds a `config.toml` or `data/`, in which case that stays. It also keeps `printwarden.log` there.

```
config.toml          printer address, access code, keys (secrets; 0600; never in a backup)
data/library.json    settings, spools, maintenance, the queue
data/journal/        journal.json (jobs, looks), media/ (plate pictures, end photos, timelapse frames)
data/verdicts/       verdicts.db (every look and its label), photos/
data/models/ sliced/ downloaded models; sliced files ready to send
data/job/            the running job's .3mf, copied off the printer for the watcher
data/backups/        copies saved automatically before a restore
```

## Design decisions, and why

- **Status is never served stale.** `snapshot_state` raises if the printer can't be reached rather than
  return old data: acting on a stale "idle" is how a print starts on top of another.
  `known_state` is the other half: what the printer last said, without asking, used where asking would
  fail (for example while deciding whether to alert about an unreachable printer).
- **The A1 only reports what changed.** After a reconnect, a new job, or sending a job, the program asks
  for a full report (`pushall`) because anything reported while away is lost.
- **Commands are confirmed by state, not by replies.** A reply can be lost when the command arrived. "Started"
  means the printer shows the job preparing or printing; "paused" means it shows PAUSE.
- **Reports flowing does not mean commands work.** Once an MQTT session kept receiving reports
  while two start commands got no reply at all (a one-way session); only a new session fixed it. So the
  supervisor periodically sends a request and waits for its answer (`link_check`), opens a new session
  if there is none, and `start_print` does the same once, retrying the start only when the state shows
  an idle printer and no job, so it can never start twice.
- **Files go through `curl`.** The printer's FTPS server requires TLS session reuse on the data
  connection, which Python's `ftplib` can't do.
- **Nothing typed on a page reaches the printer as G-code.** Controls build their own lines from fixed
  numbers inside the safe ranges.
- **Controls need a session and a header a cross-site form can't send.** The PIN protects every
  state-changing request; the claude.ai connector has its own long password because it faces the internet.
- **Downloads are fenced.** The server fetches model files, so it checks every address (and every
  redirect) is public https and caps the size: a link must never reach into your home network.
- **One way to judge, many judges.** `judges.py` gives every backend the same call; the pause rules stay in
  the watcher so a different model can't change when a print is paused.
- **Everything optional fails soft.** A broken job lookup, expected-picture render, recorder, webhook,
  camera check or judge never stops the watcher or a start.
- **Ages use a monotonic clock.** A clock change (NTP, daylight saving) must not look like a dead printer.
- **Restoring is all-or-nothing and restarts the service,** because the old data is in memory. It refuses
  during a print: a restart would interrupt the watcher.

## Printer quirks worth knowing

Seen on the A1 unless it says otherwise; the P1S is expected to match but has not been run on real hardware.

- The external spool's type and colour come from the printer's external-spool report. On a P1S the AMS report (units, slots, humidity, which slot is feeding) is merged by unit and slot id, because the printer sends only what changed; a slot that reports only its id is empty. The A1 reports no AMS and behaves as before. Spool records know their slot ("A1" to "D4", or "Ext"), and a job's grams are deducted from the spool in each slot that fed it. Not yet seen on a real P1S with an AMS.
- The camera on port 6000 is a single stream (the P1S's live view is the same local stream in Bambu's printer file); the webcam is a separate USB device read with `ffmpeg`.
- A few connections at once: the Bambu app, Bambu Studio and this program each hold one.
- The levelling key in a start command: firmware reads `bed_leveling` or `bed_levelling` depending on the
  source, so both are sent.
- A stopped print ends as FAILED; `print_error` (and the HMS list) say whether anything went wrong.
- Planned pauses (a nut or magnet insert) are normal: a pause with no new error is not reported as a problem.
- Error codes: an HMS alert is shown as the code the printer's screen and Bambu's wiki use (for example
  `0300_8013`), with Bambu's own text from `hms_en.json`.
