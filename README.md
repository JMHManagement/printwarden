# PrintWarden

PrintWarden is a free program you run on your own computer (or a small server) that gives a **Bambu Lab A1 or
P1S** a web dashboard, a connection to Claude, and a failure watcher. The watcher looks at your print through the
cameras, and if it is clearly going wrong (spaghetti, a part that came loose, a blob on the nozzle) it **pauses** the
print. It never cancels one. Everything runs on your own network; nothing goes to a cloud service except what you
choose to send to Claude.

## What it does

- **A dashboard** for your phone and computer: time left, live cameras, a 3D view of the job's toolpath, pause,
  resume, stop and the light. Everything that changes the printer needs a 6-digit PIN that you choose.
- **A failure watcher.** A free detector (Obico, an open-source spaghetti detector; optional) as the main watch, and Claude looking at the cameras when the
  detector is suspicious and on a sparse schedule for what it cannot see. It pauses after two confident, agreeing
  verdicts. There is a first-layer look, a *Check now* button, and a scorecard that shows how often it was right.
  [How it works](docs/watcher.md).
- **A Claude connector.** In a normal Claude chat (claude.ai, the phone app, Claude Desktop) you can ask how the print is
  going, look through the cameras, pause it, or paste a model link and have it sliced and started.
  [Using it with Claude](docs/using-claude.md).
- **Slicing and model links.** Paste a Printables link, a direct file link, or drop a file, and PrintWarden slices it with
  Bambu Studio's own profiles for your printer and sends it. [Slicing](docs/slicing.md).
- **Spools.** Keep your spools, add one by photographing its label, and see grams used per print. With an AMS, a spool
  can be recorded in each slot and the job is charged to the spool that fed it.
