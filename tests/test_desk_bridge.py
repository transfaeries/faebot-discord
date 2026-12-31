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


async def send_socket_request(socket_path: Path, payload: bytes) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    try:
        writer.write(payload)
        writer.write_eof()
        await writer.drain()
        raw = await reader.read()
        data: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return data
    finally:
        writer.close()
        await writer.wait_closed()


def make_bot(tmp_path: Path) -> faediscord.Faebot:
    intents = discord.Intents.default()
    reader = MagicMock()
    bot = faediscord.Faebot(intents=intents, diary=reader)
    bot.fdb = MagicMock()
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


@pytest.mark.asyncio
async def test_desk_bridge_socket_delivers_and_stamps_history_honestly(
    tmp_path: Path,
) -> None:
    bot = make_bot(tmp_path)
    sent_msg = MagicMock()
    sent_msg.id = 999888
    sent_msg.content = "happy new year from the desk 🦋"
    sent_msg.created_at = datetime.datetime(
        2026, 12, 31, 17, 5, 0, tzinfo=datetime.timezone.utc
    )

    dm_channel = MagicMock()
    dm_channel.id = 555111
    dm_channel.send = AsyncMock(return_value=sent_msg)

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
        patch.object(bot, "get_channel", return_value=dm_channel),
        patch.object(faediscord, "admin", "transfaeries"),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", ""),
        patch("faediscord.capture.record_faebot_message") as rec,
    ):
        await bot.desk_bridge.start()
        try:
            mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
            assert mode == 0o660

            reply = await send_socket_request(
                sock_path,
                json.dumps(
                    {"action": "dm_fae", "message": "happy new year from the desk 🦋"}
                ).encode("utf-8"),
            )
            assert reply == {"status": "delivered", "message_id": "999888"}
            dm_channel.send.assert_awaited_once_with("happy new year from the desk 🦋")
            assert bot.conversations["555111"]["conversation"][-1] == (
                "[2026-12-31 17:05:00] faebot (from the desk): "
                "happy new year from the desk 🦋"
            )
            bot.fdb.save_conversation.assert_awaited_once()
            rec.assert_called_once()
            _, kwargs = rec.call_args
            assert kwargs["from_desk"] is True
            assert kwargs["model"] == "desk"
        finally:
            await bot.desk_bridge.stop()
        assert not sock_path.exists()


@pytest.mark.asyncio
async def test_desk_bridge_refuses_over_2000_chars_before_touching_discord(
    tmp_path: Path,
) -> None:
    called = False

    async def deliver(text: str):
        nonlocal called
        called = True
        return "delivered", "1"

    sock_path = tmp_path / "desk.sock"
    bridge = desk_bridge.DeskBridge(deliver, socket_path=str(sock_path))
    await bridge.start()
    try:
        reply = await send_socket_request(
            sock_path,
            json.dumps({"action": "dm_fae", "message": "x" * 2001}).encode("utf-8"),
        )
        assert reply["status"] == "failed"
        assert "2,001" in reply["reason"] and "2,000" in reply["reason"]
        assert not called
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_desk_bridge_refuses_to_unlink_regular_file(tmp_path: Path) -> None:
    regular = tmp_path / "not-a-socket"
    regular.write_text("keep me", encoding="utf-8")
    bridge = desk_bridge.DeskBridge(AsyncMock(), socket_path=str(regular))
    with pytest.raises(RuntimeError, match="not a socket"):
        await bridge.start()
    assert regular.read_text(encoding="utf-8") == "keep me"


@pytest.mark.asyncio
async def test_send_desk_dm_maps_4xx_failed_and_5xx_or_408_or_drop_unknown(
    tmp_path: Path,
) -> None:
    bot = make_bot(tmp_path)
    dm_channel = MagicMock()
    dm_channel.id = 555111
    bot.conversations["555111"] = {
        "id": "555111",
        "conversation": [],
        "conversants": {"transfaeries": "fae"},
        "name": "fae",
        "is_dm": True,
        "history_length": 50,
    }

    def http_exc(code: int, text: str) -> discord.HTTPException:
        resp = MagicMock()
        resp.status = code
        resp.reason = text
        return discord.HTTPException(resp, text)

    with (
        patch.object(bot, "get_channel", return_value=dm_channel),
        patch.object(faediscord, "admin", "transfaeries"),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", ""),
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
async def test_send_desk_dm_post_send_db_error_still_returns_delivered(
    tmp_path: Path,
) -> None:
    bot = make_bot(tmp_path)
    sent_msg = MagicMock()
    sent_msg.id = 777
    sent_msg.created_at = datetime.datetime(
        2026, 12, 31, 17, 10, 0, tzinfo=datetime.timezone.utc
    )
    dm_channel = MagicMock()
    dm_channel.id = 555111
    dm_channel.send = AsyncMock(return_value=sent_msg)
    bot.conversations["555111"] = {
        "id": "555111",
        "conversation": [],
        "conversants": {"transfaeries": "fae"},
        "name": "fae",
        "is_dm": True,
        "history_length": 50,
    }
    bot.fdb.save_conversation = AsyncMock(side_effect=RuntimeError("db down"))

    with (
        patch.object(bot, "get_channel", return_value=dm_channel),
        patch.object(faediscord, "admin", "transfaeries"),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", ""),
    ):
        status, msg_id = await bot.send_desk_dm("still delivered")
        assert status == "delivered"
        assert msg_id == "777"


@pytest.mark.asyncio
async def test_dm_arrival_signal_written_only_for_faes_non_command_dm(
    tmp_path: Path,
) -> None:
    bot = make_bot(tmp_path)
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

    other_msg = MagicMock()
    other_msg.id = 102
    other_msg.channel = dm_channel
    other_msg.guild = None
    other_msg.webhook_id = None
    other_msg.content = "hello from someone else"
    other_msg.author = MagicMock()
    other_msg.author.id = 999999
    other_msg.author.name = "stranger"

    dot_msg = MagicMock()
    dot_msg.id = 103
    dot_msg.channel = dm_channel
    dot_msg.guild = None
    dot_msg.webhook_id = None
    dot_msg.content = ".aside"
    dot_msg.author = fae_msg.author

    with (
        patch.object(bot, "_handle_conversation", handle_mock),
        patch.object(bot, "_initialize_conversation", init_mock),
        patch.object(faediscord, "admin", "transfaeries"),
        patch.object(faediscord, "FAE_DISCORD_USER_ID", ""),
        patch("faediscord.capture.record_message"),
    ):
        await bot.on_message(other_msg)
        assert not wake_dir.exists() or list(wake_dir.glob("*.json")) == []

        await bot.on_message(dot_msg)
        assert not wake_dir.exists() or list(wake_dir.glob("*.json")) == []

        await bot.on_message(fae_msg)
        signals = list(wake_dir.glob("*.json"))
        assert len(signals) == 1
        data = json.loads(signals[0].read_text(encoding="utf-8"))
        assert data["message_id"] == "101"
        assert data["author"] == "transfaeries"
        # Discord-me STILL handles the DM normally (never muted)
        handle_mock.assert_awaited()
