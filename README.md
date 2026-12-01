# synology-mcp

One MCP server for every bot that needs files on the Synology NAS (Artemis).
Each bot is confined to its own folder, enforced twice:

1. **synology-mcp**: the bot's key picks its folder; every path is relative to it and `..` is rejected.
2. **DSM**: calls run as the bot's own DSM user, so DSM's share/folder permissions apply too.

```
cloud bot --(ContextForge token + X-Bot-Key)--> ContextForge (192.168.10.70:4444)
          --(X-Bot-Key passed through)--> synology-mcp (CT 122, :8765/mcp)
          --(bot's own DSM login)--> Artemis File Station
```

## Tools

| Tool | What it does |
|---|---|
| `list_dir` | List a folder (paged) |
| `stat` | Type, size, modified time |
| `read_file` | Read any file: text as text, binary as base64 |
| `write_file` | Create/replace any file (`encoding: text` or `base64`); creates parent folders |
| `make_dir` | Create a folder |
| `move` | Move and/or rename inside the bot's folder |
| `delete` | Delete a file or folder (recursive) |

Size limit per file: `nas.max_file_mb` in `bots.yaml` (default 25 MB).
DSM sessions are cached per bot and renewed automatically when they expire.

## Deploy (CT 122, `/opt/synology-mcp`)

```bash
git clone <repo-url> /opt/synology-mcp && cd /opt/synology-mcp
cp bots.example.yaml bots.yaml
cp .env.example .env && chmod 600 .env
chmod 644 bots.yaml   # the container runs as 'nobody' and must read it; it holds only key hashes
docker compose build
docker compose run --rm synology-mcp synology-mcp-keygen     # prints the bot key + its hash
# edit bots.yaml (paste the hash) and .env (the DSM password)
docker compose up -d && docker compose logs -f
```

Access to `:8765` is limited by the Proxmox CT firewall to ContextForge (192.168.10.70) only.

## Add a bot

1. **DSM**: create user `bot-<name>`, File Station only, with Read on the `bots` share and
   Read/Write on `/bots/<name>` (see "DSM setup" below).
2. `docker compose run --rm synology-mcp synology-mcp-keygen`; keep the key for the bot.
3. Add a block to `bots.yaml` and its password to `.env`.
4. `docker compose up -d --force-recreate`
5. **ContextForge**: create an API token for the bot, scoped to the `nas-files` virtual server.
6. Give the bot: the MCP URL, its ContextForge token, its Cloudflare service token, and its `X-Bot-Key`.

## Remove a bot

Delete its block from `bots.yaml` and its line from `.env`, `docker compose up -d --force-recreate`,
then revoke its ContextForge token and Cloudflare service token. Disable the DSM user if no longer needed.

## ContextForge

- MCP server: `http://192.168.10.73:8765/mcp` (Streamable HTTP).
- The `X-Bot-Key` header must be allowed as a **passthrough header**
  (passthrough must be enabled on the gateway, and `X-Bot-Key` added to the allowlist).
- Calls without a valid key are refused, so even a leaked ContextForge token can't reach files.

## DSM setup for a bot user

- Applications: **File Station: Allow**; everything else Deny. Check the Preview column: a group Deny overrides.
- 2-step verification off for the account (API logins can't answer it).
- Shared folder `bots`: **Read only**. `homes`: **No access**.
- `/bots/<name>` (File Station → Properties → Permission): Read & Write, applied to this folder, child folders, files.
- Optional: `bots` share → "Hide sub-folders and files from users without permissions".

## Update

```bash
cd /opt/synology-mcp && git pull && docker compose up -d --build
```

## Troubleshooting

Errors include DSM's code. Common ones: 400 wrong password, 402 File Station not allowed,
403 2-step verification on, 105/407 no permission on that path, 408 not found, 414 already exists.
If DSM Auto Block blocked the CT's IP after failed logins, remove it under
Control Panel → Security → Protection → Allow/Block List.
