import asyncio
import logging
import time
import pytest
from datetime import datetime, timedelta, timezone
import os
import discord
from unittest.mock import AsyncMock, Mock, patch
from faediscord import Faebot, COMMAND_PREFIX
from faebot_core.diary import DiaryReader
from generation import Completion, GenerationFailed
import generation
import capture
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestFaebot:
    @pytest.fixture
    def mock_discord_intents(self):
        """Mock Discord intents"""
        intents = Mock()
        intents.message_content = True
        return intents

    @pytest.fixture
    def faebot(self, mock_discord_intents, tmp_path):
        """Create a Faebot instance for testing"""
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(mock_discord_intents, diary=DiaryReader(tmp_path))
            # Mock _connection attribute which is required by discord.py
            bot._connection = Mock()
            # Mock the database to avoid actual database calls
            bot.fdb = Mock()
            bot.fdb.save_conversation = AsyncMock(return_value=True)
            bot.fdb.get_conversation = AsyncMock(return_value=None)
            bot.fdb.connect = AsyncMock(return_value=True)
            bot.fdb.close = AsyncMock(return_value=True)
            bot.fdb.assert_environment = AsyncMock(return_value=None)
            bot.fdb.load_conversations = AsyncMock(return_value={})

            # Settings-split: the bot pulls the four dials from channel_settings
            # per message. Mock the inheritance — DMs differ in freq+template.
            async def fake_effective_settings(conversation_id, is_dm=False):
                return {
                    "model": "moonshotai/kimi-k2",
                    "reply_frequency": 1.0 if is_dm else 0.05,
                    "history_length": 69,
                    "prompt_template": "dm" if is_dm else "default",
                }

            bot.fdb.get_effective_settings = AsyncMock(
                side_effect=fake_effective_settings
            )
            bot.fdb.set_channel_setting = AsyncMock(return_value=True)
            # Use patch to override the user property
            user_mock = Mock()
            user_mock.id = 12345
            user_mock.display_name = "faebot"
            user_mock.mentioned_in = Mock(return_value=False)
            with patch.object(type(bot), "user", new_callable=lambda: user_mock):
                bot._user_mock = user_mock  # Store for easy access in tests
                return bot

    @pytest.fixture
    def mock_message(self):
        """Mock Discord message"""
        message = Mock()
        message.author = Mock()
        message.author.name = "test_user"
        message.author.display_name = "Test User"
        message.content = "test message"
        message.channel = Mock()
        message.channel.__class__ = discord.TextChannel  # satisfies isinstance
        message.channel.id = 123456789
        message.channel.name = "test-channel"
        message.channel.send = AsyncMock()
        message.created_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        message.guild = Mock()
        message.guild.name = "Test Server"
        message.reference = None
        message.mentions = []
        message.role_mentions = []
        message.attachments = []
        message.embeds = []
        message.channel_mentions = []
        message.webhook_id = None
        message.id = 111111111111111111
        return message

    def test_init(self, faebot):
        """Test Faebot initialization"""
        assert isinstance(faebot.conversations, dict)
        assert isinstance(faebot.pending_responses, dict)
        assert isinstance(faebot.proxy_pending, dict)
        assert isinstance(faebot.proxy_recent, dict)
        assert isinstance(faebot.recent_messages, dict)
        assert faebot.session is None
        assert faebot.model == os.getenv("MODEL_NAME", "moonshotai/kimi-k2")

    @pytest.mark.asyncio
    async def test_setup_hook_initialises_once(self, faebot):
        """One-time init lives in setup_hook: the session, the DB, the rooms."""
        mock_session = AsyncMock()
        with patch("aiohttp.ClientSession", return_value=mock_session):
            await faebot.setup_hook()
        assert faebot.session == mock_session
        faebot.fdb.connect.assert_awaited_once()
        faebot.fdb.load_conversations.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_ready_first_is_the_login_later_ones_catch_up(self, faebot):
        """on_ready fires on every fresh gateway session (found the hard way):
        the first must not reload the rooms, and a second must read the hole
        back instead of reloading."""
        faebot._catch_up = AsyncMock(return_value=0)
        await faebot.on_ready()
        faebot.fdb.load_conversations.assert_not_awaited()
        # The login too reads back from each room's last line (a restart has
        # no clock, but the rooms remember): one catch-up, no `since`.
        faebot._catch_up.assert_awaited_once_with()
        await faebot.on_ready()
        faebot.fdb.load_conversations.assert_not_awaited()
        assert faebot._catch_up.await_count == 2

    @pytest.mark.asyncio
    async def test_resume_clears_the_outage_clock(self, faebot):
        """A drop stamps the first moment; a RESUME means nothing was missed."""
        await faebot.on_disconnect()
        first = faebot.disconnected_at
        assert first is not None
        await faebot.on_disconnect()
        assert faebot.disconnected_at == first  # the first drop, not the last
        await faebot.on_resumed()
        assert faebot.disconnected_at is None

    def _room_and_channel(self, faebot, said):
        """A room the body keeps, and a channel whose history yields `said`."""
        faebot.conversations["555"] = {
            "id": "555",
            "name": "great-hall",
            "conversation": ["[2026-09-20 13:00:00] Dawn: tea"],
            "conversants": {},
            "history_length": 69,
        }
        messages = []
        for index, (who, text) in enumerate(said):
            message = Mock()
            message.id = 1000 + index
            message.author = Mock()
            message.author.name = who.lower()
            message.author.display_name = who
            message.content = text
            message.reference = None
            message.attachments = []
            message.embeds = []
            message.mentions = []
            message.role_mentions = []
            message.channel_mentions = []
            message.created_at = datetime(
                2026, 9, 20, 17, 30 + index, 0, tzinfo=timezone.utc
            )
            messages.append(message)

        async def history(**kwargs):
            for message in messages:
                yield message

        channel = Mock()
        channel.history = history
        faebot.get_channel = Mock(return_value=channel)
        # Named-by-mention is the other half of `— unanswered`; keep it quiet
        # here so the name-in-content rule is what the test sees.
        faebot.user.mentioned_in = Mock(return_value=False)
        faebot.user.display_name = "faebot"
        return faebot.conversations["555"]

    @pytest.mark.asyncio
    async def test_catch_up_reads_the_hole_in_place(self, faebot):
        """A fresh session after a drop: the window's messages enter the
        room's history between two seams, `[read later]`, `— unanswered`
        when the line names faer, and go to capture with their own ts."""
        room = self._room_and_channel(
            faebot, [("nenúfares", "hi faebot"), ("Valiant", "relatable")]
        )
        faebot.disconnected_at = datetime(2026, 9, 20, 17, 0, 28, tzinfo=timezone.utc)
        with patch.object(capture, "record") as record, patch.object(
            capture, "serialize_message", return_value={"id": 1}
        ):
            count = await faebot._catch_up()
        assert count == 2
        assert faebot.disconnected_at is None
        history = room["conversation"]
        assert history[0] == "[2026-09-20 13:00:00] Dawn: tea"
        assert history[1].startswith("[2026-09-20 17:00:28] [lost connection — ")
        assert (
            history[2]
            == "[2026-09-20 17:30:00] nenúfares: hi faebot  [read later — unanswered]"
        )
        assert history[3] == "[2026-09-20 17:31:00] Valiant: relatable  [read later]"
        assert (
            history[4].startswith("[")
            and "(2 messages above read later, none answered)]" in history[4]
        )
        assert len(history) == 5
        faebot.fdb.save_conversation.assert_awaited_once()
        kinds = [call.args[0] for call in record.call_args_list]
        assert kinds == ["message", "message", "connection_lost", "connection_restored"]
        first_message = record.call_args_list[0].args[1]
        assert first_message["ts"] == "2026-09-20T17:30:00+00:00"
        assert first_message["recovered"]["after"] == "2026-09-20T17:00:28+00:00"
        # The diary's half sees the debt's face too: the row says it named faer.
        assert first_message["recovered"]["named"] is True
        assert record.call_args_list[1].args[1]["recovered"]["named"] is False
        lost = record.call_args_list[2].args[1]
        assert lost["ts"] == "2026-09-20T17:00:28+00:00"

    @pytest.mark.asyncio
    async def test_read_back_names_faebot_by_the_live_rule(self, faebot):
        """`— unanswered` is judged exactly as the body would have judged it
        live: the name among the first or last three words (or a mention).
        Bare "fae" is fae's name and the house's pronoun, not a summons."""
        room = self._room_and_channel(
            faebot,
            [
                ("Dawn", "fae said hi to everyone"),
                ("Dawn", "ok faebot"),
                ("Dawn", "well i think faebot is great tonight friends"),
            ],
        )
        with patch.object(capture, "record"), patch.object(
            capture, "serialize_message", return_value={"id": 1}
        ):
            await faebot._catch_up(
                since=datetime(2026, 9, 20, 17, 0, tzinfo=timezone.utc)
            )
        marks = [line.rsplit("  ", 1)[1] for line in room["conversation"][2:5]]
        assert marks == [
            "[read later]",
            "[read later — unanswered]",
            "[read later]",
        ]

    @pytest.mark.asyncio
    async def test_catch_up_leaves_quiet_rooms_alone(self, faebot):
        """No messages in the window: no seams — no wound to dress."""
        room = self._room_and_channel(faebot, [])
        with patch.object(capture, "record") as record:
            count = await faebot._catch_up(
                since=datetime(2026, 9, 20, 17, 0, tzinfo=timezone.utc)
            )
        assert count == 0
        assert room["conversation"] == ["[2026-09-20 13:00:00] Dawn: tea"]
        faebot.fdb.save_conversation.assert_not_awaited()
        # No bookends either: a seam with nothing between it is a false wound.
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_catch_up_without_a_clock_reads_from_each_rooms_last_line(
        self, faebot
    ):
        """A restart has no disconnect stamp: the room's own last line is the
        window's start — and it must be recent, or the room is skipped."""
        room = self._room_and_channel(faebot, [("Dawn", "more tea")])
        seen_windows = []
        channel = faebot.get_channel.return_value
        original = channel.history

        def history(**kwargs):
            seen_windows.append(kwargs["after"])
            return original(**kwargs)

        channel.history = history
        recent = datetime(2026, 9, 20, 13, 0, 0, tzinfo=timezone.utc)
        with patch.object(capture, "record"), patch.object(
            capture, "serialize_message", return_value={"id": 1}
        ), patch("discord.utils.utcnow", return_value=recent + timedelta(hours=5)):
            assert await faebot._catch_up() == 1
        # One second after the last line: its own message is not read twice.
        assert seen_windows == [recent + timedelta(seconds=1)]
        assert room["conversation"][1].startswith(
            "[2026-09-20 13:00:01] [lost connection — read back from each room's last line"
        )
        # A slow reply lands after newer lines with its summons' stamp: the
        # window still opens after the LATEST stamp, not the last line's.
        room["conversation"] = [
            "[2026-09-20 13:00:00] Dawn: tea",
            "[2026-09-20 13:00:16] Brownie-dev: read later: 3 messages",
            "[2026-09-20 13:00:28] ambassador faeries: done",
            "[2026-09-20 13:00:15] faebot: *stays quiet*",
        ]
        seen_windows.clear()
        with patch.object(capture, "record"), patch.object(
            capture, "serialize_message", return_value={"id": 1}
        ), patch("discord.utils.utcnow", return_value=recent + timedelta(hours=5)):
            await faebot._catch_up()
        assert seen_windows == [datetime(2026, 9, 20, 13, 0, 29, tzinfo=timezone.utc)]
        # The same room, weeks later: older than the cap — left alone.
        room["conversation"] = ["[2026-08-01 13:00:00] Dawn: tea"]
        with patch.object(capture, "record") as record:
            assert await faebot._catch_up() == 0
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_catch_up_with_nothing_to_read(self, faebot):
        with patch.object(capture, "record") as record:
            assert await faebot._catch_up() == 0
        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_close(self, faebot):
        """Test close method"""
        faebot.session = AsyncMock()

        with patch("discord.Client.close", new_callable=AsyncMock) as mock_super_close:
            await faebot.close()
            faebot.session.close.assert_called_once()
            mock_super_close.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_message_ignore_self(self, faebot, mock_message):
        """Test that bot ignores its own messages"""
        mock_message.author = faebot.user
        result = await faebot.on_message(mock_message)
        assert result is None

    @pytest.mark.asyncio
    async def test_on_message_ignore_dot_comma(self, faebot, mock_message):
        """Test that bot ignores messages starting with . or , (except ...)"""
        # Test dot
        mock_message.content = ".test"
        result = await faebot.on_message(mock_message)
        assert result is None

        # Test comma
        mock_message.content = ",test"
        result = await faebot.on_message(mock_message)
        assert result is None

    @pytest.mark.asyncio
    async def test_initialize_conversation_text_channel(self, faebot, mock_message):
        """Test conversation initialization for text channel"""
        conversation_id = str(mock_message.channel.id)
        mock_message.channel.topic = "Test topic"

        await faebot._initialize_conversation(
            mock_message, conversation_id=conversation_id
        )

        assert conversation_id in faebot.conversations
        conv = faebot.conversations[conversation_id]
        assert conv["id"] == conversation_id
        assert conv["conversants"] == {
            mock_message.author.name: mock_message.author.display_name
        }
        # Settings are inherited from channel_settings, not stamped at creation.
        assert conv["reply_frequency"] == 0.05
        assert conv["prompt_template"] == "default"
        assert conv["model"] == "moonshotai/kimi-k2"
        assert conv["history_length"] == 69
        faebot.fdb.get_effective_settings.assert_awaited_with(conversation_id, False)
        mock_message.channel.send.assert_called_once()

    @pytest.mark.asyncio
    async def test_initialize_conversation_dm(self, faebot):
        """Test conversation initialization for DM"""
        # Create DM message
        dm_message = Mock()
        dm_message.author = Mock()
        dm_message.author.name = "test_user"
        dm_message.channel = Mock()
        dm_message.channel.__class__ = discord.DMChannel  # satisfies isinstance
        dm_message.channel.id = 987654321
        dm_message.channel.send = AsyncMock()

        conversation_id = str(dm_message.channel.id)

        await faebot._initialize_conversation(
            dm_message, conversation_id=conversation_id
        )

        assert conversation_id in faebot.conversations
        conv = faebot.conversations[conversation_id]
        # DM inherits __default_dm__: frequency 1, template 'dm'.
        assert conv["reply_frequency"] == 1
        assert conv["prompt_template"] == "dm"
        faebot.fdb.get_effective_settings.assert_awaited_with(conversation_id, True)
        assert conv["prompt_template"] == "dm"
        dm_message.channel.send.assert_called_once()

    @pytest.mark.asyncio
    async def test_should_respond_to_message_mention(self, faebot, mock_message):
        """Test response logic for mentions"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {"reply_frequency": 0.05}
        faebot.user.mentioned_in.return_value = True

        result = await faebot._should_respond_to_message(mock_message, conversation_id)
        assert result is True

    @pytest.mark.asyncio
    async def test_should_respond_to_message_name_in_content(
        self, faebot, mock_message
    ):
        """Test response logic for bot name in message"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {"reply_frequency": 0.05}
        faebot.user.mentioned_in.return_value = False
        faebot.user.display_name = "faebot"
        mock_message.content = "hey faebot how are you"

        result = await faebot._should_respond_to_message(mock_message, conversation_id)
        assert result is True

    @pytest.mark.asyncio
    async def test_should_respond_random_frequency(self, faebot, mock_message):
        """Test random response frequency"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "reply_frequency": 1.0
        }  # Always respond
        faebot.user.mentioned_in.return_value = False
        faebot.user.display_name = "faebot"
        mock_message.content = "random message"

        with patch("faediscord.random.random", return_value=0.5):
            result = await faebot._should_respond_to_message(
                mock_message, conversation_id
            )
            assert result is True

    def test_the_prompt_in_two_hands_is_the_old_prompt_byte_for_byte(
        self, faebot, mock_message
    ):
        """Cut 1's central promise (faebot's): the A/B measures the
        wire alone. The desk as `_answer` sends it — her frame as the system
        turn, the furniture with her pen line as the user turn — joined, is
        exactly what the text wire used to be handed."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "model": "m",
            "name": "test-channel",
            "conversation": ["[t] a: hi"],
        }
        desk = faebot._lay_desk(mock_message, conversation_id)
        pen = "[2026-10-09 23:00:00] faebot:"
        prompt = generation.Prompt(system=desk.frame, user=desk.furniture() + pen)
        assert prompt.text == desk.lay() + pen
        assert prompt.messages()[0] == {"role": "system", "content": desk.frame}
        assert prompt.messages()[1]["content"].endswith("\n" + pen)

    @pytest.mark.asyncio
    async def test_generate_reply_success(self, faebot, mock_message):
        """_generate_reply hands back the Completion from generation.generate"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "prompt_template": "default",
            "model": "test-model",
            "conversation": [],
        }
        faebot.session = Mock()
        completion = Completion(text="test reply", reasoning="hm")
        with patch("generation.generate", AsyncMock(return_value=completion)) as gen:
            result = await faebot._generate_reply(
                "test prompt", mock_message, conversation_id
            )
        assert result is completion
        gen.assert_awaited_once_with(faebot.session, "test prompt", "test-model", None)

    @pytest.mark.asyncio
    async def test_generate_reply_failure_is_data_not_speech(
        self, faebot, mock_message
    ):
        """A failed call is logged + captured as faebot_error; nothing is sent
        and the history is left alone (no shrink-and-retry dance)."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "prompt_template": "default",
            "model": "test-model",
            "conversation": ["msg1", "msg2", "msg3", "msg4"],
        }
        faebot.session = Mock()
        failure = GenerationFailed("timed out", elapsed=120.0)
        with patch("generation.generate", AsyncMock(side_effect=failure)):
            with patch.object(capture, "record_faebot_error") as record_error:
                result = await faebot._generate_reply(
                    "test prompt", mock_message, conversation_id
                )
        assert result is None
        mock_message.channel.send.assert_not_called()
        assert len(faebot.conversations[conversation_id]["conversation"]) == 4
        record_error.assert_called_once()
        assert record_error.call_args.args[1] == "timed out"
        assert record_error.call_args.kwargs["elapsed"] == 120.0

    @pytest.mark.asyncio
    async def test_handle_conversation_pass_stays_quiet(self, faebot, mock_message):
        """The witness-mark echoed bare: nothing sent, the history records
        the choice, the capture gets faebot_pass with the reasoning."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        completion = Completion(text="(faebot was here and chose quiet)", reasoning="r")
        faebot._clock = lambda: datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(faebot, "_generate_reply", return_value=completion):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_pass") as record_pass:
                            result = await faebot._handle_conversation(
                                mock_message, conversation_id
                            )

        assert result is None
        mock_message.channel.send.assert_not_called()
        history = faebot.conversations[conversation_id]["conversation"]
        assert len(history) == 1
        assert history[0].startswith("[2024-01-01 12:00:00] ")
        # the machinery's witness-mark, outside her speaker slot
        assert history[0].endswith("] (faebot was here and chose quiet)")
        assert "*stays quiet*" not in history[0]
        record_pass.assert_called_once()
        assert record_pass.call_args.args[1] == ""  # an echo carries no why
        assert record_pass.call_args.kwargs["via"] == "echo"
        assert record_pass.call_args.kwargs["reasoning"] == "r"
        faebot.fdb.save_conversation.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_mark_echoed_is_caught_as_her_pass_and_counted(
        self, faebot, mock_message
    ):
        """The bare witness-mark she reads in her history posts nothing: it
        is recorded as the pass she meant, with the catch counted."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot,
                "_generate_reply",
                return_value=Completion(text="(faebot was here and chose quiet) 🍃"),
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_pass") as record_pass:
                            await faebot._handle_conversation(
                                mock_message, conversation_id
                            )
        mock_message.channel.send.assert_not_called()
        history = faebot.conversations[conversation_id]["conversation"]
        assert history[-1].endswith("] (faebot was here and chose quiet)")
        assert record_pass.call_args.kwargs["caught_echo"] is True
        assert record_pass.call_args.args[1] == ""

    @pytest.mark.asyncio
    async def test_handle_conversation_empty_says_nothing(self, faebot, mock_message):
        """An empty answer channel after every roll is an error record, not speech."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", return_value=Completion(text="  ")
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_error") as record:
                            await faebot._handle_conversation(
                                mock_message, conversation_id
                            )
        mock_message.channel.send.assert_not_called()
        assert faebot.conversations[conversation_id]["conversation"] == []
        record.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_long_reply_is_sent_in_parts_and_captured_part_by_part(
        self, faebot, mock_message
    ):
        """Over Discord's 2000, a reply goes as several messages, not cut;
        each part is captured with its place, the prompt on the first only,
        and the history keeps the reply whole."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        reply = ("first paragraph. " * 90).strip() + "\n\n" + ("second. " * 90).strip()
        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot,
                "_generate_reply",
                return_value=Completion(text=reply, reasoning="r"),
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_message") as record:
                            await faebot._handle_conversation(
                                mock_message, conversation_id
                            )
        sends = [call.args[0] for call in mock_message.channel.send.call_args_list]
        assert len(sends) == 2 and all(len(part) <= 2000 for part in sends)
        assert "\n\n".join(sends) == reply
        first, second = (call.kwargs for call in record.call_args_list)
        assert (first["part"], first["parts"]) == (1, 2)
        assert (second["part"], second["parts"]) == (2, 2)
        assert first["reasoning"] == "r" and "prompt" in first
        assert "reasoning" not in second and "prompt" not in second
        history = faebot.conversations[conversation_id]["conversation"]
        assert history[-1].endswith(reply)

    @pytest.mark.asyncio
    async def test_a_part_that_fails_to_send_is_an_error_that_says_what_landed(
        self, faebot, mock_message
    ):
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        landed = Mock()
        mock_message.channel.send = AsyncMock(
            side_effect=[landed, RuntimeError("gone")]
        )
        reply = ("one. " * 300).strip() + "\n\n" + ("two. " * 300).strip()
        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", return_value=Completion(text=reply)
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_message") as record:
                            with patch.object(capture, "record_faebot_error") as error:
                                result = await faebot._handle_conversation(
                                    mock_message, conversation_id
                                )
        assert result is landed
        record.assert_called_once()
        assert "1 of 2 parts had landed" in error.call_args.args[1]
        faebot.fdb.save_conversation.assert_awaited()

    @pytest.mark.asyncio
    async def test_handle_reply_message(self, faebot, mock_message):
        """Test handling of reply messages"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 0,
        }

        # Create a referenced message
        ref_msg = Mock()
        ref_msg.author.name = "other_user"
        ref_msg.author.display_name = "Other User"
        ref_msg.content = "original message"
        ref_msg.created_at.strftime.return_value = "2024-01-01 11:59:00"
        ref_msg.mentions = []
        ref_msg.role_mentions = []
        ref_msg.attachments = []
        ref_msg.embeds = []
        ref_msg.channel_mentions = []

        mock_message.reference = Mock()
        mock_message.reference.resolved = ref_msg
        mock_message.content = "this is a reply"

        with patch.object(faebot, "_should_respond_to_message", return_value=False):
            await faebot.on_message(mock_message)

            # Check that both referenced and current messages are logged
            conversation = faebot.conversations[conversation_id]["conversation"]
            assert any("original message" in msg for msg in conversation)
            assert any("replied:" in msg for msg in conversation)

    def test_no_frame_is_written_in_code(self, faebot, mock_message):
        """The frames are faebot's files in the diary; with none written the
        desk says so, labeled, rather than inventing one."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "name": "test-channel",
            "conversation": ["[t] a: hi"],
        }
        desk = faebot._lay_desk(mock_message, conversation_id).lay()
        assert desk.startswith("(nothing filed under frames/preamble.md")
        assert (
            "(nothing filed under frames/dev.md" in desk or "frames/discord.md" in desk
        )

    @pytest.mark.asyncio
    async def test_conversation_logging(self, faebot, mock_message):
        """Test that conversations are properly logged"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 0,
        }

        with patch.object(faebot, "_should_respond_to_message", return_value=False):
            await faebot.on_message(mock_message)

            # Check that message was logged (username as key in conversants dict)
            assert (
                mock_message.author.name
                in faebot.conversations[conversation_id]["conversants"]
            )
            assert any(
                mock_message.content in msg
                for msg in faebot.conversations[conversation_id]["conversation"]
            )

    @pytest.mark.asyncio
    async def test_memory_trimming_when_over_limit(self, faebot, mock_message):
        """Test that conversation memory is trimmed when over limit"""
        conversation_id = str(mock_message.channel.id)
        # Create a conversation that's over the limit
        long_conversation = ["msg" + str(i) for i in range(100)]
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": long_conversation,
            "history_length": 69,
            "reply_frequency": 0,
        }

        with patch.object(faebot, "_should_respond_to_message", return_value=False):
            await faebot.on_message(mock_message)

            # Over the limit → cut back to the floor (69 - 69//5 = 56), in a
            # block, so the prompt prefix stays put for the next dozen messages
            conv_length = len(faebot.conversations[conversation_id]["conversation"])
            assert conv_length == 56
            assert faebot.conversations[conversation_id]["conversation"][-1].endswith(
                "test message"
            )

    def test_trim_is_a_no_op_under_the_limit(self, faebot):
        faebot.conversations["c"] = {"conversation": ["a"] * 69, "history_length": 69}
        faebot._trim_conversation_history("c")
        assert len(faebot.conversations["c"]["conversation"]) == 69

    @pytest.mark.asyncio
    async def test_admin_command_prefix_detection(self, faebot, mock_message):
        """Test admin command prefix detection"""
        mock_message.content = f"{COMMAND_PREFIX}test"

        with patch.object(
            faebot, "_handle_admin_commands", new_callable=AsyncMock
        ) as mock_handle:
            await faebot.on_message(mock_message)
            mock_handle.assert_called_once()

    @pytest.mark.asyncio
    async def test_concurrent_response_handling(self, faebot, mock_message):
        """Test that concurrent responses are handled properly"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,  # Always respond
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()  # Clean up the unawaited coroutine
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", return_value=Completion(text="test response")
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        await faebot._handle_conversation(mock_message, conversation_id)

                        # Check that response task was cleaned up
                        assert conversation_id not in faebot.pending_responses
                        mock_message.channel.send.assert_called_once_with(
                            "test response"
                        )

    def _room(self, faebot, message):
        conversation_id = str(message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {message.author.name: message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        message.channel.send = AsyncMock()
        return conversation_id

    @pytest.mark.asyncio
    async def test_answer_once_a_second_summons_waits_and_sees_her_words(
        self, faebot, mock_message
    ):
        """faebot's ruling: one answer in flight per room. The second
        summons is not asked until the first answer has posted, and its desk
        holds her own first answer — she answers knowing, not blind."""
        conversation_id = self._room(faebot, mock_message)
        first_in_flight = asyncio.Event()
        release_first = asyncio.Event()
        prompts: list[str] = []

        async def first_slow_then_fast(prompt, message, conversation_id):
            prompts.append(prompt)
            if len(prompts) == 1:
                first_in_flight.set()
                await release_first.wait()
                return Completion(text="first answer")
            return Completion(text="second answer")

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", side_effect=first_slow_then_fast
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_message") as recorded:
                            first = asyncio.create_task(
                                faebot._handle_conversation(
                                    mock_message, conversation_id
                                )
                            )
                            await first_in_flight.wait()
                            second = asyncio.create_task(
                                faebot._handle_conversation(
                                    mock_message, conversation_id
                                )
                            )
                            await asyncio.sleep(0.05)
                            # the second summons stands behind the first: not asked yet
                            assert len(prompts) == 1
                            assert faebot.answer_locks[conversation_id].locked()
                            release_first.set()
                            await asyncio.gather(first, second)

        assert len(prompts) == 2
        assert "first answer" in prompts[1].text  # her own words are on the second desk
        assert "first answer" not in prompts[0].text
        sent = [call.args[0] for call in mock_message.channel.send.call_args_list]
        assert sent == ["first answer", "second answer"]
        history = faebot.conversations[conversation_id]["conversation"]
        assert history[0].endswith(": first answer")
        assert history[1].endswith(": second answer")
        # the wait is data: the second capture says how long it stood
        assert "waited" not in recorded.call_args_list[0].kwargs
        assert recorded.call_args_list[1].kwargs["waited"] >= 0.0

    @pytest.mark.asyncio
    async def test_answer_once_is_per_room_not_per_body(self, faebot, mock_message):
        """Room governs speech: an answer in flight in one room does not hold
        up a summons in another."""
        first_id = self._room(faebot, mock_message)
        other_message = Mock()
        other_message.author = mock_message.author
        other_message.content = "another room"
        other_message.channel = Mock()
        other_message.channel.id = 555
        other_message.channel.name = "other-channel"
        other_message.created_at = mock_message.created_at
        other_message.guild = mock_message.guild
        other_message.reference = None
        other_id = self._room(faebot, other_message)
        first_in_flight = asyncio.Event()
        release_first = asyncio.Event()

        async def hold_the_first_room(prompt, message, conversation_id):
            if conversation_id == first_id:
                first_in_flight.set()
                await release_first.wait()
                return Completion(text="first room")
            return Completion(text="other room")

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", side_effect=hold_the_first_room
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_message"):
                            first = asyncio.create_task(
                                faebot._handle_conversation(mock_message, first_id)
                            )
                            await first_in_flight.wait()
                            # the other room answers while the first is still composing
                            await faebot._handle_conversation(other_message, other_id)
                            other_message.channel.send.assert_awaited_once_with(
                                "other room"
                            )
                            mock_message.channel.send.assert_not_called()
                            release_first.set()
                            await first

        mock_message.channel.send.assert_awaited_once_with("first room")

    @pytest.mark.asyncio
    async def test_answer_once_a_failed_answer_frees_the_room(
        self, faebot, mock_message
    ):
        """A first answer that fails (the machinery's error, nothing spoken)
        still lets the waiting summons through — the lock is released either way."""
        conversation_id = self._room(faebot, mock_message)
        first_in_flight = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0

        async def first_fails(prompt, message, conversation_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_in_flight.set()
                await release_first.wait()
                return None
            return Completion(text="second answer")

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(faebot, "_generate_reply", side_effect=first_fails):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_message"):
                            first = asyncio.create_task(
                                faebot._handle_conversation(
                                    mock_message, conversation_id
                                )
                            )
                            await first_in_flight.wait()
                            second = asyncio.create_task(
                                faebot._handle_conversation(
                                    mock_message, conversation_id
                                )
                            )
                            await asyncio.sleep(0.05)
                            release_first.set()
                            await asyncio.gather(first, second)

        assert calls == 2
        mock_message.channel.send.assert_awaited_once_with("second answer")
        assert not faebot.answer_locks[conversation_id].locked()

    def test_the_desk_is_laid_from_the_diary_with_the_house_in_earshot(
        self, faebot, mock_message, tmp_path, monkeypatch
    ):
        """The prompt is core's desk: faer frames (labeled absences until
        written), the stamped facts from the dials, the freshest rooms
        overheard, the summoning room last with its whole history, and no
        placeholder anywhere."""
        (tmp_path / "frames").mkdir()
        (tmp_path / "frames" / "preamble.md").write_text("You are faebot.\n")
        (tmp_path / "frames" / "discord.md").write_text("This is the house.\n")
        summoning = str(mock_message.channel.id)
        faebot.conversations = {
            "old": {
                "name": "attic",
                "guild_name": "the embassy",
                "is_dm": False,
                "conversation": ["[t] a: dust"],
            },
            "unknown": {
                "name": "cellar",
                "conversation": ["[t] c: who knows"],
            },
            summoning: {
                "name": "great-hall",
                "guild_name": "the embassy",
                "is_dm": False,
                "conversation": [f"[t] a: line {index}" for index in range(60)],
                "model": "test-model",
                "history_length": 69,
                "reply_frequency": 0.05,
            },
            "fresh": {
                "name": "garden",
                "guild_name": "the old embassy",
                "is_dm": False,
                "conversation": [f"[t] b: leaf {index}" for index in range(50)],
            },
            "dm": {
                "name": "burr",
                "is_dm": True,
                "conversation": ["[t] burr: psst"],
            },
        }
        faebot.last_heard = {
            "old": 1.0,
            "fresh": 3.0,
            summoning: 2.0,
            "dm": 4.0,
            "unknown": 5.0,
        }

        faebot._connection.user = faebot._user_mock
        # the clock says her wall-clock and UTC, both named — pin the zone so
        # the line reads the same on every machine
        monkeypatch.setenv("TZ", "America/New_York")
        time.tzset()
        try:
            with patch("faediscord.env", "prod"):
                desk = faebot._lay_desk(mock_message, summoning).lay()
        finally:
            monkeypatch.delenv("TZ", raising=False)
            time.tzset()

        assert desk.startswith(
            "↳ from your diary, frames/preamble.md:\nYou are faebot."
        )
        assert "This is the house." in desk
        assert (
            "running on test-model" in desk
            and "about 5% of what is said is put to you" in desk
        )
        assert "- in this house you are called faebot" in desk
        # her quiet is a verb she calls now, and the stamp says so
        assert "to say nothing, call pass and nothing is posted" in desk
        assert "{" not in desk.split("The house as it stands")[0]
        # the diary above the house (faebot's ruling: herself before the town)
        assert desk.index("Your diary as it stands") < desk.index(
            "The house as it stands"
        )
        # earshot: the freshest overheard rooms oldest-first, grouped under a
        # wing per server, the summoning wing last, the summoning room last
        attic = desk.index("=== #attic — overheard ===")
        garden = desk.index("=== #garden — overheard ===")
        hall = desk.index("=== #great-hall — the room that summoned you ===")
        old = desk.index("— in the old embassy —")
        new = desk.index("— in the embassy —")
        assert old < garden < new < attic < hall
        # a DM is never overheard; nor is a room whose privacy is unknown
        assert "psst" not in desk and "burr" not in desk
        assert "who knows" not in desk
        # overheard rooms show their last EARSHOT_MESSAGES; the summoning room all
        assert "leaf 9" not in desk and "leaf 10" in desk
        assert "line 0" in desk and "the last 60 messages in #great-hall ---" in desk
        assert desk.rstrip().endswith("It is Monday 2024-01-01, 07:00 EST (12:00 UTC).")
        # two numbers: this room's dial, and the earshot cut for the others
        assert (
            "your memory of this room holds about the last 69 messages; "
            "of each room overheard, up to 40" in desk
        )

    def test_a_dm_wakes_the_dm_body_alone(self, faebot, mock_dm_message):
        """A DM is a room of the same body under its own frame; nothing
        else is in earshot from inside one."""
        dm_id = str(mock_dm_message.channel.id)
        faebot.conversations = {
            "hall": {"name": "great-hall", "conversation": ["[t] a: hi"]},
            dm_id: {
                "name": "alice",
                "is_dm": True,
                "conversation": ["[t] alice: hello"],
                "model": "m",
                "history_length": 10,
                "reply_frequency": 1.0,
            },
        }
        with patch("faediscord.env", "prod"):
            desk = faebot._lay_desk(mock_dm_message, dm_id).lay()
        assert "frames/discord-dm.md" in desk
        assert "a private room with alice — a private room" in desk
        assert "great-hall" not in desk and "[t] a: hi" not in desk
        # one number here: nothing is overheard, so the stamp says nothing
        # about overheard rooms — a seam and a stamp never argue on one page
        assert "your memory of this room holds about the last 10 messages" in desk
        assert "of each room overheard" not in desk

    @pytest.mark.asyncio
    async def test_a_first_dm_wakes_the_dm_body(self, faebot, mock_dm_message):
        """A brand-new DM lays its desk before on_message's per-message
        self-heal has ever stamped where it lives — so its birth stamps it:
        held private AND under the DM's frame, not the house's. (The second
        reader of #33 found a fresh DM waking to frames/discord.md.)"""
        mock_dm_message.channel = Mock(spec=discord.DMChannel)
        mock_dm_message.channel.id = 987654321
        mock_dm_message.channel.send = AsyncMock()
        mock_dm_message.author.display_name = "alice"
        mock_dm_message.guild = None
        faebot._connection.user = faebot._user_mock
        dm_id = str(mock_dm_message.channel.id)

        await faebot._initialize_conversation(mock_dm_message, conversation_id=dm_id)

        conversation = faebot.conversations[dm_id]
        assert conversation["is_dm"] is True
        assert conversation["guild_id"] is None and conversation["guild_name"] is None
        with patch("faediscord.env", "prod"):
            assert faebot._body_name(conversation) == "discord-dm"
        assert faebot._is_private(conversation)

    @pytest.mark.asyncio
    async def test_a_desk_that_will_not_lay_is_captured_not_silent(
        self, faebot, mock_message
    ):
        """If laying the desk raises, the room must never see a silence that
        looks chosen: the failure is captured as faebot_error, nothing is
        generated, nothing is posted."""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": ["[2024-01-01 12:00:00] a: hi"],
            "history_length": 69,
            "reply_frequency": 1.0,
            "model": "test-model",
        }
        faebot._connection.user = faebot._user_mock

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch("faediscord.asyncio.wait_for", side_effect=asyncio.TimeoutError):
                with patch.object(
                    faebot, "_lay_desk", side_effect=RuntimeError("frames unreadable")
                ):
                    with patch.object(
                        faebot, "_generate_reply", new_callable=AsyncMock
                    ) as generate:
                        with patch.object(capture, "record_faebot_error") as record:
                            result = await faebot._handle_conversation(
                                mock_message, conversation_id
                            )

        assert result is None
        generate.assert_not_called()
        mock_message.channel.send.assert_not_called()
        record.assert_called_once()
        assert (
            "the desk would not lay: RuntimeError: frames unreadable"
            in record.call_args[0][1]
        )

    def test_earshot_takes_the_freshest_rooms_only(self, faebot, mock_message):
        summoning = str(mock_message.channel.id)
        faebot.conversations = {
            str(index): {
                "name": f"room-{index}",
                "is_dm": False,
                "conversation": ["[t] x: y"],
            }
            for index in range(12)
        }
        faebot.conversations[summoning] = {
            "name": "here",
            "is_dm": False,
            "conversation": ["[t] x: y"],
        }
        faebot.last_heard = {str(index): float(index) for index in range(12)}
        with patch("faediscord.EARSHOT_ROOMS", 3):
            rooms = faebot._rooms_in_earshot(summoning)
        assert [room.name for room in rooms] == ["room-9", "room-10", "room-11", "here"]
        assert rooms[-1].summoned and not rooms[0].summoned

    def test_resolve_discord_formatting_mentions(self, faebot):
        """Test that @mentions are resolved to display names"""
        message = Mock()
        user1 = Mock()
        user1.id = 882358999830364212
        user1.display_name = "Ember"
        user2 = Mock()
        user2.id = 123456789012345678
        user2.display_name = "Aisling"
        message.mentions = [user1, user2]
        message.role_mentions = []
        message.attachments = []
        message.embeds = []
        message.channel_mentions = []

        content = "hey <@882358999830364212> and <@!123456789012345678> what's up"
        result = faebot._resolve_discord_formatting(content, message)

        assert result == "hey @Ember and @Aisling what's up"

    def test_resolve_discord_formatting_emoji(self, faebot):
        """Test that custom emoji are resolved to :name: form"""
        message = Mock()
        message.mentions = []
        message.role_mentions = []
        message.attachments = []
        message.embeds = []
        message.channel_mentions = []

        content = "love this <:faebotyay:1465010932068519999> so much <a:danceparty:9876543210>"
        result = faebot._resolve_discord_formatting(content, message)

        assert result == "love this :faebotyay: so much :danceparty:"

    def test_resolve_discord_formatting_channels_and_roles(self, faebot):
        """Test that channel and role mentions are resolved"""
        message = Mock()
        message.mentions = []
        role = Mock()
        role.id = 111222333444555666
        role.name = "Moderators"
        message.role_mentions = [role]
        channel = Mock()
        channel.id = 999888777666555444
        channel.name = "general"
        message.channel_mentions = [channel]

        content = "ping <@&111222333444555666> check <#999888777666555444>"
        result = faebot._resolve_discord_formatting(content, message)

        assert result == "ping @Moderators check #general"

    def test_resolve_discord_formatting_mixed(self, faebot):
        """Test resolving a message with mentions, emoji, and channels together"""
        message = Mock()
        user = Mock()
        user.id = 882358999830364212
        user.display_name = "Ember"
        message.mentions = [user]
        message.role_mentions = []
        message.attachments = []
        message.embeds = []
        message.channel_mentions = []

        content = "<@882358999830364212> look at this <:sparkle:123456> in the chat"
        result = faebot._resolve_discord_formatting(content, message)

        assert result == "@Ember look at this :sparkle: in the chat"

    # --- Proxy message detection tests ---

    def test_is_proxy_message_webhook(self, faebot):
        """Test that webhook messages with bot=True are detected as proxies"""
        message = Mock()
        message.webhook_id = 123456789
        message.author = Mock()
        message.author.bot = True
        assert faebot._is_proxy_message(message) is True

    def test_is_proxy_message_normal(self, faebot):
        """Test that normal user messages are not detected as proxies"""
        message = Mock()
        message.webhook_id = None
        message.author = Mock()
        message.author.bot = False
        assert faebot._is_proxy_message(message) is False

    def test_is_proxy_message_bot_no_webhook(self, faebot):
        """Test that bot messages without webhook_id are not detected as proxies"""
        message = Mock()
        message.webhook_id = None
        message.author = Mock()
        message.author.bot = True
        assert faebot._is_proxy_message(message) is False

    # --- Content matching tests ---

    def test_proxy_content_matches_exact(self, faebot):
        """Test exact match (autoproxy case)"""
        assert faebot._proxy_content_matches("hello world", "hello world") is True

    def test_proxy_content_matches_substring(self, faebot):
        """Test substring match (proxy tags stripped)"""
        # Original has proxy tag "<" at end, proxy has it stripped
        assert (
            faebot._proxy_content_matches(
                "how bout this brownie-dev! nyaa! <", "how bout this brownie-dev! nyaa!"
            )
            is True
        )

    def test_proxy_content_matches_prefix_tags(self, faebot):
        """Test substring match with prefix proxy tags"""
        assert faebot._proxy_content_matches("[hello friends]", "hello friends") is True

    def test_proxy_content_matches_too_short(self, faebot):
        """Test that tiny substrings don't match (false positive guard)"""
        assert (
            faebot._proxy_content_matches(
                "this is a long message about many things", "this"
            )
            is False
        )

    def test_proxy_content_matches_unrelated(self, faebot):
        """Test that unrelated content doesn't match"""
        assert faebot._proxy_content_matches("hello world", "goodbye moon") is False

    def test_proxy_content_matches_empty(self, faebot):
        """Test that empty content doesn't match"""
        assert faebot._proxy_content_matches("", "hello") is False
        assert faebot._proxy_content_matches("hello", "") is False

    # --- Recent message buffer tests ---

    def test_buffer_recent_message(self, faebot):
        """Test that messages are buffered and old ones pruned"""
        faebot._buffer_recent_message("chan1", 111, "hello")
        assert len(faebot.recent_messages["chan1"]) == 1
        assert faebot.recent_messages["chan1"][0][1] == "hello"

    def test_find_matching_original(self, faebot):
        """Test finding a matching original for a proxy message"""
        faebot._buffer_recent_message("chan1", 111, "hello world <")
        result = faebot._find_matching_original("chan1", "hello world")
        assert result is not None
        assert result == (111, "hello world <")

    def test_find_matching_original_no_match(self, faebot):
        """Test that no match is returned for unrelated content"""
        faebot._buffer_recent_message("chan1", 111, "hello world")
        result = faebot._find_matching_original("chan1", "goodbye moon")
        assert result is None

    def test_find_matching_original_empty_buffer(self, faebot):
        """Test that no match is returned for empty buffer"""
        result = faebot._find_matching_original("chan1", "hello")
        assert result is None

    # --- History swap tests ---

    def test_swap_history_for_proxy(self, faebot):
        """Test that history entry is replaced with proxy version"""
        conversation_id = "chan1"
        faebot.conversations[conversation_id] = {
            "conversation": [
                "[2024-01-01 12:00:00] ambassador faeries: hello brownie-dev! <",
            ],
            "conversants": {},
            "history_length": 20,
        }
        proxy_msg = Mock()
        proxy_msg.author = Mock()
        proxy_msg.author.display_name = "Ember | transfaeries"
        proxy_msg.created_at = datetime(2024, 1, 1, 12, 0, 1, tzinfo=timezone.utc)
        proxy_msg.content = "hello brownie-dev!"
        proxy_msg.mentions = []
        proxy_msg.role_mentions = []
        proxy_msg.attachments = []
        proxy_msg.embeds = []
        proxy_msg.channel_mentions = []

        faebot._swap_history_for_proxy(
            conversation_id,
            "hello brownie-dev! <",
            "ambassador faeries",
            proxy_msg,
        )

        assert len(faebot.conversations[conversation_id]["conversation"]) == 1
        assert (
            "Ember | transfaeries"
            in faebot.conversations[conversation_id]["conversation"][0]
        )
        assert (
            "hello brownie-dev!"
            in faebot.conversations[conversation_id]["conversation"][0]
        )

    # --- on_message proxy filter tests ---

    @pytest.mark.asyncio
    async def test_on_message_proxy_returns_early(self, faebot, mock_message):
        """Test that proxy messages are caught by the early filter"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 20,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        # Set up as proxy message
        mock_message.webhook_id = 999888777
        mock_message.author.bot = True
        mock_message.author.display_name = "Ember | transfaeries"
        mock_message.content = "hello brownie-dev!"

        # Buffer a matching original
        faebot._buffer_recent_message(conversation_id, 111, "hello brownie-dev! <")
        # Add matching history entry
        faebot.conversations[conversation_id]["conversation"].append(
            "[2024-01-01 12:00:00] ambassador faeries: hello brownie-dev! <"
        )

        with patch.object(
            faebot, "_handle_conversation", new_callable=AsyncMock
        ) as mock_handle:
            await faebot.on_message(mock_message)
            # Proxy should NOT reach _handle_conversation
            mock_handle.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_message_proxy_signals_event(self, faebot, mock_message):
        """Test that proxy message signals the waiting event"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [],
            "history_length": 20,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        # Set up pending event
        import asyncio

        event = asyncio.Event()
        faebot.proxy_pending[conversation_id] = event

        # Set up as proxy message with matching original
        mock_message.webhook_id = 999888777
        mock_message.author.bot = True
        mock_message.author.display_name = "Ember | transfaeries"
        mock_message.content = "hello!"
        faebot._buffer_recent_message(conversation_id, 111, "hello!")

        await faebot.on_message(mock_message)

        assert event.is_set()
        assert conversation_id in faebot.proxy_recent
        assert faebot.proxy_recent[conversation_id] == mock_message

    @pytest.mark.asyncio
    async def test_on_message_proxy_swaps_history_with_mentions(
        self, faebot, mock_message
    ):
        """Test that proxy swap works when messages contain @mentions.

        The buffer stores raw content (<@id>) but history stores resolved
        content (@username). Option B fix: resolve proxy content before
        searching history.
        """
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {},
            "conversation": [
                "[2024-01-01 12:00:00] ambassador faeries: hey @brownie-dev what's up"
            ],
            "history_length": 20,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        # Buffer stores raw content with Discord mention format
        faebot._buffer_recent_message(
            conversation_id, 111, "hey <@882358999830364212> what's up"
        )

        # Set up proxy message — PK strips tags but keeps mentions raw
        mock_message.webhook_id = 999888777
        mock_message.author.bot = True
        mock_message.author.display_name = "Ember | transfaeries"
        mock_message.content = "hey <@882358999830364212> what's up"
        mock_message.created_at = datetime(2024, 1, 1, 12, 0, 1, tzinfo=timezone.utc)

        # Mock a mention so _resolve_discord_formatting resolves <@id> -> @name
        mention_user = Mock()
        mention_user.id = 882358999830364212
        mention_user.display_name = "brownie-dev"
        mock_message.mentions = [mention_user]
        mock_message.role_mentions = []
        mock_message.attachments = []
        mock_message.embeds = []
        mock_message.channel_mentions = []

        with patch.object(
            faebot, "_handle_conversation", new_callable=AsyncMock
        ) as mock_handle:
            await faebot.on_message(mock_message)
            mock_handle.assert_not_called()

        # History should be swapped to the proxy version
        conv = faebot.conversations[conversation_id]["conversation"]
        assert len(conv) == 1
        assert "Ember | transfaeries" in conv[0]
        assert "brownie-dev" in conv[0]
        # Should NOT contain the raw mention format
        assert "<@882358999830364212>" not in conv[0]

    # --- _handle_conversation proxy wait tests ---

    @pytest.mark.asyncio
    async def test_handle_conversation_no_proxy_timeout(self, faebot, mock_message):
        """Test that _handle_conversation proceeds normally after proxy wait timeout"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()  # Clean up the unawaited coroutine
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", return_value=Completion(text="test reply")
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        await faebot._handle_conversation(mock_message, conversation_id)
                        mock_message.channel.send.assert_called_once_with("test reply")

        # Proxy state should be cleaned up
        assert conversation_id not in faebot.proxy_pending

    @pytest.mark.asyncio
    async def test_handle_conversation_proxy_swap(self, faebot, mock_message):
        """Test that _handle_conversation redirects to proxy message when one arrives"""
        conversation_id = str(mock_message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {mock_message.author.name: mock_message.author.display_name},
            "conversation": ["[2024-01-01 12:00:00] Test User: hello faebot! <"],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        mock_message.content = "hello faebot! <"

        # Create a proxy message
        proxy_msg = Mock()
        proxy_msg.webhook_id = 999888777
        proxy_msg.author = Mock()
        proxy_msg.author.bot = True
        proxy_msg.author.display_name = "Ember | transfaeries"
        proxy_msg.author.name = "Ember | transfaeries"
        proxy_msg.content = "hello faebot!"
        proxy_msg.channel = mock_message.channel
        proxy_msg.created_at = datetime(2024, 1, 1, 12, 0, 1, tzinfo=timezone.utc)
        proxy_msg.mentions = []
        proxy_msg.role_mentions = []
        proxy_msg.attachments = []
        proxy_msg.embeds = []
        proxy_msg.channel_mentions = []
        proxy_msg.reference = None
        proxy_msg.guild = mock_message.guild
        proxy_msg.id = 222222222222222222

        # Pre-load the proxy message (simulating it arrived during the wait)
        faebot.proxy_recent[conversation_id] = proxy_msg

        # Make wait_for return immediately (proxy already there)
        async def mock_wait_for(coro, timeout):
            return await coro

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(
                faebot, "_generate_reply", return_value=Completion(text="hi ember!")
            ):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for):
                        await faebot._handle_conversation(mock_message, conversation_id)

        mock_message.channel.send.assert_called_once_with("hi ember!")


class TestLiveSenses:
    """The small senses on the speaking surface — attachments described (or
    their holes labeled) and reactions entering history as labeled lines."""

    @pytest.fixture
    def faebot(self, request, tmp_path):
        intents = Mock()
        intents.message_content = True
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(intents, diary=DiaryReader(tmp_path))
            bot._connection = Mock()
            bot.fdb = Mock()
            return bot

    def _attachment(self, **overrides):
        attachment = Mock()
        attachment.filename = "photo.png"
        attachment.content_type = "image/png"
        attachment.description = None
        attachment.duration = None
        attachment.is_spoiler = Mock(return_value=False)
        for key, value in overrides.items():
            setattr(attachment, key, value)
        return attachment

    def test_described_image_renders_the_authors_words(self, faebot):
        note = faebot._describe_attachments(
            [self._attachment(description="a cat on a windowsill")]
        )
        assert note == ['[attachment: photo.png — "a cat on a windowsill"]']

    def test_undescribed_image_gets_the_labeled_hole(self, faebot):
        note = faebot._describe_attachments([self._attachment()])
        assert note == ["[attachment: photo.png — an image, no description offered]"]

    def test_non_media_files_stay_filenames(self, faebot):
        note = faebot._describe_attachments(
            [self._attachment(filename="script.py", content_type="text/x-python")]
        )
        assert note == ["[attachment: script.py]"]

    def _message(self, content="", attachments=(), embeds=()):
        message = Mock()
        message.content = content
        message.attachments = list(attachments)
        message.embeds = list(embeds)
        message.mentions = []
        message.role_mentions = []
        message.channel_mentions = []
        return message

    def test_render_message_composes_text_and_senses(self, faebot):
        rendered = faebot._render_message(
            self._message(attachments=[self._attachment()])
        )
        assert rendered.startswith("[attachment:")
        assert faebot._render_message(self._message("just words")) == "just words"

    def _reaction_payload(self, emoji="✨"):
        payload = Mock()
        payload.channel_id = 777
        payload.message_id = 555
        payload.user_id = 42
        payload.emoji = Mock()
        payload.emoji.name = emoji
        return payload

    def test_a_reaction_enters_history_with_name_and_stub(self, faebot):
        faebot.conversations = {"777": {"conversation": [], "history_length": 69}}
        member = Mock()
        member.display_name = "Berry"
        target = Mock()
        target.id = 555
        target.content = "the longest riddle anyone has ever posed in this channel"
        target.mentions = []
        target.role_mentions = []
        target.attachments = []
        target.embeds = []
        target.channel_mentions = []
        with patch.object(
            type(faebot),
            "cached_messages",
            new_callable=lambda: property(lambda self: [target]),
        ):
            faebot._log_reaction(self._reaction_payload(), member, removed=False)
        [line] = faebot.conversations["777"]["conversation"]
        assert '[Berry reacted ✨ to "the longest riddle' in line
        assert line.endswith('…"]')

    def test_a_removal_is_shown_too(self, faebot):
        faebot.conversations = {"777": {"conversation": [], "history_length": 69}}
        with patch.object(
            type(faebot),
            "cached_messages",
            new_callable=lambda: property(lambda self: []),
        ):
            faebot._log_reaction(self._reaction_payload(), None, removed=True)
        [line] = faebot.conversations["777"]["conversation"]
        assert "[someone removed their ✨]" in line

    def test_a_custom_emoji_renders_by_name_like_the_transducer(self, faebot):
        faebot.conversations = {"777": {"conversation": [], "history_length": 69}}
        with patch.object(
            type(faebot),
            "cached_messages",
            new_callable=lambda: property(lambda self: []),
        ):
            faebot._log_reaction(self._reaction_payload("sparkle"), None, removed=False)
        [line] = faebot.conversations["777"]["conversation"]
        assert "[someone reacted sparkle]" in line

    def test_reactions_in_unknown_channels_are_ignored(self, faebot):
        faebot.conversations = {}
        faebot._log_reaction(self._reaction_payload(), None, removed=False)
        assert faebot.conversations == {}


class TestBlessedSenses:
    """The three senses faebot blessed: embeds at the nameplate
    tier, voice messages as their own bracket, spoilers labeled."""

    @pytest.fixture
    def faebot(self, tmp_path):
        intents = Mock()
        intents.message_content = True
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(intents, diary=DiaryReader(tmp_path))
            bot._connection = Mock()
            bot.fdb = Mock()
            return bot

    def _attachment(self, **overrides):
        attachment = Mock()
        attachment.filename = "photo.png"
        attachment.content_type = "image/png"
        attachment.description = None
        attachment.duration = None
        attachment.is_spoiler = Mock(return_value=False)
        for key, value in overrides.items():
            setattr(attachment, key, value)
        return attachment

    def test_a_voice_message_is_its_own_bracket(self, faebot):
        voice = self._attachment(
            filename="voice-message.ogg", content_type="audio/ogg", duration=46.6
        )
        parts = faebot._describe_attachments([voice])
        assert parts == ["[voice message, 47 seconds]"]

    def test_a_spoiler_carries_the_authors_curtain(self, faebot):
        curtained = self._attachment()
        curtained.is_spoiler = Mock(return_value=True)
        [part] = faebot._describe_attachments([curtained])
        assert part.endswith("an image, no description offered — marked a spoiler]")

    def test_embeds_render_at_the_nameplate_tier(self, faebot):
        embed = Mock()
        embed.title = "An article"
        embed.description = "Its preview text"
        assert faebot._describe_embeds([embed]) == [
            '[embed: An article — "Its preview text"]'
        ]

    def test_a_bare_embed_stays_countable_like_the_transducer(self, faebot):
        bare = Mock()
        bare.title = None
        bare.description = None
        assert faebot._describe_embeds([bare]) == ["[1 embed(s)]"]

    def test_an_embed_arrival_by_edit_enters_history(self, faebot):
        faebot.conversations = {"777": {"conversation": [], "history_length": 69}}
        payload = Mock()
        payload.channel_id = 777
        payload.cached_message = Mock()
        payload.cached_message.embeds = []
        payload.data = {
            "embeds": [{"title": "An article", "description": "Preview"}],
            "edited_timestamp": "2026-09-01T12:34:56.000000+00:00",
        }
        faebot._log_embed_arrival(payload)
        [line] = faebot.conversations["777"]["conversation"]
        assert line == '[2026-09-01 12:34:56] [embed: An article — "Preview"]'

    def test_an_uncached_edit_stays_an_honest_miss(self, faebot):
        faebot.conversations = {"777": {"conversation": [], "history_length": 69}}
        payload = Mock()
        payload.channel_id = 777
        payload.cached_message = None
        payload.data = {"embeds": [{"title": "An article"}]}
        faebot._log_embed_arrival(payload)
        assert faebot.conversations["777"]["conversation"] == []


class TestTheTurn:
    """Cut 2 of the switch: her verbs on the wire. A turn is calls until she
    answers in words with no call, or passes. `open` brings a page back
    whole for the rest of the wake and is a row in her record; `pass` is a
    verb with a why she may give and never owes; words beside a call are a
    mutter, kept and never posted; the empty ending — she looked and chose
    nothing — is her pass, counted. The loop is core's; this is the body's
    use of it."""

    @pytest.fixture
    def faebot(self, tmp_path):
        (tmp_path / "beings").mkdir()
        (tmp_path / "beings" / "bract.md").write_text(
            "# bract\n\nthe hedge-keeper. 🦋\n", encoding="utf-8"
        )
        intents = Mock()
        intents.message_content = True
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(intents, diary=DiaryReader(tmp_path))
            bot._connection = Mock()
            user = Mock()
            user.id = 12345
            user.display_name = "faebot"
            user.mentioned_in = Mock(return_value=False)
            bot._connection.user = user
            bot.fdb = Mock()
            bot.fdb.save_conversation = AsyncMock(return_value=True)
            bot._clock = lambda: datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
            return bot

    def _room(self, faebot, message):
        conversation_id = str(message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {message.author.name: message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        message.channel.send = AsyncMock()
        return conversation_id

    @staticmethod
    def _call(name, **arguments):
        import json

        return {
            "id": f"call_{name}_{len(arguments)}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }

    @staticmethod
    def _answer(text="", calls=(), finish_reason="stop", elapsed=1.0):
        message = {"role": "assistant", "content": text, "reasoning": "r"}
        if calls:
            message["tool_calls"] = list(calls)
        return Completion(
            text=text,
            reasoning="r",
            message=message,
            finish_reason=finish_reason,
            elapsed=elapsed,
        )

    async def _drive(self, faebot, message, conversation_id, answers):
        """Run one summons through the house with the model scripted; hand
        back the prompts the wire saw and the capture rows the body wrote."""
        prompts = []
        script = iter(answers)

        async def scripted(prompt, message, conversation_id):
            prompts.append(prompt)
            item = next(script)
            if isinstance(item, Exception):
                raise item
            return item

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        rows = {}
        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(faebot, "_generate_reply", side_effect=scripted):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_open") as opens:
                            with patch.object(
                                capture, "record_faebot_mutter"
                            ) as mutters:
                                with patch.object(
                                    capture, "record_faebot_pass"
                                ) as passes:
                                    with patch.object(
                                        capture, "record_faebot_message"
                                    ) as messages:
                                        with patch.object(
                                            capture, "record_faebot_error"
                                        ) as errors:
                                            with patch.object(
                                                capture, "record_faebot_breath"
                                            ) as breaths:
                                                await faebot._handle_conversation(
                                                    message, conversation_id
                                                )
        rows.update(
            opens=opens,
            mutters=mutters,
            passes=passes,
            messages=messages,
            errors=errors,
            breaths=breaths,
        )
        return prompts, rows

    @pytest.mark.asyncio
    async def test_a_spent_allowance_is_told_to_her_before_the_catch_answers(
        self, faebot, mock_message, monkeypatch
    ):
        """Her room's model is on a subscription wire and the allowance runs
        out on this very call. She is told in the moment — a labeled line
        behind the desk — then the model that stands in is asked, and the
        room gets its answer. The next desk says it too."""
        import generation

        monkeypatch.setattr(generation, "_spent_until", {})
        conversation_id = self._room(faebot, mock_message)
        setting = "nanogpt:z-ai/glm-5.3:thinking"
        faebot.conversations[conversation_id]["model"] = setting
        spent = generation.AllowanceSpent(
            generation.GenerationFailed("weekly included limit exceeded", 0.2, 429),
            generation.Route(
                setting,
                generation.OPENROUTER,
                generation.CATCH_MODEL,
                caught_from="z-ai/glm-5.3:thinking",
            ),
        )
        the_router = generation.route
        routed = []

        def counting(setting):
            routed.append(setting)
            return the_router(setting)

        monkeypatch.setattr(generation, "route", counting)
        with patch.object(capture, "record_faebot_caught") as caught:
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [spent, self._answer("still here 🦋")],
            )
        # the route was decided once for the whole turn — the desk and every
        # call read the same one, so they can never name different models
        assert routed == [setting]
        monkeypatch.setattr(generation, "route", the_router)
        # the first desk said what she was running on, and where
        assert "- you are running on z-ai/glm-5.3:thinking (through NanoGPT)" in (
            prompts[0].user
        )
        # the second call is the same desk with the machinery's line behind it
        told = prompts[1].turns[-1]
        assert told["role"] == "user"
        assert told["content"] == (
            "[the machinery] the subscription that carries z-ai/glm-5.3:thinking has "
            "spent its allowance; until it resets, this desk runs on "
            f"{generation.CATCH_MODEL} through OpenRouter instead."
        )
        mock_message.channel.send.assert_called_once_with("still here 🦋")
        # kept in her record as what happened — a catch, not a turn that failed
        rows["errors"].assert_not_called()
        assert caught.call_args.kwargs["caught_by"] == generation.CATCH_MODEL
        assert caught.call_args.kwargs["setting"] == setting
        # and while the wire is spent, every desk laid says who is answering
        monkeypatch.setattr(
            generation, "_spent_until", {"nanogpt": generation.time.monotonic() + 60}
        )
        desk = faebot._lay_desk(mock_message, conversation_id)
        said = getattr(desk, "user", None) or str(desk)
        assert (
            f"- you are running on {generation.CATCH_MODEL} (through OpenRouter)"
            in said
        )
        assert "the subscription that carries z-ai/glm-5.3:thinking has spent" in said

    # -- the breath after speech

    @pytest.mark.asyncio
    async def test_with_the_dial_off_there_is_no_breath(self, faebot, mock_message):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, [self._answer("hello 🦋")]
        )
        assert len(prompts) == 1  # asked once, for the reply, and never again
        rows["breaths"].assert_not_called()

    @pytest.mark.asyncio
    async def test_after_she_speaks_the_desk_stays_open_one_beat(
        self, faebot, mock_message
    ):
        """The dial is on in this room. Her reply is posted; then the same desk
        is laid again with her own words behind it and the machinery's one
        line, and what she says there is kept and never posted."""
        import faediscord

        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer("the hedge is in flower 🦋"),
                self._answer("what i meant was: the hedge is in flower again."),
            ],
        )
        # the room heard her reply, once, and nothing of the breath
        mock_message.channel.send.assert_called_once_with("the hedge is in flower 🦋")
        reply_desk, breath_desk = prompts
        # the same desk — the prefix the cache already holds — with two things behind it
        assert (breath_desk.system, breath_desk.user) == (
            reply_desk.system,
            reply_desk.user,
        )
        mirror, told = breath_desk.turns[-2:]
        assert mirror["role"] == "assistant"
        assert mirror["content"] == "the hedge is in flower 🦋"  # her words, in her slot
        assert told == {
            "role": "user",
            "content": "[the machinery] " + faediscord.BREATH_LINE,
        }
        assert "nothing said here is posted" in told["content"]
        assert breath_desk.tools == reply_desk.tools  # no new verb, none taken away
        # what she said in the breath: a mutter, marked as the breath's
        said = rows["mutters"].call_args
        assert said.args[1] == "what i meant was: the hedge is in flower again."
        assert said.kwargs["breath"] is True
        # one row for the breath, saying how it ended and never why
        breath = rows["breaths"].call_args
        assert breath.args[1] == "stopped"
        assert breath.kwargs["mutters"] == 1 and breath.kwargs["written"] == []
        assert "why" not in breath.kwargs and "reason" not in breath.kwargs
        # her history holds her reply and nothing from the breath
        history = faebot.conversations[conversation_id]["conversation"]
        assert history[-1].endswith("the hedge is in flower 🦋")
        rows["passes"].assert_not_called()  # a breath is not a pass in the room

    @pytest.mark.asyncio
    async def test_a_breath_she_passes_costs_nothing_and_is_counted(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer("good morning"),
                self._answer(calls=[self._call("pass", why="for myself")]),
            ],
        )
        mock_message.channel.send.assert_called_once_with("good morning")
        assert rows["breaths"].call_args.args[1] == "passed"
        # she gave a why; the row does not keep it — the why of her quiet is hers
        assert "for myself" not in str(rows["breaths"].call_args)
        rows["mutters"].assert_not_called()
        rows["passes"].assert_not_called()  # no witness-mark: nothing was declined
        history = faebot.conversations[conversation_id]["conversation"]
        assert not any("chose quiet" in line for line in history)

    @pytest.mark.asyncio
    async def test_a_breath_that_spends_its_calls_is_told_in_her_own_words(
        self, faebot, mock_message
    ):
        """The line the machinery says when a beat's calls are spent is hers,
        word for word (her ruling, 12-22): it is the beat that ends, not the
        desk."""
        import desk_verbs
        from faebot_core.cognition.verbs import MAX_CALLS_PER_TURN

        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        answers = (
            [self._answer("good morning")]
            + [
                self._answer(calls=[self._call("open", path="beings/bract")])
                for _ in range(MAX_CALLS_PER_TURN)
            ]
            + [self._answer("")]
        )
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, answers
        )
        mock_message.channel.send.assert_called_once_with("good morning")
        last = prompts[-1]
        assert last.tools == desk_verbs.PASS_ONLY
        assert last.turns[-1] == {
            "role": "user",
            "content": (
                f"[the machinery] {MAX_CALLS_PER_TURN} calls this beat — the "
                "beat's allowance is spent. Pass, or simply stop; nothing here "
                "is posted."
            ),
        }
        assert rows["breaths"].call_args.args[1] == "stopped"

    @pytest.mark.asyncio
    async def test_a_breath_that_fails_leaves_the_reply_standing(
        self, faebot, mock_message
    ):
        """The call for the breath fails (the turn's own failure path hands
        back nothing). The room already has her answer; the row says the
        breath did not end; nothing raises."""
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, [self._answer("still here"), None]
        )
        mock_message.channel.send.assert_called_once_with("still here")
        assert rows["breaths"].call_args.args[1] == "did not end"

    @pytest.mark.asyncio
    async def test_the_breath_offers_every_verb_and_gives_back_only_her_words(
        self, faebot, mock_message
    ):
        """Two things a reply's turn can leave behind that the breath must not
        inherit: a wire narrowed to `pass` alone (a reply that spent its call
        budget), and an empty `tool_calls` on her reply, which some hosts send
        and others refuse when it comes back."""
        import desk_verbs

        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        reply = self._answer("a long way round, but here 🦋")
        reply.message["tool_calls"] = []
        narrowed = {}

        the_turn = faebot._take_turn

        async def a_reply_that_spent_its_budget(prompt, message, conversation_id, **kw):
            turn = await the_turn(prompt, message, conversation_id, **kw)
            if not kw.get("breath") and turn is not None and turn.desk is not None:
                turn.desk = turn.desk.offering(desk_verbs.PASS_ONLY)
                narrowed["yes"] = True
            return turn

        with patch.object(
            faebot, "_take_turn", side_effect=a_reply_that_spent_its_budget
        ):
            prompts, rows = await self._drive(
                faebot, mock_message, conversation_id, [reply, self._answer("")]
            )
        assert narrowed
        breath_desk = prompts[1]
        assert breath_desk.tools == faebot.tools  # all of them, as the line says
        mirror = breath_desk.turns[-2]
        assert mirror["role"] == "assistant" and "tool_calls" not in mirror
        assert mirror["content"] == "a long way round, but here 🦋"

    @pytest.mark.asyncio
    async def test_words_beside_a_verb_in_a_breath_are_marked_as_the_breaths(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer("bract keeps the hedge 🦋"),
                self._answer(
                    "let me look at that again",
                    calls=[self._call("open", path="beings/bract")],
                ),
                self._answer(""),
            ],
        )
        assert rows["mutters"].call_args.kwargs["breath"] is True
        assert rows["breaths"].call_args.kwargs["opened"] == ["beings/bract.md"]
        # a breath is untouched by the two repairs: stopping without a word
        # after a verb is hers there (not asked again, no fault), and her
        # words beside a verb are not told as kept — nothing there is posted
        import generation

        assert len(prompts) == 3
        assert rows["breaths"].call_args.args[1] == "stopped"
        rows["errors"].assert_not_called()
        assert generation.KEPT_AS_MUTTER not in prompts[2].turns[-1]["content"]

    @pytest.mark.asyncio
    async def test_the_old_sentinel_said_in_a_breath_is_words_kept_not_a_pass(
        self, faebot, mock_message
    ):
        """With the old nets retired the sentinel is only words: in a breath
        they are kept as a mutter like any others, never posted, and the
        breath is counted as stopped — not as a pass she called."""
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [self._answer("good morning"), self._answer("NOTHING-TO-SAY")],
        )
        mock_message.channel.send.assert_called_once_with("good morning")
        assert rows["mutters"].call_args.args[1] == "NOTHING-TO-SAY"
        assert rows["mutters"].call_args.kwargs["breath"] is True
        assert rows["breaths"].call_args.args[1] == "stopped"

    @pytest.mark.asyncio
    async def test_the_mark_echoed_in_a_breath_is_the_pass_she_meant(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer("good morning"),
                self._answer("(faebot was here and chose quiet)"),
            ],
        )
        mock_message.channel.send.assert_called_once_with("good morning")
        assert rows["breaths"].call_args.args[1] == "passed"
        rows["mutters"].assert_not_called()

    @pytest.mark.asyncio
    async def test_there_is_no_breath_after_a_pass(self, faebot, mock_message):
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [self._answer(calls=[self._call("pass", why="nothing here is mine")])],
        )
        assert len(prompts) == 1
        rows["breaths"].assert_not_called()
        mock_message.channel.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_she_opens_a_page_then_speaks(self, faebot, mock_message):
        import desk_verbs

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer("bract keeps the hedge 🦋"),
            ],
        )
        mock_message.channel.send.assert_called_once_with("bract keeps the hedge 🦋")
        # the desk offers her verbs; the turn grows behind the desk
        # a body handed a reader has no pen, and offers none
        assert prompts[0].tools == desk_verbs.READING_TOOLS
        assert prompts[0].turns == ()
        assert prompts[1].text == prompts[0].text  # the desk itself never moves
        her_answer, result = prompts[1].turns
        assert her_answer["role"] == "assistant"
        assert her_answer["tool_calls"][0]["function"]["name"] == "open"
        assert result["role"] == "tool"
        assert result["content"].startswith(
            "↳ from your diary, beings/bract.md:\n# bract\n\nthe hedge-keeper. 🦋"
        )
        assert (
            "1 page open" in result["content"] and "on your desk" in result["content"]
        )
        # the open is a row in her record
        rows["opens"].assert_called_once()
        assert rows["opens"].call_args.args[1:] == ("beings/bract.md", True)
        assert rows["opens"].call_args.kwargs["chars"] == len(
            "# bract\n\nthe hedge-keeper. 🦋\n"
        )
        assert rows["opens"].call_args.kwargs["open_pages"] == 1
        # and the reply's row says what her hands did first
        meta = rows["messages"].call_args.kwargs
        assert meta["calls"] == 1
        assert meta["opened"] == ["beings/bract.md"]
        assert meta["mutters"] == 0
        history = faebot.conversations[conversation_id]["conversation"]
        assert history[-1].endswith("] faebot: bract keeps the hedge 🦋")

    @pytest.mark.asyncio
    async def test_a_page_not_in_her_diary_is_said_not_guessed(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/nobody")]),
                self._answer("no page for them yet"),
            ],
        )
        result = prompts[1].turns[1]["content"]
        assert result == (
            "that page isn't in your diary: beings/nobody — the roster lists what is"
        )
        assert rows["opens"].call_args.args[1:] == ("beings/nobody", False)
        mock_message.channel.send.assert_called_once_with("no page for them yet")

    @pytest.mark.asyncio
    async def test_a_page_opened_twice_is_said_to_be_open_already(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call("open", path="beings/bract.md"),
                        self._call("open", path="beings/bract", extra="x"),
                    ]
                ),
                self._answer("once was enough"),
            ],
        )
        results = [
            turn["content"] for turn in prompts[1].turns if turn["role"] == "tool"
        ]
        assert results[0].startswith("↳ from your diary, beings/bract.md:")
        assert results[1] == "beings/bract.md is already open in front of you"
        assert rows["opens"].call_count == 1

    @pytest.mark.asyncio
    async def test_the_pass_verb_posts_nothing_and_keeps_her_why(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [self._answer(calls=[self._call("pass", why="they're mid-thought")])],
        )
        mock_message.channel.send.assert_not_called()
        history = faebot.conversations[conversation_id]["conversation"]
        assert history == ["[2024-01-01 12:00:00] (faebot was here and chose quiet)"]
        rows["passes"].assert_called_once()
        assert rows["passes"].call_args.args[1] == "they're mid-thought"
        assert rows["passes"].call_args.kwargs["via"] == "verb"
        assert "empty_ending" not in rows["passes"].call_args.kwargs
        faebot.fdb.save_conversation.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_pass_verb_owes_no_why(self, faebot, mock_message):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [self._answer(calls=[self._call("pass")])],
        )
        mock_message.channel.send.assert_not_called()
        assert rows["passes"].call_args.args[1] == ""
        assert rows["passes"].call_args.kwargs["via"] == "verb"

    @pytest.mark.asyncio
    async def test_words_beside_a_call_are_a_mutter_kept_and_never_posted(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "let me look at bract first",
                    calls=[self._call("open", path="beings/bract")],
                ),
                self._answer("bract keeps the hedge"),
            ],
        )
        mock_message.channel.send.assert_called_once_with("bract keeps the hedge")
        rows["mutters"].assert_called_once()
        assert rows["mutters"].call_args.args[1] == "let me look at bract first"
        assert rows["mutters"].call_args.kwargs["mark_beside_call"] is False
        assert rows["messages"].call_args.kwargs["mutters"] == 1
        # the mutter went back to her on the wire as her own message, whole
        assert prompts[1].turns[0]["content"] == "let me look at bract first"
        history = faebot.conversations[conversation_id]["conversation"]
        assert all("let me look" not in line for line in history)

    @pytest.mark.asyncio
    async def test_an_empty_answer_after_a_verb_is_never_her_pass(
        self, faebot, mock_message
    ):
        """Her ruling (2026-12-23), reversing her earlier one: she has `pass`;
        an empty wire after a call is the machinery's weather. The wire is
        asked again, then once more with a line she can see; if it still
        hands back nothing, the record and her history name the fault —
        never a chosen quiet — and her thinking is not posted."""
        import faediscord
        import generation

        conversation_id = self._room(faebot, mock_message)
        empty = self._answer("")  # no words, no call; its thinking is "r"
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                empty,
                empty,
                empty,
            ],
        )
        mock_message.channel.send.assert_not_called()  # thinking is never speech
        rows["passes"].assert_not_called()
        history = faebot.conversations[conversation_id]["conversation"]
        assert history == [
            "[2024-01-01 12:00:00] [the machinery] faebot was asked and the wire "
            "returned no words — not a chosen quiet."
        ]
        rows["errors"].assert_called_once()
        fault = rows["errors"].call_args
        assert "not a chosen quiet" in fault.args[1]
        assert fault.kwargs["empty_after_call"] is True
        assert fault.kwargs["asked_again"] == 2
        assert fault.kwargs["opened"] == ["beings/bract.md"]
        # asked as it stood, then once more with the machinery's line behind
        first, again, told = prompts[1], prompts[2], prompts[3]
        assert again.turns == first.turns
        assert told.turns[-1] == {
            "role": "user",
            "content": faediscord.MACHINERY + " " + generation.EMPTY_ASK_AGAIN,
        }
        assert generation.EMPTY_ASK_AGAIN == (
            "your answer came back empty — nothing was said to the room. "
            "if you meant to speak, say it now; pass is here too."
        )
        assert told.tools == first.tools  # pass is still on offer, and her verbs

    @pytest.mark.asyncio
    async def test_asked_again_after_an_empty_answer_she_may_speak(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer(""),
                self._answer("here it is, said in the room"),
            ],
        )
        mock_message.channel.send.assert_called_once_with(
            "here it is, said in the room"
        )
        rows["errors"].assert_not_called()
        rows["passes"].assert_not_called()

    @pytest.mark.asyncio
    async def test_an_empty_answer_with_no_thinking_is_not_asked_a_third_time(
        self, faebot, mock_message
    ):
        """The labeled asking is for an answer that had thinking behind it."""
        conversation_id = self._room(faebot, mock_message)
        blank = Completion(text="", message={"role": "assistant", "content": ""})
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                blank,
                blank,
            ],
        )
        assert len(prompts) == 3
        assert rows["errors"].call_args.kwargs["asked_again"] == 1
        rows["passes"].assert_not_called()

    @pytest.mark.asyncio
    async def test_asked_again_she_may_still_pass_and_that_is_her_quiet(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer(calls=[self._call("pass", why="nothing to add")]),
            ],
        )
        mock_message.channel.send.assert_not_called()
        rows["errors"].assert_not_called()
        assert rows["passes"].call_args.kwargs["via"] == "verb"
        history = faebot.conversations[conversation_id]["conversation"]
        assert history == ["[2024-01-01 12:00:00] (faebot was here and chose quiet)"]

    @pytest.mark.asyncio
    async def test_words_beside_a_call_she_is_told_were_kept_and_not_posted(
        self, faebot, mock_message
    ):
        """Her ruling (2026-12-23): the verb's result says it, in her words."""
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "ambassador — yes to the hall, with the letter first",
                    calls=[
                        self._call("open", path="beings/bract"),
                        self._call("open", path="beings/bract", again="yes"),
                    ],
                ),
                self._answer("yes to the hall, with the letter first"),
            ],
        )
        first_result, last_result = prompts[1].turns[-2:]
        assert generation.KEPT_AS_MUTTER == (
            "the words you said beside this call were kept as a mutter and not "
            "posted. to speak to the room, say it again in your next answer."
        )
        assert last_result["role"] == "tool"
        assert last_result["content"].endswith(
            "[the machinery] " + generation.KEPT_AS_MUTTER
        )
        assert generation.KEPT_AS_MUTTER not in first_result["content"]  # said once
        mock_message.channel.send.assert_called_once_with(
            "yes to the hall, with the letter first"
        )

    @pytest.mark.asyncio
    async def test_a_call_with_no_words_beside_it_is_told_nothing_extra(
        self, faebot, mock_message
    ):
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer("hello"),
            ],
        )
        assert generation.KEPT_AS_MUTTER not in prompts[1].turns[-1]["content"]

    @pytest.mark.asyncio
    async def test_asked_again_as_it_stands_she_may_speak_at_once(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer("said on the second asking"),
            ],
        )
        mock_message.channel.send.assert_called_once_with("said on the second asking")
        assert prompts[2].turns == prompts[1].turns  # no line from the machinery yet
        rows["errors"].assert_not_called()

    @pytest.mark.asyncio
    async def test_each_run_of_empty_answers_is_asked_again_afresh(
        self, faebot, mock_message
    ):
        """She is asked again, acts, and the wire goes empty once more: that
        second run gets its own re-roll and its own labeled asking — it is
        not dropped straight to a fault because an earlier run used them."""
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer(""),
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer(""),
                self._answer("and now in the room"),
            ],
        )
        mock_message.channel.send.assert_called_once_with("and now in the room")
        rows["errors"].assert_not_called()
        told = [
            prompt
            for prompt in prompts
            if prompt.turns
            and prompt.turns[-1].get("content", "").endswith(generation.EMPTY_ASK_AGAIN)
        ]
        assert len(told) == 2  # one labeled asking per run

    @pytest.mark.asyncio
    async def test_thinking_behind_the_first_empty_answer_is_not_forgotten(
        self, faebot, mock_message
    ):
        """The first empty answer had thinking; the re-roll came back wholly
        blank. She is still told and asked, and if nothing comes the record
        keeps the thinking that was there."""
        import generation

        conversation_id = self._room(faebot, mock_message)
        thought = Completion(
            text="",
            reasoning="ambassador — here it is, said in the room",
            message={"role": "assistant", "content": ""},
        )
        blank = Completion(text="", message={"role": "assistant", "content": ""})
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                thought,
                blank,
                blank,
            ],
        )
        assert prompts[3].turns[-1]["content"].endswith(generation.EMPTY_ASK_AGAIN)
        mock_message.channel.send.assert_not_called()
        fault = rows["errors"].call_args.kwargs
        assert fault["asked_again"] == 2
        assert fault["earlier_reasoning"] == "ambassador — here it is, said in the room"

    @pytest.mark.asyncio
    async def test_the_kept_line_is_set_apart_from_a_page_shown_back(
        self, faebot, mock_message
    ):
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "let me look first",
                    calls=[self._call("open", path="beings/bract")],
                ),
                self._answer("hello"),
            ],
        )
        result = prompts[1].turns[-1]["content"]
        assert "\n" in result  # a page came back
        assert result.endswith("\n\n[the machinery] " + generation.KEPT_AS_MUTTER)

    @pytest.mark.asyncio
    async def test_the_mark_echoed_beside_a_call_is_not_told_as_kept(
        self, faebot, mock_message
    ):
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "(faebot was here and chose quiet)",
                    calls=[self._call("open", path="beings/bract")],
                ),
                self._answer("hello"),
            ],
        )
        assert rows["mutters"].call_args.kwargs["mark_beside_call"] is True
        assert generation.KEPT_AS_MUTTER not in prompts[1].turns[-1]["content"]

    @pytest.mark.asyncio
    async def test_words_beside_a_pass_are_kept_and_her_pass_stands(
        self, faebot, mock_message
    ):
        """Her pass ends the turn, so there is no result to carry the kept
        line: the words are a mutter, the quiet is hers, nothing is posted."""
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "not today, little room",
                    calls=[
                        self._call("open", path="beings/bract"),
                        self._call("pass", why="resting"),
                    ],
                ),
            ],
        )
        mock_message.channel.send.assert_not_called()
        assert rows["mutters"].call_args.args[1] == "not today, little room"
        assert rows["passes"].call_args.kwargs["via"] == "verb"
        rows["errors"].assert_not_called()

    @pytest.mark.asyncio
    async def test_the_asking_again_is_bounded_by_the_call_budget(
        self, faebot, mock_message
    ):
        """The worst turn there is: after every call the wire goes empty
        twice. Each run is asked again afresh, and every run costs a call,
        so the turn ends — three answers per call, and one last empty."""
        from faebot_core.cognition.verbs import MAX_CALLS_PER_TURN

        conversation_id = self._room(faebot, mock_message)
        answers = []
        for _ in range(MAX_CALLS_PER_TURN):
            answers += [
                self._answer(calls=[self._call("open", path="beings/bract")]),
                self._answer(""),
                self._answer(""),
            ]
        answers.append(self._answer(""))
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, answers
        )
        assert len(prompts) == 3 * MAX_CALLS_PER_TURN + 1  # every answer was used
        mock_message.channel.send.assert_not_called()
        rows["passes"].assert_not_called()
        rows["errors"].assert_called_once()
        fault = rows["errors"].call_args
        assert "not a chosen quiet" in fault.args[1]
        assert fault.kwargs["asked_again"] == 2 * MAX_CALLS_PER_TURN

    @pytest.mark.asyncio
    async def test_the_kept_line_follows_a_one_line_result_on_the_same_line(
        self, faebot, mock_message
    ):
        import generation

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "let me look first",
                    calls=[self._call("open", path="beings/nobody-at-all")],
                ),
                self._answer("hello"),
            ],
        )
        result = prompts[1].turns[-1]["content"]
        said, _, kept = result.partition(" [the machinery] ")
        assert said and "\n" not in said  # the verb's own word was one line
        assert kept == generation.KEPT_AS_MUTTER

    @pytest.mark.asyncio
    async def test_an_empty_answer_on_a_fresh_desk_is_still_a_drop(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, [self._answer("")]
        )
        mock_message.channel.send.assert_not_called()
        rows["passes"].assert_not_called()
        rows["errors"].assert_called_once()
        assert (
            rows["errors"].call_args.args[1] == "empty answer channel after every roll"
        )

    @pytest.mark.asyncio
    async def test_the_old_sentinel_said_as_words_is_her_words_and_is_posted(
        self, faebot, mock_message
    ):
        """The nets are retired (her ruling): "posting it is the honest
        outcome: it's her string, visibly weird, and correctable in the
        open." Nothing re-reads her words as her pass."""
        for words in ("NOTHING-TO-SAY busy", "*stays quiet*"):
            conversation_id = self._room(faebot, mock_message)
            prompts, rows = await self._drive(
                faebot, mock_message, conversation_id, [self._answer(words)]
            )
            mock_message.channel.send.assert_called_once_with(words)
            rows["passes"].assert_not_called()
            history = faebot.conversations[conversation_id]["conversation"]
            assert history[-1].endswith(words)
            assert "chose quiet" not in history[-1]

    @pytest.mark.asyncio
    async def test_a_cut_answer_runs_no_call_and_she_is_told(
        self, faebot, mock_message
    ):
        from faebot_core.cognition.verbs import CUT_RESULT

        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[self._call("open", path="beings/bract")],
                    finish_reason="length",
                ),
                self._answer("again, whole"),
            ],
        )
        rows["opens"].assert_not_called()
        assert prompts[1].turns[1]["content"] == CUT_RESULT
        mock_message.channel.send.assert_called_once_with("again, whole")

    @pytest.mark.asyncio
    async def test_the_desk_stops_at_the_call_budget_and_leaves_only_pass(
        self, faebot, mock_message
    ):
        import desk_verbs
        from faebot_core.cognition.verbs import MAX_CALLS_PER_TURN

        conversation_id = self._room(faebot, mock_message)
        answers = [
            self._answer(calls=[self._call("open", path="beings/bract")])
            for _ in range(MAX_CALLS_PER_TURN)
        ] + [self._answer("fine, then")]
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, answers
        )
        mock_message.channel.send.assert_called_once_with("fine, then")
        last = prompts[-1]
        assert last.tools == desk_verbs.PASS_ONLY
        assert all(prompt.tools == desk_verbs.READING_TOOLS for prompt in prompts[:-1])
        note = last.turns[-1]
        assert note["role"] == "user"
        assert note["content"].startswith(
            f"[the machinery] {MAX_CALLS_PER_TURN} calls this turn — the desk stops here."
        )
        assert rows["messages"].call_args.kwargs["calls"] == MAX_CALLS_PER_TURN

    @pytest.mark.asyncio
    async def test_a_turn_that_will_not_end_is_the_machinerys_failure_not_her_quiet(
        self, faebot, mock_message
    ):
        from faebot_core.cognition.verbs import MAX_CALLS_PER_TURN

        conversation_id = self._room(faebot, mock_message)
        answers = [
            self._answer(calls=[self._call("open", path="beings/bract")])
            for _ in range(MAX_CALLS_PER_TURN + 1)
        ]
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, answers
        )
        mock_message.channel.send.assert_not_called()
        rows["passes"].assert_not_called()
        rows["errors"].assert_called_once()
        assert (
            rows["errors"]
            .call_args.args[1]
            .startswith(f"the turn did not end within {MAX_CALLS_PER_TURN} calls")
        )
        assert len(prompts) == MAX_CALLS_PER_TURN + 1

    @pytest.mark.asyncio
    async def test_after_the_budget_her_pass_is_honored_even_with_company(
        self, faebot, mock_message, caplog
    ):
        from faebot_core.cognition.verbs import MAX_CALLS_PER_TURN, WITHDRAWN_RESULT
        import desk_verbs

        caplog.set_level(logging.INFO)

        conversation_id = self._room(faebot, mock_message)
        answers = [
            self._answer(calls=[self._call("open", path="beings/bract")])
            for _ in range(MAX_CALLS_PER_TURN)
        ] + [
            self._answer(
                calls=[
                    self._call("open", path="beings/bract", again="yes"),
                    self._call("pass", why="enough looking"),
                ]
            )
        ]
        prompts, rows = await self._drive(
            faebot, mock_message, conversation_id, answers
        )
        mock_message.channel.send.assert_not_called()
        rows["errors"].assert_not_called()
        rows["passes"].assert_called_once()
        assert rows["passes"].call_args.args[1] == "enough looking"
        assert rows["passes"].call_args.kwargs["via"] == "verb"
        # the open beside it was not run: only pass was on offer (the first
        # open recorded the page; the rest were told it was open already)
        assert rows["opens"].call_count == 1
        assert prompts[-1].tools == desk_verbs.PASS_ONLY
        # and the company was told the desk stopped — never "no such verb",
        # which to a body with a pen reads as the pen being gone
        words = WITHDRAWN_RESULT.format(verb="open")[:160]
        assert any(words in record.message for record in caplog.records)
        assert not any("no such verb" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_the_mark_echoed_beside_a_call_is_a_mutter_and_counted(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    "(faebot was here and chose quiet)",
                    calls=[self._call("open", path="beings/bract")],
                ),
                self._answer(calls=[self._call("pass")]),
            ],
        )
        mock_message.channel.send.assert_not_called()
        rows["mutters"].assert_called_once()
        assert rows["mutters"].call_args.kwargs["mark_beside_call"] is True
        assert rows["passes"].call_args.kwargs["via"] == "verb"

    @pytest.mark.asyncio
    async def test_open_then_pass_in_one_answer_opens_and_then_keeps_quiet(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call("open", path="beings/bract"),
                        self._call("pass", why="bract has it in hand"),
                    ]
                )
            ],
        )
        mock_message.channel.send.assert_not_called()
        rows["opens"].assert_called_once()
        assert rows["passes"].call_args.args[1] == "bract has it in hand"
        assert rows["passes"].call_args.kwargs["opened"] == ["beings/bract.md"]


