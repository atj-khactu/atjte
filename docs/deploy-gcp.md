# Setting up a Google Cloud VM

How to create a VM on Google Cloud (Compute Engine) and set it up as an atjte server: the
engine, the gateways and the Strategy Panel, with the panel served on your Tailscale
network. It follows [deploy.md](deploy.md), which describes the layout on the server, code
updates and the two ways to open the panel. This page covers what is specific to Google
Cloud, in order.

Below:

| placeholder | example | what |
|---|---|---|
| `<name>` | `atjct_ty` | the folder under `private/deployments/` for this server |
| `<server>` | `atj-tokyo` | the SSH host alias in its `ssh_config` |
| `<vm>` | `trading-bot-tokyo` | the VM's name in Google Cloud |
| `<zone>` | `asia-northeast1-c` | the VM's zone |
| `<ip>` | `34.85.66.18` | the VM's external IP |
| `<machine-name>` | `atjct-tokyo` | the VM's name on the tailnet |

Commands with `$` run on your computer, from the repository root. Commands without it run on
the VM.

## 1. Create the VM

In the console: **Compute Engine → VM instances → Create instance**.

| setting | choose | why |
|---|---|---|
| Region / zone | near the venues you trade (`asia-northeast1`, Tokyo, for Binance, OKX and Bybit) | latency to the exchanges |
| Machine type | **e2-medium** (2 shared vCPU, 4 GB) | the panel, each gateway and each bot are separate Python processes of about 80–150 MB each; 2 GB (e2-small) leaves no headroom, and running out of memory kills a process, possibly a live bot |
| | e2-standard-2 (2 full vCPU, 8 GB) | many latency-sensitive bots, or backtests on the server |
| Boot disk | Ubuntu 24.04 LTS, balanced persistent disk, **30 GB** | the ledger, bar sets and logs grow; 10 GB fills up |
| Firewall | leave **Allow HTTP / HTTPS traffic unticked** | the panel listens only on `127.0.0.1` and is reached over Tailscale |

The machine type can be changed later: stop the VM, edit it and start it again. After the
restart, `atjte-resume` starts the gateways and bots that were running.
The disk can be enlarged at any time without stopping the VM.

**Make the external IP static.** By default it is *ephemeral* and changes when the VM
stops. Reserve it under **VPC network → IP addresses**: on the VM's address, choose
**Promote to static**. The `ssh_config` and any IP allowlists at the exchanges depend on it.

## 2. SSH key and `ssh_config`

Each server has its own folder, `private/deployments/<name>/`, which is git-ignored. Create
a key just for this server:

```
$ mkdir private/deployments/<name>
$ ssh-keygen -t ed25519 -N "" -C atj -f private/deployments/<name>/id_ed25519
```

The comment (`-C atj`) matters: Google Cloud reads it as the **user name** and creates
that user on the VM, with passwordless `sudo`. Google Cloud does not allow SSH logins as
`root`, so this user replaces the `root` login used on other servers.

Add the public key to the VM: on the VM's page, **Edit → Security and access → SSH keys →
Add item**, paste the contents of `id_ed25519.pub` as a single line, then **Save**.

Write `private/deployments/<name>/ssh_config`:

```
# Use: ssh -F private/deployments/<name>/ssh_config <server>
Host <server>
    HostName <ip>
    User atj
    IdentityFile ~/PycharmProjects/atjte-trading/private/deployments/<name>/id_ed25519
    IdentitiesOnly yes
    UserKnownHostsFile ~/PycharmProjects/atjte-trading/private/deployments/<name>/known_hosts
    StrictHostKeyChecking accept-new
    ServerAliveInterval 30
    ConnectTimeout 15
```

and test it:

```
$ ssh -F private/deployments/<name>/ssh_config <server> 'whoami; sudo -n true && echo sudo-ok'
```

The first connection records the VM's host key in the folder's `known_hosts`.
The browser **SSH** button on the VM's page also works without a key, and remains the way
in if your own SSH ever fails.

## 3. Install atjte

Python and the venv tools:

```
sudo apt-get update && sudo apt-get install -y python3-venv python3-pip
sudo mkdir -p /opt/atjte/app
```

Copy the code. Only files tracked by git are sent: nothing under `private/` leaves your
computer.

```
$ git ls-files -z | grep -zv '^private/' | tar --null -T - -cf - | ssh -F private/deployments/<name>/ssh_config <server> 'sudo tar -xf - -C /opt/atjte/app'
```

