import datetime
import logging
import os
from decimal import Decimal
from functools import wraps

# Get environment variables
admin = os.getenv("ADMIN", "")
env = os.getenv("ENVIRONMENT", "dev").lower()


# Command registry
admin_commands = {}
COMMAND_PREFIX = (
    "faedev;" if (env == "dev") else "fae;"
)  # Should match the one in main file


def admin_command(command_name):
    """Decorator to register admin commands with secure error handling"""

    def decorator(func):
        @wraps(func)
        async def wrapper(bot, message, *args, **kwargs):
            try:
                # Check if user is admin
                if message.author.name not in [
                    name.strip() for name in admin.split(",")
                ]:
                    logging.info(
                        f"Admin command attempted whilst not admin by {message.author.name}"
                    )
                    return await message.channel.send(
                        "You must be admin to use these commands"
                    )

                # Execute the command
                return await func(bot, message, *args, **kwargs)

            except Exception as e:
                # Log the detailed error
                logging.error(
                    f"Error executing command '{command_name}': {str(e)}", exc_info=True
                )

                # Provide sanitized feedback in the channel
                await message.channel.send(
                    "Command execution failed. Check logs for details."
                )

        # Register the command
        admin_commands[COMMAND_PREFIX + command_name] = wrapper
        return wrapper

    return decorator


# Admin command implementations
@admin_command("conversations")
async def _list_conversations(bot, message, message_tokens=None, conversation_id=None):
    """List all conversations in memory"""
    if len(bot.conversations) == 0:
        logging.info("asked to list conversations but there are none")
        return await message.channel.send("there are no conversations in memory")
    # Create a formatted string of conversations
    reply = "here are the conversations I have in memory:\n"
    for x in bot.conversations.keys():
        reply = (
            reply
            + str(bot.conversations[x]["id"])
            + " - "
            + str(bot.conversations[x]["name"])
            + " - "
            + str(len(bot.conversations[x]["conversation"]))
            + "\n"
        )
    logging.info(
        f"Admin {message.author.name} listed {len(bot.conversations)} conversations"
    )
    return await message.channel.send(reply)


@admin_command("invite")
async def _invite_conversation(bot, message, message_tokens=None, conversation_id=None):
    """initialises a conversation in a non dm channel"""
    logging.info(
        f"Admin {message.author.name} initialized new conversation in channel with ID {conversation_id}"
    )
    return await bot._initialize_conversation(
        message, message_tokens=message_tokens, conversation_id=conversation_id
    )


@admin_command("help")
async def _admin_help(bot, message, message_tokens=None, conversation_id=None):
    """Show available admin commands"""
    commands = list(admin_commands.keys())
    help_text = "Available admin commands:\n"
    for cmd in commands:
        doc = admin_commands[cmd].__doc__ or "No description"
        help_text += f"- `{cmd}`: {doc}\n"
    return await message.channel.send(help_text)


@admin_command("model")
async def _set_or_return_model(bot, message, message_tokens=None, conversation_id=None):
    """sets the model to use for generating responses or returns the current model name. Usage: fae;model [conversation_id] [new_model] Other wires: nanogpt:<model>."""
    target_id = conversation_id

    # Check if first argument is a conversation ID
    if len(message_tokens) > 1:
        potential_conv_id = message_tokens[1]
        if potential_conv_id in bot.conversations:
            target_id = potential_conv_id
            message_tokens = [message_tokens[0]] + message_tokens[2:]
        elif potential_conv_id.isdigit():
            logging.debug(
                f"Admin {message.author.name} attempted to access non-existent conversation {potential_conv_id}"
            )
            return await message.channel.send(
                f"Conversation {potential_conv_id} not found"
            )

    if len(message_tokens) > 1:
        new_model = message_tokens[1]
        old_model = bot.conversations[target_id]["model"]
        bot.conversations[target_id]["model"] = new_model
        await bot.fdb.set_channel_setting(target_id, "model", new_model)
        logging.debug(
            f"Admin {message.author.name} changed model for conversation {target_id} from {old_model} to {new_model}"
        )
        return await message.channel.send(
            f"Model changed to: {new_model} for conversation {target_id}"
        )
    else:
        current_model = bot.conversations[target_id]["model"]
        logging.debug(
            f"Admin {message.author.name} queried model for conversation {target_id}: {current_model}"
        )
        return await message.channel.send(
            f"Current model for conversation {target_id}: {current_model}"
        )


