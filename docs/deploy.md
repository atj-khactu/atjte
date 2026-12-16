# Deploying to a server

How the engine, the gateways and the Strategy Panel run on a remote Linux server
(a "droplet"), and the two ways to open the panel from your own computer:

- an **SSH tunnel**: nothing extra to install; the panel is reachable only while the tunnel is open;
- **Tailscale**: the panel gets its own HTTPS address on your private network (tailnet),
  open from any of your devices, with no tunnel to keep running.

For a new server on Google Cloud, start with [deploy-gcp.md](deploy-gcp.md): creating the VM
and installing everything below, step by step.

In both cases the panel listens **only on the server's loopback** (`127.0.0.1`). It is
never exposed to the internet.

The values for a real server (address, SSH key, `ssh_config`, systemd units) live in
`private/deployments/<name>/`, which is git-ignored. Below, `<server>` is the SSH host alias
from that `ssh_config`, for example `atj-london`.

## Layout on the server

```
/opt/atjte/
    app/          the code (this repo's src/, tests/, ...)
    venv/         the Python environment, with atjte installed from app/
    workspace/    the workspace (see workspaces.md): strategies, gateways, keys, env/.env
```

| systemd unit | what |
|---|---|
| `atjte-panel.service` | the Strategy Panel, `atjte panel --web --port 8069` |
| `atjte-resume.service` | after a reboot, starts the gateways and the bots that were running before it |
| `atjte-snapshot.timer` | every 15 s, records which gateways and bots are running (`workspace/resume.json`) |

All of them use `KillMode=process`: stopping or restarting the panel never stops its bots
and gateways. Do not `systemctl stop` or `restart atjte-resume`: its stop step stops
every bot and gateway (that is what it does at shutdown).

## Connecting with SSH

```
ssh -F private/deployments/<name>/ssh_config <server>
```

The `ssh_config` names the server's address, the key (`private/deployments/<name>/id_ed25519`) and
its own `known_hosts`, so nothing in your `~/.ssh` is needed or changed.

### Updating the code

From the repo, copy the changed files and keep their paths:

```
tar -cf - src/atjte/panel/app.py src/atjte/panel/data.py | ssh -F private/deployments/<name>/ssh_config <server> "cd /opt/atjte/app && tar -xf -"
```

- **Page files** (`web_templates/*.html`, `web_static/*.js`) are read on every page load:
  reload the browser tab.
- **Python** code loads when its process starts:
  - panel code: `systemctl restart atjte-panel` (the bots keep running);
  - engine or strategy code: restart that bot from the panel;
  - gateway code: restart that gateway (its bots lose the venue for a few seconds).

## Option 1: SSH tunnel

The tunnel forwards a port on your computer to the panel's port on the server. Nothing is
installed on either side, and the panel is only reachable while the tunnel is open.

1. Open the tunnel (leave this window open):

   ```
   ssh -F private/deployments/<name>/ssh_config -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18069:127.0.0.1:8069 <server>
   ```

   - `-L 127.0.0.1:18069:127.0.0.1:8069`: your port 18069 goes to the server's 8069.
     Any free local port works; 18069 avoids clashing with a panel running on your own
     computer at 8069.
   - `-N`: forward only, no shell.
   - `ExitOnForwardFailure=yes`: fail at once if port 18069 is already taken.

2. Open **http://127.0.0.1:18069** in your browser.

When the tunnel closes (window closed, laptop asleep, network change) the page stops
updating; the bots and gateways on the server keep running. Reopen the tunnel and reload.

**Good for:** occasional access from one computer that holds the SSH key.
**Not for:** phones and tablets, or other people.

## Option 2: Tailscale

Tailscale puts your devices and the server on a private network (a *tailnet*), encrypted
end to end. `tailscale serve` gives the panel an HTTPS address that only devices on your
tailnet can reach, and the panel admits only the Tailscale logins you allow.

### One-time setup

1. **Your devices.** Install Tailscale and sign in, on each computer or phone you want to
   open the panel from.

2. **The server.** Install Tailscale from its official package repository and join the
   tailnet (Ubuntu shown):

   ```
   . /etc/os-release
   curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
   curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list
   apt-get update && apt-get install -y tailscale
   tailscale up --hostname=<machine-name>
   ```

   `tailscale up` prints a sign-in link: open it and approve the machine. Then in the admin
   console (login.tailscale.com → Machines → the server → ⋯) choose **Disable key expiry**,
   or the server drops off the tailnet when its key expires (180 days by default).

3. **Allow HTTPS on the tailnet** (once per tailnet). The first `tailscale serve` on a
   tailnet without it prints a link (`https://login.tailscale.com/f/serve?node=...`) and
   waits. Open it and turn on HTTPS certificates and Serve. This also publishes the
   machine names in a public certificate log, the price of a real HTTPS certificate.

4. **Start the panel for the tailnet.** In `/etc/systemd/system/atjte-panel.service`:

   ```
   ExecStart=/opt/atjte/venv/bin/atjte panel --web --port 8069 --tailscale --allow-user you@example.com
   ```

   | option | what |
   |---|---|
   | `--tailscale` | also serve the tailnet: the panel opens a second loopback port, `--port + 1` (8070), for `tailscale serve` to forward to |
   | `--allow-user LOGIN` | a Tailscale login allowed in (repeat for each). Requests through the tailnet carry the visitor's login, set by Tailscale; any other login is refused |
   | `--pin` | also ask for a PIN (`ATJTE_PANEL_PIN` in `workspace/env/.env`, 6+ digits). Five wrong PINs lock the page for 15 minutes |

   Then `systemctl daemon-reload && systemctl restart atjte-panel`.

5. **Forward the tailnet's HTTPS to the panel:**

   ```
   tailscale serve --bg 8070
   ```

   `--bg` keeps it after you log out and across reboots. Check with `tailscale serve status`.

6. Open **https://<machine-name>.<tailnet>.ts.net** from a device signed in with an allowed
   login. The tailnet name is in `tailscale status` or the admin console.

### Who can get in

| check | by |
|---|---|
| the device is on your tailnet | Tailscale |
| the login is in `--allow-user` | the panel |
| the PIN, with `--pin` | the panel |

Everyone else, including other people's devices on a shared tailnet, is refused. The panel
still listens only on `127.0.0.1`; Tailscale delivers the requests to it.

### Optional: close the public ports

Once Tailscale works, SSH can also go over the tailnet (`ssh root@<machine-name>`), and the
server's public SSH port can be closed with the firewall:

```
ufw allow in on tailscale0
ufw default deny incoming
ufw default allow outgoing
ufw enable
```

Keep the provider's browser console (DigitalOcean: Droplet → Access → Console) as the way
back in if Tailscale ever fails. Outgoing connections to the exchanges are not affected.

## Which to use

| | SSH tunnel | Tailscale |
|---|---|---|
| Install | nothing | Tailscale on the server and your devices |
| Open from | a computer with the SSH key | any of your devices, phones included |
| Address | http://127.0.0.1:18069, while the tunnel is open | https://<machine-name>.<tailnet>.ts.net, always |
| Access check | the SSH key | your tailnet + allowed login (+ PIN) |
| Several people | each needs the SSH key | add their login with `--allow-user` |

Both can be used at the same time: the tunnel reaches port 8069, Tailscale port 8070.
