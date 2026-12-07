"""PrintWarden for a Bambu Lab A1 or P1S.

    python -m printer_control                run everything (first run: the setup page opens first)
    python -m printer_control setup          run the setup page again (printer address, access code, keys)
    python -m printer_control status         print the printer's current status
    python -m printer_control snapshot FILE  save a camera photo
    python -m printer_control set-password   one-time: password for the claude.ai connector
    python -m printer_control serve          run the dashboard and the claude.ai connector
    python -m printer_control export-verdicts DIR [--all]
                                             copy labelled watcher looks (or all) with a manifest
    python -m printer_control tray            the desktop app: a tray icon that runs everything (see tray.py)
    python -m printer_control desktop ...     Start Menu / app launcher entries and the data folder (see desktop.py)
"""
import getpass
import json
import os
import sys
import threading
from pathlib import Path

if __name__ == "__main__" and sys.argv[1:2] in (["tray"], ["desktop"]):
    # Light commands: don't load the whole program (and a printer connection's worth of modules) for them.
    from . import desktop, tray
    raise SystemExit((tray.main if sys.argv[1] == "tray" else desktop.main)(sys.argv[2:]))

from . import (backup, config, dashboard, health, hms, job, journal, judges, library, makerworld, printers, push, remote, setup,
               slicer, state, toolpath, tools, verdicts, watcher, webhook)
from .bambu import Printer
from .camera import CameraFeed, open_webcam
from .procutil import RESTART_EXIT_CODE


def connect(cfg: config.Config) -> Printer:
    if not (cfg.printer_ip and cfg.printer_serial and cfg.access_code):
        raise SystemExit("Set printer_ip, printer_serial and access_code in config.toml.")
    try:
        model = printers.choose(cfg.printer_model, cfg.printer_serial)
    except printers.UnknownModel as e:
        raise SystemExit(f"config.toml: {e}")
    model = printers.with_room_notes(model, cfg.watch_room_notes)       # the watcher's prompts read it from here
    printer = Printer(cfg.printer_ip, cfg.printer_serial, cfg.access_code, cfg.start_url, model)
    printer.connect()
    return printer


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if setup.needed(mode, config.CONFIG_PATH):      # no config.toml yet, or `setup` asked for
        if not setup.run():
            raise SystemExit("Setup wasn't finished: nothing was saved.")
        mode = "serve" if mode in ("", "setup", "serve") else mode
    cfg = config.load()
    if mode == "set-password":
        password = getpass.getpass("New connector password (12+ characters): ")
        if len(password) < 12 or password != getpass.getpass("Again: "):
            raise SystemExit("Too short, or the two entries didn't match. Nothing changed.")
        config.save_value("password_hash", remote.hash_password(password))
        return print("Saved. Restart the connector to use it.")
    if mode == "status":
        return print(json.dumps(state.summarize(connect(cfg).snapshot_state()), indent=1))
    if mode == "snapshot":
        Path(sys.argv[2]).write_bytes(connect(cfg).snapshot())
        return print(f"Saved {sys.argv[2]}")
    if mode in ("", "serve"):
        return serve(cfg)
    if mode == "export-verdicts" and len(sys.argv) > 2:
        n = verdicts.VerdictDB(config.ROOT / "data" / "verdicts").export(Path(sys.argv[2]), labelled_only="--all" not in sys.argv)
        return print(f"Exported {n} looks to {sys.argv[2]}")
    raise SystemExit(__doc__)


