#!/usr/bin/env python3
"""
Discord bot for Docker container lifecycle management.

Fully env-configurable — no hardcoded server names, ports, or patterns.
Manages any set of containers listed in the SERVERS env var.

Commands (prefix: !):
  !start [name]     – Start a container and notify when its health check passes.
  !stop [name]      – Gracefully stop a container.
  !status [name]    – Show status (all servers, or one specific).
  !restart [name]   – Stop then start a container.
  !servers          – List all managed containers with player counts.

If only ONE server is configured in SERVERS, the [name] argument is optional.

Access control:
  Commands only work in the Discord server that owns NOTIFY_CHANNEL_ID (never in DMs).
  !start / !stop / !restart also need a role in ALLOWED_ROLE_IDS or a user in
  ALLOWED_USER_IDS. If both are empty, the "Manage Server" permission is required.
  ALLOW_EVERYONE=true lifts this for every member of that Discord server.

Background monitoring:
  State monitor (every CHECK_INTERVAL s):
    - Crashes: container was running → now stopped with non-zero exit code → 🔴 alert.
    - External starts: container wasn't running → now running → 🟢 alert.
  Auto-shutdown monitor (every AUTO_SHUTDOWN_CHECK_INTERVAL s):
    - Polls player count via SLP. After AUTO_SHUTDOWN_IDLE_MINUTES of 0 players,
      the container is gracefully stopped and a 😴 notification is sent.
"""

import asyncio
import contextlib
import logging
import os
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncIterator, Dict, Optional

import discord
import docker
from discord.ext import commands, tasks
from dotenv import load_dotenv
from mcstatus import JavaServer

# ── Config ─────────────────────────────────────────────────────────
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN not set in environment or .env file")

NOTIFY_CHANNEL_ID_STR = os.getenv("NOTIFY_CHANNEL_ID")
if not NOTIFY_CHANNEL_ID_STR:
    raise RuntimeError("NOTIFY_CHANNEL_ID not set")
NOTIFY_CHANNEL_ID = int(NOTIFY_CHANNEL_ID_STR)



def _parse_ids(var: str) -> frozenset[int]:
    """Parse a comma-separated env var of Discord IDs."""
    return frozenset(int(x.strip()) for x in os.getenv(var, "").split(",") if x.strip())


# Who may start/stop/restart. Both empty = members with "Manage Server".
ALLOWED_ROLE_IDS = _parse_ids("ALLOWED_ROLE_IDS")
ALLOWED_USER_IDS = _parse_ids("ALLOWED_USER_IDS")
# Opt-in: any member of the home Discord server may control servers. Overrides the lists.
ALLOW_EVERYONE = os.getenv("ALLOW_EVERYONE", "false").strip().lower() == "true"

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "10"))
STARTUP_TIMEOUT = int(os.getenv("STARTUP_TIMEOUT", "120"))
STOP_TIMEOUT = int(os.getenv("STOP_TIMEOUT", "30"))

# ── Auto-shutdown config ─────────────────────────────────────────────
AUTO_SHUTDOWN_ENABLED = os.getenv("AUTO_SHUTDOWN_ENABLED", "false").lower() == "true"
AUTO_SHUTDOWN_IDLE_MINUTES = int(os.getenv("AUTO_SHUTDOWN_IDLE_MINUTES", "30"))
AUTO_SHUTDOWN_CHECK_INTERVAL = int(os.getenv("AUTO_SHUTDOWN_CHECK_INTERVAL", "60"))

# ── Logging ────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ── Server definition (pure env) ───────────────────────────────────


@dataclass
class Server:
    """A managed container, fully defined by env vars."""

    name: str
    host: str = "127.0.0.1"
    port: int = 25565
    startup_pattern: Optional[str] = None  # regex to confirm "ready" in logs
    crash_exit_codes: Optional[set[int]] = None  # None = all non-zero; empty = never
    auto_shutdown: bool = False  # per-server auto-shutdown toggle
    query_host: str = "127.0.0.1"  # host for SLP player-count queries
    query_port: int = 25565  # port for SLP player-count queries


def _env_key(container_name: str, suffix: str) -> str:
    """Build the env var name for a per-container override.

    Example: container "minecraft-server" + suffix "HOST" → SERVER_MINECRAFT_SERVER_HOST
    """
    safe = container_name.upper().replace("-", "_")
    return f"SERVER_{safe}_{suffix}"


