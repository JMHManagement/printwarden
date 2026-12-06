# The failure watcher

The watcher looks at a running print and **pauses it (never cancels it)** when it has clearly failed.
This page is the full description: what looks, how often, what it is told, when it pauses, and the
extras (the first-layer look, the bed-clear check, Check now, the accuracy scorecard). The rules the
watcher follows, exactly as the code states them, are in the generated
[watcher-guidelines.md](watcher-guidelines.md); to use a model other than Claude see
[local-judge.md](local-judge.md).

## How it works

`watcher.py`, running inside the service, checks a print while it runs and **pauses** (never
cancels) when it has clearly failed:
- **Obico's detector** is the main watch: its open-source failure model (`obico-ml-api`, run as
  a Docker container next to the service, `detector_url`) scores a webcam frame every ~10 s.
  Free and fast, but it only knows spaghetti.
- **Claude** (`anthropic_api_key`; default `claude-opus-5-5`) is the backup. It looks at once
  whenever the detector gets suspicious, and on a sparse schedule of its own for what the
  detector can't see (a detached part, an empty bed, a layer shift, a blob on the nozzle):
  about `watch_per_print` (8) looks per print, spaced by the print's estimated length (the
  slicer's estimate from the job file, else minutes left and percent done from the printer) and
  clamped to `watch_min_minutes` (3) and `watch_max_minutes` (15). A 30-minute print gets a look
  about every 4 minutes, a 2-hour or longer one every 15. The first `watch_early_layers` (10)
  layers, where adhesion fails, are looked at every `watch_early_minutes` (1.5). `watch_minutes`
  (10) applies when the length is unknown, and while the detector is off or hasn't answered for
  2 minutes the looks are never further apart than `watch_blind_minutes` (5). Set all the minute
  values equal for a fixed interval. The confirming look 30 s after a failed verdict doesn't
  wait for the schedule. `/api/watcher` and `watcher_status` show the interval in use
  (`check_seconds`, and `checking`, e.g. "every 15 min (print about 120 min)"), and so does the
  dashboard's watcher line.