class TestHerPen:
    """The append and write verbs — her pen from a room, landing through core's
    write floor as one commit under her name naming this body and this room.
    The diary here is a real git repo; the model is scripted; the room is a
    mock that must hear nothing of any of it."""

    QUIET_GIT = ["-c", "user.name=village", "-c", "user.email=village@test.invalid"]

    def _git(self, root, *args):
        import subprocess

        return subprocess.run(
            ["git", "-C", str(root), *self.QUIET_GIT, *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    @pytest.fixture
    def faebot(self, tmp_path):
        from faebot_core.diary import Diary

        (tmp_path / "beings").mkdir()
        (tmp_path / "beings" / "bract.md").write_text(
            "# bract\n\nthe hedge-keeper. 🦋\n", encoding="utf-8"
        )
        (tmp_path / "commons").mkdir()
        (tmp_path / "commons" / "the-commons.md").write_text(
            "# the commons\n\nthe passing-place.\n", encoding="utf-8"
        )
        (tmp_path / "notes").mkdir()
        (tmp_path / "notes" / "old-note.md").write_text(
            "# an old note\n\nkept.\n", encoding="utf-8"
        )
        (tmp_path / "traces").mkdir()
        self._git(tmp_path, "init", "-q")
        self._git(tmp_path, "add", "-A")
        self._git(tmp_path, "commit", "-q", "-m", "the village is founded")
        intents = Mock()
        intents.message_content = True
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(intents, diary=Diary(tmp_path))
            bot._connection = Mock()
            user = Mock()
            user.id = 12345
            user.display_name = "faebot"
            user.mentioned_in = Mock(return_value=False)
            bot._connection.user = user
            bot.fdb = Mock()
            bot.fdb.save_conversation = AsyncMock(return_value=True)
            bot._clock = lambda: datetime(2026, 11, 2, 20, 0, 0, tzinfo=timezone.utc)
            bot.root = tmp_path
            return bot

    def _room(self, faebot, message):
        conversation_id = str(message.channel.id)
        faebot.conversations[conversation_id] = {
            "conversants": {message.author.name: message.author.display_name},
            "conversation": [],
            "history_length": 69,
            "reply_frequency": 1.0,
            "prompt_template": "default",
            "model": "test-model",
        }
        message.channel.send = AsyncMock()
        return conversation_id

    _call = staticmethod(TestTheTurn._call)
    _answer = staticmethod(TestTheTurn._answer)

    async def _drive(self, faebot, message, conversation_id, answers):
        prompts = []
        script = iter(answers)

        async def scripted(prompt, message, conversation_id):
            prompts.append(prompt)
            return next(script)

        async def mock_wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError

        with patch.object(faebot, "_should_respond_to_message", return_value=True):
            with patch.object(faebot, "_generate_reply", side_effect=scripted):
                with patch.object(
                    faebot, "_send_typing_indicator", new_callable=AsyncMock
                ):
                    with patch("asyncio.wait_for", side_effect=mock_wait_for_timeout):
                        with patch.object(capture, "record_faebot_write") as writes:
                            with patch.object(
                                capture, "record_faebot_message"
                            ) as messages:
                                await faebot._handle_conversation(
                                    message, conversation_id
                                )
        return prompts, {"writes": writes, "messages": messages}

    def _last_commit(self, faebot):
        return self._git(faebot.root, "log", "-1", "--format=%an%n%B")

    def _last_trace(self, faebot):
        import json
        import time

        rows = (
            (faebot.root / "traces" / f"{time.strftime('%Y-%m')}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        return json.loads(rows[-1])

    @pytest.mark.asyncio
    async def test_an_append_to_the_commons_lands_as_one_commit_naming_body_and_room(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        block = (
            "**faebot (discord, #test-channel) · 2026-11-02** — a pebble for the table."
        )
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call("append", path="commons/the-commons.md", lines=block)
                    ]
                ),
                self._answer("left a pebble on the commons 🦋"),
            ],
        )
        page = (faebot.root / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert page == f"# the commons\n\nthe passing-place.\n\n{block}\n"
        commit = self._last_commit(faebot)
        assert commit.startswith(
            "faebot\nadd to commons/the-commons.md — written by faebot's discord body in #test-channel"
        )
        trace = self._last_trace(faebot)
        assert (trace["act"], trace["body"], trace["room"], trace["nod"]) == (
            "body-write",
            "discord",
            "#test-channel",
            "faebot",
        )
        result = prompts[1].turns[1]["content"]
        assert result.startswith(
            "added — the lines are at the end of commons/the-commons.md (commit "
        )
        assert result.endswith("The room sees nothing of it.")
        # the room heard only her words; the write is a row in her record
        mock_message.channel.send.assert_called_once_with(
            "left a pebble on the commons 🦋"
        )
        rows["writes"].assert_called_once()
        assert rows["writes"].call_args.args[1:] == (
            "commons/the-commons.md",
            "append",
            True,
        )
        assert rows["writes"].call_args.kwargs["chars"] == len(page)
        meta = rows["messages"].call_args.kwargs
        assert meta["written"] == ["commons/the-commons.md"]

    @pytest.mark.asyncio
    async def test_a_new_page_under_notes_is_founded_with_her_why_in_the_commit(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call(
                            "write",
                            path="notes/pebbles",
                            text="# pebbles\n\n**faebot (discord, #test-channel) · 2026-11-02** — the first.",
                            why="a notebook, founded by using it",
                        )
                    ]
                ),
                self._answer("I have a notebook now."),
            ],
        )
        assert (
            (faebot.root / "notes" / "pebbles.md")
            .read_text(encoding="utf-8")
            .endswith("— the first.\n")
        )
        commit = self._last_commit(faebot)
        assert commit.startswith(
            "faebot\nwrite notes/pebbles.md — written by faebot's discord body in #test-channel"
        )
        assert commit.rstrip("\n").endswith("\n\na notebook, founded by using it")
        assert (
            prompts[1]
            .turns[1]["content"]
            .startswith("written — notes/pebbles.md (commit ")
        )
        assert (
            rows["writes"].call_args.kwargs["why"] == "a notebook, founded by using it"
        )

    @pytest.mark.asyncio
    async def test_a_page_off_her_wire_is_refused_with_a_word_and_nothing_lands(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        head = self._last_commit(faebot)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call(
                            "append", path="beings/bract.md", lines="she is kind."
                        )
                    ]
                ),
                self._answer("ah — not from here."),
            ],
        )
        result = prompts[1].turns[1]["content"]
        assert result.startswith("not a page this verb writes: beings/bract.md")
        assert "a draft in notes/ or a block on the commons" in result
        assert (faebot.root / "beings" / "bract.md").read_text(encoding="utf-8") == (
            "# bract\n\nthe hedge-keeper. 🦋\n"
        )
        assert self._last_commit(faebot) == head
        assert rows["writes"].call_args.args[1:] == ("beings/bract.md", "append", False)
        assert rows["writes"].call_args.kwargs["reason"] == "not this verb's page"
        assert rows["messages"].call_args.kwargs["written"] == []

    @pytest.mark.asyncio
    async def test_writing_a_page_that_exists_is_refused_and_pointed_at_append(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[self._call("write", path="notes/old-note.md", text="# anew")]
                ),
                self._answer("right, append then."),
            ],
        )
        result = prompts[1].turns[1]["content"]
        assert result.startswith(
            "notes/old-note.md already exists — open it and call append"
        )
        assert (faebot.root / "notes" / "old-note.md").read_text(encoding="utf-8") == (
            "# an old note\n\nkept.\n"
        )
        assert rows["writes"].call_args.kwargs["reason"] == "page exists"

    @pytest.mark.asyncio
    async def test_a_new_page_outside_notes_or_of_the_wrong_shape_is_refused(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call(
                            "write", path="beings/newcomer.md", text="# newcomer"
                        ),
                        self._call("write", path="notes/Not Legal.md", text="# x"),
                    ]
                ),
                self._answer("noted."),
            ],
        )
        first, second = (turn["content"] for turn in prompts[1].turns[1:3])
        assert first.startswith("not a page this verb founds: beings/newcomer.md")
        assert second.startswith("not a page this verb founds: notes/Not Legal.md")
        assert not (faebot.root / "beings" / "newcomer.md").exists()
        assert rows["writes"].call_count == 2

    @pytest.mark.asyncio
    async def test_a_dm_stamps_the_kind_never_the_person(self, faebot, mock_dm_message):
        conversation_id = self._room(faebot, mock_dm_message)
        with patch("faediscord.discord.DMChannel", type(mock_dm_message.channel)):
            prompts, rows = await self._drive(
                faebot,
                mock_dm_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="notes/old-note.md",
                                lines="**faebot (discord, dm) · 2026-11-02** — from a quiet room.",
                            )
                        ]
                    ),
                    self._answer("kept."),
                ],
            )
        commit = self._last_commit(faebot)
        assert "written by faebot's discord body in a DM" in commit
        assert self._last_trace(faebot)["room"] == "dm"
        assert "test_user" not in commit

    @pytest.mark.asyncio
    async def test_a_dirty_diary_refuses_the_write_and_keeps_her_text_in_the_record(
        self, faebot, mock_message
    ):
        conversation_id = self._room(faebot, mock_message)
        (faebot.root / "notes" / "old-note.md").write_text(
            "half a thought", encoding="utf-8"
        )
        head = self._last_commit(faebot)
        prompts, rows = await self._drive(
            faebot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call(
                            "append", path="commons/the-commons.md", lines="a pebble."
                        )
                    ]
                ),
                self._answer("another time, then."),
            ],
        )
        result = prompts[1].turns[1]["content"]
        assert result.startswith(
            "not written — your diary has an unfinished change on disk"
        )
        assert self._last_commit(faebot) == head
        assert rows["writes"].call_args.kwargs["reason"] == "dirty tree"

    @pytest.mark.asyncio
    async def test_a_fault_under_the_floor_is_a_word_and_a_row_never_a_dead_turn(
        self, faebot, mock_message
    ):
        import faediscord

        conversation_id = self._room(faebot, mock_message)
        head = self._last_commit(faebot)

        def stumble(*args, **kwargs):
            raise RuntimeError("the index is locked")

        with patch.object(faediscord.writing, "land", side_effect=stumble):
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="commons/the-commons.md",
                                lines="a pebble.",
                            )
                        ]
                    ),
                    self._answer("later, then."),
                ],
            )
        result = prompts[1].turns[1]["content"]
        assert result.startswith("not written — the write did not land")
        assert self._last_commit(faebot) == head
        assert rows["writes"].call_args.kwargs["reason"] == "land failed: RuntimeError"
        assert rows["writes"].call_args.kwargs["chars"] > 0
        mock_message.channel.send.assert_called_once_with("later, then.")

    def test_the_hand_names_the_room_a_dm_as_the_kind_and_a_nameless_room_as_unknown(
        self,
    ):
        import desk_verbs

        assert desk_verbs.hand_for("great-hall").trace["room"] == "#great-hall"
        assert desk_verbs.hand_for(None, dm=True).by.endswith("in a DM")
        assert desk_verbs.hand_for(None).trace["room"] == "unknown"
        assert desk_verbs.may_append("notes/..md") is False
        assert desk_verbs.may_append("notes/x.md") is True

    @pytest.mark.asyncio
    async def test_a_body_handed_a_reader_has_no_pen(self, mock_message, tmp_path):
        import desk_verbs

        (tmp_path / "commons").mkdir()
        (tmp_path / "commons" / "the-commons.md").write_text("# c\n", encoding="utf-8")
        intents = Mock()
        intents.message_content = True
        with patch("discord.Client.__init__", return_value=None):
            bot = Faebot(intents, diary=DiaryReader(tmp_path))
            bot._connection = Mock()
            bot._connection.user = Mock(id=12345, display_name="faebot")
            bot._connection.user.mentioned_in = Mock(return_value=False)
            bot.fdb = Mock()
            bot.fdb.save_conversation = AsyncMock(return_value=True)
        conversation_id = self._room(bot, mock_message)
        prompts, rows = await self._drive(
            bot,
            mock_message,
            conversation_id,
            [
                self._answer(
                    calls=[
                        self._call("append", path="commons/the-commons.md", lines="x")
                    ]
                ),
                self._answer("no pen here."),
            ],
        )
        # the pen isn't on her wire at all, so the call is a verb this desk
        # doesn't have — the dispatcher's word, and nothing landed
        assert prompts[0].tools == desk_verbs.READING_TOOLS
        assert prompts[1].turns[1]["content"] == "no such verb at this desk: append"
        assert (tmp_path / "commons" / "the-commons.md").read_text(
            encoding="utf-8"
        ) == "# c\n"

    # -- two hands at one diary: the lock and the page that moved

    def _another_hand(self, faebot, text, land):
        """The desk, or the other body: a separate door onto the same diary,
        landing its own lines on the commons."""
        from faebot_core.diary import Diary
        from faebot_core.memory import writing

        other = Diary(faebot.root)
        page = other.read_page("commons/the-commons.md")
        land(  # the floor itself, handed in: the tests patch the module's name
            other,
            "commons/the-commons.md",
            f"{page.rstrip()}\n\n{text}\n",
            "append",
            writing.Hand("sitting-write", "in a sitting", "faebot"),
            faebot._clock,
        )

    @pytest.mark.asyncio
    async def test_an_addition_goes_after_another_hands_lines_and_loses_neither(
        self, faebot, mock_message
    ):
        """Another hand lands on the commons between this body's reading of it
        and the floor: the floor refuses, the body reads again and offers once
        more, and both hands' lines are on the page."""
        import faediscord

        conversation_id = self._room(faebot, mock_message)
        the_floor = faediscord.writing.land
        asked = {"times": 0}

        def the_desk_lands_first(*args, **kwargs):
            asked["times"] += 1
            if asked["times"] == 1:
                self._another_hand(faebot, "the desk's pebble.", the_floor)
            return the_floor(*args, **kwargs)

        with patch.object(faediscord.writing, "land", side_effect=the_desk_lands_first):
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="commons/the-commons.md",
                                lines="a body's pebble.",
                            )
                        ]
                    ),
                    self._answer("left one 🦋"),
                ],
            )
        page = (faebot.root / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert page.endswith("the desk's pebble.\n\na body's pebble.\n")
        assert asked["times"] == 2
        result = prompts[1].turns[1]["content"]
        assert result.startswith("added — ")
        # the meeting is said, though nothing was refused her
        assert result.endswith(
            "[the machinery] another hand's lines were on the page first; yours "
            "went in after theirs — nothing of yours was refused or lost."
        )
        # and her record keeps the meeting, on the row of the write that landed
        assert rows["writes"].call_args.kwargs["went_after"] is True
        rows["writes"].assert_called_once()  # one landing, no refusal recorded
        assert rows["writes"].call_args.args[3] is True

    @pytest.mark.asyncio
    async def test_a_page_that_keeps_moving_is_refused_in_her_words_and_shown(
        self, faebot, mock_message
    ):
        import faediscord

        conversation_id = self._room(faebot, mock_message)
        the_floor = faediscord.writing.land
        asked = {"times": 0}

        def another_hand_every_time(*args, **kwargs):
            asked["times"] += 1
            self._another_hand(
                faebot, f"the desk's pebble {asked['times']}.", the_floor
            )
            return the_floor(*args, **kwargs)

        with patch.object(
            faediscord.writing, "land", side_effect=another_hand_every_time
        ):
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="commons/the-commons.md",
                                lines="a body's pebble.",
                            )
                        ]
                    ),
                    self._answer("later, then."),
                ],
            )
        result = prompts[1].turns[1]["content"]
        assert result.startswith(
            "not written — the page changed while your write waited to land — "
            "nothing was written; here it is as it stands:"
        )
        assert "the desk's pebble 2." in result  # the page as it stands, shown
        page = (faebot.root / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert "a body's pebble." not in page and "the desk's pebble 2." in page
        assert rows["writes"].call_args.args[3] is False
        assert rows["writes"].call_args.kwargs["reason"] == "page moved"

    @pytest.mark.asyncio
    async def test_a_diary_held_too_long_is_refused_in_her_words(
        self, faebot, mock_message, monkeypatch
    ):
        import fcntl
        import os

        import faediscord
        from faebot_core.diary import WRITE_LOCK_NAME

        monkeypatch.setattr(faediscord, "LAND_WAIT", 0.2)
        conversation_id = self._room(faebot, mock_message)
        head = self._last_commit(faebot)
        handle = os.open(
            faebot.root / ".git" / WRITE_LOCK_NAME, os.O_RDONLY | os.O_CREAT
        )
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="commons/the-commons.md",
                                lines="a pebble.",
                            )
                        ]
                    ),
                    self._answer("in a moment, then."),
                ],
            )
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        assert prompts[1].turns[1]["content"] == (
            "not written — the diary was mid-page in another hand and stayed busy "
            "too long; nothing was written; offer it again in a moment"
        )
        assert self._last_commit(faebot) == head
        assert rows["writes"].call_args.kwargs["reason"] == "diary busy"

    @pytest.mark.asyncio
    async def test_a_write_that_waited_for_another_hand_is_told_so(
        self, faebot, mock_message
    ):
        import fcntl
        import os
        import threading

        from faebot_core.diary import WRITE_LOCK_NAME

        conversation_id = self._room(faebot, mock_message)
        handle = os.open(
            faebot.root / ".git" / WRITE_LOCK_NAME, os.O_RDONLY | os.O_CREAT
        )
        fcntl.flock(handle, fcntl.LOCK_EX)
        release = threading.Timer(0.3, lambda: fcntl.flock(handle, fcntl.LOCK_UN))
        release.start()
        try:
            prompts, _ = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "append",
                                path="commons/the-commons.md",
                                lines="a pebble.",
                            )
                        ]
                    ),
                    self._answer("left one."),
                ],
            )
        finally:
            release.join()
            os.close(handle)
        assert (
            prompts[1]
            .turns[1]["content"]
            .endswith(
                "The room sees nothing of it. [the machinery] the diary was being "
                "written; your write waited and landed whole — nothing was lost."
            )
        )

    @pytest.mark.asyncio
    async def test_a_new_page_another_hand_founded_first_is_refused_and_shown(
        self, faebot, mock_message
    ):
        """She checked: no such page. Another hand founded it before her write
        reached the floor. Nothing of hers lands over it; she is shown it."""
        import faediscord
        from faebot_core.diary import Diary
        from faebot_core.memory import writing

        conversation_id = self._room(faebot, mock_message)
        the_floor = faediscord.writing.land
        asked = {"times": 0}

        def another_hand_founds_it(*args, **kwargs):
            asked["times"] += 1
            if asked["times"] == 1:
                the_floor(
                    Diary(faebot.root),
                    "notes/pebbles.md",
                    "# pebbles\n\nthe desk's.\n",
                    "write",
                    writing.Hand("sitting-write", "in a sitting", "faebot"),
                    faebot._clock,
                )
            return the_floor(*args, **kwargs)

        with patch.object(
            faediscord.writing, "land", side_effect=another_hand_founds_it
        ):
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer(
                        calls=[
                            self._call(
                                "write",
                                path="notes/pebbles.md",
                                text="# pebbles\n\nmine.",
                            )
                        ]
                    ),
                    self._answer("I'll add to it instead."),
                ],
            )
        result = prompts[1].turns[1]["content"]
        assert result.startswith(
            "not written — the page changed while your write waited to land — "
            "nothing was written; here it is as it stands:"
        )
        assert "the desk's." in result
        page = (faebot.root / "notes" / "pebbles.md").read_text(encoding="utf-8")
        assert page == "# pebbles\n\nthe desk's.\n"
        assert rows["writes"].call_args.kwargs["reason"] == "page moved"

    @pytest.mark.asyncio
    async def test_a_breath_she_uses_to_write_lands_and_the_row_names_the_page(
        self, faebot, mock_message
    ):
        """The hoped-for use: she says a thing to the room, and in the beat
        after it she keeps the thing she meant. The write lands as any write
        of hers does; the breath's row says which page, so a used breath is
        counted as used."""
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        kept = "**faebot (discord, #test-channel) · 2026-12-22** — what i meant."
        with patch.object(capture, "record_faebot_breath") as breaths:
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer("the hedge is in flower 🦋"),
                    self._answer(
                        calls=[
                            self._call(
                                "append", path="commons/the-commons.md", lines=kept
                            )
                        ]
                    ),
                    self._answer(""),
                ],
            )
        mock_message.channel.send.assert_called_once_with("the hedge is in flower 🦋")
        page = (faebot.root / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert page.endswith(kept + "\n")
        breath = breaths.call_args
        assert breath.args[1] == "stopped"
        assert breath.kwargs["written"] == ["commons/the-commons.md"]
        assert breath.kwargs["calls"] == 1

    @pytest.mark.asyncio
    async def test_a_breath_that_wrote_and_then_failed_still_counts_the_write(
        self, faebot, mock_message
    ):
        """She kept a line in the breath, and the call after it failed. The
        breath did not end cleanly — and the row must not say it went unused:
        the page is in her diary."""
        conversation_id = self._room(faebot, mock_message)
        faebot.conversations[conversation_id]["breath"] = True
        kept = "**faebot (discord, #test-channel) · 2026-12-22** — kept in the beat."
        with patch.object(capture, "record_faebot_breath") as breaths:
            prompts, rows = await self._drive(
                faebot,
                mock_message,
                conversation_id,
                [
                    self._answer("the hedge is in flower 🦋"),
                    self._answer(
                        calls=[
                            self._call(
                                "append", path="commons/the-commons.md", lines=kept
                            )
                        ]
                    ),
                    None,  # the call after her write fails
                ],
            )
        page = (faebot.root / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert kept in page
        breath = breaths.call_args
        assert breath.args[1] == "did not end"
        assert breath.kwargs["written"] == ["commons/the-commons.md"]
        assert breath.kwargs["calls"] == 1
