# Status: what is proven and what is not

PrintWarden 1.1.0 was built and tried around one printer on one home network. This page is honest about what has been
seen working on real hardware and what has only been tested against fakes (the automatic tests never touch a real printer).

## At a glance

| | |
|---|---|
| **Bambu Lab A1** (0.4 mm nozzle, external spool, firmware 01.04.00.00) | Seen working: status, cameras, files, the Claude judge on real pictures, the setup page's printer search |
| **Bambu Lab P1S** | **Not yet run on a real printer.** Built from Bambu's own files and tested against fakes only |
| AMS (P1S) | **Built, not yet tried on a P1S with an AMS.** Slot reading, the slot-to-filament mapping, the temperature rules for multi-filament files, per-slot spools and the dashboard panel are tested against fakes and hand-built test files (not a real multi-colour slice). The A1 is unchanged and has no AMS support |
| Windows, Linux and Docker installs | The code and installers are tested with fakes; **the Windows installer, the Linux installer, the tray app and the Docker image have not been tried on a clean machine** |

## Seen working on the real A1 and a real network

- Status, both cameras (live stream and snapshots), the file list, file rename and delete on the SD card (with a test
  file), and the Claude judge on real pictures with the job file and the expected picture.
- The setup page's printer search found the real printer and its serial number.
- The reconnect nudge for a silent MQTT connection, the health checks, backup and restore of the real data (into a scratch
  folder), the bed-clear check on the empty plate, and the webhook against a local receiver.
- A print has been started over the connector. That first one failed (a sliced file whose start G-code held the nozzle too
  cold for PETG), which is why `start_print` now reads and checks the file itself. Seen on the printer afterwards: the
  nozzle size, the external spool's type and colour, and the job name echoing what `start_print` sent.

## Not yet seen working, on any printer

- **A real failure.** Claude has judged real healthy prints correctly, and the prompt was checked on crudely edited
  (synthetic) failure frames, but neither Claude nor the detector has been seen catching a real failure. The pause rules
  are hand-picked, not tuned: that is what the Right/Wrong ratings and the scorecard are for.
- **The checks on a real start.** The file checks and the wait for the printer to start were written after that first print and
  have not yet been watched on a real start. Which levelling key the firmware reads is also unconfirmed (`bed_leveling` or
  `bed_levelling`), so both are sent. **Open item:** confirm that the levelling stage shows on the printer's screen at the
  start of a print that PrintWarden started. If you run it, please say what you see.
- **Model links.** Printables pages resolve to their files through its public API (tested against the live API for the file
  list and download link; the file download itself only with fakes). MakerWorld needs a signed-in download, so it is
  explained, not attempted by default; the signed-in route is not proven.
- **The dashboard can start only `.gcode.3mf` files** at the top of the SD card (the ones PrintWarden or Claude put there).
  Jobs sent from Bambu Studio sit in `cache/` as `.3mf` and are not listed.
- **Speed, fan and preheat commands** (`print_speed`, `gcode_line`: documented by others, untested on this firmware), a Web
  Push arriving on an iPhone, and the dashboard on a real iPhone at all (checked in a desktop browser at 375 px).
- **Timelapse** videos from a real print, and a USB webcam.

## The P1S: built from Bambu's files, never run on a real printer

The P1S is a second row in the printer-model table (`printers.py`), with every value read from Bambu Studio 02.09's own
profile files: model id C12, serial prefix 01P, the start G-code line `;===== machine: P1S-0.4 ===`, the X1 Carbon quality
presets it borrows, and no flow calibration. What has been checked:

- A real file sliced with Studio's command line for the P1S passes the P1S file checks and is refused on an A1, and a real
  A1 file the other way round. The profile lookup finds a profile for each of its four nozzles and the standard qualities.
- The camera is the same code as the A1's (JPEG frames over port 6000: Studio's `C12.json` lists the live view as `local`),
  and nothing in it is tied to a model.
- The watcher's prompt describes the connected model: the P1S's wording (an enclosed machine, a bed that only moves up and
  down, a camera in the chamber's front-left corner) is written from Bambu's files and is untested on real frames. The A1's
  wording is the one tuned on real frames.

What has not: a connection to a P1S, the setup page finding one, the camera, the file list, pause, stop and start, and the
watcher's verdicts on a P1S. In particular the `file:///sdcard/` address in the start command is the A1's and is unconfirmed
for the P1S (see `start_url` in [troubleshooting](troubleshooting.md#the-p1s)). The P1S's last firmware without authorization
control (01.08.01.00) comes from Bambu forum reports, not from Bambu: see [firmware.md](firmware.md).

### The AMS on the P1S

Built from the printer's reports as other projects document them (see the comments in `state.py` and `bambu.py`) and from
Bambu Studio's own files, and tested against fakes plus multi-filament test files built by hand from Studio's installed P1S
templates. Those files were **not sliced**, so a real multi-colour slice from Studio is itself still unproven. What has
**not** been seen: a real AMS report on a real P1S (the slot, humidity and "feeding now" fields),
`ams_mapping` being accepted by a printer and the right slot feeding each filament, `ams_filament_setting` for an AMS slot
sticking, the flush-temperature rule against a real multi-colour print, and a spool reporting its remaining percent.
Until someone runs it, treat a multi-colour start as an experiment and stay with the printer. **AMS Lite is not
supported yet:** an A1 with an AMS Lite shows no AMS and prints from the external spool as before. The external spool
can't be mixed with AMS slots. See [safety](safety.md#the-ams).

### The slicer's memory cap

Stopping a Bambu Studio slice that uses more than `slicer_memory_gb` (default `auto`: half this computer's memory) is
tested against fakes only. A real single-filament slice has run under the cap (it used about 0.1 GB); a real
multi-colour slice has not, so whether one stays under it is unknown. If a slice you expect to work is stopped, set a
higher number (see [slicing](slicing.md#the-slicers-memory-cap)).

## Not tested at all

- Any printer other than an A1 with a 0.4 mm nozzle and a single external spool, apart from the P1S above.
- The Docker setup, the install scripts and the tray app on a clean machine, and the Linux tray on a real desktop.

If you run it on a P1S, or anything on this page that says "not yet", please open an issue with what you saw: that is the
most useful thing you can do for this project.

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
