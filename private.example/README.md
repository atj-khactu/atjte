# private.example/

A template of the `private/` folder: the git-ignored place for everything that
belongs to you and not to the code. Nothing in `private/` is ever committed or pushed.

To start, copy it and fill in the `.example` files:

```
cp -r private.example private
```

```
private/
    workspace/          the atjte workspace (docs/workspaces.md)
        atjte_workspace.json                the marker that makes it a workspace
        env/.env.example                    → .env: loopback tokens, PIN, API keys
        gateways/ccxt/OKX/                  one gateway instance
            gateway.json                    its settings (port, accounts, ...)
            gateway.env.example             → gateway.env: the exchange's API keys
        strategies/btc_usdt_okx_example/    one Single-Exchange project
            project_settings.py             the venue, market and gateway
            panel.json                      its name in the panel
            strategies/                     its strategies, one folder each
        strategy_types/                     imported strategy types
        data/  archive/                     written by the panel
    research/           scratch work; _shared/atj.css is the panel's look
    deployments/        one folder per server (docs/deploy.md, docs/deploy-gcp.md)
        example/
            ssh_config.example              → ssh_config: the server's address and key
            systemd/                        the panel, resume and snapshot units
```

## Notes

- **Prefer the tools to hand-made files.** The panel creates gateways (or
  `atjte-gateway --new`) and projects (Import strategy), and writes a
  `gateway.env.example` and README for each gateway. The files here show the
  shape of what they produce.
- **Secrets go only in the copies**: `.env`, `gateway.env`, `ssh_config`,
  `id_ed25519`. The `.gitignore` refuses those names everywhere, so a key typed
  into this template by mistake is not committed either.
- **Tokens pair up.** Each `<kind>_gateway_token` in `env/.env` must equal the
  one in that gateway's `gateway.env`.
- **Point the panel at the workspace**: run atjte from inside
  `private/workspace/`, set `ATJTE_HOME`, or pick it with `atjte panel --workspace`.
- **Deployments**: copy `deployments/example/` to `deployments/<name>/`, create
  its key, fill in `ssh_config`, and set `--allow-user` in
  `systemd/atjte-panel.service` to your Tailscale login.
