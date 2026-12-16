# Gateway host: feeds and gateways for other machines

A **gateway host** runs gateways for bots on *other* machines, over Tailscale. Today that is
the data feeds (Databento, the ATJ Feed); MT5 is supported the same way.

```
atjte gateway-host --dir <folder> [--port 8790]
```

The folder is a workspace (only `gateways/` and `env/.env` are used). It can be an existing
panel workspace: the page and the Strategy Panel then manage the same gateways, which is how
the Tokyo VM runs it.

## What listens where

| | Address | Who |
|---|---|---|
| A gateway with **Listen on: 127.0.0.1** (the default) | loopback | this machine's bots |
| A gateway with **Listen on: tailscale** | this machine's Tailscale address **and** loopback, same port | bots on any machine of the tailnet, and this machine's own |
| The host page and API | loopback and the Tailscale address, port 8790 | the tailnet |

A public or wildcard address is refused everywhere (`listen_host` is 127.0.0.1, `tailscale`, or a
100.x address). Never `tailscale funnel`.

## Keys

`env/.env` of the folder holds two keys, made at the first start:

- `gateway_host_admin_key`: signs in to the page (set up, start, stop, Connect). Print it with
  `atjte gateway-host --dir <folder> --show-key`.
- `gateway_host_status_key`: read-only `GET /api/status`, which Strategy Panels poll. It shows only
  the gateways that serve the tailnet, and never a secret.

## Using a remote gateway from a Strategy Panel

1. On the host page, pick the gateway and press **Connect**. The connection string
   (`atjgw://100.x.x.x:5670/databento/db_cme?token=…&status=8790&key=…`) carries its token.
2. On the Strategy Panel's Gateways tab, press **Add remote** and paste it. Or run
   `atjte remote-gateway add` (it prompts for the string without echoing it).
3. The gateway is listed with its host (`databento ↗ 100.x.x.x`), its status, accounts and log
   mirrored every 3 s. Start, stop and setup stay on the host page.
4. Point a strategy at it with its address:
   - a venue gateway (MT5): assign it like a local one; `gateway_host` is written for you;
   - the CME maker: `REF_GATEWAY_HOST` (Databento) and `FEED_GATEWAY_HOST` (ATJ Feed) =
     the host's Tailscale address, with the same ports.

   The token is found by address in the workspace's registry (`remote_<name>_token` in
   `env/.env`); no settings file holds it.

## Latency

Tailscale adds well under a millisecond on a direct link (`tailscale ping` says `via <ip>:41641`).
Over a relay (`via DERP(...)`) it is slower and uneven. Distance is the real cost: Tokyo to London
is about 217 ms round trip. Keep a venue's order gateway next to the bot that trades it; share
feeds and slow hedges across the tailnet.

## The Tokyo VM

- `atjte-gateway-host.service` runs `atjte gateway-host --dir /opt/atjte/workspace --port 8790`
  as root, beside `atjte-panel`.
- Page: http://100.78.23.58:8790/ (tailnet only).
- `db_cme` (5670) and `ATJ Feed Gateway` (5680) listen on tailscale and loopback.