- **The tradeoff.** Claude looks cost money (a few cents each with three pictures and the slicer
  previews; roughly tens of cents for an ordinary print, see [claude.md](using-claude.md#the-watchers-own-claude-api-key)); the detector costs nothing. Leaning on the detector cuts the Claude bill several
  times over on long prints, at the price of a slower catch for the failures it is blind to: on
  a long print a detached part or a layer shift can go up to `watch_max_minutes` before Claude
  sees it, plus 30 s to confirm. Spaghetti, the most common failure, is still caught within
  seconds of the detector noticing. If your prints are short or valuable, or you have no
  detector, lower `watch_max_minutes` (the old behaviour was a look every 5 minutes); if cost
  matters more, raise it. Each look
  takes `watch_shots` (default 3) webcam pictures about 4 s apart, so the moving toolhead
  uncovers what it hid in the first one.
- Claude is also told **what is being printed** (`job.py`): the service copies the running job's
  sliced `.3mf` off the printer's SD card (`cache/<name>.3mf` for jobs from Bambu's apps) and
  reads each part's footprint, bed position and height, the filament type and colour, planned
  pauses and the slicer's preview pictures. Without this, a small dark part on the dark bed read
  as "nothing is printing". If the file can't be found, Claude is told the job is unknown and
  that a bare-looking bed is not a failure.
- What Claude is told (`prompt_for(model)` in `watcher.py`): a guide to the
  printer and its two cameras, written for the connected model (the A1's wording is the one tuned on real
  frames, apart from the room: see "Telling it about your room" below; the P1S, an enclosed machine whose bed only moves up and down, has its own description and camera
  view, and its cues about what moves are different: see `docs/watcher-guidelines.md`), the real failures (spaghetti, detached part, blob on the
  nozzle, layer shift, warping, under-extrusion, printing in air) and the normal things that look
  like them (purge and calibration lines, supports, brim, PETG strings, lamp glare, black on the
  dark plate, the room's cables). Its key test, on the A1: plastic on the plate moves with the plate between
  shots (on the P1S it stays put, since the bed only goes up and down), a blob moves with the toolhead, the
  room doesn't move, and a real failure shows in every
  clear shot. Absence alone (a part it can't find) is never a failure. The message gives the
  status, then what should be on the bed (each part's height now, where it sits in words, how
  easy it is to see, supports / brim / prime tower / ironing / print order, read from the file's
  project settings; colour from the spool the printer reports, since files often keep the
  profile's default colour), the slicer previews, the labelled pictures, and the detector's
  score last, so the score doesn't frame what Claude sees. Claude answers with observations per
  picture first, then failure mode, the pictures that show it (`seen_in`), verdict, confidence
  and a plain reason for your phone; the failure mode prefixes the event text.
- **First-layer check.** When the printer reaches layer 2 (layer 1 is down), Claude gets one dedicated
  look whose instructions are about adhesion: the part or brim not sticking or lifting, big gaps
  or missing footprint, nozzle too high or too low, plastic dragged around. Small cosmetic flaws
  are "ok" or "watch"; "failed" (failure mode `first_layer`) needs a part that has clearly not
  stuck, in at least two pictures. It is not a new kind of pause: it follows the same rule as any
  look (two failed verdicts at 0.8 or more, 30 s apart; pause only). A print joined after layer 3
  gets none. The verdict database stores it with trigger `first-layer`, so you can label and
  compare first-layer verdicts apart from the rest.
- **Expected picture (internal).** Each look also gets a computer-drawn picture of what the slicer says
  the print should look like now: the toolpath up to the current layer from straight above
  (`toolpath.render_expected`; bed grid, front at the bottom, older layers dim, the newest layer
  bright by path type), labelled "not a camera picture". Claude compares how many parts there
  should be, where they sit and their shape with the cameras: a part that has moved, or is
  missing, is easier to name. It is never shown in the dashboard, and is only sent when the
  file's layer count matches the printer's (so a stale file gives nothing). There is no camera
  calibration: the top-down view is compared against the plate's edges. Turn it off with
  `watch_expected = false`. Whether it helps or confuses the model is not measured yet; the
  labelled history is how to find out.
- **Choosing the judge, and the rules.** The model that looks at the pictures is a config choice:
  `judge` (`anthropic`, `openai` for any OpenAI-compatible server such as Ollama or llama.cpp, or
  `none` for the detector only), `judge_url`, `judge_api_key` and `judge_model`. See
  [docs/local-judge.md](local-judge.md). Only the Anthropic backend has been tried on real
  prints. When the watcher pauses, what it is told and what it never does is in
  [docs/watcher-guidelines.md](watcher-guidelines.md), generated from the code
  (`python tools/gen_guidelines.py`).
- A pause needs two failed Claude verdicts in a row, each at confidence 0.8 or more and, when
  Claude got several pictures, naming at least two that show the failure; or a sustained high
  detector score when Claude can't be reached. Thresholds at the top of `watcher.py` are
  hand-picked, not tuned.
- `tools/eval_watcher.py` runs the Claude check over saved cases (pictures, status, job file,
  expected result) against a given copy of `printer_control`, to compare prompts. It needs the
  API key from `config.toml`.
- When you resume a print it paused, the watcher starts over and watches the rest of the print
  (next Claude look after the interval in use). If no pause has shown within 60 s and the
  printer is printing, it says "pause not confirmed" and carries on watching; a pause that came
  and went between two looks counts as paused and resumed. If the printer doesn't answer the
  watcher's pause at all, it says the pause isn't confirmed yet. The next look then either
  confirms it, or finds it still printing, says so, and looks again 30 s later (pausing again
  if the print still looks failed).
- It also tells you when the printer pauses by itself (an error code or alert appeared or changed
  since it started or resumed printing: filament runout, HMS) and when a print finishes or
  fails, even with the watcher switched off. Pauses with no new error (from the screen, the app,
  a planned pause) are not reported, nor is a pause the printer was already in when the watcher
  started. Ends come from the printer object's own record of entering
  FINISH or FAILED (`bambu.Printer.entered_since`), so a job that started and ended, or an end
  followed at once by the next job, between two looks is still announced, once per end.
- Alerts (a pause, a failed print, a finished one) go to the JSON webhook (`webhook_url`) if set;
  the dashboard's own phone push notifications are separate (`push.py`).
- Status and the on/off switch are on
  the dashboard and in the `watcher_status` / `set_watcher` tools.
- **Verdict database** (`data/verdicts/verdicts.db` plus `photos/`): every look is stored with its
  trigger, detector score, verdict, job, layer and prompt version. The Watcher page has thumbs
  (Right / Wrong) on each look, so a labelled dataset builds up. Pictures of unlabelled looks
  beyond the newest `verdict_keep_photos` (500) are deleted; labelled pictures and all rows are
  kept. `python -m printer_control export-verdicts DIR [--all]` writes a manifest plus pictures.
  The pictures show the room, so exporting is a deliberate step.

## Setting up the free detector

The detector is optional, and free. On its own it is a first safety net (it only knows spaghetti and pauses only
when it stays sure for about a minute); next to Claude it lets Claude look less often, which is what keeps the
bill down. It is a separate program, Obico's open-source `ml_api`, from the
[obico-server project](https://github.com/TheSpaghettiDetective/obico-server) (the `ml_api` folder). It runs as a
Docker container and answers on port 3333. Follow Obico's own instructions to start it: they change, and this
project does not ship or pin an image.

PrintWarden needs two settings in `config.toml`:

```toml
detector_url = "http://127.0.0.1:3333"                           # where the detector answers
detector_image_url = "http://127.0.0.1:8080/camera/printer.jpg"  # the picture it should look at
```

How it works: every few seconds PrintWarden asks `<detector_url>/p/?img=<detector_image_url>`, and **the detector
downloads that picture itself**. So `detector_image_url` has to be an address the *container* can reach. It is a
camera picture served by PrintWarden's own dashboard: `/camera/printer.jpg` for the printer's camera, or
`/camera/webcam.jpg` if you have a USB webcam. Looking at the dashboard needs no PIN. With both settings empty, the
detector is off.

**On a Windows PC with Docker Desktop**, a container cannot reach the PC as `127.0.0.1`. Publish the detector's port
(`-p 3333:3333`, or `ports:` in a compose file) and point the picture address at Docker's name for your PC:

```toml
detector_url = "http://127.0.0.1:3333"
detector_image_url = "http://host.docker.internal:8080/camera/printer.jpg"
```

If Windows asks about the firewall for Python the first time, allow it on private networks (the installer
does not change firewall rules).

Not tried on a Windows PC: the Docker Desktop lines are what PrintWarden's settings call for, not something run
there. The watcher's startup line in the log says whether the detector is on.

## Watcher accuracy

The Watcher page has a link to its own scorecard page (`/api/scorecard`, `verdicts.VerdictDB.scorecard`),
built from your Right / Wrong ratings on its looks: how often it was right, false alarms (a look that
said watch or failed and you rated Wrong), misses (said all was well, rated Wrong), and a breakdown by
what it said, by why it looked (schedule, detector, first layer, confirming look) and, once you have
changed model or prompt, by model and prompt version. "Unsure" ratings are left out of the percentage.
Fewer than ten ratings is flagged as too few to mean much. It never changes how the watcher behaves.

## Bed-clear check

Before a start, the same judge (Claude or whichever backend you configured) looks at both cameras and
says whether the build plate is empty (`watcher.BED_PROMPT`; one call, a few cents; turn it off with
`bed_check = false`). It adds to the "I've looked, the bed is empty" confirmation, it doesn't replace it:

- **Dashboard:** under the bed photo the start sheet says what the camera thinks. If it is *sure*
  (confidence 0.75 or more) something is on the plate, the confirmation reads "start anyway" and the
  request must carry that override; otherwise the server refuses it. Unsure, empty, or a camera or
  judge that fails changes nothing: only a confident "not empty" ever gets in the way.
- **Chat (`start_print`):** refused while the camera is sure something is on the bed, with what it
  sees; there is no override through the connector, so a wrong "not empty" means starting from the
  dashboard where you can confirm it yourself.
- Many parts are black on the dark plate and hard to see: the prompt tells the judge to answer with
  low confidence rather than guess, so a part it can't make out never blocks a print. It also means it
  can miss one; your own look at the photo stays the safeguard.

## Check now

A *Check now* link under the latest look on the Watcher page makes the watcher look immediately
(`POST /api/watcher/check`, PIN-protected; only while a print is running and the watcher has a
judge). It is an ordinary look recorded with trigger `manual`: the same pictures, judge and rules, so
one failed verdict is still only a strike and the usual confirming look follows.

## Why it is built this way

- **Two watchers, one cheap and one smart.** A free detector (Obico) scores a camera frame every few
  seconds, but it only knows spaghetti. Claude can recognise any failure and can tell a real one from a
  false alarm, but each look costs money, so it looks on a sparse schedule and at once whenever the
  detector gets suspicious.
- **Pause, never cancel.** A wrong pause costs a tap on Resume. A wrong cancel loses the print.
- **Two agreeing verdicts.** One look can be fooled by glare, a hand in the frame, or the toolhead
  hiding the part. A pause needs two "failed" verdicts about 30 seconds apart, each confident, each
  naming at least two pictures. That one rule is what keeps a watcher that cries wolf from being
  switched off.
- **The pause rules live in the watcher, not in the model.** Swapping Claude for another judge changes
  what it sees, never when a print is paused.
- **Nothing here can start, stop or resume a print.** The only thing the watcher ever sends the printer
  is "pause".

## Telling it about your room

The watcher's picture can include things that look like filament but are part of your room: a cable behind the printer,
a pile of cloth, a lamp, a window. Say so in `watch_room_notes` in `config.toml` (free text; empty by default) and the
prompt lists them under "does not move at all", which is how the watcher tells them from plastic:

```toml
watch_room_notes = "a black cable behind the printer, a basket at the left of the bed, a desk lamp at the right"
```

That is all most people need. For more control, a line of the text that starts with a tag replaces one more piece of
the prompt: `lamp:` (what the light is called, e.g. `the desk lamp`), `light:` (the whole "Light." paragraph),
`not-spaghetti:` (look-alikes of spaghetti off the bed) and `not-on-bed:` (things that do not make the plate "not
empty"). Use `\n` between lines inside the quotes; plain lines are listed with a comma between them. A line that
starts with one of those four words and a colon is always taken as that tag, so a plain line must not begin that way
(`lamp on the desk` is fine, `lamp: on the desk` is the lamp tag). A tag with nothing after its colon is ignored and
the default wording stays. Only the first 3000 characters are used. The change shows in the
prompt version, so the scorecard keeps looks made with different notes apart. The exact wording is in
[the generated rules](watcher-guidelines.md) (without notes).

## Tips

- Rate its looks (Right / Wrong under each look on the Watcher page). The scorecard then shows how it
  does on *your* printer and filament, which is the only honest way to tune the thresholds.
- Black filament on the dark plate is the hard case for every camera judge. If you print mostly black,
  expect more "partial visibility" looks and rely on the printer camera's side view for height.
- Keep the plate lit. A bright, steady lamp helps both cameras more than any setting.
- If you see false pauses, rate the looks and read the scorecard before changing the schedule: what prevents
  a false pause is the two-verdict rule, not looking less often.

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