def load_servers() -> Dict[str, Server]:
    """Parse SERVERS env var and per-server overrides into Server objects."""
    raw = os.getenv("SERVERS", "")
    if not raw.strip():
        raise RuntimeError("SERVERS env var is empty — list at least one container name")

    defaults_host = os.getenv("DEFAULT_HOST", "host.docker.internal")
    defaults_port = int(os.getenv("DEFAULT_PORT", "25565"))

    servers: Dict[str, Server] = {}
    for name in raw.split(","):
        name = name.strip()
        if not name:
            continue

        host = os.getenv(_env_key(name, "HOST"), defaults_host)
        port = int(os.getenv(_env_key(name, "PORT"), str(defaults_port)))
        pattern = os.getenv(_env_key(name, "STARTUP_PATTERN")) or None
        crash_codes_raw = os.getenv(_env_key(name, "CRASH_EXIT_CODES"))

        if crash_codes_raw is None:
            crash_codes = None  # all non-zero
        elif crash_codes_raw.strip() == "":
            crash_codes = set()  # never alert
        else:
            crash_codes = {int(x.strip()) for x in crash_codes_raw.split(",") if x.strip()}

        # Auto-shutdown: per-server override, falls back to global toggle
        auto_shutdown_raw = os.getenv(_env_key(name, "AUTO_SHUTDOWN"))
        if auto_shutdown_raw is not None:
            auto_shutdown = auto_shutdown_raw.lower() == "true"
        else:
            auto_shutdown = AUTO_SHUTDOWN_ENABLED

        # Query host/port for SLP player-count queries (default: same as HOST/PORT)
        query_host = os.getenv(_env_key(name, "QUERY_HOST"), host)
        query_port = int(os.getenv(_env_key(name, "QUERY_PORT"), str(port)))

        servers[name] = Server(
            name=name,
            host=host,
            port=port,
            startup_pattern=pattern,
            crash_exit_codes=crash_codes,
            auto_shutdown=auto_shutdown,
            query_host=query_host,
            query_port=query_port,
        )
        log.info(f"Registered server: {name} → {host}:{port}" + (f" pattern={pattern}" if pattern else ""))

    return servers


SERVERS = load_servers()
log.info(f"Managing {len(SERVERS)} server(s): {list(SERVERS.keys())}")


# ── Docker client ──────────────────────────────────────────────────
# These helpers block. Call them from async code via asyncio.to_thread().

docker_client = docker.from_env()


def get_container(name: str) -> Optional[docker.models.containers.Container]:
    try:
        return docker_client.containers.get(name)
    except docker.errors.NotFound:
        return None


def container_running(name: str) -> bool:
    c = get_container(name)
    return c is not None and c.status == "running"


def container_exit_code(name: str) -> Optional[int]:
    c = get_container(name)
    if c is None:
        return None
    return c.attrs.get("State", {}).get("ExitCode")


def container_started_at(name: str) -> Optional[datetime]:
    c = get_container(name)
    if c is None:
        return None
    raw = c.attrs.get("State", {}).get("StartedAt", "")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.rstrip("Z")).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def port_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, TimeoutError):
        return False


def log_matches(name: str, pattern: str) -> bool:
    """Search the logs of the current run only; Docker keeps those of earlier runs too."""
    c = get_container(name)
    if c is None:
        return False
    started = container_started_at(name)
    if started is None:
        return False
    try:
        logs = c.logs(since=started.timestamp()).decode("utf-8", errors="replace")
        return bool(re.search(pattern, logs))
    except Exception as exc:
        log.warning(f"Failed to read logs for {name}: {exc}")
        return False


async def fetch_player_count(host: str, port: int, timeout: float = 5.0) -> Optional[int]:
    """Query a Minecraft server via SLP for online player count.
    
    Returns None if the server is unreachable or times out.
    """
    try:
        server = await JavaServer.async_lookup(f"{host}:{port}", timeout=timeout)
        status = await server.async_status()
        return status.players.online
    except Exception:
        return None


# ── Bot setup ──────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.guilds = True
intents.messages = True
intents.message_content = True
bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None,
    allowed_mentions=discord.AllowedMentions.none(),  # echoed input must never ping
)

