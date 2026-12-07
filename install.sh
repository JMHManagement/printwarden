#!/usr/bin/env bash
# Install and start PrintWarden on Linux or macOS. First run opens a setup page: nothing to edit by hand.
#
#   ./install.sh               install and run it now, in this terminal (Ctrl-C stops it)
#   ./install.sh --desktop     Linux desktop: an app-launcher entry and a tray icon (Open dashboard, Start when I
#                              log in, View log, Quit); asks about starting at login, then starts it
#   ./install.sh --service     a systemd --user service: starts at login, restarts if it stops, no tray
#   ./install.sh --uninstall   remove the launcher, autostart entry, service and .venv (asks before deleting your data)
#
# Anything else is passed to the program: ./install.sh setup
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"
PY="${PYTHON:-python3}"
MODE=""
case "${1:-}" in
  --desktop|--service|--uninstall) MODE="$1"; shift ;;
esac

ask() {   # ask "question" default(y|n): reads from the terminal; with no terminal, the default is the answer
  local q="$1" d="$2" a hint="[y/N]"
  [ "$d" = y ] && hint="[Y/n]"
  if [ -t 0 ]; then read -r -p "$q $hint " a || a=""; else a=""; fi
  a="${a:-$d}"
  case "$a" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

if [ "$MODE" = "--uninstall" ]; then
  if command -v systemctl >/dev/null 2>&1 && [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/printwarden.service" ]; then
    systemctl --user disable --now printwarden 2>/dev/null || true
    rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/printwarden.service"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "Removed the systemd --user service."
  fi
  DATA=""
  if [ -x .venv/bin/python ]; then
    .venv/bin/python -m printer_control tray --stop 2>/dev/null || true
    .venv/bin/python -m printer_control desktop uninstall || true
    DATA="$(.venv/bin/python -m printer_control desktop home || true)"
  else
    rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/printwarden.desktop" "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/printwarden.desktop"
    DATA="${PRINTWARDEN_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/printwarden}"
  fi
  rm -rf .venv && echo "Removed the program's .venv folder."
  if [ -n "$DATA" ] && [ -d "$DATA" ] && [ "$(cd "$DATA" && pwd)" != "$HERE" ]; then
    echo
    echo "Your settings (printer address, access code, API key), history and timelapses are in:"
    echo "    $DATA"
    if ask "Delete that folder too? This cannot be undone." n; then rm -rf "$DATA"; echo "Deleted $DATA"; else echo "Kept $DATA (a later install picks it up again)."; fi
  elif [ -n "$DATA" ]; then
    echo "Your settings and history are inside this folder ($HERE), so they were left alone."
  fi
  echo "Done. Delete this folder yourself if you no longer need it."
  exit 0
fi

"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null \
  || { echo "Python 3.12 or newer is needed (found: $("$PY" --version 2>&1 || echo none)). Set PYTHON=/path/to/python3.12 to choose one."; exit 1; }
command -v curl >/dev/null || echo "Note: curl is needed to list and send files to the printer's card."
command -v ffmpeg >/dev/null || echo "Note: ffmpeg is optional (timelapse videos, a USB webcam)."

[ -x .venv/bin/python ] && .venv/bin/python -m printer_control tray --stop >/dev/null 2>&1 || true   # a running tray keeps its files open
# The desktop tray's AppIndicator backend is a system package (PyGObject), which a plain venv can't see:
# for --desktop the venv is made (or remade, it holds nothing but packages) able to see system packages.
if [ "$MODE" = "--desktop" ] && [ -d .venv ] && ! grep -qi '^include-system-site-packages *= *true' .venv/pyvenv.cfg 2>/dev/null; then
  rm -rf .venv
fi
if [ ! -d .venv ]; then
  if [ "$MODE" = "--desktop" ]; then "$PY" -m venv --system-site-packages .venv; else "$PY" -m venv .venv; fi
fi
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt

case "$MODE" in
  --desktop)
    [ "$(uname -s)" = "Linux" ] || { echo "--desktop is for Linux desktops. On macOS use ./install.sh and open the dashboard in a browser."; exit 1; }
    .venv/bin/python -m printer_control desktop install
    if ask "Start PrintWarden automatically when you log in?" y; then .venv/bin/python -m printer_control desktop autostart on; fi
    if ! .venv/bin/python -c 'import pystray' 2>/dev/null; then
      echo
      echo "No tray icon can be shown yet: this desktop is missing a system tray library. PrintWarden still runs,"
      echo "just without an icon (stop it with: .venv/bin/python -m printer_control tray --stop). To get the icon:"
      echo "  Debian / Ubuntu / Mint:  sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1"
      echo "  Fedora:                  sudo dnf install python3-gobject libayatana-appindicator-gtk3"
      echo "  Arch:                    sudo pacman -S python-gobject libayatana-appindicator"
      echo "then run ./install.sh --desktop again. GNOME also needs the 'AppIndicator and KStatusNotifierItem Support'"
      echo "extension to show tray icons at all."
    fi
    echo
    echo "PrintWarden is in your app launcher. Starting it now: your browser opens the setup page, where you need"
    echo "the printer's access code (on the printer: Settings, then WLAN or LAN)."
    nohup .venv/bin/python -m printer_control tray >/dev/null 2>&1 &
    ;;
  --service)
    command -v systemctl >/dev/null || { echo "--service needs systemd."; exit 1; }
    UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/printwarden.service"
    mkdir -p "$(dirname "$UNIT")"
    .venv/bin/python -m printer_control desktop service-unit > "$UNIT"
    systemctl --user daemon-reload
    systemctl --user enable --now printwarden
    echo
    echo "PrintWarden runs as a user service: it starts when you log in and restarts if it stops."
    echo "  status:  systemctl --user status printwarden        stop:  systemctl --user stop printwarden"
    echo "  log:     journalctl --user -u printwarden -f        start: systemctl --user start printwarden"
    echo "To keep it running when you are not logged in (a headless box), run once:  sudo loginctl enable-linger $USER"
    echo
    sleep 4
    LINK="$(journalctl --user -u printwarden -n 40 --no-pager 2>/dev/null | grep -o 'http://[^ ]*key=[^ ]*' | tail -1 || true)"
    if [ -n "$LINK" ]; then echo "First-run setup: open this link in a browser on your network:"; echo "    $LINK"; else echo "The setup link (first run) is in the log: journalctl --user -u printwarden"; fi
    ;;
  *)
    exec .venv/bin/python -m printer_control "$@"
    ;;
esac
