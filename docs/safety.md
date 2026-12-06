# Safety rules and how the printer is protected

What this program will and will not do to your printer, and the checks it makes first. The rules are
in code and covered by tests; they exist because a real print failed early on (a file with
another start G-code held the nozzle too cold).

## Firmware

Newer Bambu firmware has "authorization control": the printer refuses **start, pause and stop** from third-party
software (status, cameras and files keep working) unless it is on older firmware or in LAN-only mode with Developer Mode.
The last firmware without it is **01.04.00.00** on the A1 (tested here) and **01.08.01.00** on the P1S (from Bambu forum
reports, not from Bambu, and not tried on a P1S here). The values are in `printers.py` (`last_open_firmware`,
`auth_firmware`). The full explanation and both ways out are in **[firmware.md](firmware.md)**.

When the printer refuses a command for authorization (error 84033543, or a reason that says so), every command says what
to do about it, for the model it is talking to: (a) put the printer back on its last firmware without the control, which
keeps Bambu Handy working, by updating from the SD card (Bambu's wiki, "Firmware update from SD card"); or (b) turn on
LAN-only mode and Developer Mode on the printer, which disconnects Bambu Handy and the cloud. Nothing here tries to get
around the refusal. A printer that ignores a start without answering gets the same advice added to the failure message.

The program asks the printer for its firmware version once (the `get_version` request) and warns, on the
dashboard's connection panel and in the setup page's connection test, when the version is at or past the
boundary for its model. The warning says "may": with LAN-only mode and Developer Mode on, newer firmware works,
and the program cannot see whether that mode is on.

## The rules

- `start_print` refuses unless the printer is idle with no alerts, the file exists, and the caller
  confirms it looked at a camera photo of an empty bed.
- `start_print` also reads the file itself first (`preflight.py`): the server's own copy if
  `send_to_printer` uploaded that very copy, otherwise a fresh download from the SD card. It takes
  only `.gcode.3mf` files and refuses unless the file was sliced for the configured model (`printer_model` in
  `config.toml`: A1 or P1S; the file's own `printer_model` "Bambu Lab A1" or "Bambu Lab P1S", or model id N2S
  or C12; a renamed copy of the profile is fine; the A1 mini and the P1P aren't) and the nozzle the printer
  reports, names its build plate, runs Bambu's start G-code for that model (the `;===== machine: A1 ===`
  line, or `;===== machine: P1S-0.4 ===` for the P1S, in the settings and in the G-code; the A1 mini's and the
  P1P's don't count, and neither model's file passes on the other), prints one filament of the type set for the external spool, and holds sane
  temperatures for it (nozzle / bed): PLA 190-230 / 45-70 °C, PETG 230-270 / 60-90 °C, TPU
  200-240 / 25-55 °C. Any other type is refused, with a note to add its ranges (`NOZZLE_RANGES`,
  `BED_RANGES` in `preflight.py`). The 45 °C PLA minimum rules out PLA on the Cool Plate and
  SuperTack plate (35 °C in Bambu's profiles). Temperatures are checked in the settings and in
  the G-code: the setpoint when the first layer starts and every change after it, a heater
  turned off mid-print included (the end G-code, after `MACHINE_END_GCODE_START`, isn't read),
  because the start G-code's own steps (140 °C to probe, the print temperature minus 50 to
  wipe) are not printing temperatures. The bed setpoint when the first layer starts must also
  equal the settings' temperature for the file's plate (`textured_plate_temp_initial_layer` and
  the like). Temperature commands are read however they are written (`m104`, `M104S220`,
  `M109 R220`, `N10 M104 S220*45`). If the spool reports no filament, it refuses
  and says so: set it on the printer's screen or in Bambu Handy. This is what a file that held
  PETG at 205 °C (a file with a generic start G-code) now fails on. A damaged or
  password-protected file is refused, not crashed on.
- After sending, `start_print` waits up to 60 s until the printer reports PREPARE or RUNNING for
  that job (by `subtask_name`, the file name without `.gcode.3mf`, or `gcode_file`); otherwise it
  reports failure with the printer's error code and alerts. If the printer never answers the start
  command, it still waits, since the job may have arrived, and reports what the state shows.
  Worst case, when every step is slow or times out, `start_print` returns in under 5 minutes:
  up to 18 s per status read (two before sending, and one more past the 60 s wait), 30 s for
  the file list, 120 s for the download (none when the server's own copy is checked), 25 s for
  the start command, and the 60 s wait itself. If the printer can't be reached at all, it fails
  within 18 s.
- `pause_print`, `resume_print` and `stop_print` first check there is something to act on (stop
  says "Nothing was printing" and sends nothing when the printer is idle, finished or failed),
  then wait up to 15 s to see the state change. If it hasn't changed, they say "Not confirmed
  yet" (the printer may still be finishing buffered moves), whether or not it answered.
- `send_to_printer` refuses to overwrite the file the printer is printing (or has paused).
- `list_files` lists the printable files (.3mf, .gcode) with `can_start`: only `.gcode.3mf` files
  can be started.
- What a command reports: `start_print` says "Started" only once the printer shows the job
  preparing or printing (waiting up to 60 s), and pause / resume / stop say they're done only
  once the printer shows the new state (waiting up to 15 s). A refusal is reported as failure.
  A missing answer isn't taken as failure, since the reply can be lost when the command arrived;
  the state decides. `set_light` counts as done when the printer answers it.
- Three of Bambu Studio's print options are switches on the dashboard's start sheet, and optional
  parameters of the chat `start_print` tool: **bed leveling** (on by default), **flow calibration** and
  the printer's own **timelapse** (both off by default). Nothing is remembered between starts. The
  dashboard accepts only a real `true` for flow calibration and timelapse and only a real `false` to turn
  leveling off; the connector's tool takes booleans, and the connector's argument parser may read words
  such as "yes" or "no" as booleans first.
  With bed leveling off the printer uses the mesh it already has; flow calibration measures the loaded filament's flow dynamics
  (pressure advance) and uses some extra filament, which matters on the external spool because it
  has no RFID tag to say which calibration to use. `vibration_cali` and `layer_inspect` are always
  off (neither the A1 nor the P1S can inspect the first layer). Unlike Bambu Studio, flow calibration is off by default here. The P1S has no flow calibration option in Bambu's printer file, so a start that asks for it is refused (the dashboard hides the switch).
- Status is never served stale: if the printer can't be reached, the tool says so. It has
  `finished` and `failed` flags (a print someone stopped also ends as FAILED; `print_error` says
  what went wrong, if anything) and `filament`: the type and colour set for the external spool
  (jobs are always sent with `use_ams` false and nothing mapped, so they print from the external spool, with or without an AMS on the printer; an AMS is not supported, and a file that prints with more than one filament is refused).
- The printer reports only what changed. A new job (the printer entering PREPARE, or another
  `subtask_name`; not `gcode_file`, which changes within a job and reads "" after a failed print)
  clears the last job's progress, and the next status read asks the printer for a full report,
  since a reprint wouldn't resend an unchanged `total_layer_num`. Sending a job does the same, and
  so does a dropped connection, since changes reported while away are lost. The error that ended
  a print stays in the status until the next job is being prepared. A report that can't be read
  is logged and skipped (in the service log), so it can't stop the status.


[Back to the README](../README.md) · [All documentation](../README.md#documentation)