def serve(cfg: config.Config) -> None:
    """One process, one printer connection, two web servers: the dashboard for the home network,
    and (once a password and public address exist) the claude.ai connector for the Funnel."""
    import asyncio
    import os
    import threading

    import uvicorn

    slicer.configure(cfg.slicer_memory_gb)      # every Bambu Studio run is capped at this many GB (0 = no cap)
    printer = connect(cfg)
    feeds = {"printer": CameraFeed(printer.open_camera)}
    if cfg.webcam_device:
        feeds["webcam"] = CameraFeed(lambda: open_webcam(cfg.webcam_device), read_frame=lambda nxt: nxt())
    history = dashboard.History(printer)
    history.start()

    def restart_soon() -> None:      # a moment for the page's answer to go out; the exit code says "restart me on purpose"
        threading.Timer(1.0, lambda: os._exit(RESTART_EXIT_CODE)).start()

    def set_connector_hash(value: str) -> None:
        config.save_value("password_hash", value)
        # The connector reads its password at startup; the tray or systemd brings the service straight back.
        restart_soon()

    data = config.ROOT / "data"
    known_state = lambda: printer.snapshot_state(max_age=1e9)   # noqa: E731 - the last merged state, no network
    book = journal.Journal(data / "journal", known_state, feeds, job_file=data / "job" / "current.3mf",
                           sliced=data / "sliced", entered_since=printer.entered_since,
                           frame_budget=cfg.timelapse_mb * 1_000_000)
    hook = webhook.Webhook(cfg.webhook_url, cfg.webhook_secret)
    webhook.attach(hook, book)
    records = library.Library(data / "library.json")
    book.on_end.append(records.job_ended)

    def frames() -> dict:
        return watcher.burst(feeds, {"webcam": cfg.watch_shots})

    looks_db = verdicts.VerdictDB(data / "verdicts", keep_photos=cfg.verdict_keep_photos)

    def record(look: dict) -> None:
        """Every look into the verdict database, and its pictures into the journal: the dashboard
        shows the very pictures Claude judged, with a right/wrong button."""
        look_id = looks_db.record(**look)
        book.record_look(look["frames"], look_id=look_id, at=look["time"])
        v = look["verdict"]
        if v is not None and v.verdict != "ok":
            hook.send("look", id=look_id, verdict=v.verdict, confidence=v.confidence, reason=v.reason,
                      failure_mode=v.failure_mode, trigger=look["trigger"], job=look["status"].get("file"),
                      layer=look["status"].get("layer"))

    paths = toolpath.Toolpaths(data / "job" / "current.3mf")
    try:
        judge = judges.make(cfg)
    except ValueError as e:
        raise SystemExit(f"config.toml: {e}")
    lookup = job.Lookup(printer.download, config.ROOT / "data" / "job")
    watch = watcher.Watcher(
        printer, frames, state.summarize,
        detector=(watcher.Detector(cfg.detector_url, cfg.detector_image_url).score
                  if cfg.detector_url and cfg.detector_image_url else None),
        judge=judge,
        claude_seconds=cfg.watch_minutes * 60,
        schedule=watcher.Schedule(per_print=cfg.watch_per_print, lo=cfg.watch_min_minutes * 60,
                                  hi=cfg.watch_max_minutes * 60, fallback=cfg.watch_minutes * 60,
                                  early=cfg.watch_early_minutes * 60, early_layers=cfg.watch_early_layers,
                                  blind_hi=cfg.watch_blind_minutes * 60),
        job=lookup,
        record=record, model=judges.model_name(cfg),
        expected=((lambda s: paths.expected_png(s.get("layer_num"), s.get("total_layer_num")))
                  if cfg.watch_expected else None))
    watch.notify = webhook.notifier(hook, watch.notify)     # every alert also goes to the webhook
    watch.enabled = cfg.watch_enabled
    system = health.Health(printer, feeds, watch)
    watch.run_forever()
    health.Supervisor(system, lambda text: watch.notify(text)).run_forever()    # after the loop: it checks the loop

    def pause_layers() -> list:
        found = paths.shell_bytes()
        return json.loads(found[1]).get("pause_layers", []) if found else []

    devices = push.Push(data / "push.json")
    notifier = push.Notifier(devices, known_state, watch, pause_layers, hms.describe)
    book.on_end.append(notifier.job_ended)
    notifier.run_forever()
    book.run_forever()
    print(f"watcher: detector {'on' if watch.detector else 'off'}, Claude {'on' if watch.judge else 'off'}")

    auth = dashboard.Auth(lambda: config.load().pin_hash,
                          lambda h: config.save_value("pin_hash", h),
                          dashboard.load_secret(config.ROOT / "session_secret"))
    connector_ready = bool(cfg.public_url and cfg.password_hash)
    # One set of tools for the connector and the dashboard: the same checks either way, and
    # start_print knows which files send_to_printer uploaded.
    try:
        bed_judge = judges.make_bed(cfg)
        label_reader = judges.make_label(cfg)
    except ValueError as e:
        raise SystemExit(f"config.toml: {e}")
    mw_store = makerworld.TokenStore(data / "makerworld" / "token.json")   # not in backups; the dashboard signs in and out
    toolset = tools.build(printer, feeds, data, watch, bed_judge=bed_judge, health=system, journal=book,
                          library=records, verdicts=looks_db, makerworld_store=mw_store)
    named = {f.__name__: f for f in toolset}

    def dashboard_start(filename, clear, **options):
        return named["start_print"].without_camera_check(filename, **options)
    dashboard_start.slots_used = named["start_print"].slots_used       # which AMS slots fed the file just started
    apps = [uvicorn.Config(dashboard.build_app(printer, feeds, auth, history, lambda: connector_ready,
                                               set_connector_hash, watch,
                                               toolpaths=paths, journal=book, list_files=named["list_files"],
                                               start_print=dashboard_start, download=printer.download,
                                               work=data, library=records, push=devices, tools=named,
                                               secure_url=cfg.secure_url, verdicts=looks_db, health=system, bed_judge=bed_judge, label_reader=label_reader,
                                               restart=restart_soon,
                                               public_url=lambda: config.load().public_url,
                                               set_public_url=lambda url: config.save_value("public_url", url),
                                               makerworld=makerworld.SignIn(mw_store)),
                           host="0.0.0.0", port=cfg.dashboard_port, log_level="warning",
                           # an open camera stream never ends by itself; don't let it block a restart
                           timeout_graceful_shutdown=3)]
    if connector_ready:
        provider = remote.OwnerOAuthProvider(cfg.password_hash, cfg.public_url)
        server = remote.build_server(provider, toolset, [], tools.INSTRUCTIONS)
        # Listens on this machine only; Tailscale Funnel is what makes it reachable.
        apps.append(uvicorn.Config(server.streamable_http_app(transport_security=server._transport_security),
                                   host="127.0.0.1", port=cfg.remote_port, log_level="info",
                                   timeout_graceful_shutdown=3))
        print("claude.ai connector: on")
    else:
        print("claude.ai connector: off (needs public_url and a password)")

    async def run() -> None:
        await asyncio.gather(*(uvicorn.Server(c).serve() for c in apps))
    asyncio.run(run())


if __name__ == "__main__":
    main()
