# Using PrintWarden with Claude

PrintWarden can act as a **connector** for Claude. Once it is connected, you can say things like "how is my
print going?", "show me the bed", "pause it", or "print this link in black PLA" in a normal Claude chat, on your
phone or computer, and Claude does it through PrintWarden, behind the same safety checks as the dashboard.

The connector is optional. The dashboard and the watcher work without it.

## Two different things called "Claude"

People mix these up, so it is worth being clear:

| | What it is | What it costs | Where you set it up |
|---|---|---|---|
| **The connector** | You chat with Claude (claude.ai, the phone app, Claude Desktop) and it can use your printer | Nothing extra: it uses your normal Claude plan | This page, steps 1 to 3 |
| **The watcher's own Claude** | PrintWarden itself sends pictures of your print to Claude to spot a failure, while you are not in any chat | Pay as you go, on an **Anthropic API key**, separate from a Claude subscription | The setup page, or [below](#the-watchers-own-claude-api-key) |

You can use either, both, or neither.

**PrintWarden has to be running** for any of this to work, and for the watcher to watch. On a PC that means the
PC is on and PrintWarden is open (the tray icon is there). If it is not running, Claude says the printer is
unreachable.

## Setting up the connector

Claude's apps do not connect to your PC directly. Claude's servers do, so the connector needs a **public https
address** that leads to PrintWarden, even if your phone is on the same Wi-Fi. PrintWarden listens for the
connector on port 8790 of your own machine only; something has to carry the internet to it. From a home PC the
easiest is **Tailscale Funnel**.

### Step 1: a public address (Tailscale Funnel)

1. Install Tailscale on the PC that runs PrintWarden (tailscale.com/download) and sign in. It is free for personal use.
2. Open a terminal (on Windows: PowerShell) and run:

   ```
   tailscale funnel --bg 8790
   ```

   The first time, Tailscale may say that something has to be switched on for your account (HTTPS certificates,
   and Funnel itself) and give you a link to do it. Follow it, then run the command again. This needs a recent
   Tailscale; the command is the same on Windows, macOS and Linux.
3. It prints your address, which looks like `https://my-pc.tail1234.ts.net/`. `tailscale funnel status` shows
   it again, and `tailscale funnel reset` turns the Funnel off.
4. Tell PrintWarden the address. Open the dashboard, go to **Printer, Settings, Claude connector**, paste the
   address into **Connector public address** and press Save. It must start with `https://` and have **no slash at the
   end and no `/mcp`**; the box says what is wrong if it doesn't. Saving restarts PrintWarden (the tray app brings it
   back by itself), so do it when no print is running: it is refused while one is. There is no file to edit.

Only port 8790 (the connector) is exposed this way. The dashboard on port 8080 stays on your home network.

**Cloudflare Tunnel is an alternative** if you already have a domain on Cloudflare: make a tunnel whose public
hostname points at `http://127.0.0.1:8790`, and use that hostname as `public_url`. Do not use the throwaway
`trycloudflare.com` addresses: they change on every start, and the connector is tied to the address it was set up with.
Any other reverse proxy with a real certificate works too, as long as it forwards to port 8790.

The address only works while the PC is on, Tailscale is running and PrintWarden is open.

### Step 2: a connector password

The connector is on the internet, so it has its own long password, separate from the dashboard's 6-digit PIN.

1. On the same dashboard page (**Printer, Settings, Claude connector**), under the address.
2. Choose a password of **12 or more characters** that is not only digits, and save it. Use a password you do not use
   anywhere else; whoever has it can control your printer.

