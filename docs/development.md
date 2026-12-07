# Development

How to run the tests, how the project is kept honest, and where to start for common changes.

## Run it from source

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt          # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -q                       # no printer needed
.venv/bin/python -m printer_control                 # first run opens the setup page
```

`python tools/dev_preview.py COPY_OF_current.3mf` serves the dashboard page against a running service
(GET only) so a visual change can be tried without deploying.

## Branches and releases

- **`main` is the released version.** It only changes when a full update is published on purpose (a tagged
  release such as `v1.0.0`; the Docker image, `ghcr.io/<owner>/<repository>`, gets its `latest` tag from release tags). Nothing is committed to it directly.
- **`dev` is where the work happens.** Commits and pushes go there as often as needed; CI runs on it.
- **To release:** make sure `dev` is green and the checklist below passes, update `CHANGELOG.md` and
  `__version__` in `printer_control/__init__.py`, then update `main` from `dev` and tag it.

## How changes are made

- **Tests first.** A bug or a behaviour gets a failing test, then the fix. The printer, cameras, clock and
  judge are always faked (`tests/` has the fakes: `FakePrinter`, `CardPrinter`, the `Rig` for the watcher).
  A change without a test that would have caught it isn't trusted yet.
- **Safety rules are tested as rules.** The watcher's rules (pause only, two confident agreeing verdicts,
  nothing delays a confirm) each have tests that try to break them.
- **A second pair of eyes before it ships.** Larger changes were reviewed by a separate reviewer reading
  only the diff and the tests, looking for correctness and safety bugs; their findings became tests too.
- **Real checks where fakes can lie.** Things that only run against the real world (the printer, the
  Anthropic API, the card, the network search) are exercised once by hand and noted in
  [status.md](status.md).
- **Generated docs stay in sync.** `docs/watcher-guidelines.md` and `docs/configuration.md` are rendered
  from the code (`python tools/gen_guidelines.py`, `python tools/gen_config_docs.py`); a test fails if they
  are stale.
- **Keep secrets and personal details out.** No access codes, keys, addresses, names or paths in code, docs or
  tests; use placeholders (`192.0.2.x`, `example.com`).
- **Links in the docs are tested.** `tests/test_docs_links.py` checks that every relative link and `#anchor` in the README and
  the docs points at something that exists.

## Where to start

| I want to... | Look at |
|---|---|
| Change what the watcher is told | `PROMPT` in `watcher.py`; then `python tools/gen_guidelines.py` |
| Change how often it looks | `Schedule` in `watcher.py`, `check_interval` |
| Add a judge backend (another API, a local model) | `judges.py`: give it `look(...)` and `check_bed(...)`, add it to `_backend` and `docs/local-judge.md` |
| Add a setting | `Config` in `config.py` (with a comment), `config.example.toml`, then `python tools/gen_config_docs.py` |
| Add a dashboard control | `dashboard.py` route (use `change()` so it is guarded), `dashboard.html`, a test in `tests/test_dashboard_*.py` |
| Support another filament | `NOZZLE_RANGES`, `BED_RANGES` in `preflight.py`, and `FLUSH_RANGES` there too (the nozzle temperatures Bambu's change-filament code uses to flush): a type missing from it is refused for plates that use more than one filament |
| Support another printer | Add a row to the table in `printers.py`, taking every value from Bambu Studio's own files (`printers/<id>.json`, `profiles/BBL/machine/`; a test checks them when Studio is installed), then the checks follow the model. The watcher prompt's description of the machine and its camera (`machine_description`, `camera_view`, `bed_note`) is part of the row; the 256 mm bed in `job.py`/`toolpath.py` is shared by the A1 and P1S. Read [safety.md](safety.md) first; this needs the hardware to test. |

## Checklist before publishing changes

1. `python -m pytest -q` passes; generated docs are current.
2. A grep of tracked files for your address, network names, serials, keys and names finds nothing.
3. The change is described honestly in [status.md](status.md) if it isn't proven on real hardware.

## Contributing

Issues and pull requests are welcome. This is an early project built around one printer: please say what
printer and firmware you use, and expect that only the A1 is tested on real hardware today (the P1S is built but not yet run on one). Be kind to the hardware:
nothing should ever start, stop or cancel a print without a person's say-so, other than the watcher's
pause.
