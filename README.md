# Server Manager Bot

Discord bot for managing Docker containers — start, stop, restart, status, and crash notifications. Fully env-configurable. No hardcoded server names.

## Commands

| Command | Description |
|---|---|
| `!start [name]` | Start a container and wait until it's ready (port + optional log pattern) |
| `!stop [name]` | Gracefully stop a container |
| `!restart [name]` | Stop then start |
| `!status [name]` | Show state, port status, uptime (or all servers if no name) |
| `!servers` | List all containers with player counts & auto-shutdown status |

If only **one** server is in `SERVERS`, the `[name]` argument is optional.

`!start`, `!stop` and `!restart` are restricted. See [Security](#security).

## Background monitoring

- **Crash detection** — if a container was running and exits with a non-zero code, the bot posts a 🔴 alert.
- **External startup** — if a container starts outside the bot, it posts a 🟢 notification.

Polls every `CHECK_INTERVAL` seconds (default: 10s).

- **Auto-shutdown**: When enabled in `.env`, servers with 0 players for `AUTO_SHUTDOWN_IDLE_MINUTES` are automatically stopped. Player counts and idle timers are shown inline in `!servers`. No extra commands — pure config.

## Security

- **Who can control servers:** `!start`, `!stop` and `!restart` need a role listed in `ALLOWED_ROLE_IDS` or a user listed in `ALLOWED_USER_IDS`. If both are empty, only members with the **Manage Server** permission can use them. Once either is set, that list alone decides. Set `ALLOW_EVERYONE=true` to let every member of your Discord server control the servers instead; it overrides both lists.
- **Where commands work:** only in the Discord server that owns `NOTIFY_CHANNEL_ID`. DMs and other servers are ignored. Any member there can use `!status` and `!servers`, which show the configured host and port.
- **Docker socket:** the bot mounts `/var/run/docker.sock`, which is equivalent to **root access on the host**. Run only an image you trust, and keep `DISCORD_TOKEN` secret.
- Turn off **Public Bot** in the Discord Developer Portal so others can't invite your bot.

## Setup

### 1. Create `.env`

```bash
cp .env.example .env
```

Fill in your values:

```env
DISCORD_TOKEN=your_bot_token_here
NOTIFY_CHANNEL_ID=1234567890123456789
ALLOWED_ROLE_IDS=
ALLOWED_USER_IDS=
ALLOW_EVERYONE=false

SERVERS=cobbleverse,minecraft
DEFAULT_HOST=host.docker.internal

SERVER_COBBLEVERSE_PORT=25566
SERVER_COBBLEVERSE_STARTUP_PATTERN=Done \([0-9.]+s\)!

SERVER_MINECRAFT_PORT=25565
SERVER_MINECRAFT_STARTUP_PATTERN=Done \([0-9.]+s\)!

CHECK_INTERVAL=10
STARTUP_TIMEOUT=120
STOP_TIMEOUT=30
```

### 2. Get a Discord bot token

1. Go to https://discord.com/developers/applications
2. Create a New Application → name it
3. Go to **Bot** → **Add Bot**
4. Copy the token → paste into `DISCORD_TOKEN`
5. Enable **Message Content Intent**
6. Under **OAuth2 → URL Generator**, select `bot` with `View Channels`, `Send Messages` and `Embed Links`, use the generated URL to invite the bot

### 3. Get the channel ID

Enable Developer Mode in Discord (Settings → App Settings → Advanced), then right-click the target channel → **Copy Channel ID**.

To get a role or user ID for the allowlist, right-click the role or user → **Copy ID**.

### 4. Run

Use the pre-built image (amd64 and arm64):

```bash
docker compose -f docker-compose.consumer.yml up -d
```

Or build it yourself:

```bash
docker compose up -d --build
```

### Export for another machine

```bash
docker save server-manager-bot -o server-manager-bot.tar
docker load -i server-manager-bot.tar   # on target
```

## Architecture

```
┌─────────────────────────────────────┐
│            Docker Host              │
│                                     │
│  ┌──────────────────────┐           │
│  │  server-manager-bot  │           │
│  │  (python + discord)  │──docker───│── sock ──┐
│  └──────────────────────┘  SDK      │          │
│                                     │          │
│  ┌──────────┐  ┌──────────┐        │    starts/stops
│  │cobbleverse│  │minecraft │        │◄────────┘
│  │ :25566   │  │ :25565   │        │
│  └──────────┘  └──────────┘        │
└─────────────────────────────────────┘
```

## Docker networking pitfall

**`127.0.0.1` is NOT the host from inside a container.** The bot runs in its own container, so `127.0.0.1` resolves to the *container's* loopback — not the Docker host's. If you set `DEFAULT_HOST=127.0.0.1`, port checks and SLP queries will silently fail.

Use **`host.docker.internal`** instead. This is built into Docker Desktop (Mac/Windows). On Linux, add the host-gateway mapping in `docker-compose.yml`:

```yaml
services:
  server-bot:
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

Your `.env` should use:

```env
DEFAULT_HOST=host.docker.internal
```

## Env reference

| Variable | Default | Description |
|---|---|---|
| `DISCORD_TOKEN` | *required* | Bot token from Discord Developer Portal |
| `NOTIFY_CHANNEL_ID` | *required* | Discord channel ID for notifications |
| `ALLOWED_ROLE_IDS` | *empty* | Comma-separated role IDs that may start/stop/restart |
| `ALLOWED_USER_IDS` | *empty* | Comma-separated user IDs that may start/stop/restart |
| `ALLOW_EVERYONE` | `false` | `true` lets every member of the Discord server start/stop/restart |
| `SERVERS` | *required* | Comma-separated container names (e.g. `cobbleverse,minecraft`) |
| `DEFAULT_HOST` | `host.docker.internal` | Fallback host for port checks |
| `DEFAULT_PORT` | `25565` | Fallback port for port checks |
| `SERVER_<NAME>_HOST` | `DEFAULT_HOST` | Per-server host override |
| `SERVER_<NAME>_PORT` | `DEFAULT_PORT` | Per-server port override |
| `SERVER_<NAME>_STARTUP_PATTERN` | *none* | Regex to confirm server is "ready" in logs |
| `SERVER_<NAME>_CRASH_EXIT_CODES` | *none* | Comma-separated exit codes to treat as crashes (e.g. `1,134,139`). Empty = never crash-alert. Unset = all non-zero. |
| `AUTO_SHUTDOWN_ENABLED` | `false` | Master toggle for auto-shutdown feature |
| `AUTO_SHUTDOWN_IDLE_MINUTES` | `30` | Minutes of 0 players before auto-shutdown |
| `AUTO_SHUTDOWN_CHECK_INTERVAL` | `60` | Seconds between player count polls |
| `SERVER_<NAME>_AUTO_SHUTDOWN` | `AUTO_SHUTDOWN_ENABLED` | Per-server auto-shutdown toggle |
| `SERVER_<NAME>_QUERY_HOST` | `SERVER_<NAME>_HOST` | Host for SLP player-count queries |
| `SERVER_<NAME>_QUERY_PORT` | `SERVER_<NAME>_PORT` | Port for SLP player-count queries |
| `CHECK_INTERVAL` | `10` | Seconds between state polls |
| `STARTUP_TIMEOUT` | `120` | Max seconds to wait for startup |
| `STOP_TIMEOUT` | `30` | Seconds before forceful stop |

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest
```

## Releasing

Push a version tag from `main`:

```bash
git tag v1.0.0
git push origin v1.0.0
```

The release workflow runs the tests, publishes `ghcr.io/soon156/discord-bot-ip` (`1.0.0`, `1.0`, `1`, `latest`), then creates a GitHub Release with a changelog. Tags with a suffix, such as `v1.1.0-rc.1`, become pre-releases and don't move `latest`.

After the first release, check that the package's visibility is **Public** in its GitHub package settings.

## License

[MIT](LICENSE): free to use, modify and share.
