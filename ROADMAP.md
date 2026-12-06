# Roadmap

Where PrintWarden is going: a clean, self-hosted, open-source print manager for Bambu Lab printers (think OctoPrint, for
printers that do not run OctoPrint), with a failure watcher that uses a vision model as its judge. This lists what is **not
done yet**, roughly in order. What exists today is in the [README](README.md) and what has been proven on real hardware is
in [docs/status.md](docs/status.md). Sizes are rough: S = a day or less, M = a few days, L = a week or more. Nothing here is a
promise or a date.

## 1. Prove what is built

Most of the remaining work is evidence, not features.

- **A P1S on real hardware.** The P1S is built from Bambu's own files and tested against fakes. It needs someone to run it:
  connect, read the camera, pause, start, and check the watcher's wording on real pictures. The `start_url` form it wants,
  and the first firmware with authorization control (taken from forum reports), are the two facts to confirm. *Needs a P1S.*
- **A real failure.** Neither the detector nor Claude has been seen catching a genuine failure. The Right/Wrong ratings and the
  scorecard exist to collect that evidence; the thresholds in `watcher.py` are hand-picked until there is enough of it.
  *Needs time and prints.*
- **Do the extras help?** Whether the drawn "expected picture" and the dedicated first-layer look improve the watcher's
  verdicts is not measured; it needs labelled looks from real prints.
- **Clean-machine installs.** The Windows and Linux installers, the tray app (especially on Linux) and the Docker image have not
  been tried on a clean machine. *S, and the most useful early reports.*

## 2. More printers and setups

- **The AMS.** Multi-colour and multi-spool printing: AMS state, filament mapping, and relaxing the "one filament" check.
  Needs the hardware to test. *L.*
- **Other Bambu models** (A1 mini, P1P, X1). Same LAN protocol; each one is a new row in the model table (`printers.py`) read
  from Bambu's own files, plus a tester. The checks are model-specific on purpose. *M each.*
- **Several printers in one dashboard.** Today it is one printer per PrintWarden. *L.*
- **Moonraker / Klipper and PrusaLink.** A printer backend behind the interface the dashboard and tools already use, and a
  different file and slicing story (no Bambu Studio). The draw is the watcher and the connector. *L and M.*

## 3. The watcher

- **A better first-layer look:** park the toolhead clear of the part for a clearer view, and use the toolhead camera once its
  resolution is known.
- **A camera-like expected view** (needs a one-time calibration per printer), instead of the top-down picture.
- **Local models.** The OpenAI-compatible judge is tested against fakes only. Work out which small local vision models can follow
  the answer format reliably, and compare judges on the same labelled looks.
- **A recording for every look**, including looks skipped while the watcher is off, for later analysis.

## 4. Claude and access

- **Claude Code and other clients, directly.** A connector added at claude.ai already works in Claude Code signed in to the same
  account. A direct `claude mcp add` with its own sign-in does not: the connector accepts sign-ins only from Claude's own callback
  addresses, which keeps a look-alike app from phishing the password page. **1.1 idea: loopback redirect URIs, opt-in** (off
  by default, switched on by the owner in the dashboard, and only for `127.0.0.1`/`localhost` redirects). A long-lived token the owner
  creates and can revoke would be another way in. *M.*
- **More than one person.** One PIN and one connector password for one owner today. *M to L, little use for a single printer.*
- **Plugins.** The signed JSON webhook covers most of what plugins are used for; a real plugin system is not planned soon.

## 5. Timelapse and quality of life

- The printer's own timelapse file (as an option next to the per-layer frames), pre-encoded storage, and choosing the camera.
  Parking the toolhead per layer is deliberately not done, because it changes the print.
- **Remote access without extra tools.** PrintWarden does not host a relay; you bring Tailscale, a tunnel or a VPN. A guided
  setup for the common cases is possible. *M.*
