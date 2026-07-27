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

Background monitoring:
  State monitor (every CHECK_INTERVAL s):
    - Crashes: container was running → now stopped with non-zero exit code → 🔴 alert.
    - External starts: container wasn't running → now running → 🟢 alert.
  Auto-shutdown monitor (every AUTO_SHUTDOWN_CHECK_INTERVAL s):
    - Polls player count via SLP. After AUTO_SHUTDOWN_IDLE_MINUTES of 0 players,
      the container is gracefully stopped and a 😴 notification is sent.
"""

import asyncio
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional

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


def log_matches(name: str, pattern: str, tail: int = 50) -> bool:
    c = get_container(name)
    if c is None:
        return False
    try:
        logs = c.logs(tail=tail).decode("utf-8", errors="replace")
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
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# Per-container tracking state
_startup_flags: Dict[str, bool] = {}  # True while a user-requested start is in progress
_last_running: Dict[str, bool] = {}   # crash-detection reference
_zero_player_since: Dict[str, Optional[datetime]] = {}  # when each server first hit 0 players


# ── Helpers ────────────────────────────────────────────────────────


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
        running = container_running(s.name)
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
async def cmd_start(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Start a server and wait for it to become ready."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    if container_running(srv.name):
        await ctx.send(f"✅ **{srv.name}** is already running. {_uptime_str(srv.name)}")
        return

    c = get_container(srv.name)
    if c is None:
        await ctx.send(f"❌ Container `{srv.name}` not found on this host.")
        return

    await ctx.send(f"🚀 Starting **{srv.name}**…")

    try:
        c.start()
    except docker.errors.APIError as exc:
        await ctx.send(f"❌ Failed to start `{srv.name}`: `{exc}`")
        log.error(f"docker start {srv.name}: {exc}")
        return

    _startup_flags[srv.name] = True
    await ctx.send(f"⏳ Waiting for **{srv.name}** to finish loading…")

    # Phase 1: wait for port
    deadline = asyncio.get_event_loop().time() + STARTUP_TIMEOUT
    port_ready = False
    while asyncio.get_event_loop().time() < deadline:
        if port_open(srv.host, srv.port):
            port_ready = True
            break
        await asyncio.sleep(5)

    if not port_ready:
        _startup_flags[srv.name] = False
        await ctx.send(f"⚠️ **{srv.name}** started but port `{srv.port}` not open after {STARTUP_TIMEOUT}s.")
        return

    # Phase 2: wait for startup_pattern in logs (if configured)
    if srv.startup_pattern:
        for _ in range(int(STARTUP_TIMEOUT / 5)):
            if log_matches(srv.name, srv.startup_pattern):
                break
            await asyncio.sleep(5)
        else:
            _startup_flags[srv.name] = False
            await ctx.send(f"🟡 **{srv.name}** port is open but startup pattern not yet seen in logs.")
            return

    _startup_flags[srv.name] = False
    _last_running[srv.name] = True  # prevent monitor from re-firing
    uptime = _uptime_str(srv.name)
    await ctx.send(f"🟢 **{srv.name}** is ready! {uptime}")


@bot.command(name="stop")
async def cmd_stop(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Gracefully stop a server."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    if not container_running(srv.name):
        await ctx.send(f"⏹️ **{srv.name}** is already stopped.")
        return

    c = get_container(srv.name)
    if c is None:
        await ctx.send(f"❌ Container `{srv.name}` not found.")
        return

    await ctx.send(f"⏹️ Stopping **{srv.name}**…")

    try:
        c.stop(timeout=STOP_TIMEOUT)
    except docker.errors.APIError as exc:
        await ctx.send(f"❌ Failed to stop `{srv.name}`: `{exc}`")
        return

    _last_running[srv.name] = False  # prevent monitor from re-firing
    await ctx.send(f"✅ **{srv.name}** stopped.")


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
    for srv in targets:
        c = get_container(srv.name)
        status_str = c.status if c else "not found"
        icon = "🟢" if (c and c.status == "running") else "🔴"
        line = f"{icon} **{srv.name}** — `{status_str}`"

        if c and c.status == "running":
            port_ok = port_open(srv.host, srv.port)
            line += f" | port {srv.port} {'🟢' if port_ok else '🔴'} | {_uptime_str(srv.name)}"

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
            code = container_exit_code(srv.name)
            line += f" | exit code `{code}`"

        lines.append(line)

    embed = discord.Embed(
        title="🖥️ Server Status",
        description="\n".join(lines),
        color=0x2ECC71 if all(c and c.status == "running" for c in (get_container(s.name) for s in targets) if c) else 0xE74C3C,
        timestamp=datetime.now(timezone.utc),
    )
    await ctx.send(embed=embed)


@bot.command(name="restart")
async def cmd_restart(ctx: commands.Context, *, arg: Optional[str] = None) -> None:
    """Stop then start a server."""
    srv = _resolve_server(ctx, arg)
    if srv is None:
        return

    await ctx.send(f"🔄 Restarting **{srv.name}**…")

    c = get_container(srv.name)
    if c is not None and c.status == "running":
        try:
            c.stop(timeout=STOP_TIMEOUT)
        except docker.errors.APIError as exc:
            await ctx.send(f"❌ Failed to stop `{srv.name}`: `{exc}`")
            return
        await asyncio.sleep(3)

    await cmd_start(ctx, arg=srv.name)


# ── Background monitor ─────────────────────────────────────────────


@tasks.loop(seconds=CHECK_INTERVAL)
async def state_monitor() -> None:
    """Watch all managed containers for unexpected state changes."""
    try:
        for srv in SERVERS.values():
            running = container_running(srv.name)
            was_running = _last_running.get(srv.name, False)
            in_startup = _startup_flags.get(srv.name, False)

            # Crash detection
            if was_running and not running and not in_startup:
                code = container_exit_code(srv.name)
                if _is_crash(srv, code):
                    await notify(
                        f"🔴 **{srv.name}** crashed!\n"
                        f"Container exited with code `{code}`.\n"
                        f"Use `!start {srv.name}` to bring it back up.",
                        color=0xFF0000,
                    )

            # External startup
            if not was_running and running and not in_startup:
                await notify(
                    f"🟢 **{srv.name}** detected as running. {_uptime_str(srv.name)}",
                    color=0x00FF00,
                )

            _last_running[srv.name] = running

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
            if not srv.auto_shutdown:
                continue

            running = container_running(srv.name)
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
                        c = get_container(srv.name)
                        if c:
                            c.stop(timeout=STOP_TIMEOUT)
                            _last_running[srv.name] = False
                            _zero_player_since[srv.name] = None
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

    for srv in SERVERS.values():
        running = container_running(srv.name)
        _last_running[srv.name] = running
        _startup_flags[srv.name] = False
        _zero_player_since[srv.name] = None
        log.info(f"  {srv.name}: {'running' if running else 'stopped'}"
                 f"{' (auto-shutdown enabled)' if srv.auto_shutdown else ''}")

    if not state_monitor.is_running():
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
