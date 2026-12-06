# Printer firmware: authorization control

Read this before you rely on PrintWarden to pause or start a print. It takes five minutes, and it
explains the one thing that can make PrintWarden look broken when it is not.

## Which option for a new P1S?

> A P1S out of the box is probably on firmware newer than 01.08.02.00 (often 1.09 or
> 1.10), and the SD-card downgrade is reported to be **refused** on those. So: try [Option A](#option-a-go-back-to-the-older-firmware-bambu-handy-keeps-working)
> **once**. If the printer refuses the older file, don't keep fighting it: use
> [Option B](#option-b-lan-only-mode-with-developer-mode-works-on-any-firmware) (LAN-only mode with Developer Mode), which
> works on any firmware. The price of B is that Bambu Handy and Bambu's cloud stop working for that printer.

## What the problem is

Newer Bambu Lab firmware has a feature called **authorization control**. With it on, the printer only
accepts **start, pause and stop** from Bambu's own apps (Bambu Handy, Bambu Studio) and from software that
Bambu has approved. Software on your own network that is not on that list, such as PrintWarden, gets
a refusal.

What still works either way: **status, the cameras and the files on the card.** So the dashboard,
the live view and the file list keep working on new firmware. Only the three commands that change what the
printer is doing are blocked, and those are the ones that matter for the watcher (it pauses) and for
Claude (it can pause, start and stop).

PrintWarden never tries to get around the refusal. You have two ways to make it work.

## Which firmware is affected

| Printer | Last firmware without authorization control | Where it starts | Source |
|---|---|---|---|
| Bambu Lab A1 | **01.04.00.00** | 01.05.00.00 | Tested: PrintWarden was built and run on an A1 with 01.04.00.00 |
| Bambu Lab P1S | **01.08.01.00** | 01.08.02.00 | Bambu forum reports. This is **not** official and has not been tried on a P1S here, so check it against Bambu's release notes for your firmware |

The same line in the code is in `printer_control/printers.py` (`last_open_firmware` and `auth_firmware`), if
Bambu's release notes show a different boundary and you want to correct it.

Find your printer's version on its screen, under Settings (the device or firmware page). PrintWarden also
reads it and tells you, see [below](#how-printwarden-tells-you).

## Option A: go back to the older firmware (Bambu Handy keeps working)

Use this if you want to keep Bambu Handy and Bambu's cloud features. You install the last firmware that has no
authorization control, and then you stop the printer from updating itself. Everything keeps working as before,
and PrintWarden can pause, start and stop.

The steps, in short. Bambu's own page has the exact file handling for your model and is the one to follow:

- P1S (and the other P1 printers): [P1 firmware update from SD card](https://wiki.bambulab.com/en/p1/manual/P1-firmware-update-from-SD-card).
- A1: Bambu's wiki has the same page for the A1. Search it for "A1 firmware update from SD card".

1. **Get the older firmware file** for your model: A1 **01.04.00.00**, or P1S **01.08.01.00**. Bambu's firmware
   download page on bambulab.com lists the current version and a release history with download links.
   If the older version is not offered for your model, Option A is not available and you need Option B.
2. **Put it on the SD card** that is in the printer (or any card), following the wiki page above for the file
   name and the place on the card.
3. **Put the card in the printer and update from it**, as that page describes. Do not switch the printer off
   while it installs.
4. **Check the version** on the printer's screen, under Settings.
5. **Stop it from updating itself again.** In the printer's own Settings, turn off automatic firmware updates (the
   wording and place differ between firmware versions, so look under Settings on the printer's screen). Then
   **decline the update prompts** that Bambu Handy and Bambu Studio show from time to time. Accepting one puts the
   newer firmware back, and PrintWarden's commands stop working again.

Things to know:

- **A downgrade can be refused.** Some P1S owners on 01.09 or 01.10 report that the printer will not accept the
  older file ([the forum thread](https://forum.bambulab.com/t/p1-downgrade-from-1-10-x-or-1-09-x-back-to-1-08-01-00-possible/253257)).
  If yours refuses it, use Option B.
- PrintWarden was tested **on** an A1 that was already on 01.04.00.00. The downgrade itself has not been tried
  here, so treat Bambu's wiki as the instructions and this page as the overview.
- Bambu can change what its firmware pages offer at any time.

## Option B: LAN-only mode with Developer Mode (works on any firmware)

Use this if you cannot go back, or you do not use Bambu Handy anyway. Bambu has a switch for exactly this kind of
software: with **LAN-only mode** and **Developer Mode** on, the printer accepts commands from software on your own
network, on any firmware version. Bambu describes it on its
[third-party integration page](https://wiki.bambulab.com/en/software/third-party-integration).

On the printer's screen, under Settings (the network or WLAN part), turn on **LAN Only Mode**, then **Developer
Mode**. The exact names and places depend on your firmware; Bambu's page shows them.

The price: **Bambu Handy and Bambu's cloud stop working** for that printer. No remote view and no remote
control through Bambu's app, no cloud print jobs. Bambu Studio can still talk to the printer over your home network.
PrintWarden does not need the cloud: it talks to the printer directly, with the access code.

(If you also want remote access, PrintWarden's own dashboard and the Claude connector are the replacement; see
[Using PrintWarden with Claude](using-claude.md).)

## What happens if you do neither

You can still install and use PrintWarden:

- Status, both cameras and the files on the card work.
- The watcher still looks at the print. When it thinks something has failed it alerts you that it could **not**
  pause the print (with the printer's reason), because its **pause is refused**. It cannot stop the print for you.
- A **start** from the dashboard or from Claude is refused, and so are **pause** and **stop**.

## How PrintWarden tells you

- **On the dashboard.** Tap the status dot at the top right. If your firmware is at or past the boundary for
  your model, the list has a **Firmware** line with your version, saying that it may refuse start, pause and stop and
  naming the last version without that (for example "01.09.00.00: may refuse start, pause and stop; last version
  without this: 01.08.01.00"). The setup page's connection test shows the same warning.
- **On a refused command.** A command that the printer turns down says so in plain words, for example "The
  printer's firmware blocked 'pause' (authorization control)", followed by the two ways out above, with the
  version for your model. Claude passes that message on in the chat. A start that the printer ignores without
  answering gets the same advice added to the failure message.

The warning says "may", not "will": with LAN-only mode and Developer Mode on, new firmware works fine, and
PrintWarden cannot see whether you turned that mode on. If you did, you can ignore the warning.

[Back to the README](../README.md) · [All documentation](../README.md#documentation)