# Per-container tracking state
_busy: set[str] = set()  # servers the bot itself is starting or stopping right now
_last_running: Dict[str, bool] = {}   # crash-detection reference
_zero_player_since: Dict[str, Optional[datetime]] = {}  # when each server first hit 0 players


# ── Access control ─────────────────────────────────────────────────


class NotAuthorized(commands.CheckFailure):
    """The member may not control servers."""


@bot.check
async def _home_guild_only(ctx: commands.Context) -> bool:
    """Ignore DMs and any Discord server other than the notify channel's."""
    channel = bot.get_channel(NOTIFY_CHANNEL_ID)
    home = getattr(channel, "guild", None)
    return home is not None and ctx.guild is not None and ctx.guild.id == home.id


def _may_control(member: discord.Member) -> bool:
    if ALLOW_EVERYONE:
        return True
    if not ALLOWED_ROLE_IDS and not ALLOWED_USER_IDS:
        return member.guild_permissions.manage_guild
    return member.id in ALLOWED_USER_IDS or any(r.id in ALLOWED_ROLE_IDS for r in member.roles)


async def _control_check(ctx: commands.Context) -> bool:
    # Outside a guild the author is a plain User with no roles or permissions.
    if not isinstance(ctx.author, discord.Member) or not _may_control(ctx.author):
        raise NotAuthorized()
    return True


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, NotAuthorized):
        await ctx.send("⛔ You don't have permission to control servers.")
    elif isinstance(error, (commands.CommandNotFound, commands.CheckFailure)):
        return  # not ours, or not our Discord server
    else:
        log.error(f"Command {ctx.command} failed: {error}", exc_info=error)
        await ctx.send("❌ Something went wrong. Check the bot logs.")


# ── Helpers ────────────────────────────────────────────────────────


@contextlib.asynccontextmanager
async def _operation(name: str) -> AsyncIterator[None]:
    """Mark a server busy so the monitors ignore state changes the bot itself causes."""
    _busy.add(name)
    try:
        yield
    finally:
        _zero_player_since[name] = None  # a fresh start gets a fresh idle timer
        try:
            _last_running[name] = await asyncio.to_thread(container_running, name)
        finally:
            _busy.discard(name)


async def _reject_if_busy(ctx: commands.Context, srv: Server) -> bool:
    if srv.name in _busy:
        await ctx.send(f"⏳ **{srv.name}** is already starting or stopping.")
        return True
    return False


def _resolve_server(ctx: commands.Context, arg: Optional[str] = None) -> Optional[Server]:
    """Resolve a server name from a command argument, or default if only one exists."""
    if arg:
        s = SERVERS.get(arg)
        if s is None:
            asyncio.create_task(ctx.send(f"❌ Unknown server `{arg}`. Known: {', '.join(SERVERS)}"))
        return s
    if len(SERVERS) == 1:
        return next(iter(SERVERS.values()))
    names = ", ".join(f"`{n}`" for n in SERVERS)
    asyncio.create_task(ctx.send(f"❌ Specify a server name. Options: {names}"))
    return None


def _is_crash(srv: Server, exit_code: Optional[int]) -> bool:
    """Return True if the exit code should trigger a crash notification.

    None = unknown → not a crash (couldn't determine).
    crash_exit_codes = None → all non-zero codes are crashes (default).
    crash_exit_codes = set() → never treat as crash.
    crash_exit_codes = {1,2} → only these specific codes.
    """
    if exit_code is None or exit_code == 0:
        return False
    if srv.crash_exit_codes is None:
        return True  # all non-zero
    return exit_code in srv.crash_exit_codes


def _uptime_str(name: str) -> str:
    started = container_started_at(name)
    if started is None:
        return "Uptime: unknown"
    delta = datetime.now(timezone.utc) - started
    total_s = int(delta.total_seconds())
    if total_s < 60:
        return f"Uptime: {total_s}s"
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return f"Uptime: {' '.join(parts)}"


