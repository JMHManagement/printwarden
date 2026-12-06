# Install

One command starts a small web page that finds your printer, asks for its access code, tests the
connection and writes `config.toml` for you. There is nothing to edit by hand. When you save, the
dashboard starts on the same address.

You need: a Bambu Lab **A1** or **P1S** (the A1 is tested on real hardware, the P1S is not yet) on your home
network, and a computer that is on while you print (the PC you use every day is fine, or a Raspberry Pi, a mini PC, an
old laptop, a home server).

**PrintWarden only works while it is running.** The watcher watches, and Claude can reach the printer, only while the
program is running. On a PC that means the PC is on and the app is open (its tray icon is near the clock). For long
prints overnight, use a machine that stays on.

**Windows sleep stops PrintWarden.** While the PC sleeps nothing watches the print. Set **Sleep: Never** while plugged
in (Settings, System, Power & battery) for as long as a print is running, or keep the PC awake some other way.

Also read [printer firmware](firmware.md): newer Bambu firmware blocks start, pause and stop from software like this
(a brand-new P1S is very likely on such firmware: see [which option for a new P1S](firmware.md#which-option-for-a-new-p1s)).

On the **printer**, you need two things from its screen, which the setup page tells you about:

- the **access code**: Settings, then WLAN (or LAN): an 8-character code shown on the printer;
- the **serial number**: Settings, then Device (the setup page usually finds this by itself).

## Which one?

| You have | Use | It gives you |
|---|---|---|
| A Windows PC, no server | [Windows PC](#windows-pc) | A "PrintWarden" app in the Start Menu, a tray icon, Quit whenever you like |
| A Linux desktop or laptop | [Linux desktop](#linux-desktop) | The same, in the app launcher |
| A Raspberry Pi, a NAS, a mini PC or a home server | [Linux server / Raspberry Pi (systemd)](#linux-server--raspberry-pi-systemd) | A service (a background program that Linux's systemd starts at boot and restarts) |
| Docker | [Docker](#docker) | One command, no clone |

## Windows PC

For a normal PC with nothing set up. Nothing here needs administrator rights.

1. Get this folder onto the PC: download the ZIP from the repository's **Releases** page (or **Code, Download ZIP**) and
   extract it (right-click, Extract All) somewhere you will keep it, such as `Documents\PrintWarden`; or clone it with
   git. Don't run it from inside the ZIP. **Don't delete or move the folder afterwards:** the app runs from it.
2. Double-click **`Install PrintWarden.cmd`** (or run
   `powershell -ExecutionPolicy Bypass -File .\install.ps1`).

The installer:

- checks for Python 3.12 or newer. If it is missing it offers to install it with `winget` and **asks first**; say no
  and it points you to python.org instead;
- sets up PrintWarden's own Python environment in the folder (`.venv`) and installs what it needs;
- adds a **PrintWarden** app to the Start Menu, asks whether to **start it when you log in**, and starts it;
- opens the setup page in your browser. You need the printer's access code (see above).

**The firewall.** The first run makes Windows ask about "Python". Choose **Private networks** and Allow: that is
what lets your phone and other computers at home open the dashboard. Public networks aren't needed. The claude.ai
connector needs nothing inbound if you use Tailscale Funnel later. The installer never changes firewall rules.

**The tray icon** is near the clock (click the `^` arrow if it is hidden). Right-click it (or click it, on some
versions of Windows):

- the first line says what PrintWarden is doing, including if it stopped by itself and is restarting;
- **Open dashboard** (also double-click): the dashboard, or the setup page until setup is finished;
- **Start when I log in**: a checkbox. It adds or removes a shortcut in your Startup folder;
- **Run setup again**: opens the setup page again (to change the printer address, access code or key), in your
  browser. PrintWarden is **not watching the printer while that page is open**, so don't do it during a print; it
  asks first. When you save the page PrintWarden carries on by itself. While the page is open the same menu line says
  **Cancel setup**, which puts everything back as it was;
- **Open settings folder**: opens the folder with `config.toml`, your history and the log (see below);
- **View log**: opens `printwarden.log`, where everything the program prints goes;
- **Quit**: stops PrintWarden completely. Start it again from the Start Menu. Starting it a second time while it
  runs just opens the dashboard.

**Where your data is.** In `%APPDATA%\PrintWarden` (settings in `config.toml`, history and timelapses in `data\`,
the log): per user, outside the program folder, so updating or deleting the folder doesn't touch it. A checkout
that already keeps `config.toml` or `data\` next to the code keeps doing that; nothing moves by itself. To choose
another place, set the `PRINTWARDEN_HOME` environment variable.

### Running a command on Windows

Most things have a button (the tray menu, the dashboard's settings), so you rarely need this. When a page here says
to run a `python -m printer_control ...` command, this is the exact form for the Windows app. Open PowerShell in the
PrintWarden program folder (in File Explorer, open the folder, click the address bar, type `powershell` and press
Enter), then:

```powershell
$env:PRINTWARDEN_HOME = "$env:APPDATA\PrintWarden"
.\.venv\Scripts\python.exe -m printer_control set-password
```

Replace `set-password` with the command you need (`status`, `snapshot photo.jpg`). The first line points the command
at your settings folder; without it the command looks next to the program instead. **Don't type `setup` this way
while PrintWarden is running** (both would want the same port): use **Run setup again** in the tray menu.

**Update:** replace the folder's files with the new version (or `git pull`) and run the installer again.
**Uninstall:** `Install PrintWarden.cmd -Uninstall` from a command prompt (or `install.ps1 -Uninstall`). It removes
the Start Menu and Startup shortcuts and the `.venv`, and **asks before deleting your settings and history**.
**Run it in a window instead** (no tray, for troubleshooting): `.\install.ps1 -Foreground`.
**"Couldn't remove the .venv folder" (or "still running"):** PrintWarden is running and holding its own folder.
Right-click the tray icon, choose **Quit**, and run the installer again.
**"Python was not found" although you installed it from the Microsoft Store shortcut:** the `python` that comes
with Windows is only a shortcut that opens the Store, and the installer skips it on purpose. Install Python 3.12 or
newer from python.org (the installer offers to), and run it again.

Needs `curl.exe` (included with Windows 10 and 11); `ffmpeg` is optional.

## Linux desktop

```bash
./install.sh --desktop
```

Needs Python 3.12 or newer and, on a minimal system, `python3-venv`. It makes the `.venv`, adds **PrintWarden** to
your app launcher (`~/.local/share/applications/printwarden.desktop`), asks whether to start it at login
(`~/.config/autostart/printwarden.desktop`), and starts it. The browser opens the setup page. The tray icon has the
same menu as on Windows. Your data is in `~/.local/share/printwarden` (or what `PRINTWARDEN_HOME` says; a checkout
that already keeps `config.toml` or `data/` next to the code keeps doing that).

**The tray needs a system library** that varies by desktop. If it can't be loaded the installer says so and
PrintWarden runs **without an icon** (and `./install.sh --desktop` still works): open the dashboard from the
browser, and quit with `.venv/bin/python -m printer_control tray --stop`. For the icon:

- Debian, Ubuntu, Mint: `sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1`
- Fedora: `sudo dnf install python3-gobject libayatana-appindicator-gtk3`
- Arch: `sudo pacman -S python-gobject libayatana-appindicator`

then run `./install.sh --desktop` again (it makes the `.venv` able to see those system packages). GNOME doesn't show
tray icons at all without its *AppIndicator and KStatusNotifierItem Support* extension. *The Linux tray has not
been tested by the author on a real desktop.*

`./install.sh --uninstall` removes the launcher, the login entry, the `.venv` and, if you say yes, your data.

## Linux server / Raspberry Pi (systemd)

For a machine that has no screen and should run PrintWarden all the time. Clone the repository, then either:

**As your own user (simplest):**

```bash
./install.sh --service
```

This writes `~/.config/systemd/user/printwarden.service`, starts it now and at every login, and restarts it if it
stops. The first-run setup link is printed at the end (and is in `journalctl --user -u printwarden`). Control it with
`systemctl --user start|stop|status printwarden`. A user service stops when you log out; to keep it running on a
machine nobody logs in to, run once `sudo loginctl enable-linger $USER` (optional). Data goes to
`~/.local/share/printwarden`, or stays next to the code if `config.toml` or `data/` is already there.

**As a system-wide service** (its own user, started at boot): `deploy/printwarden.service`. The comments at the top
give the exact commands; the service user has to be the one who ran setup, because `config.toml` is readable only by
its owner.

**In a terminal, for a try:** `./install.sh` checks for Python 3.12 or newer, makes a `.venv`, installs the
requirements and runs the program until you press Ctrl-C. macOS can use this too (no tray or service).

## Docker

One line, on Linux or a Raspberry Pi (amd64 and arm64):

```bash
docker run -d --name printwarden --restart unless-stopped --network host -v printwarden-data:/data ghcr.io/jmhmanagement/printwarden:latest && docker logs -f printwarden
```

The setup link is printed in the log; open it on any device on your network (Ctrl-C leaves the log, PrintWarden keeps
running). Or with the compose file, no clone needed:

```bash
mkdir printwarden && cd printwarden && curl -fsSL https://raw.githubusercontent.com/JMHManagement/printwarden/main/docker-compose.yml -o docker-compose.yml && docker compose up -d && docker compose logs -f printwarden
```

Needs Docker (with the compose plugin for the second form). The image has no Bambu Studio in it, so slicing in the
dashboard or from Claude is not available in Docker: slice in Bambu Studio on your computer and upload the
`.gcode.3mf` (see [slicing](slicing.md#finding-bambu-studio)).

Your settings and history live in the `printwarden-data` volume, so updating (`docker compose pull && docker compose up -d`,
or `docker pull` and re-create the container) keeps them. The compose file uses the host's network so the container can find the printer and reach its
camera. For a USB webcam, uncomment the `devices` lines. Developers can uncomment `build: .` to build from a clone.

**Docker Desktop (Windows, macOS)** has no host networking: in `docker-compose.yml` delete `network_mode: host`
and uncomment `ports: 8080:8080`, then type the printer's address into the setup page (the automatic search
can't see past Docker's network). The camera connection to the printer still works.

*This Docker setup has not been run on a real Docker host by the author: if something in it doesn't
work, please open an issue.*

## What the setup page does

1. **Find my printer** looks for Bambu printers on your network two ways: the printers announce
   themselves (works on most home networks) and, if that finds nothing, it checks each address in your
   /24 (a home network is usually 254 addresses that share their first three numbers, such as 192.168.1.x) for the
   printer's MQTT port (the channel it reports its status on) and reads the serial number from its certificate.
   You can always type the address instead.
2. **Test connection** connects with the access code and asks for the printer's status.
3. **Claude** (optional): an Anthropic API key lets Claude watch your prints and pause one that has
   clearly failed. Without it, everything else works and the watcher stays off.
4. **USB webcam** (optional, **Linux only for now**): a path such as `/dev/video0`. On Windows the webcam reader isn't
   available yet, so leave it empty and use the printer's own camera.
5. **Save and start** writes `config.toml` (readable only by you: it holds the access code and key)
   and starts the dashboard. The page is protected by a one-time key carried in its link (printed in the
   terminal, or in `printwarden.log` for the tray app, which also opens the link for you), so others on your
   network can't use it.

To change these later, choose **Run setup again** in the tray menu (Windows, Linux desktop), or run
`python -m printer_control setup` (or `./install.sh setup`) on a server, or edit `config.toml` (**Open settings
folder** in the tray menu finds it). Every other setting is described in `config.example.toml`. The Claude
connector's address and password are set on the dashboard (Printer, Settings), not in the file.

## What else is used

| Tool | For | If missing |
|---|---|---|
| `curl` | Listing and sending files to the printer's SD card | File list and sending don't work (needed) |
| `ffmpeg` | Timelapse videos and a USB webcam | No timelapse video, no webcam |
| Bambu Studio | Slicing models here: found in `C:\Program Files\Bambu Studio` on Windows, or an unpacked AppImage on Linux (see [slicing](slicing.md#finding-bambu-studio)) | Everything else works; slice in Bambu Studio and upload the `.gcode.3mf` instead. The dashboard says how to get it |
| Obico ML API | The free spaghetti detector (Obico is an open-source project) that makes Claude look sooner | Claude still looks on its schedule |

## Troubleshooting

- **"Couldn't get a status from the printer."** Check, in this order: the printer is on and on Wi-Fi;
  the address is right (the router's device list shows it; the printer's address can change unless you
  reserve it in the router); the serial number has no typos; the access code is the one currently on the
  printer's screen (it can change if you reset the network settings).
- **The search finds nothing.** Your computer and the printer must be on the same network (not a guest
  Wi-Fi or a different VLAN, a separately switched-off part of the network that some routers make). In Docker on Windows or macOS, type the address by hand.
- **Works at first, then the printer shows as not answering.** An A1 or P1S only accepts a few connections at
  once (the Bambu app, Bambu Studio and this program each use one). Close one of the others. The dot at
  the top right of the dashboard says whether the printer, the cameras and the watcher are working.
- **A camera shows "unavailable".** The printer's own camera is a single stream: it is unavailable
  while another program holds it. The webcam needs `ffmpeg` and the right device path.
- **Pause, stop or start is refused.** That is the printer's firmware: see [printer firmware](firmware.md).

## Printer notes and quirks

- **Firmware.** Bambu's newer firmware (authorization control) refuses start, pause and stop from software like this,
  while status, cameras and files keep working. The A1's last open firmware is **01.04.00.00** (tested), the P1S's
  **01.08.01.00** (from forum reports). Your two options, downgrading (Bambu Handy keeps working) or LAN-only mode with
  Developer Mode (it does not), are in [firmware.md](firmware.md).
- **Which model.** The setup page picks the A1 or P1S from what the printer announces or its serial number and
  writes `printer_model` to `config.toml`; a config with none is read as an A1 unless the serial says P1S.
- **The external spool.** The printer reports one external spool; the program reads its material and colour
  from the printer. Multi-spool (AMS) setups are not supported or tested.
- **Error codes.** When the printer reports an error (an HMS code, Bambu's health-message code), the dashboard shows the code in the form
  Bambu's wiki uses (for example `0300_8013`) with the plain-language text and a link.
- **Printer addresses change.** If the dashboard stops reaching the printer after a router restart, run
  "Run setup again" (tray menu), or `python -m printer_control setup` on a server, to find it, and give it a fixed address in your router.
