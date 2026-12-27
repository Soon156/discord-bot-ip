import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord
import docker
import pytest

os.environ.update(DISCORD_TOKEN="x", NOTIFY_CHANNEL_ID="1", SERVERS="mc")
for _var in ("ALLOWED_ROLE_IDS", "ALLOWED_USER_IDS"):
    os.environ[_var] = ""
os.environ["ALLOW_EVERYONE"] = ""  # set, so a local .env can't switch it on
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
with mock.patch.object(docker, "from_env"):
    import server_manager_bot as b


@pytest.fixture
def container(monkeypatch):
    c = mock.MagicMock(status="running")
    c.attrs = {"State": {"StartedAt": "2026-01-01T01:02:03.123456789Z", "ExitCode": 143}}
    c.stop.side_effect = lambda timeout: setattr(c, "status", "exited")
    c.start.side_effect = lambda: setattr(c, "status", "running")
    monkeypatch.setattr(b, "get_container", lambda name: c)
    monkeypatch.setattr(b, "port_open", lambda host, port: True)
    monkeypatch.setattr(b, "notify", mock.AsyncMock())
    b._busy.clear()
    b._zero_player_since.clear()
    b._last_running.clear()
    b._last_running["mc"] = True
    return c


@pytest.fixture
def ctx():
    return mock.MagicMock(send=mock.AsyncMock())


def member(user_id=5, roles=(), manage=False):
    m = mock.MagicMock(spec=discord.Member)
    m.id = user_id
    m.roles = [SimpleNamespace(id=r) for r in roles]
    m.guild_permissions = SimpleNamespace(manage_guild=manage)
    return m


def test_no_allowlist_requires_manage_server():
    assert b._may_control(member(manage=True))
    assert not b._may_control(member())


def test_allowlist_by_role_or_user(monkeypatch):
    monkeypatch.setattr(b, "ALLOWED_ROLE_IDS", frozenset({7}))
    monkeypatch.setattr(b, "ALLOWED_USER_IDS", frozenset({9}))
    assert b._may_control(member(roles=[7]))
    assert b._may_control(member(user_id=9))
    assert not b._may_control(member(manage=True))


def test_allow_everyone_is_opt_in_and_members_only(ctx, monkeypatch):
    assert b.ALLOW_EVERYONE is False
    monkeypatch.setattr(b, "ALLOW_EVERYONE", True)
    monkeypatch.setattr(b, "ALLOWED_USER_IDS", frozenset({9}))
    ctx.author = member()
    assert asyncio.run(b._control_check(ctx))
    ctx.author = mock.MagicMock(spec=discord.User)  # not a member of the server
    with pytest.raises(b.NotAuthorized):
        asyncio.run(b._control_check(ctx))


def test_only_control_commands_are_restricted(ctx):
    ctx.author = member()
    for cmd in b.bot.commands:
        restricted = b._control_check in cmd.checks
        assert restricted == (cmd.name in {"start", "stop", "restart"})
    with pytest.raises(b.NotAuthorized):
        asyncio.run(b._control_check(ctx))
    ctx.author = mock.MagicMock(spec=discord.User)
    with pytest.raises(b.NotAuthorized):
        asyncio.run(b._control_check(ctx))


def test_home_guild_only(monkeypatch):
    assert b._home_guild_only in b.bot._checks
    home = SimpleNamespace(guild=SimpleNamespace(id=1))
    allowed = lambda guild: asyncio.run(b._home_guild_only(SimpleNamespace(guild=guild)))
    monkeypatch.setattr(b.bot, "get_channel", lambda _: home)
    assert allowed(SimpleNamespace(id=1))
    assert not allowed(SimpleNamespace(id=2))
    assert not allowed(None)  # DM
    monkeypatch.setattr(b.bot, "get_channel", lambda _: None)
    assert not allowed(SimpleNamespace(id=1))


def test_restart_does_not_report_crash(container, ctx):
    async def go():
        async def tick():
            await asyncio.sleep(1)  # during the pause between stop and start
            assert container.status == "exited"
            await b.state_monitor.coro()

        await asyncio.gather(b.cmd_restart.callback(ctx, arg="mc"), tick())
        await b.state_monitor.coro()

    asyncio.run(go())
    b.notify.assert_not_called()
    assert container.status == "running"
    assert not b._busy


def test_stop_then_monitor_is_silent(container, ctx):
    async def go():
        await b.cmd_stop.callback(ctx, arg="mc")
        await b.state_monitor.coro()

    asyncio.run(go())
    assert container.status == "exited"
    b.notify.assert_not_called()


def test_real_crash_is_reported_once(container):
    container.status = "exited"

    async def go():
        await b.state_monitor.coro()
        await b.state_monitor.coro()

    asyncio.run(go())
    b.notify.assert_called_once()
    assert "crashed" in b.notify.call_args.args[0]


def test_busy_server_rejects_commands(container, ctx):
    b._busy.add("mc")
    asyncio.run(b.cmd_stop.callback(ctx, arg="mc"))
    container.stop.assert_not_called()


def test_idle_server_is_shut_down(container, monkeypatch):
    monkeypatch.setattr(b.SERVERS["mc"], "auto_shutdown", True)
    monkeypatch.setattr(b, "AUTO_SHUTDOWN_IDLE_MINUTES", 0)
    monkeypatch.setattr(b, "fetch_player_count", mock.AsyncMock(return_value=0))

    async def go():
        await b.auto_shutdown_monitor.coro()  # starts the timer
        await b.auto_shutdown_monitor.coro()  # stops the server
        await b.state_monitor.coro()

    asyncio.run(go())
    container.stop.assert_called_once()
    b.notify.assert_called_once()
    assert "auto-shutdown" in b.notify.call_args.args[0]


def test_status_and_servers_render(container, ctx, monkeypatch):
    monkeypatch.setattr(b, "fetch_player_count", mock.AsyncMock(return_value=3))
    asyncio.run(b.cmd_status.callback(ctx))
    asyncio.run(b.cmd_servers.callback(ctx))
    assert all("`3` online" in c.kwargs["embed"].description for c in ctx.send.call_args_list)


def test_startup_pattern_ignores_previous_runs(container):
    container.logs.return_value = b"Done (1.0s)!"
    assert b.log_matches("mc", r"Done \([0-9.]+s\)!")
    started = b.container_started_at("mc").timestamp()
    container.logs.assert_called_once_with(since=started)