async def notify(message: str, *, color: int = 0x00FF00) -> None:
    channel = bot.get_channel(NOTIFY_CHANNEL_ID)  # type: ignore[assignment]
    if channel is None:
        log.error(f"Channel {NOTIFY_CHANNEL_ID} not found")
        return
    embed = discord.Embed(
        description=message,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    await channel.send(embed=embed)  # type: ignore[union-attr]
    log.info(f"Notified: {message}")


# ── Commands ───────────────────────────────────────────────────────


@bot.command(name="servers")
async def cmd_servers(ctx: commands.Context) -> None:
    """List all managed containers with player counts and auto-shutdown status."""
    lines = []
    for s in SERVERS.values():
        running = await asyncio.to_thread(container_running, s.name)
        icon = "🟢" if running else "🔴"

        # Player count via SLP
        player_part = ""
        auto_part = ""
        if running:
            count = await fetch_player_count(s.query_host, s.query_port)
            if count is not None:
                player_part = f" — `{count}` online"
            else:
                player_part = " — SLP unreachable"
            if s.auto_shutdown:
                since = _zero_player_since.get(s.name)
                if since is not None:
                    elapsed = (datetime.now(timezone.utc) - since).total_seconds()
                    remaining = AUTO_SHUTDOWN_IDLE_MINUTES * 60 - elapsed
                    if remaining > 0:
                        auto_part = f" (idle: {int(remaining / 60)}m)"
                    else:
                        auto_part = " (shutting down...)"

        lines.append(f"{icon} **{s.name}** — `{s.host}:{s.port}`{player_part}{auto_part}")

    # Summary line if auto-shutdown is active for any server
    summary = ""
    has_auto = any(s.auto_shutdown for s in SERVERS.values())
    if has_auto:
        summary = f"\n😴 Auto-shutdown active — idle timeout: `{AUTO_SHUTDOWN_IDLE_MINUTES}m`"

    embed = discord.Embed(
        title="📋 Managed Servers",
        description="\n".join(lines) + summary,
        color=0x3498DB,
        timestamp=datetime.now(timezone.utc),
    )
    await ctx.send(embed=embed)


@bot.command(name="start")
@commands.check(_control_check)
async def cmd_start(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Start a server and wait for it to become ready."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    if await _reject_if_busy(ctx, srv):
        return

    async with _operation(srv.name):
        await _start_server(ctx, srv)


async def _start_server(ctx: commands.Context, srv: Server) -> None:
    """Start the container and wait until ready. Caller must hold _operation()."""
    if await asyncio.to_thread(container_running, srv.name):
        await ctx.send(f"✅ **{srv.name}** is already running. {await asyncio.to_thread(_uptime_str, srv.name)}")
        return

    c = await asyncio.to_thread(get_container, srv.name)
    if c is None:
        await ctx.send(f"❌ Container `{srv.name}` not found on this host.")
        return

    await ctx.send(f"🚀 Starting **{srv.name}**…")

    try:
        await asyncio.to_thread(c.start)
    except docker.errors.APIError as exc:
        await ctx.send(f"❌ Failed to start `{srv.name}`: `{exc}`")
        log.error(f"docker start {srv.name}: {exc}")
        return

    await ctx.send(f"⏳ Waiting for **{srv.name}** to finish loading…")

    # Phase 1: wait for port
    deadline = asyncio.get_event_loop().time() + STARTUP_TIMEOUT
    port_ready = False
    while asyncio.get_event_loop().time() < deadline:
        if await asyncio.to_thread(port_open, srv.host, srv.port):
            port_ready = True
            break
        await asyncio.sleep(5)

    if not port_ready:
        await ctx.send(f"⚠️ **{srv.name}** started but port `{srv.port}` not open after {STARTUP_TIMEOUT}s.")
        return

    # Phase 2: wait for startup_pattern in logs (if configured)
    if srv.startup_pattern:
        for _ in range(int(STARTUP_TIMEOUT / 5)):
            if await asyncio.to_thread(log_matches, srv.name, srv.startup_pattern):
                break
            await asyncio.sleep(5)
        else:
            await ctx.send(f"🟡 **{srv.name}** port is open but startup pattern not yet seen in logs.")
            return

    uptime = await asyncio.to_thread(_uptime_str, srv.name)
    await ctx.send(f"🟢 **{srv.name}** is ready! {uptime}")


@bot.command(name="stop")
@commands.check(_control_check)
async def cmd_stop(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Gracefully stop a server."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    if await _reject_if_busy(ctx, srv):
        return

    async with _operation(srv.name):
        c = await asyncio.to_thread(get_container, srv.name)
        if c is None:
            await ctx.send(f"❌ Container `{srv.name}` not found.")
            return
        if c.status != "running":
            await ctx.send(f"⏹️ **{srv.name}** is already stopped.")
            return

        await ctx.send(f"⏹️ Stopping **{srv.name}**…")
        if await _stop_container(ctx, srv, c):
            await ctx.send(f"✅ **{srv.name}** stopped.")


async def _stop_container(
    ctx: commands.Context, srv: Server, c: docker.models.containers.Container
) -> bool:
    """Stop a container, reporting failure to the channel. Caller must hold _operation()."""
    try:
        await asyncio.to_thread(c.stop, timeout=STOP_TIMEOUT)
    except docker.errors.APIError as exc:
        await ctx.send(f"❌ Failed to stop `{srv.name}`: `{exc}`")
        log.error(f"docker stop {srv.name}: {exc}")
        return False
    return True


@bot.command(name="status")
async def cmd_status(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Show status for one or all servers, with player counts."""
    if arg:
        srv = SERVERS.get(arg)
        if srv is None:
            await ctx.send(f"❌ Unknown server `{arg}`.")
            return
        targets = [srv]
    else:
        targets = list(SERVERS.values())

    lines = []
    all_running = True
    for srv in targets:
        c = await asyncio.to_thread(get_container, srv.name)
        status_str = c.status if c else "not found"
        all_running = all_running and status_str == "running"
        icon = "🟢" if (c and c.status == "running") else "🔴"
        line = f"{icon} **{srv.name}** — `{status_str}`"

        if c and c.status == "running":
            port_ok = await asyncio.to_thread(port_open, srv.host, srv.port)
            line += f" | port {srv.port} {'🟢' if port_ok else '🔴'} | {await asyncio.to_thread(_uptime_str, srv.name)}"

            # Player count via SLP
            count = await fetch_player_count(srv.query_host, srv.query_port)
            if count is not None:
                line += f" | `{count}` online"
            else:
                line += f" | SLP unreachable"

            # Auto-shutdown idle timer
            if srv.auto_shutdown:
                since = _zero_player_since.get(srv.name)
                if since is not None:
                    elapsed = (datetime.now(timezone.utc) - since).total_seconds()
                    remaining = AUTO_SHUTDOWN_IDLE_MINUTES * 60 - elapsed
                    if remaining > 0:
                        line += f" (idle: {int(remaining / 60)}m)"

        elif c and c.status == "exited":
            code = await asyncio.to_thread(container_exit_code, srv.name)
            line += f" | exit code `{code}`"

        lines.append(line)

    embed = discord.Embed(
        title="🖥️ Server Status",
        description="\n".join(lines),
        color=0x2ECC71 if all_running else 0xE74C3C,
        timestamp=datetime.now(timezone.utc),
    )
    await ctx.send(embed=embed)


@bot.command(name="restart")
@commands.check(_control_check)
async def cmd_restart(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Stop then start a server."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    if await _reject_if_busy(ctx, srv):
        return

    async with _operation(srv.name):
        await ctx.send(f"🔄 Restarting **{srv.name}**…")
        c = await asyncio.to_thread(get_container, srv.name)
        if c is not None and c.status == "running":
            if not await _stop_container(ctx, srv, c):
                return
            await asyncio.sleep(3)
        await _start_server(ctx, srv)


# ── Background monitor ─────────────────────────────────────────────


@tasks.loop(seconds=CHECK_INTERVAL)
async def state_monitor() -> None:
    """Watch all managed containers for unexpected state changes."""
    try:
        for srv in SERVERS.values():
            if srv.name in _busy:
                continue
            running = await asyncio.to_thread(container_running, srv.name)
            if srv.name in _busy:
                continue  # an operation began while we were asking Docker
            was_running = _last_running.get(srv.name, False)

            _last_running[srv.name] = running

            # Crash detection
            if was_running and not running:
                code = await asyncio.to_thread(container_exit_code, srv.name)
                if _is_crash(srv, code):
                    await notify(
                        f"🔴 **{srv.name}** crashed!\n"
                        f"Container exited with code `{code}`.\n"
                        f"Use `!start {srv.name}` to bring it back up.",
                        color=0xFF0000,
                    )

            # External startup
            if not was_running and running:
                await notify(
                    f"🟢 **{srv.name}** detected as running. {await asyncio.to_thread(_uptime_str, srv.name)}",
                    color=0x00FF00,
                )

        log.debug(f"Monitor tick OK — { {n: 'up' if _last_running.get(n) else 'down' for n in SERVERS} }")
    except Exception as exc:
        log.error(f"Monitor tick failed: {exc}", exc_info=True)


@state_monitor.before_loop
async def _before_monitor() -> None:
    await bot.wait_until_ready()


# ── Auto-shutdown monitor ─────────────────────────────────────────


@tasks.loop(seconds=AUTO_SHUTDOWN_CHECK_INTERVAL)
async def auto_shutdown_monitor() -> None:
    """Poll player counts and shut down idle servers after AUTO_SHUTDOWN_IDLE_MINUTES."""
    try:
        for srv in SERVERS.values():
            if not srv.auto_shutdown or srv.name in _busy:
                continue

            running = await asyncio.to_thread(container_running, srv.name)
            if not running:
                _zero_player_since[srv.name] = None  # reset timer when stopped
                continue

            count = await fetch_player_count(srv.query_host, srv.query_port)
            log.debug(f"Player count {srv.name}: {count}")

            if count is None:
                continue  # unreachable — don't change timer

            if count == 0:
                since = _zero_player_since.get(srv.name)
                if since is None:
                    _zero_player_since[srv.name] = datetime.now(timezone.utc)
                    log.info(f"{srv.name}: 0 players — idle timer started ({AUTO_SHUTDOWN_IDLE_MINUTES}m)")
                else:
                    elapsed = (datetime.now(timezone.utc) - since).total_seconds()
                    if elapsed >= AUTO_SHUTDOWN_IDLE_MINUTES * 60:
                        log.info(f"{srv.name}: idle for {AUTO_SHUTDOWN_IDLE_MINUTES}m — shutting down")
                        if srv.name in _busy:
                            continue
                        async with _operation(srv.name):
                            c = await asyncio.to_thread(get_container, srv.name)
                            if c is None:
                                continue
                            await asyncio.to_thread(c.stop, timeout=STOP_TIMEOUT)
                        await notify(
                            f"😴 **{srv.name}** auto-shutdown after {AUTO_SHUTDOWN_IDLE_MINUTES} minutes with no players.",
                            color=0xFFA500,
                        )
            else:
                _zero_player_since[srv.name] = None  # players returned — reset timer

        log.debug("Auto-shutdown tick OK")
    except Exception as exc:
        log.error(f"Auto-shutdown tick failed: {exc}", exc_info=True)


@auto_shutdown_monitor.before_loop
async def _before_auto_shutdown() -> None:
    await bot.wait_until_ready()


# ── Bot events ─────────────────────────────────────────────────────


@bot.event
async def on_ready() -> None:
    log.info(f"Logged in as {bot.user} (ID: {bot.user.id})")

    if bot.get_channel(NOTIFY_CHANNEL_ID) is None:
        log.error(f"Channel {NOTIFY_CHANNEL_ID} not found: all commands will be ignored")

    if ALLOW_EVERYONE:
        log.warning("ALLOW_EVERYONE is on: any member can start, stop and restart servers")

    if state_monitor.is_running():
        return  # reconnect: keep the state we already track

    for srv in SERVERS.values():
        running = await asyncio.to_thread(container_running, srv.name)
        _last_running[srv.name] = running
        _zero_player_since[srv.name] = None
        log.info(f"  {srv.name}: {'running' if running else 'stopped'}"
                 f"{' (auto-shutdown enabled)' if srv.auto_shutdown else ''}")

    state_monitor.start()
    log.info(f"State monitor started (every {CHECK_INTERVAL}s).")

    if not auto_shutdown_monitor.is_running():
        auto_shutdown_monitor.start()
    has_auto = any(s.auto_shutdown for s in SERVERS.values())
    if has_auto:
        log.info(f"Auto-shutdown monitor started (every {AUTO_SHUTDOWN_CHECK_INTERVAL}s, idle timeout: {AUTO_SHUTDOWN_IDLE_MINUTES}m)")
    else:
        log.info("Auto-shutdown monitor running but no servers have it enabled.")


# ── Entry point ────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        bot.run(DISCORD_TOKEN)
    except KeyboardInterrupt:
        log.info("Shutting down by user request.")
