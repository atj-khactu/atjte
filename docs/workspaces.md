# Workspaces

A **workspace** is the folder that the bots, the gateways and the control
panel (StrategyPanel) all work in. It holds everything that belongs to *you*
and not to the engine: your strategy projects, your gateway instances and
their keys, your env file, the panel's data and your archive. The engine
(`atjte`) is code only, and every path it needs comes from the workspace
(`atjte.workspace`).

## Layout

```
<workspace>/
    atjte_workspace.json        the MARKER: makes this folder a workspace
    strategies/<project>/       your strategy projects (see the README)
    gateways/<kind>/<name>/     gateway instances: gateway.json + gateway.env (keys)
    strategy_types/<name>/      imported (custom) strategy types: strategy.json + code
                                (atjte.custom_types), shared by every project using it
    env/.env                    loopback tokens and other KEY = VALUE credentials
    data/                       the panel's data (see below)
    archive/                    archived projects
    license.key                 the control panel's license
```

`data/` is where the panel and the libraries keep their own files, for example:

| path | what |
|---|---|
| `data/accounts.json` | the named accounts (exchange, name, label) |
| `data/accounts/<kind>/<gateway>/<account>/` | the account ledgers (`atjte.account_ledger`) |
| `data/events.csv` | the trading-blackout event calendar (`atjte.events`) |
| `data/reporting/` | the report database daemon's config (`reporting.json`) and database (`atjte.reportdb`) |

## The marker: `atjte_workspace.json`

A JSON object. Every key is optional, and every path is relative to the
marker's folder:

```json
{
  "schema": 1,
  "timezone": "Europe/London",
  "env_file": "../env/.env",
  "archive_dir": "../projects/archive"
}
```

| key | default | what |
|---|---|---|
| `schema` | `1` | the marker format version |
| `timezone` | machine local | an IANA name; the ONE day boundary for the risk day, PnL by day and the panel's "today" (`atjte.clock`, set from the panel's Settings page) |
| `strategies_dir` | `strategies` | path override |
| `gateways_dir` | `gateways` | path override |
| `types_dir` | `strategy_types` | path override |
| `env_file` | `env/.env` | path override |
| `data_dir` | `data` | path override |
| `archive_dir` | `archive` | path override |
| `license_file` | `license.key` | path override |

A running bot reads the timezone once, when it starts. The panel follows a
change within a couple of seconds.

## How a workspace is found

`atjte.workspace.find()` tries these in order:

1. **`ATJTE_HOME`**: the environment variable, if set, names the workspace folder.
2. **A shipped (frozen) application**: `%LOCALAPPDATA%\atjte` on Windows,
   `~/.atjte` elsewhere.
3. **The marker**: the nearest folder holding `atjte_workspace.json`, walking
   up from the strategy folder and then from the current directory.

If none of these finds a workspace, you get `WorkspaceNotFound`. A
supervisor (the panel) passes `ATJTE_HOME` to every bot it spawns, so the
bots always resolve the same workspace as the panel.

To see what resolves and where every path points:

```
python -m atjte workspace
```

## Creating a workspace

Connect the Strategy Panel to the workspace folder (`pip install atjte[panel]`):

```
atjte panel --web --open --workspace <folder>    # in the browser, http://127.0.0.1:8069
atjte panel --workspace <folder>                 # in the terminal
```

Without `--workspace`, the panel opens the workspace last chosen on its
Settings tab, otherwise the one `ATJTE_HOME` or the marker resolves.

### Sign-in for the browser panel (optional)

Off by default. Switch each part on with flags when you deploy:

```
atjte panel --web --tailscale --workspace <folder> \
    --google-login --allow-email you@example.com --google-client <client.json> \
    --2fa --allow-ip 100.101.102.103 [--session-hours 12]
```

- `--google-login`: sign in with Google. Only addresses given with
  `--allow-email` get in. Any other Google account is refused, even after it
  signs in at Google. You need a Google Cloud OAuth client of type
  "Web application". Register its redirect URI as
  `https://<machine>.<tailnet>.ts.net/auth/callback`; to sign in on this
  machine too, also register `http://127.0.0.1:8069/auth/callback`. The panel
  prints both at start. Give the client with `--google-client` (the JSON
  Google lets you download), or set `ATJTE_PANEL_GOOGLE_CLIENT_ID` and
  `ATJTE_PANEL_GOOGLE_CLIENT_SECRET`. Keep the file inside the workspace (not
  tracked by git), never in the repository.
- `--2fa`: after Google, a 6-digit code from an authenticator app.
  - Setup happens at the first sign-in: scan the QR code
    (`pip install segno` shows one) or type the setup key, confirm with a
    code, and save the 8 one-time recovery codes that are shown once.
  - Five wrong codes lock that address for 5 minutes.
  - `atjte panel --reset-2fa ADDRESS` deletes that address's setup, so it
    sets up again at its next sign-in.
- `--allow-ip ADDR/NET` (repeatable): only those addresses. Over Tailscale,
  this is the device's tailnet address (100.x.y.z, shown in the Tailscale
  admin console or by `tailscale ip`). A refused address is printed in the
  panel's console. This machine itself is always allowed.
- A session lasts 12 hours from sign-in (`--session-hours`). After that, open
  pages disconnect, and a reload shows the sign-in page.
  `atjte panel --sign-out-everyone` ends every session at once.

The keys and the 2FA setups are kept in `<workspace>/.panel_auth/`.

Or create one from Python:

```python
from pathlib import Path
from atjte import workspace

ws = workspace.ensure(Path("~/atjte-workspace").expanduser())
ws.gateways_dir.mkdir(exist_ok=True)
```

`ensure()` writes the marker and creates `strategies/`, `data/`, `archive/`
and `env/`. It never touches a file that already exists. `gateways/` is
created by the first `atjte-gateway --new ...`.

## Credentials

- **Bots read no venue key.** The keys belong to the gateways, each in its
  own `gateways/<kind>/<name>/gateway.env`. A bot reads only the loopback
  tokens (`ccxt_gateway_token`, `mt5_gateway_token`, ...) from `env/.env`.
  The panel writes those tokens when it sets up a gateway.
- **`env/.env` never overrides the environment.** It is loaded with
  `setdefault`, so a real environment variable always wins.
- The variable names, with their role and account suffixes, are listed in
  the `atjte.credentials` module docstring.

## Keep it out of git

A workspace holds keys, tokens and your strategies, so never commit it to
this repository. This repository is public.

- **Best:** keep the workspace outside the checkout and point the panel or
  `ATJTE_HOME` at it.
- **Inside the checkout:** the repository's `.gitignore` ignores
  `/workspace/`, so a workspace at `<repo>/workspace/` stays untracked.
  Never `git add -f` anything in it.
- **Versioning your strategies:** if you want history for them, make the
  workspace its own **private** git repository. Give it a `.gitignore` that
  keeps the secrets and the runtime state out:

  ```gitignore
  env/.env
  gateways/**/gateway.env
  license.key
  data/
  strategies/**/logs/
  strategies/**/report/
  strategies/**/*_state.json
  strategies/**/spread_1s.json
  strategies/**/fill_marks.csv
  strategies/**/stop.signal
  ```

## Legacy

A development checkout may still keep keys as literals in
`<repo>/config/api_credentials.py`. When the workspace sits inside a git
checkout, `atjte.credentials` reads that file by path; it never imports it.
New setups should use the gateways' `gateway.env` files instead.
