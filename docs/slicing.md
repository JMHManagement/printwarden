# Slicing and model links

Bambu Studio's command line (for example the official Linux AppImage, unpacked on the host)
slices with its own built-in profiles for the configured printer model (A1 or P1S, `printer_model` in
`config.toml`; see `printers.py`). `slicer.py`
flattens the layered profiles into the complete files the command line needs. Tools:
`fetch_model` (direct https file links, or a Printables model page: its public API gives the model
files' download links; MakerWorld pages with your own signed-in token, see below;
public addresses only, 200 MB cap, at most 12 files per page), `slice_model`
(filament, quality, supports, infill, walls, brim, scale, orientation), `send_to_printer`, then
`start_print`. `upload_model` takes a model Claude designed itself, sent as gzip+base64 text (or plain text for ASCII STL, OBJ, STEP), checks it matches its file type and caps it at the same 200 MB. Files live in `data/{models,sliced}`; `start_print` downloads
files it has to check into `data/preflight/` and deletes them after.
- Slicing follows the nozzle the printer reports (0.2, 0.4, 0.6 or 0.8 mm on both models; with no answer it
  assumes 0.4 and `start_print` checks the nozzle later) and is refused for any other size. On the A1 the
  presets are Bambu's `@BBL A1` ones. The P1S borrows the X1 Carbon's (`@BBL X1C`), shared with the P1P and X1, so
  a preset or filament is offered only if its file lists the P1S machine as compatible, and its filament files
  have no common suffix (`Generic PLA`, `Generic PLA @0.2 nozzle`, `Bambu PLA Basic @BBL P1S 0.4 nozzle`).
- The build plate defaults to the Textured PEI Plate, the usual one; the result says
  which plate it sliced for. All five plates Bambu Studio offers are allowed: the A1's and the P1S's machine
  model files rule none out (the A1 mini's rules out Cool Plate and Engineering Plate).

## Finding Bambu Studio

Slicing here needs Bambu Studio's command line; nothing else does. PrintWarden looks, when it starts, in:

- **Windows:** `C:\Program Files\Bambu Studio` (the normal installer), also `%LOCALAPPDATA%\Programs\Bambu Studio`.
- **Linux:** an *unpacked* AppImage, because its profiles are inside the AppImage and can't be read from it:
  `./Bambu_Studio*.AppImage --appimage-extract`, then move the `squashfs-root` folder to `~/bambu-studio/` (also
  looked for: `/opt/bambu-studio/squashfs-root`, which the server install uses, and
  `~/.local/share/bambu-studio/squashfs-root`). Flatpak installs are not detected.
- **Anywhere else:** set `PRINTWARDEN_STUDIO` to the folder that holds Studio's program (`bambu-studio.exe`, or
  `AppRun` on Linux).

Without it the dashboard, files, camera, watcher and starting a print all work. Asking to slice (from the New job
page or from Claude) answers that Bambu Studio isn't installed and where to get it, and you can slice in Bambu Studio
yourself and upload the `.gcode.3mf` instead. Restart PrintWarden after installing Studio.

## The slicer's memory cap

A very complex model, or a multi-filament one, can make Bambu Studio's slicer use a huge amount of memory (one slice once used all of
a 64 GB PC's memory and page file). On **Windows** PrintWarden therefore stops the slicer, and everything it started, if it uses
more than **`slicer_memory_gb`** GB (default `auto`: half this computer's memory, or 8 GB if that can't be read) and answers "The slicer used more than N GB and was stopped, so nothing was
sliced". Nothing is sent to the printer. Try a simpler model or one filament, or set a higher `slicer_memory_gb` number in `config.toml`
(`0` turns the cap off). On Linux and in Docker the setting does nothing. See [configuration](configuration.md).

## Where models come from

On the dashboard's New job page you can drop a file, paste a link, or use the model library:

- **A direct file link** (`.stl`, `.3mf`, `.step`, `.obj`, or a `.zip` of them) from any public https address.
- **A Printables model page** (`printables.com/model/...`): the page's public API gives the download link of
  each model file; up to 12 files and 200 MB.
- **MakerWorld**: it only gives files to signed-in accounts. On the dashboard, Printer, Settings, MakerWorld,
  you sign in once with your own Bambu account (email, password, then the emailed or authenticator code). The
  server keeps only the resulting token, in `data/makerworld/token.json` (private, never in a backup or the
  repo), and "Sign out of MakerWorld" deletes it; the password is never stored and Claude never sees it.
  Then a MakerWorld link (add `#profileId-<n>` for a profile) downloads that model's 3MF with its plates.
  These endpoints are not documented by Bambu and may change, and MakerWorld's terms may not allow automated
  downloads (it also limits them per account), so each link is fetched once, requests are spaced out, and a
  Cloudflare check is reported rather than worked around: then download the 3MF in your browser and drop it
  into New job.
  Accounts created with Apple or Google have no password: set one first with "Forgot password" on bambulab.com.
- **From chat**: `print_from_link` does the download, slice (for the filament you name) and upload in one call,
  and starts only on your go.

When the loaded spool in the records has printed temperature ranges and is the same material as the slice's
filament profile, `slice_model` keeps the profile's temperatures inside them: `nozzle_temperature` and
`nozzle_temperature_initial_layer` go into the spool's nozzle range, and the keys of the chosen plate
(`textured_plate_temp`, `cool_plate_temp`, `eng_plate_temp`, `hot_plate_temp` or `supertack_plate_temp`, plus
their `_initial_layer` twins) into its bed range. Values already inside the range are left alone, and the
result's `temperature_note` says what moved. A spool with no ranges, or of another material, changes nothing.

`slice_model` also takes `nozzle_temp` and `bed_temp` (whole degrees C, 0 = the profile's own) to pick
temperatures per print. They replace both nozzle keys and the selected plate's two bed keys, and the spool's range
no longer moves what was asked for. A value outside the safe range `preflight.py` allows for the filament type
(`NOZZLE_RANGES`, `BED_RANGES`) is refused before slicing, so `start_print` never meets a file it would reject; a
value outside the loaded spool's printed range but inside the safe one is used, with a `temperature_note` saying
so. The result's `temperatures` gives the nozzle and bed temperatures (and first-layer ones) the slice uses.

Everything is fenced: public https addresses only (never an address inside your network, checked at every
redirect), model file types only, a size cap.

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