@admin_command("breath")
async def _set_or_return_breath(bot, message, message_tokens, conversation_id):
    """Turn the breath after speech on or off for a room, or say which it is. Usage: fae;breath [conversation_id] [on|off]"""
    target_id = conversation_id
    if len(message_tokens) > 1:
        if message_tokens[1] in bot.conversations:
            target_id = message_tokens[1]
            message_tokens = [message_tokens[0]] + message_tokens[2:]
        elif message_tokens[1].isdigit():
            return await message.channel.send(
                f"Conversation {message_tokens[1]} not found"
            )
    if target_id not in bot.conversations:
        return await message.channel.send(
            f"Conversation {target_id} is not one this body keeps"
        )
    if len(message_tokens) > 1:
        word = message_tokens[1].lower()
        if word not in ("on", "off"):
            return await message.channel.send("The breath is either on or off")
        try:
            taken = await bot.fdb.set_channel_setting(target_id, "breath", word == "on")
        except Exception as error:
            # a database the breath's migration has not reached has no such
            # column: said plainly, and nothing turns on
            logging.error(
                f"fae;breath could not be set: {type(error).__name__}: {error}"
            )
            taken = False
        if not taken:
            return await message.channel.send(
                "The breath could not be set — the database did not take it "
                "(has migration 008 run?)"
            )
        bot.conversations[target_id]["breath"] = word == "on"
        logging.info(
            f"Admin {message.author.name} turned the breath {word} for conversation {target_id}"
        )
        return await message.channel.send(
            f"The breath is {word} for conversation {target_id}"
        )
    current = "on" if bot.conversations[target_id].get("breath") else "off"
    return await message.channel.send(
        f"The breath is {current} for conversation {target_id}"
    )


@admin_command("frequency")
async def _set_reply_frequency(bot, message, message_tokens, conversation_id):
    """Set or get reply frequency (0-1) for a conversation. Usage: fae;frequency [conversation_id] [value]"""
    target_id = conversation_id

    # Check if first argument is a conversation ID
    if len(message_tokens) > 1:
        potential_conv_id = message_tokens[1]
        if potential_conv_id in bot.conversations:
            target_id = potential_conv_id
            message_tokens = [message_tokens[0]] + message_tokens[2:]

    if len(message_tokens) > 1:
        try:
            new_freq = float(message_tokens[1])
            if not 0 <= new_freq <= 1:
                return await message.channel.send("Frequency must be between 0 and 1")
            old_freq = bot.conversations[target_id]["reply_frequency"]
            bot.conversations[target_id]["reply_frequency"] = new_freq
            # Store the exact decimal (from the original string) so the NUMERIC
            # column keeps 0.3 as 0.3, not the 0.29999… float approximation.
            await bot.fdb.set_channel_setting(
                target_id, "reply_frequency", Decimal(message_tokens[1])
            )
            logging.debug(
                f"Admin {message.author.name} changed reply frequency for conversation {target_id} from {old_freq} to {new_freq}"
            )
            return await message.channel.send(
                f"Reply frequency set to: {new_freq} for conversation {target_id}"
            )
        except ValueError:
            logging.debug(
                f"Admin {message.author.name} provided invalid frequency value: {message_tokens[1]}"
            )
            return await message.channel.send(
                "Please provide a valid number between 0 and 1"
            )
    else:
        current_freq = bot.conversations[target_id]["reply_frequency"]
        logging.debug(
            f"Admin {message.author.name} queried reply frequency for conversation {target_id}: {current_freq}"
        )
        return await message.channel.send(
            f"Current reply frequency for conversation {target_id}: {current_freq}"
        )


@admin_command("catchup")
async def _catch_up(bot, message, message_tokens, conversation_id):
    """Read back what the house said while faebot was deaf. Usage:
    fae;catchup [since] — with a moment (ISO-8601 with zone), every room the
    body keeps reads from there to now; without one, each room reads from
    its own last line (capped at a few days). The automatic version runs on
    a fresh gateway session; this is the hand-cranked one, for a hole the
    clock missed (a restart, a reboot) and for testing the mending live."""
    since = None
    if len(message_tokens) > 1:
        try:
            since = datetime.datetime.fromisoformat(
                message_tokens[1].replace("Z", "+00:00")
            )
        except ValueError:
            return await message.channel.send(
                "since must be ISO-8601, e.g. 2026-09-20T17:00:28Z"
            )
        if since.tzinfo is None:
            return await message.channel.send("since needs a zone (Z or +00:00)")
    count = await bot._catch_up(since=since)
    window = f"since {since.isoformat()}" if since else "from each room's last line"
    logging.info(
        f"Admin {message.author.name} ran catchup {window}: {count} read later"
    )
    return await message.channel.send(
        f"read later: {count} message{'s' if count != 1 else ''} {window}"
    )