Create the venv and install the package with the extras the server needs. Then install
the package again as **editable** (`-e`), so code copied into `/opt/atjte/app` later
takes effect, as [deploy.md](deploy.md#updating-the-code) assumes:

```
sudo python3 -m venv /opt/atjte/venv
sudo /opt/atjte/venv/bin/pip install --upgrade pip
sudo /opt/atjte/venv/bin/pip install "/opt/atjte/app[panel,backtester,atjfeed,ctrader,ibkr,databento]"
sudo /opt/atjte/venv/bin/pip install --no-deps -e /opt/atjte/app
/opt/atjte/venv/bin/atjte version
```

Create an empty workspace, readable only by root:

```
sudo /opt/atjte/venv/bin/python -c "from pathlib import Path; from atjte import workspace; workspace.ensure(Path('/opt/atjte/workspace'))"
sudo chmod 700 /opt/atjte/workspace /opt/atjte/workspace/env
```

Strategies, gateways, API keys and `env/.env` are added afterwards (see
[workspaces.md](workspaces.md)).

## 4. Tailscale

Install Tailscale and join the tailnet **before** starting the panel. With `--tailscale`,
the panel exits at startup when the `tailscale` command is missing or the machine is not
signed in.

```
. /etc/os-release
sudo curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
sudo curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list
sudo apt-get update && sudo apt-get install -y tailscale
sudo tailscale up --hostname=<machine-name>
```

Open the sign-in link it prints and approve the machine. Then, in the admin console
(login.tailscale.com → **Machines** → the VM → ⋯):

- **Disable key expiry**, or the VM leaves the tailnet after 180 days.
- **Settle the machine's name now.** The panel reads its tailnet name once, when it
  starts (step 5). If you rename the machine after that, the page it serves still points
  to the old address and stays blank (see [Troubleshooting](#troubleshooting)).

Check the name the panel will use:

```
tailscale status --json | python3 -c "import json,sys; print(json.load(sys.stdin)['Self']['DNSName'])"
```

## 5. The systemd units

Use the same units as the other servers. Copy them from an existing deployment into
`private/deployments/<name>/systemd/` and set `--allow-user` in `atjte-panel.service` to
the Tailscale logins allowed in. See [deploy.md](deploy.md#layout-on-the-server) for what
each unit does.

```
$ cd private/deployments/<name>/systemd
$ tar -cf - atjte-panel.service atjte-resume.service atjte-snapshot.service atjte-snapshot.timer | ssh -F ../ssh_config <server> 'sudo tar -xf - -C /etc/systemd/system --no-same-owner'
```

```
sudo systemctl daemon-reload
sudo systemctl enable --now atjte-resume.service atjte-snapshot.timer atjte-panel.service
systemctl is-active atjte-panel atjte-resume atjte-snapshot.timer
sudo ss -ltnp | grep -E ':80(69|70)'
```

The panel should be `active` and listen on `127.0.0.1:8069` and `127.0.0.1:8070` only.
If it shows `activating`, it is restarting in a loop: read `sudo journalctl -u atjte-panel -n 20`.

## 6. Serve the panel on the tailnet

```
sudo tailscale serve --bg 8070
tailscale serve status
```

If HTTPS is not yet on for the tailnet, the command prints a link to turn it on (once per
tailnet, see [deploy.md](deploy.md#option-2-tailscale)).

Open **https://\<machine-name>.\<tailnet>.ts.net** from a device on the tailnet, signed in
with an allowed login. The **first request takes up to a minute** while Tailscale fetches
the HTTPS certificate. Before that, the page does not load at all.

## 7. Optional

- **Direct tailnet connections.** Behind Google Cloud's firewall, the tailnet traffic goes
  through a Tailscale relay (`tailscale status` shows `relay "tok"`). A VPC firewall rule
  allowing inbound **UDP 41641** to the VM lets devices connect directly. The panel works
  either way, and traffic to the exchanges is not affected.
- **Close public SSH** once SSH over the tailnet works, as in
  [deploy.md](deploy.md#optional-close-the-public-ports): remove the VPC firewall rule
  for port 22, or keep it limited to your own IP. The browser SSH in the console uses
  Google's own range (`35.235.240.0/20`, through IAP) and keeps working if that range is
  allowed.

## Troubleshooting

| symptom | cause | fix |
|---|---|---|
| `atjte-panel` stays `activating`; the log says *the tailscale command is not installed* | the panel started before Tailscale was installed | step 4; the unit retries by itself |
| the log says *tailscale reports no name for this machine* | the VM is not signed in to the tailnet yet | open the sign-in link from `tailscale up` |
| the page does not load, a few seconds after `tailscale serve` | the HTTPS certificate is still being fetched | wait a minute; `journalctl -u tailscaled` shows `got cert` |
| the page's frame loads but stays blank | the machine was renamed on the tailnet after the panel started: the page loads the terminal from the old address (look for `data-session-websocket-url` in the page source) | `sudo systemctl restart atjte-panel` (bots and gateways keep running) |
| `Permission denied (publickey)` | the key was not saved on the VM, or the user in `ssh_config` differs from the key's comment | step 2: check **SSH keys** on the VM's Edit page |
| the SSH address changed | the IP was ephemeral and the VM was stopped | reserve a static IP (step 1) and update `HostName` |
