"""Tests for the desk-to-discord-body Unix-socket bridge and DM wake signals."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import desk_bridge
import faediscord


async def send_socket_request(
    socket_path: Path, payload: bytes, *, chunk_size: int = 0
) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    try:
        if chunk_size > 0:
            for i in range(0, len(payload), chunk_size):
                writer.write(payload[i : i + chunk_size])
                await writer.drain()
                await asyncio.sleep(0.01)
        else:
            writer.write(payload)
            await writer.drain()
        raw = await reader.read()
        data: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return data
    finally:
        writer.close()
        await writer.wait_closed()


def make_bot() -> faediscord.Faebot:
    intents = discord.Intents.default()
    reader = MagicMock()
    bot = faediscord.Faebot(intents=intents, diary=reader)
    bot.fdb = MagicMock()
    bot.fdb.connect = AsyncMock()
    bot.fdb.assert_environment = AsyncMock()
    bot.fdb.load_conversations = AsyncMock(return_value={})
    bot.fdb.save_conversation = AsyncMock(return_value=True)
    bot.fdb.get_effective_settings = AsyncMock(
        return_value={
            "model": "moonshotai/kimi-k3",
            "reply_frequency": 1.0,
            "history_length": 50,
            "prompt_template": "dm",
            "breath": False,
        }
    )
    bot.fdb.close = AsyncMock()
    return bot


def make_fae_user(dm_channel: Any) -> MagicMock:
    user = MagicMock()
    user.id = 424242
    user.name = "transfaeries"
    user.display_name = "fae"
    user.dm_channel = dm_channel
    user.create_dm = AsyncMock(return_value=dm_channel)
    return user


@pytest.mark.asyncio
async def test_desk_bridge_socket_delivers_stamps_and_handles_chunked_writes(
    tmp_path: Path,
) -> None:
    bot = make_bot()
    sent_msg = MagicMock()
    sent_msg.id = 999888
    sent_msg.content = "happy new year from the desk 🦋"
    sent_msg.created_at = datetime.datetime(
        2026, 12, 31, 17, 5, 0, tzinfo=datetime.timezone.utc
    )

    dm_channel = MagicMock()
    dm_channel.id = 555111
    dm_channel.send = AsyncMock(return_value=sent_msg)
    fae_user = make_fae_user(dm_channel)

    bot.conversations["555111"] = {
        "id": "555111",
        "conversation": ["[2026-12-31 16:00:00] transfaeries: hey there"],
        "conversants": {"transfaeries": "fae"},
        "name": "fae",
        "is_dm": True,
        "guild_id": None,
        "guild_name": None,
        "history_length": 50,
    }

    sock_path = tmp_path / "run" / "desk.sock"
    bot.desk_bridge = desk_bridge.DeskBridge(
        bot.send_desk_dm, socket_path=str(sock_path)
    )
    with (
        patch.object(bot, "get_user", return_value=fae_user),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", "424242"),
        patch("faediscord.capture.record_faebot_message") as rec,
    ):
        await bot.desk_bridge.start()
        try:
            mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
            assert mode == 0o660

            # Send in tiny chunks to prove newline-delimited reader handles fragmentation
            payload = (
                json.dumps(
                    {"action": "dm_fae", "message": "happy new year from the desk 🦋"}
                )
                + "\n"
            ).encode("utf-8")
            reply = await send_socket_request(sock_path, payload, chunk_size=12)
            assert reply == {"status": "delivered", "message_id": "999888"}
            assert bot.conversations["555111"]["conversation"][-1] == (
                "[2026-12-31 17:05:00] faebot (from the desk): "
                "happy new year from the desk 🦋"
            )
            rec.assert_called_once()
            _, kwargs = rec.call_args
            assert kwargs["from_desk"] is True
            assert kwargs["as_machinery"] is False

            # as_machinery stamps [the machinery], never faebot's name
            payload2 = (
                json.dumps(
                    {
                        "action": "dm_fae",
                        "message": "soft cap crossed",
                        "as_machinery": True,
                    }
                )
                + "\n"
            ).encode("utf-8")
            reply2 = await send_socket_request(sock_path, payload2)
            assert reply2 == {"status": "delivered", "message_id": "999888"}
            assert bot.conversations["555111"]["conversation"][-1] == (
                "[2026-12-31 17:05:00] [the machinery]: soft cap crossed"
            )
        finally:
            await bot.desk_bridge.stop()
        assert not sock_path.exists()


@pytest.mark.asyncio
async def test_setup_hook_survives_bridge_start_failure(tmp_path: Path) -> None:
    bot = make_bot()
    regular = tmp_path / "not-a-socket"
    regular.write_text("keep me", encoding="utf-8")
    bot.desk_bridge = desk_bridge.DeskBridge(bot.send_desk_dm, socket_path=str(regular))

    # setup_hook MUST NOT crash the Discord body when the optional bridge fails
    await bot.setup_hook()
    assert regular.read_text(encoding="utf-8") == "keep me"
    if bot.session:
        await bot.session.close()


@pytest.mark.asyncio
async def test_preexisting_parent_dir_mode_is_not_modified(tmp_path: Path) -> None:
    existing = tmp_path / "private_dir"
    existing.mkdir(mode=0o700)
    os.chmod(existing, 0o700)
    sock_path = existing / "desk.sock"
    bridge = desk_bridge.DeskBridge(AsyncMock(), socket_path=str(sock_path))
    await bridge.start()
    try:
        assert stat.S_IMODE(os.lstat(existing).st_mode) == 0o700
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_send_desk_dm_fails_closed_without_fae_user_id() -> None:
    bot = make_bot()
    with patch.object(faediscord, "FAE_DISCORD_USER_ID", ""):
        status, reason = await bot.send_desk_dm("hello")
        assert status == "failed"
        assert "FAE_DISCORD_USER_ID" in reason


@pytest.mark.asyncio
async def test_send_desk_dm_lock_timeout_returns_failed_without_sending() -> None:
    bot = make_bot()
    dm_channel = MagicMock()
    dm_channel.id = 555111
    dm_channel.send = AsyncMock()
    fae_user = make_fae_user(dm_channel)

    lock = asyncio.Lock()
    await lock.acquire()
    bot.answer_locks["555111"] = lock

    with (
        patch.object(bot, "get_user", return_value=fae_user),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", "424242"),
        patch.object(bot, "DESK_DM_LOCK_TIMEOUT", 0.05),
    ):
        status, reason = await bot.send_desk_dm("hello")
        assert status == "failed"
        assert "busy" in reason
        dm_channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_desk_bridge_refuses_over_2000_chars_before_touching_discord(
    tmp_path: Path,
) -> None:
    called = False

    async def deliver(text: str, as_machinery: bool):
        nonlocal called
        called = True
        return "delivered", "1"

    sock_path = tmp_path / "desk.sock"
    bridge = desk_bridge.DeskBridge(deliver, socket_path=str(sock_path))
    await bridge.start()
    try:
        reply = await send_socket_request(
            sock_path,
            (json.dumps({"action": "dm_fae", "message": "x" * 2001}) + "\n").encode(
                "utf-8"
            ),
        )
        assert reply["status"] == "failed"
        assert "2,001" in reply["reason"] and "2,000" in reply["reason"]
        assert not called
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_send_desk_dm_maps_4xx_failed_and_5xx_or_408_or_drop_unknown() -> None:
    bot = make_bot()
    dm_channel = MagicMock()
    dm_channel.id = 555111
    fae_user = make_fae_user(dm_channel)

    def http_exc(code: int, text: str) -> discord.HTTPException:
        resp = MagicMock()
        resp.status = code
        resp.reason = text
        return discord.HTTPException(resp, text)

    with (
        patch.object(bot, "get_user", return_value=fae_user),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", "424242"),
    ):
        dm_channel.send = AsyncMock(side_effect=http_exc(403, "Cannot DM"))
        status, reason = await bot.send_desk_dm("hi")
        assert status == "failed" and "403" in reason

        dm_channel.send = AsyncMock(side_effect=http_exc(408, "Timeout"))
        status, reason = await bot.send_desk_dm("hi")
        assert status == "unknown" and "408" in reason

        dm_channel.send = AsyncMock(side_effect=http_exc(502, "Bad Gateway"))
        status, reason = await bot.send_desk_dm("hi")
        assert status == "unknown" and "502" in reason

        dm_channel.send = AsyncMock(side_effect=ConnectionResetError("gone"))
        status, reason = await bot.send_desk_dm("hi")
        assert status == "unknown" and "ConnectionResetError" in reason


@pytest.mark.asyncio
async def test_send_desk_dm_post_send_db_error_still_returns_delivered() -> None:
    bot = make_bot()
    sent_msg = MagicMock()
    sent_msg.id = 777
    sent_msg.created_at = datetime.datetime(
        2026, 12, 31, 17, 10, 0, tzinfo=datetime.timezone.utc
    )
    dm_channel = MagicMock()
    dm_channel.id = 555111
    dm_channel.send = AsyncMock(return_value=sent_msg)
    fae_user = make_fae_user(dm_channel)
    bot.fdb.save_conversation = AsyncMock(side_effect=RuntimeError("db down"))

    with (
        patch.object(bot, "get_user", return_value=fae_user),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", "424242"),
    ):
        status, msg_id = await bot.send_desk_dm("still delivered")
        assert status == "delivered"
        assert msg_id == "777"


@pytest.mark.asyncio
async def test_close_saves_conversations_before_stopping_bridge() -> None:
    bot = make_bot()
    bot.conversations["1"] = {"id": "1", "conversation": []}
    order: list[str] = []

    async def save_conv(*args: Any, **kwargs: Any) -> bool:
        order.append("save")
        return True

    async def stop_bridge() -> None:
        order.append("stop_bridge")
        raise RuntimeError("bridge error")

    bot.fdb.save_conversation = AsyncMock(side_effect=save_conv)
    bot.desk_bridge.stop = AsyncMock(side_effect=stop_bridge)  # type: ignore[method-assign]
    await bot.close()
    assert order == ["save", "stop_bridge"]


@pytest.mark.asyncio
async def test_dm_arrival_signal_coalesces_and_fails_closed_without_id(
    tmp_path: Path,
) -> None:
    bot = make_bot()
    wake_dir = tmp_path / "dm-signals"
    bot.desk_bridge = desk_bridge.DeskBridge(bot.send_desk_dm, wake_dir=str(wake_dir))
    handle_mock = AsyncMock()
    init_mock = AsyncMock()

    dm_channel = MagicMock(spec=discord.DMChannel)
    dm_channel.id = 555111

    fae_msg = MagicMock()
    fae_msg.id = 101
    fae_msg.channel = dm_channel
    fae_msg.guild = None
    fae_msg.webhook_id = None
    fae_msg.content = "happy new year back!"
    fae_msg.created_at = datetime.datetime(
        2026, 12, 31, 17, 15, 0, tzinfo=datetime.timezone.utc
    )
    fae_msg.author = MagicMock()
    fae_msg.author.id = 424242
    fae_msg.author.name = "transfaeries"
    fae_msg.author.display_name = "fae"

    with (
        patch.object(bot, "_handle_conversation", handle_mock),
        patch.object(bot, "_initialize_conversation", init_mock),
        patch("faediscord.capture.record_message"),
    ):
        # Without FAE_DISCORD_USER_ID: fails closed, no signal written
        with patch.object(faediscord, "FAE_DISCORD_USER_ID", ""):
            await bot.on_message(fae_msg)
            assert not wake_dir.exists() or list(wake_dir.glob("*.json")) == []

        # With FAE_DISCORD_USER_ID: two DMs coalesce into one latest.json with count=2
        with patch.object(faediscord, "FAE_DISCORD_USER_ID", "424242"):
            await bot.on_message(fae_msg)
            fae_msg.id = 102
            await bot.on_message(fae_msg)
            signals = list(wake_dir.glob("*.json"))
            assert len(signals) == 1
            data = json.loads(signals[0].read_text(encoding="utf-8"))
            assert data["message_id"] == "102"
            assert data["count"] == 2
            handle_mock.assert_awaited()


@pytest.mark.asyncio
async def test_setup_hook_warns_when_bridge_configured_without_fae_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bot = make_bot()
    bot.desk_bridge = desk_bridge.DeskBridge(
        bot.send_desk_dm, socket_path=str(tmp_path / "desk.sock")
    )
    bot.fdb.connect = AsyncMock()  # type: ignore[method-assign]
    bot.fdb.assert_environment = AsyncMock()  # type: ignore[method-assign]
    bot.fdb.load_conversations = AsyncMock(return_value={})  # type: ignore[method-assign]

    with (
        patch.object(faediscord, "FAE_DISCORD_USER_ID", ""),
        patch("faediscord.aiohttp.ClientSession", return_value=MagicMock()),
        caplog.at_level("WARNING"),
    ):
        await bot.setup_hook()
        await bot.desk_bridge.stop()

    assert any("FAE_DISCORD_USER_ID" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_as_machinery_requires_strict_boolean_true(tmp_path: Path) -> None:
    seen: list[bool] = []

    async def deliver(text: str, as_machinery: bool):
        seen.append(as_machinery)
        return "delivered", "1"

    sock_path = tmp_path / "desk.sock"
    bridge = desk_bridge.DeskBridge(deliver, socket_path=str(sock_path))
    await bridge.start()
    try:
        r1 = await send_socket_request(
            sock_path,
            (
                json.dumps(
                    {"action": "dm_fae", "message": "hi", "as_machinery": "false"}
                )
                + "\n"
            ).encode("utf-8"),
        )
        r2 = await send_socket_request(
            sock_path,
            (
                json.dumps({"action": "dm_fae", "message": "hi", "as_machinery": True})
                + "\n"
            ).encode("utf-8"),
        )
        assert r1["status"] == "delivered"
        assert r2["status"] == "delivered"
        assert seen == [False, True]
    finally:
        await bridge.stop()
