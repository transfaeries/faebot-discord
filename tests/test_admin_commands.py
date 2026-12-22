import os
import sys
import pytest
from unittest.mock import AsyncMock, patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from admin_commands import (  # noqa: E402
    admin_command,
    admin_commands,
    COMMAND_PREFIX,
    _list_conversations,
    _invite_conversation,
    _admin_help,
    _set_or_return_model,
    _set_reply_frequency,
    _set_history_length,
    _show_conversation_prompt,
    _toggle_debug_mode,
)


class TestAdminCommands:
    @pytest.fixture
    def mock_bot(self):
        """Mock bot instance for testing"""
        bot = MagicMock()
        bot.conversations = {}
        bot.debug_prompts = False
        # Settings setters write through to channel_settings (async).
        bot.fdb.set_channel_setting = AsyncMock(return_value=True)
        return bot

    @pytest.fixture
    def mock_message(self):
        """Mock Discord message"""
        message = MagicMock()
        message.author = MagicMock()
        message.author.name = "test_admin"
        message.content = f"{COMMAND_PREFIX}test"
        message.channel = MagicMock()
        message.channel.send = AsyncMock()
        return message

    @pytest.fixture
    def setup_test_conversation(self, mock_bot):
        """Setup a test conversation in the mock bot"""
        mock_bot.conversations = {
            "123456": {
                "id": "123456",
                "name": "test-channel",
                "conversation": ["message1", "message2"],
                "model": "google/gemini-2.0-flash-001",
                "reply_frequency": 0.5,
                "history_length": 50,
                "prompt_template": "default",
                "conversants": {"test_user": "Test User"},
            },
            "789012": {
                "id": "789012",
                "name": "another-channel",
                "conversation": ["hello", "world"],
                "model": "google/gemini-2.0-pro-001",
                "reply_frequency": 0.7,
                "history_length": 100,
                "prompt_template": "default",
                "conversants": {},
            },
        }
        return mock_bot

    def test_admin_command_decorator(self):
        """Test that the admin_command decorator registers commands correctly"""
        # Clear existing commands for this test
        admin_commands.clear()

        # Create a test command
        @admin_command("test")
        async def test_command(bot, message, message_tokens=None, conversation_id=None):
            """Test command"""
            pass

        assert f"{COMMAND_PREFIX}test" in admin_commands
        assert admin_commands[f"{COMMAND_PREFIX}test"].__doc__ == "Test command"

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_list_conversations_empty(self, mock_bot, mock_message):
        """Test listing conversations when there are none"""
        result = await _list_conversations(mock_bot, mock_message)

        mock_message.channel.send.assert_called_once_with(
            "there are no conversations in memory"
        )
        assert result == mock_message.channel.send.return_value

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_list_conversations(self, setup_test_conversation, mock_message):
        """Test listing conversations when there are some"""
        mock_bot = setup_test_conversation

        await _list_conversations(mock_bot, mock_message)

        mock_message.channel.send.assert_called_once()
        call_args = mock_message.channel.send.call_args[0][0]
        assert "here are the conversations I have in memory" in call_args
        assert "123456" in call_args
        assert "789012" in call_args
        assert "test-channel" in call_args
        assert "another-channel" in call_args

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_invite_conversation(self, mock_bot, mock_message):
        """Test initializing a conversation"""
        mock_bot._initialize_conversation = AsyncMock()
        conversation_id = "123456"

        await _invite_conversation(mock_bot, mock_message, ["invite"], conversation_id)

        mock_bot._initialize_conversation.assert_called_once_with(
            mock_message, message_tokens=["invite"], conversation_id=conversation_id
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_admin_help(self, mock_bot, mock_message):
        """Test the admin help command"""
        await _admin_help(mock_bot, mock_message)

        mock_message.channel.send.assert_called_once()
        call_args = mock_message.channel.send.call_args[0][0]
        assert "Available admin commands" in call_args

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_set_model(self, setup_test_conversation, mock_message):
        """Test setting a new model for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        new_model = "new-model-name"
        mock_message.content = f"{COMMAND_PREFIX}model {new_model}"

        await _set_or_return_model(
            mock_bot, mock_message, ["model", new_model], conversation_id
        )

        assert mock_bot.conversations[conversation_id]["model"] == new_model
        mock_message.channel.send.assert_called_once_with(
            f"Model changed to: {new_model} for conversation {conversation_id}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_get_current_model(self, setup_test_conversation, mock_message):
        """Test getting the current model for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        current_model = mock_bot.conversations[conversation_id]["model"]

        await _set_or_return_model(mock_bot, mock_message, ["model"], conversation_id)

        mock_message.channel.send.assert_called_once_with(
            f"Current model for conversation {conversation_id}: {current_model}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_set_model_for_specific_conversation(
        self, setup_test_conversation, mock_message
    ):
        """Test setting a model for a specific conversation by ID"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"  # Current conversation
        target_id = "789012"  # Target to modify
        new_model = "new-model-name"
        mock_message.content = f"{COMMAND_PREFIX}model {target_id} {new_model}"

        await _set_or_return_model(
            mock_bot, mock_message, ["model", target_id, new_model], conversation_id
        )

        assert mock_bot.conversations[target_id]["model"] == new_model
        mock_message.channel.send.assert_called_once_with(
            f"Model changed to: {new_model} for conversation {target_id}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_toggle_debug_mode(self, mock_bot, mock_message):
        """Test toggling debug mode"""
        # Initial state is False
        assert mock_bot.debug_prompts is False

        # First toggle (False -> True)
        await _toggle_debug_mode(mock_bot, mock_message)
        assert mock_bot.debug_prompts is True
        mock_message.channel.send.assert_called_with("Debug mode is now: on")

        # Reset mock
        mock_message.channel.send.reset_mock()

        # Second toggle (True -> False)
        await _toggle_debug_mode(mock_bot, mock_message)
        assert mock_bot.debug_prompts is False
        mock_message.channel.send.assert_called_with("Debug mode is now: off")

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_set_reply_frequency(self, setup_test_conversation, mock_message):
        """Test setting reply frequency for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        new_frequency = "0.8"
        mock_message.content = f"{COMMAND_PREFIX}frequency {new_frequency}"

        # Test the function
        await _set_reply_frequency(
            mock_bot, mock_message, ["frequency", new_frequency], conversation_id
        )

        # Verify results
        assert mock_bot.conversations[conversation_id]["reply_frequency"] == float(
            new_frequency
        )
        mock_message.channel.send.assert_called_once_with(
            f"Reply frequency set to: {new_frequency} for conversation {conversation_id}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_get_reply_frequency(self, setup_test_conversation, mock_message):
        """Test getting current reply frequency for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        current_frequency = mock_bot.conversations[conversation_id]["reply_frequency"]

        await _set_reply_frequency(
            mock_bot, mock_message, ["frequency"], conversation_id
        )

        mock_message.channel.send.assert_called_once_with(
            f"Current reply frequency for conversation {conversation_id}: {current_frequency}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_set_history_length(self, setup_test_conversation, mock_message):
        """Test setting history length for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        new_length = "200"
        mock_message.content = f"{COMMAND_PREFIX}history {new_length}"

        await _set_history_length(
            mock_bot, mock_message, ["history", new_length], conversation_id
        )

        assert mock_bot.conversations[conversation_id]["history_length"] == int(
            new_length
        )
        mock_bot.fdb.set_channel_setting.assert_awaited_once_with(
            conversation_id, "history_length", int(new_length)
        )
        mock_message.channel.send.assert_called_once_with(
            f"History length set to: {new_length} for conversation {conversation_id}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")
    async def test_set_history_length_for_specific_conversation(
        self, setup_test_conversation, mock_message
    ):
        """Regression: `history <conversation_id> <length>` must set the LENGTH,
        not parse the snowflake conversation id as the length (the old bug)."""
        mock_bot = setup_test_conversation
        target_id = "789012"
        new_length = "30"
        mock_message.content = f"{COMMAND_PREFIX}history {target_id} {new_length}"

        await _set_history_length(
            mock_bot, mock_message, ["history", target_id, new_length], "123456"
        )

        assert mock_bot.conversations[target_id]["history_length"] == 30
        mock_bot.fdb.set_channel_setting.assert_awaited_once_with(
            target_id, "history_length", 30
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_get_history_length(self, setup_test_conversation, mock_message):
        """Test getting current history length for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        current_length = mock_bot.conversations[conversation_id]["history_length"]

        await _set_history_length(mock_bot, mock_message, ["history"], conversation_id)

        mock_message.channel.send.assert_called_once_with(
            f"Current history length is set to: {current_length}"
        )

    @pytest.mark.asyncio
    @patch("admin_commands.admin", "test_admin")  # Mock the admin env variable
    async def test_show_conversation_prompt(
        self, setup_test_conversation, mock_message
    ):
        """Test showing the rendered prompt for a conversation"""
        mock_bot = setup_test_conversation
        conversation_id = "123456"
        mock_bot._lay_desk = MagicMock(
            return_value="frame\n=== #general · the embassy — the room that summoned you ===\nhi\n"
        )
        mock_bot._body_name = MagicMock(return_value="discord")

        await _show_conversation_prompt(
            mock_bot, mock_message, ["prompt"], conversation_id
        )

        mock_bot._lay_desk.assert_called_once_with(mock_message, conversation_id)
        mock_message.channel.send.assert_called_once()
        call_args = mock_message.channel.send.call_args[0][0]
        assert "frames/discord.md" in call_args
        assert "=== #general · the embassy" in call_args


class TestTheBreathDial:
    """`fae;breath` — the per-room dial for the breath after speech: said,
    set through to the settings table, and reported when the table refuses."""

    @pytest.fixture(autouse=True)
    def as_the_admin(self):
        with patch("admin_commands.admin", "test_admin"):
            yield

    @pytest.fixture
    def bot(self):
        bot = MagicMock()
        bot.conversations = {"room": {"id": "room"}}
        bot.fdb.set_channel_setting = AsyncMock(return_value=True)
        return bot

    @pytest.fixture
    def message(self):
        message = MagicMock()
        message.author.name = "test_admin"
        message.channel.send = AsyncMock()
        return message

    @pytest.mark.asyncio
    async def test_it_says_off_for_a_room_that_never_had_it(self, bot, message):
        from admin_commands import _set_or_return_breath

        await _set_or_return_breath(bot, message, ["breath"], "room")
        message.channel.send.assert_awaited_once_with(
            "The breath is off for conversation room"
        )
        bot.fdb.set_channel_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_on_and_off_are_written_through_and_take_effect_at_once(
        self, bot, message
    ):
        from admin_commands import _set_or_return_breath

        await _set_or_return_breath(bot, message, ["breath", "on"], "room")
        bot.fdb.set_channel_setting.assert_awaited_with("room", "breath", True)
        assert bot.conversations["room"]["breath"] is True
        await _set_or_return_breath(bot, message, ["breath", "off"], "room")
        bot.fdb.set_channel_setting.assert_awaited_with("room", "breath", False)
        assert bot.conversations["room"]["breath"] is False

    @pytest.mark.asyncio
    async def test_a_word_that_is_neither_changes_nothing(self, bot, message):
        from admin_commands import _set_or_return_breath

        await _set_or_return_breath(bot, message, ["breath", "maybe"], "room")
        bot.fdb.set_channel_setting.assert_not_awaited()
        assert "breath" not in bot.conversations["room"]

    @pytest.mark.asyncio
    async def test_a_table_that_will_not_take_it_is_said_and_nothing_turns_on(
        self, bot, message
    ):
        """Before the migration has run there is no column: the dial cannot be
        set, the room stays off, and the admin is told so."""
        from admin_commands import _set_or_return_breath

        bot.fdb.set_channel_setting = AsyncMock(return_value=False)
        await _set_or_return_breath(bot, message, ["breath", "on"], "room")
        assert "breath" not in bot.conversations["room"]
        assert "could not be set" in message.channel.send.await_args.args[0]

    @pytest.mark.asyncio
    async def test_a_database_without_the_column_is_said_not_raised(self, bot, message):
        """The real shape before migration 008: the write raises (there is no
        such column). The admin is told; the room stays off."""
        from admin_commands import _set_or_return_breath

        bot.fdb.set_channel_setting = AsyncMock(
            side_effect=RuntimeError('column "breath" does not exist')
        )
        await _set_or_return_breath(bot, message, ["breath", "on"], "room")
        assert "breath" not in bot.conversations["room"]
        said = message.channel.send.await_args.args[0]
        assert "could not be set" in said and "migration 008" in said

    @pytest.mark.asyncio
    async def test_a_room_this_body_does_not_keep_is_refused_before_anything_is_written(
        self, bot, message
    ):
        from admin_commands import _set_or_return_breath

        await _set_or_return_breath(bot, message, ["breath", "on"], "elsewhere")
        bot.fdb.set_channel_setting.assert_not_awaited()
        await _set_or_return_breath(bot, message, ["breath", "999999", "on"], "room")
        bot.fdb.set_channel_setting.assert_not_awaited()
        assert "999999 not found" in message.channel.send.await_args.args[0]


class TestSettingsReadTheDial:
    """The dial is optional: a table without the column, or with it unset
    everywhere, reads as off — quietly, with the other dials untouched."""

    class Pool:
        def __init__(self, rows):
            self.rows = rows

        def acquire(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def fetch(self, query, wanted):
            return [row for row in self.rows if row["conversation_id"] in wanted]

    POLICY = {
        "conversation_id": "__default__",
        "model": "moonshotai/kimi-k3",
        "reply_frequency": 0.05,
        "history_length": 69,
        "prompt_template": "default",
    }

    async def _settings(self, rows, caplog):
        import database

        store = database.FaebotDatabase()
        store.pool = self.Pool(rows)
        read = getattr(
            database.FaebotDatabase.get_effective_settings, "__wrapped__", None
        )
        with caplog.at_level("WARNING"):
            if read is not None:
                return await read(store, "room", False)
            return await store.get_effective_settings("room", False)

    @pytest.mark.asyncio
    async def test_a_table_without_the_column_reads_every_room_off(self, caplog):
        settings = await self._settings([dict(self.POLICY)], caplog)
        assert settings["breath"] is False
        assert settings["model"] == "moonshotai/kimi-k3"
        assert not caplog.records  # off is a whole answer, not a hole to warn about

    @pytest.mark.asyncio
    async def test_a_room_with_the_dial_on_reads_on_and_the_rest_inherit(self, caplog):
        rows = [
            dict(self.POLICY, breath=None),
            {
                "conversation_id": "room",
                "model": None,
                "reply_frequency": None,
                "history_length": None,
                "prompt_template": None,
                "breath": True,
            },
        ]
        settings = await self._settings(rows, caplog)
        assert settings["breath"] is True
        assert settings["history_length"] == 69