Saving restarts PrintWarden (the tray app brings it back by itself). It is refused while a print is running, so do it
when the printer is idle. The line says **Off, no password yet** until both the address and the password exist. If you
prefer a terminal, `python -m printer_control set-password` does the same (on the Windows app, the exact form is in
[install](install.md#running-a-command-on-windows)).

### Step 3: add it in Claude

#### (a) claude.ai in a browser, and the phone app

1. On claude.ai, open **Settings, Connectors**, and add a **custom connector**. (Custom connectors are available on
   paid Claude plans; check that yours includes them.)
2. Give it a name such as PrintWarden and the address **`https://my-pc.tail1234.ts.net/mcp`** (your address, then `/mcp`).
3. Connect. claude.ai opens **PrintWarden's own sign-in page**, which says that claude.ai wants to control your
   3D printer. Type the connector password and press **Allow**. You are sent back to Claude.
4. In a new chat, switch the connector on from the tools menu and ask "how is my printer doing?".

The phone app uses the connectors of your account, so once it is added on claude.ai it is there on your phone, signed
in with the same account. Adding is done on claude.ai or in Claude Desktop.

What the sign-in does: you type the password once. After that Claude holds a token that expires after an hour and is
renewed by itself; the renewal key lasts 60 days and is replaced every time it is used, so you only sign in again if
you did not use the connector for two months, or you removed it. A restart of PrintWarden does not sign you out. The
sign-in link is good for 10 minutes. Five wrong passwords lock the sign-in for 15 minutes.

#### (b) Claude Desktop

The same custom connector, added the same way: **Settings, Connectors** in the desktop app, with the same
`https://.../mcp` address and the same one-time sign-in. A connector added on claude.ai shows up in Claude Desktop for
the same account.

#### (c) Claude Code

Claude Code signed in with your claude.ai account gets that account's connectors, so a connector you added on
claude.ai in (a) works in Claude Code with nothing more to set up; it uses the same one-time sign-in. Adding PrintWarden
directly with `claude mcp add` and its own sign-in is not supported: the connector only accepts sign-ins that return to
Claude's own addresses (claude.ai and claude.com), and refuses a local address on purpose, so a look-alike app can't
phish the password page.

## What Claude can and cannot do

**Look** (no risk):

| Tool | What it does |
|---|---|
| `printer_status` | One-line summary, progress, layer, temperatures, filament, errors in words; says plainly when the printer is offline |
| `camera_snapshot` | A fresh picture from the printer camera or the webcam |
| `check_bed` | Fresh photos from every camera plus the automatic check's opinion on whether the bed is empty |
| `print_history` | Recent prints (outcome, how far, time, filament, cost); one job's detail with what the watcher saw |
| `queue_and_supplies` | Loaded and spare spools, the print queue, maintenance due, totals |
| `system_health` | Whether the printer link, cameras and watcher are working |
| `watcher_status` | What the watcher has seen and how often its verdicts were rated right |
| `list_files` | Printable files on the card; `can_start` says which can be started |

**Control a print**:

| Tool | What it does |
|---|---|
| `pause_print`, `resume_print`, `stop_print` | Act on a running print and confirm the state changed |
| `set_light` | The chamber light |
| `set_watcher` | Switch the watcher on or off (it never cancels either way) |

**Spools**:

| Tool | What it does |
|---|---|
| `add_spool` | Add a spool from a photo of its label: Claude reads the label itself, confirms in one short message, then calls this with the facts (type, colour hex and name, brand, weight, printed temperature ranges). `load_now` marks it loaded; `set_printer` (only when it goes on now and nothing is printing) also sets the printer's external spool, or the AMS slot named in `slot` ("A1" to "D4", "Ext" by default) |
| `set_spool_on_printer` | Set the printer's external spool from a spool already in the records, and mark it loaded. With an AMS, `slot` ("A1" to "D4", or "Ext", the default) sets that slot instead and records the spool there |

**Get a model printed**:

| Tool | What it does |
|---|---|
| `print_from_link` | Paste a model link (MakerWorld, Printables or a file): downloads it, slices it for the filament you name (it asks first if you did not), puts it on the printer, and returns time, filament, flags (several plates, long, large, supports) and the plate picture. It starts only when you say go (or "just print it") and the bed check passes; the usual safety checks all still apply |
| `fetch_model`, `list_models`, `list_print_profiles`, `slice_model`, `send_to_printer` | The same steps one at a time: get a model, slice it with Bambu Studio (needs [Bambu Studio installed](slicing.md#finding-bambu-studio)), put it on the printer |
| `upload_model` | Put a model Claude designed itself on the print server (gzip + base64 text, validated; same name replaces). Meant for small meshes: every character costs Claude output tokens, so big files go through the dashboard's New job page |
| `start_print` | Start a sliced file, only after all the checks in [safety.md](safety.md) and a camera check of the bed. Bed leveling is on by default; flow calibration and timelapse are off unless asked. On a P1S with an AMS it picks a slot for each filament the file uses (by type, then exact colour) and says which slot feeds which filament; when that is not clear it refuses and lists the candidates, and you name them with `slots` (one label per filament, in filament order, e.g. `["A2","A1"]`; `["Ext"]` for the external spool). The external spool can't be mixed with AMS slots. On an A1 `slots` is not needed |

**Edit a model before slicing** (always saved as a new copy; the original is never changed, and Claude shows you the
result first): `list_model_parts`, `preview_model`, `cut_model`, `delete_model_parts`. For "cut this off" or "remove the
second part".

**Not offered, on purpose:** deleting or renaming files on the printer, backups and restores, changing settings,
timelapse videos, the toolpath preview, and rating the watcher's looks. Those are on the dashboard, behind the PIN.

### How it behaves

- **It asks instead of assuming.** Anything that changes the print and that you have not said, it asks about before
  slicing: the filament (type and colour; the printer's loaded spool is offered only as a hint to confirm), which plate of a
  multi-plate file, and supports, brim or quality when the model looks like it needs them. `print_from_link` and
  `slice_model` enforce the two that are cheap to check: no filament named returns `needs_answer` (nothing is downloaded
  or sliced), and a multi-plate file with no plate chosen does too.
- **It checks the bed before every start.** It runs `check_bed` and must look at the photos itself before saying the
  plate is empty; if it is unsure it asks you.
- **It only pauses on its own, and stops only when you tell it to.** Like the watcher, Claude is told to pause a print that
  looks failed, show you what it saw, and call `stop_print` only when you say so, because a stop cannot be undone.
- **It tunes the print itself.** No extra AI runs on the server: Claude judges the model from what the tools return
  (size, the plate picture, a first-layer contact figure, the slicer's warnings, time and grams) and what you say the part is
  for. Within validated limits it may change supports (off, tree, normal, build plate only), brim, orientation, quality
  (layer height, from Bambu's own profiles for your printer model), infill (5-100%), walls (1-10) and the filament profile.
  It tells you in a line or two what it changed and why before it starts, and never changes the filament type you named.
- **A refused start stays refused.** If a start is refused, the message says exactly which check failed (nozzle, plate,
  filament type, temperatures, or the firmware, see [firmware.md](firmware.md)); there is no override through the connector.
- **No printer, no pretending.** Status and cameras are always live; if the printer cannot be reached Claude is told so.

## The watcher's own Claude API key

This is separate from the connector and from any Claude subscription. The **failure watcher** looks at your print
without you being in a chat, so PrintWarden has to pay for those looks itself. It does that with an **Anthropic API key**.

- **Get one** at [console.anthropic.com](https://console.anthropic.com): make an account, add some credit, and create an
  API key (it starts with `sk-ant-`). A Claude Pro or Max subscription does **not** include API use; they are billed
  separately.
- **Give it to PrintWarden** on the setup page (the Claude step has a "Check the key" button), or later as
  `anthropic_api_key` in `config.toml`.
- **Without a key**, everything else works and the watcher stays off. The automatic bed check before a start and reading
  a spool label on the dashboard also need the key. (Claude in a chat does both by itself with the connector, using your
  subscription.)
- **Cost.** Each look is a few cents (three pictures, the slicer's previews and the printer's status go to Claude). By
  default it looks about 8 times per print on a schedule, more often in the first layers, and at once when the free
  detector below gets suspicious. So **very roughly tens of cents for an ordinary print and about a dollar for a long
  one**. Without the detector the looks are never more than 5 minutes apart, so long prints cost more. These are
  estimates from that schedule, not measurements; the Usage page in the Anthropic console shows what you really
  spent. How to tune the schedule is on the [watcher page](watcher.md).
- **Your pictures** go to Anthropic when a look happens (and are also kept on your own machine for the scorecard). Nothing else is sent.

### The free option: the detector alone

The watcher can run **without Claude and without a key**, on a free detector only. It is
[Obico](https://www.obico.io)'s open-source spaghetti detector (a small program that looks at a picture and says how much it
looks like a failed print), which runs on your own machine. It only knows one
failure (spaghetti), and on its own it pauses only if it is sure for about a minute. It is a good first safety net, and
it also makes the Claude watcher cheaper later, because Claude then looks less often.

Setting it up (a Docker container, and two lines in `config.toml`) is in
[the watcher page](watcher.md#setting-up-the-free-detector), including the Windows PC case with Docker Desktop.

## How it is locked down

It is a single-user OAuth server (`remote.py`; OAuth is the standard "sign in once, then get a token" handshake that
connectors use) facing the internet, so it is stricter than the dashboard:

- the password is stored only as a scrypt hash and compared in constant time;
- 5 wrong passwords lock sign-in for 15 minutes;
- only Claude's own callback URLs may register, so a look-alike app cannot phish a sign-in (this is also why a direct
  `claude mcp add` is not supported, above);
- tokens are stored only as hashes, expire, and refresh tokens are replaced on every use;
- the connector only answers requests for its own public address.

Whoever holds the connector password can pause, stop and start prints on your printer. Use a long, unique one.
`start_print` still needs the printer idle, no alerts, a file that passes the checks, and a camera that does not see
something on the bed. Deleting files and backups are not possible through the connector.

## Tips

- If a start is refused, fix what the message says; do not look for a way around it.
- Tool results are short plain text for a person to read; Claude relays them, so errors read well in a chat.
- After an update that adds or renames tools, disconnect and reconnect the connector (Settings, Connectors) so the chat
  sees the new tool list.
- If Claude cannot reach the printer: is PrintWarden open, is Tailscale running, does `tailscale funnel status` still show
  your address, and does `public_url` match it exactly?

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