- **The AMS (P1S).** The dashboard shows each AMS unit and slot (colour, type, how much is left, humidity), and a
  one- or multi-colour print can be started from AMS slots: you see which slot feeds each filament and can change it
  before you start. **Built and tested against fakes and hand-built test files, not yet tried on a P1S with an AMS.**
  [Details](docs/safety.md#the-ams).
- **History and timelapse.** Every job with its result, a timelapse video, and the files on the printer's card
  (rename, delete, print again).
- **Alerts.** A generic JSON webhook for your other tools (Home Assistant, n8n, a script) and push notifications
  to your phone (not yet tried on a real phone), for pauses, failed prints and finished prints.
- **Health and backup.** A small dot that says whether the printer, cameras and watcher are working, with automatic
  reconnects, plus backup and restore of your settings and history.
- **Safety checks.** Every start is checked against the printer (right file, nozzle, plate, filament, temperatures) and
  a look at the bed. [How it protects your printer](docs/safety.md).

## Supported printers

| Printer | Status |
|---|---|
| **Bambu Lab A1** (0.2, 0.4, 0.6 or 0.8 mm nozzle) | **Tested on real hardware** (firmware 01.04.00.00) |
| **Bambu Lab P1S** | **Supported, not yet tested on real hardware.** It is built from Bambu's own files with the same checks, and its tests pass against fakes, but nobody has run it on a P1S yet. Please say how it goes |

**The AMS is supported on the P1S, but has never been tried on a real one.** Slots are read, filaments are matched to
slots by type and colour, and a multi-colour file can be started. The **A1** (and a P1S with no AMS) print from the
**external spool** exactly as before, and a file that uses more than one filament is refused there. AMS Lite is not
supported yet: an A1 with an AMS Lite shows no AMS and prints from the external spool. Other Bambu models (A1 mini, P1P, X1) are not supported. Details and what has and has not been seen working:
[status](docs/status.md).

## Before you start: printer firmware

Newer Bambu firmware has **authorization control**: the printer then refuses **start, pause and stop** from software like
this unless it is put back on older firmware, or put in LAN-only mode with Developer Mode. Status, cameras and files work
either way, so you would not notice until the first pause. The last firmware without it is **01.04.00.00 on the A1** and
**01.08.01.00 on the P1S** (that one is from Bambu forum reports, not from Bambu). PrintWarden warns you on the dashboard
and says what to do when a command is refused. **A brand-new P1S is probably on newer firmware than that:** try the
downgrade once, and if the printer refuses the older file, use LAN-only mode with Developer Mode instead. Read the short
guide first: **[docs/firmware.md](docs/firmware.md)**.

## Install

Pick the one that matches your setup. All three end at the same setup page.

> **PrintWarden only works while it is running.** The watcher watches, and Claude can reach your printer, only while
> PrintWarden is running. On a PC that means **the PC is on and the app is open** (its icon is near the clock). If you
> want it watching overnight prints, use a machine that stays on.

### On your Windows PC

The friendliest one. No server and no command line, and it does not need administrator rights.

1. Download PrintWarden: on this page, **Releases** (or the green **Code** button, then **Download ZIP**).
2. **Extract** the ZIP (right-click, Extract All) to a folder you will keep, such as `Documents\PrintWarden`. Do not run it
   from inside the ZIP, and do not delete or move the folder afterwards: the app runs from it.
3. Double-click **`Install PrintWarden.cmd`**. If Windows shows a warning about the file, choose More info, then Run anyway.
   The installer checks for Python 3.12 or newer (and offers to install it, asking first), sets everything up, adds a
   **PrintWarden** app to the Start Menu, asks whether to start it when you log in, and opens the setup page in your browser.

PrintWarden then lives in the **tray icon** near the clock (click the `^` arrow if it is hidden). Right-click it for
*Open dashboard*, *Start when I log in*, *Run setup again*, *Open settings folder*, *View log* and **Quit**. You can quit any
time, and start it again from the Start Menu.

> **Windows sleep stops PrintWarden.** While the PC sleeps nothing is watching the print. Set **Sleep: Never** while
> plugged in (Settings, System, Power), or keep the PC awake some other way, whenever a print is running.
The first time, Windows asks about "Python" and the firewall: choose **Private networks** and Allow, so your phone can open
the dashboard.

More (updating, uninstalling, where your data is): [docs/install.md](docs/install.md#windows-pc).

### On a Linux desktop

```bash
git clone https://github.com/JMHManagement/printwarden.git && cd printwarden
./install.sh --desktop
```

(Or download and unpack the ZIP instead of cloning.) Needs Python 3.12 or newer. It adds PrintWarden to your app launcher
with a tray icon, asks about starting at login, and opens the setup page. On some desktops the tray icon needs a system
package; the installer tells you which, and PrintWarden works without the icon. See
[docs/install.md](docs/install.md#linux-desktop).

### On a server, NAS or Raspberry Pi

For a machine that stays on, has no screen, and keeps the watcher going all the time.

**Docker, one line:**

```bash
docker run -d --name printwarden --restart unless-stopped --network host -v printwarden-data:/data ghcr.io/jmhmanagement/printwarden:latest && docker logs -f printwarden
```

Open the setup link it prints (Ctrl-C leaves the log; PrintWarden keeps running). Works on Linux and Raspberry Pi (amd64 and
arm64). If you prefer a compose file:

```bash
mkdir printwarden && cd printwarden && curl -fsSL https://raw.githubusercontent.com/JMHManagement/printwarden/main/docker-compose.yml -o docker-compose.yml && docker compose up -d && docker compose logs -f printwarden
```

`--network host` only works on Linux. On Docker Desktop (Windows, macOS) see [docs/install.md](docs/install.md#docker).

**Without Docker, as a service:**

```bash
git clone https://github.com/JMHManagement/printwarden.git && cd printwarden
./install.sh --service        # a systemd --user service (systemd is Linux's service manager): starts at login, restarts if it stops
```

For a machine nobody logs in to, there is also a system-wide systemd unit that starts at boot:
[`deploy/printwarden.service`](deploy/printwarden.service) (the comments at the top give the commands).
Full steps: [docs/install.md](docs/install.md#linux-server--raspberry-pi-systemd).

## First-run setup

The setup page opens by itself (or prints a link, on a server). It takes a few minutes:

1. **The printer.** *Find my printer* looks for it on your network; you can type the address instead. It fills in the serial
   number and model. The one thing you must type is the **access code**: on the printer's screen, under Settings, in the
   WLAN (or LAN) part, an 8-character code. Press *Test connection*.
2. **Claude (optional).** An Anthropic API key lets the watcher look at your prints. It is separate from a Claude
   subscription and costs a few cents per look: [what it costs](docs/using-claude.md#the-watchers-own-claude-api-key). Skip it
   and everything else still works; the watcher stays off.
3. **USB webcam (optional, Linux only for now).**
4. **Save and start.** The settings are saved (readable only by you) and the dashboard starts at
   `http://<this machine>:8080`.

On your **first visit to the dashboard it asks you to choose a 6-digit PIN.** Looking is open to anyone on your home network;
every control (pause, start, delete, settings) asks for the PIN.

## Using it with Claude

To talk to your printer from a Claude chat you add PrintWarden as a **custom connector**. It needs a public https address;
from a home PC the easiest is Tailscale Funnel. The steps, what Claude can and cannot do, and the safety rules are in
**[docs/using-claude.md](docs/using-claude.md)**. Claude Code signed in with the same claude.ai account gets the connectors you added
there, so the connector works in Claude Code too.

## Documentation

| | |
|---|---|
| [Install](docs/install.md) | Windows PC, Linux desktop, Linux server, Docker, the setup page, the first connection |
| [Printer firmware](docs/firmware.md) | Authorization control: which firmware is affected and the two ways around it |
| [Using it with Claude](docs/using-claude.md) | The connector: setup, the tools, safety, and the watcher's own API key |
| [The dashboard](docs/dashboard.md) | Every page, what it keeps, health, backup and restore, files, the JSON webhook |
| [The failure watcher](docs/watcher.md) | How it works, the schedule and its trade-off, the free detector, scorecard |
| [Watcher rules (generated)](docs/watcher-guidelines.md) | The exact prompt, thresholds and pause rules, rendered from the code |
| [Other models](docs/local-judge.md) | Use another vision model or a local one |
| [Safety](docs/safety.md) | The checks before a start, firmware, what the program will and will not do |
| [Slicing and model links](docs/slicing.md) | Bambu Studio, Printables and direct links |
| [Configuration](docs/configuration.md) | Every setting and its default (generated) |
| [How it works](docs/how-it-works.md) | Architecture, modules, data, design decisions and printer quirks |
| [Troubleshooting](docs/troubleshooting.md) | Symptoms and fixes |
| [Status](docs/status.md) | What has been seen working on real hardware, and what has not |
| [Roadmap](ROADMAP.md) · [Changelog](CHANGELOG.md) | What is planned, and what changed |
| [Development](docs/development.md) · [Security](SECURITY.md) | Running the tests, contributing, reporting problems |

## Safety in short

- **It never cancels.** The watcher's only action is *pause*; a wrong pause costs a tap on Resume.
- **It never starts a print on its own.** The queue only lists; a start needs a person (or you, asking Claude), and it is
  checked against the printer first.
- **Your photos stay on your machine** except what you send to the judge you chose (Claude by default).
- **Controls need the PIN**, and the connector has its own long password, scrypt-hashed and rate-limited.
- **Early software.** It has been used on one A1. Please do not leave a printer you would hate to lose to it alone, and
  tell us what you find.

## License

[MIT](LICENSE). Copyright JMH Management.

## Not affiliated with Bambu Lab

PrintWarden is an independent project. It is not affiliated with, endorsed by, or supported by Bambu Lab. "Bambu Lab",
"A1", "P1S", "Bambu Studio" and "Bambu Handy" are trademarks of their owners. "Claude" and "Anthropic" are trademarks of
Anthropic; PrintWarden is not made or endorsed by Anthropic either.
