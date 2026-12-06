# Security

PrintWarden controls a physical machine and holds the keys to it, so it is built to be conservative.

## What it protects, and how

- **The printer.** Controls need a signed-in session (a 6-digit PIN) and a header a cross-site form cannot send. The Claude connector has its own long password, scrypt-hashed, rate-limited, with expiring hashed tokens. Nothing typed on a page reaches the printer as G-code. See [docs/safety.md](docs/safety.md).
- **Your network.** Downloads go through a fence: public https addresses only, checked on every redirect, with a size cap. The setup page is protected by a one-time key printed in the terminal and exists only until setup is saved.
- **Your secrets.** `config.toml` (access code, API keys) is written readable only by its owner, is never part of a backup, and is gitignored. Alerts and the webhook never carry the access code or keys.
- **Your photos.** Pictures of your room go to the judge you configure (Claude by default) and are stored only on your machine; exporting them is a deliberate action.

## What it does not protect against

- Anyone who has the PIN, the connector password, or your machine. Use a long connector password and keep the dashboard on your own network or behind a VPN such as Tailscale.
- A printer that has been given a broken file by another program. The pre-flight checks cover what this program starts.

## Reporting a problem

Please report security problems privately to the repository owner (use the repository's private security advisory feature) rather than in a public issue, and include the version and how to reproduce it. Do not include your `config.toml`.