@admin_command("history")
async def _set_history_length(bot, message, message_tokens, conversation_id):
    """Set or get maximum history length for a conversation. Usage: fae;history [conversation_id] [length]"""
    target_id = conversation_id
    length_index = 1
    # Default to current conversation if no ID provided

    # Check if first argument is a conversation ID
    if len(message_tokens) > 1:
        potential_conv_id = message_tokens[1]
        if potential_conv_id in bot.conversations:
            target_id = potential_conv_id
            length_index = 2

    if len(message_tokens) > length_index:
        try:
            # length_index skips the optional conversation-id token — reading
            # message_tokens[1] here was the snowflake-as-length corruption bug.
            new_length = int(message_tokens[length_index])
            if new_length < 1:
                return await message.channel.send("History length must be positive")
            old_length = bot.conversations[target_id]["history_length"]
            bot.conversations[target_id]["history_length"] = new_length
            await bot.fdb.set_channel_setting(target_id, "history_length", new_length)
            logging.debug(
                f"Admin {message.author.name} changed history length for conversation {target_id} from {old_length} to {new_length}"
            )
            return await message.channel.send(
                f"History length set to: {new_length} for conversation {target_id}"
            )
        except ValueError:
            logging.debug(
                f"Admin {message.author.name} provided invalid history length: {message_tokens[1]}"
            )
            return await message.channel.send("Please provide a valid positive integer")
    else:
        current_length = bot.conversations[target_id]["history_length"]
        logging.debug(
            f"Admin {message.author.name} queried history length for conversation {target_id}: {current_length}"
        )
        return await message.channel.send(
            f"Current history length is set to: {current_length}"
        )


@admin_command("prompt")
async def _show_conversation_prompt(
    bot, message, message_tokens=None, conversation_id=None
):
    """Show the current rendered prompt for a conversation. Usage: fae;prompt [conversation_id]"""
    target_id = conversation_id

    # Check if first argument is a conversation ID
    if len(message_tokens) > 1:
        potential_conv_id = message_tokens[1]
        if potential_conv_id in bot.conversations:
            target_id = potential_conv_id
        elif potential_conv_id.isdigit():
            logging.debug(
                f"Admin {message.author.name} attempted to access non-existent conversation {potential_conv_id}"
            )
            return await message.channel.send(
                f"Conversation {potential_conv_id} not found"
            )

    # The desk is far too long for a Discord message (tens of KB); show its
    # skeleton — the frame's source, the rooms in earshot, the size — and
    # log the whole thing where it can be read.
    desk = bot._lay_desk(message, target_id)
    logging.info(f"\n=== DESK for {target_id} ===\n{desk}\n=== END DESK ===")
    rooms = [line for line in desk.splitlines() if line.startswith("=== ")]
    body = bot._body_name(bot.conversations[target_id])

    logging.debug(
        f"Admin {message.author.name} queried prompt for conversation {target_id}"
    )
    return await message.channel.send(
        f"**Frame:** `frames/preamble.md` + `frames/{body}.md` (from the diary)\n"
        f"**Rooms on the desk:**\n"
        + "\n".join(rooms)
        + f"\n**Desk size:** {len(desk):,} chars "
        "(the whole desk is in the log)"
    )


@admin_command("debug")
async def _toggle_debug_mode(bot, message, message_tokens=None, conversation_id=None):
    """Toggle debug mode on or off. Debug mode shows prompts in logs. Usage: fae;debug"""
    # Toggle the debug state on the bot instance
    bot.debug_prompts = not bot.debug_prompts
    status = "on" if bot.debug_prompts else "off"

    logging.info(f"Admin {message.author.name} set debug mode to: {status}")
    return await message.channel.send(f"Debug mode is now: {status}")
