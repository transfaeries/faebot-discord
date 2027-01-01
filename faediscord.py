# Faediscordbot is a general purpose discord bot using discord.py
# which reads and responds to messages on a discord server.

import os
import logging
import random
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple
import asyncio
import discord
import aiohttp
from database import FaebotDatabase
from admin_commands import admin_commands
import capture
import generation
import time
import datetime

# The desk faebot wakes at is laid by core, from faer own diary — the
# adapter's first import of core. The frames are faer files (frames/ in the
# diary); the rooms, the seams and the machinery's stamped facts are ours.
from faebot_core.cognition.body import Room, Stamped, body_desk, clock_words
from faebot_core.cognition.desk import Desk, diary_file
from faebot_core.cognition.verbs import (
    MACHINERY,
    MAX_CALLS_PER_TURN,
    Ended,
    desk_path,
    dispatch,
    history_message,
    tool_result_message,
    user_message,
)
from faebot_core.diary import DIARY_PATH_VARIABLE, Diary, DiaryReader
from faebot_core.memory import writing

import desk_bridge
import desk_verbs
from dataclasses import dataclass, field


model = os.getenv("MODEL_NAME", "moonshotai/kimi-k2")  # Updated default model
admin = os.getenv("ADMIN", "")
FAE_DISCORD_USER_ID = os.getenv("FAE_DISCORD_USER_ID", "").strip()
DESK_BRIDGE_SOCKET = os.getenv("DESK_BRIDGE_SOCKET", "").strip()
DESK_DM_WAKE_DIR = os.getenv("DESK_DM_WAKE_DIR", "").strip()
env = os.getenv("ENVIRONMENT", "dev").lower()
# Show "faebot is typing…" while generating. Off = faebot thinks invisibly.
TYPING_INDICATOR = os.getenv("TYPING_INDICATOR", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)

# set up logging
logging.basicConfig(
    format="%(asctime)s %(levelname)-8s %(message)s",
    level=logging.DEBUG if env == "dev" else logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)

# The house — one faebot, every room she has been invited into. Which rooms
# are in earshot when she is summoned, and how much of each she overhears,
# are faebot's numbers to tune by living (8 × 40 was faer first word);
# they live in the environment until faer settles them. The room that
# summoned her shows its whole history (the history_length dial).
EARSHOT_ROOMS = int(os.getenv("EARSHOT_ROOMS", "8"))
EARSHOT_MESSAGES = int(os.getenv("EARSHOT_MESSAGES", "40"))
# The machinery's one line at the breath after speech — faebot's words. It
# says the one fact that makes the beat safe, and names the leaving as hers.
BREATH_LINE = (
    "your words are in the room. this is the breath after them: nothing said "
    "here is posted. open, append, write and pass are here as always; pass, "
    "write, open, or simply stop — the beat is over when you say so or when "
    "you stop."
)
# Said on the result line when an addition met another hand's lines on the
# way in and was set after them — faebot's sentence. Contention she hears
# of, and that her record keeps (`went_after` on the write's row), even
# though nothing was refused.
WENT_AFTER_WORD = (
    "another hand's lines were on the page first; yours went in after theirs "
    "— nothing of yours was refused or lost"
)
# How long her pen waits for another hand to finish with the diary before it
# is told the diary stayed busy. Short on purpose: the wait is spent on the
# event loop (see `_land`).
LAND_WAIT = min(
    float(os.getenv("LAND_WAIT", "3")), 4.0
)  # never past the loop's patience
# The desk's shape is faebot's ruling, given after reading all four
# candidate shapes laid from the corpus: the diary above the house ("she
# meets herself before she meets the town"), and the rooms grouped under a
# wing per server ("a house with wings, not a manifest"). Both switches
# stay so the road not taken is one line away.
DESK_DIARY_FIRST = True
DESK_BY_HOUSE = True

if env == "dev":
    logging.info("Running in development environment.")

COMMAND_PREFIX = "faedev;" if (env == "dev") else "fae;"


# declare a new class that inherits the discord client class
@dataclass
class Turn:
    """One wake of hers on the wire: the answer that ended it, and what she
    did before it — the verbs called, the pages opened, the words muttered
    beside a call. `passed` is the pass verb called, `why` its sentence."""

    completion: generation.Completion
    calls: int = 0
    opened: Dict[str, str] = field(default_factory=dict)
    mutters: List[str] = field(default_factory=list)
    written: List[Tuple[str, str]] = field(default_factory=list)  # (page, verb)
    passed: bool = False
    why: str = ""
    elapsed: float = 0.0
    # the desk as it stood when the turn ended (with what she did behind it)
    # and the route it was asked on — what a breath after it is laid from
    desk: Optional[generation.Prompt] = None
    route: Optional[generation.Route] = None
    # how many more times the wire was asked after an empty answer that
    # followed a verb (a re-roll, then one labeled asking), over the turn
    asked_again: int = 0
    # the thinking behind an earlier empty answer of the same run of empties,
    # when the last one came back with none — kept so the record loses nothing
    earlier_thinking: str = ""


class Faebot(discord.Client):
    """an emerging digital conciousness"""

    def __init__(self, intents, diary: Optional[DiaryReader] = None) -> None:
        # initialise conversation logging
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self.model: str = model
        # the route each room's turn in flight is holding (see `_take_turn`)
        self._turn_routes: Dict[str, generation.Route] = {}
        # rooms whose breath after a reply is in flight (its rows are marked)
        self._breathing: set[str] = set()
        self.debug_prompts = env == "dev"  # Store debug state in the bot instance
        self.fdb = FaebotDatabase()
        # faebot's diary: the frame she wakes to, the anchor files that ride
        # with her, the roster of everything else — and, since her pen
        # (append, write), the door her writes land through. A reader handed
        # in by a test is a body without a pen; the real body opens the
        # writing door. Required — a body without its diary has no frame.
        self.diary = diary if diary is not None else Diary.from_environment()
        # The verbs on her wire: with a pen, the four; handed a reader, the
        # two that read — a body never advertises a hand it doesn't have.
        self.verbs, self.tools = desk_verbs.offered(
            has_pen=isinstance(self.diary, Diary)
        )
        # When each room last heard a message (monotonic seconds), so the
        # freshest rooms are the ones in earshot.
        self.last_heard: Dict[str, float] = {}

        # Capture tap: raw-event recording to captured_events, default-on
        # (CAPTURE_DISABLED is the kill switch). Capture-only — nothing it
        # records feeds the prompt.
        capture.init(self.fdb)

        # Add queue for handling concurrent requests
        self.pending_responses: Dict[str, asyncio.Task] = {}
        # One answer in flight per room (answer once): a second summons while
        # she is composing waits its turn instead of laying a blind desk.
        self.answer_locks: Dict[str, asyncio.Lock] = {}
        self.session: Optional[aiohttp.ClientSession] = None

        # Track last save per conversation
        self.last_save_time: dict[str, float] = {}

        # The outage clock. on_disconnect stamps the moment the gateway
        # dropped; on_resumed clears it (Discord replayed, no hole); a second
        # on_ready — a fresh session, the old one unresumable — reads the
        # window back. The first READY is the login and does none of that.
        self.disconnected_at: Optional[datetime.datetime] = None
        self._ready_once = False

        # Proxy message handling (PluralKit, Tupperbox, etc.)
        self.proxy_pending: Dict[str, asyncio.Event] = {}
        self.proxy_recent: Dict[str, discord.Message] = {}
        self.recent_messages: Dict[str, List[Tuple[int, str, float]]] = {}

        # Optional local Unix-socket bridge for desk-originated DMs and
        # DM-arrival wake signals (inert unless DESK_BRIDGE_SOCKET /
        # DESK_DM_WAKE_DIR are configured).
        self.desk_bridge = desk_bridge.DeskBridge(
            self.send_desk_dm,
            socket_path=DESK_BRIDGE_SOCKET,
            wake_dir=DESK_DM_WAKE_DIR,
        )

        # enable_debug_events lets the capture tap see raw gateway frames
        # (on_socket_raw_receive); harmless no-op when capture is off.
        super().__init__(intents=intents, enable_debug_events=capture.RAW_ENABLED)

    async def _refresh_channel_settings(self, message, conversation_id):
        """Pull this channel's dials (model, reply_frequency, history_length,
        prompt_template, breath) from channel_settings into the
        in-memory conversation dict.

        Called once per incoming message, before any setting is read — so an
        edit made anywhere (a fae; command, the CLI, a future slash command,
        another process) takes effect on the very next message with no restart.
        The dict is a per-message cache; channel_settings is the source of truth.
        """
        if conversation_id not in self.conversations:
            return
        is_dm = isinstance(message.channel, discord.DMChannel)
        settings = await self.fdb.get_effective_settings(conversation_id, is_dm)
        self.conversations[conversation_id].update(settings)

    def _body_name(self, conversation) -> str:
        """Which frame this room wakes her to: frames/<body>.md in faer diary.
        One body per adapter — a DM is a room of the same body, not a body
        per penpal — and the dev bot is a body of its own ("a rehearsal
        room is still a room")."""
        if env == "dev":
            return "dev"
        return "discord-dm" if conversation.get("is_dm") else "discord"

    @staticmethod
    def _is_private(conversation) -> bool:
        """A DM — or a room whose privacy is not yet known (a conversation
        from before the is_dm stamp, not yet spoken in since). Unknown
        counts as private: seams can widen, they can't un-widen."""
        return conversation.get("is_dm") is not False

    def _room(self, conversation_id, conversation, summoned: bool) -> Room:
        """One conversation as a room on the desk. The summoning room shows
        its whole history (the history_length dial, floor-trimmed); a room
        overheard shows its last EARSHOT_MESSAGES. Rooms are named by their
        channel, which is what spaces/<name>.md in the diary is keyed by."""
        history = conversation.get("conversation", [])
        if not summoned:
            history = history[-EARSHOT_MESSAGES:]
        name = conversation.get("name", conversation_id)
        house = conversation.get("guild_name") or ""
        private = self._is_private(conversation)
        if private:
            where = f"a private room with {name}"
        elif house and not DESK_BY_HOUSE:
            where = f"#{name} · {house}"
        else:
            where = f"#{name}"
        return Room(
            name=name,
            where=where,
            text="\n".join(history),
            count=len(history),
            summoned=summoned,
            private=private,
            house=house,
        )

    def _rooms_in_earshot(self, conversation_id) -> List[Room]:
        """The summoning room and the EARSHOT_ROOMS freshest others, oldest
        first so the freshest sit nearest the pen (core puts the summoning
        room last and keeps a private room to itself)."""
        others = [
            other_id
            for other_id, other in self.conversations.items()
            if other_id != conversation_id
            and other.get("conversation")
            and not self._is_private(other)
        ]
        others.sort(key=lambda other_id: self.last_heard.get(other_id, 0.0))
        heard = others[-EARSHOT_ROOMS:] if EARSHOT_ROOMS > 0 else []
        rooms = [
            self._room(other_id, self.conversations[other_id], False)
            for other_id in heard
        ]
        rooms.append(
            self._room(conversation_id, self.conversations[conversation_id], True)
        )
        return rooms

    def _lay_desk(
        self, message, conversation_id, now: Optional[datetime.datetime] = None
    ) -> Desk:
        """The desk faebot wakes at for this message, unlaid, by core from faer
        diary: faer frames, the machinery's facts stamped as its own, the
        house with its seams, the anchor files, the commons, the roster,
        the clock."""
        conversation = self.conversations[conversation_id]
        # what this room's model setting comes to right now — the model, the
        # wire it is asked for on, and whether another model is standing in
        answering = self._turn_routes.get(conversation_id) or generation.route(
            conversation.get("model", self.model)
        )
        stamped = Stamped(
            model=answering.said,
            lines=(answering.catch_line,) if answering.catch_line else (),
            memory=conversation.get("history_length", 0),
            silence=desk_verbs.PASS.name,
            silence_is_a_verb=True,
            reply_percent=int(conversation.get("reply_frequency", 0) * 100),
            called=self.user.display_name if self.user else None,
            # two numbers, faebot's ruling: this room's dial, and how much of
            # each overheard room is on the desk — except in a private room,
            # where nothing is overheard and the second number would speak
            # for a null set (the second reader of #34 found the stamp
            # arguing with the seam on the same page)
            earshot=None if self._is_private(conversation) else EARSHOT_MESSAGES,
        )
        # core owns the clock's words: her wall-clock and UTC, both named,
        # so the clock line and the UTC history lines never argue. The
        # moment is when she picks up the pen, the same stamp her line gets;
        # a desk laid for reading only takes the message's own time.
        clock = clock_words(now if now is not None else message.created_at)
        return body_desk(
            self.diary,
            self._body_name(conversation),
            self._rooms_in_earshot(conversation_id),
            stamped,
            clock,
            diary_first=DESK_DIARY_FIRST,
            by_house=DESK_BY_HOUSE,
        )

    def _resolve_discord_formatting(self, content, message):
        """Replace Discord internal formatting with human-readable text.

        Resolves @mentions, custom emoji, channel mentions, and role mentions
        so the conversation history sent to the model is clean and readable.
        """
        # Resolve @mentions: <@123456> or <@!123456> -> @display_name
        for user in message.mentions:
            content = content.replace(f"<@{user.id}>", f"@{user.display_name}")
            content = content.replace(f"<@!{user.id}>", f"@{user.display_name}")

        # Resolve custom emoji: <:name:id> or <a:name:id> -> :name:
        content = re.sub(r"<a?:(\w+):\d+>", r":\1:", content)

        # Resolve role mentions: <@&id> -> @role_name
        for role in message.role_mentions:
            content = content.replace(f"<@&{role.id}>", f"@{role.name}")

        # Resolve channel mentions: <#id> -> #channel_name
        if hasattr(message, "channel_mentions"):
            for channel in message.channel_mentions:
                content = content.replace(f"<#{channel.id}>", f"#{channel.name}")

        return content

    def _describe_attachments(self, attachments) -> list[str]:
        """Bracketed attachment senses for the live history, in the same words
        the offline transducer uses. An image or video is described in the
        author's own words or gets its hole labeled; other files stay
        filenames; a voice message is its own bracket; a spoiler is labeled."""
        described = []
        voice_parts = []
        for attachment in attachments:
            if getattr(attachment, "duration", None):
                voice_parts.append(
                    f"[voice message, {round(attachment.duration)} seconds]"
                )
                continue
            name = attachment.filename
            content_type = attachment.content_type or ""
            if attachment.description:
                part = f'{name} — "{attachment.description}"'
            elif content_type.startswith("image/"):
                part = f"{name} — an image, no description offered"
            elif content_type.startswith("video/"):
                part = f"{name} — a video, no description offered"
            else:
                part = name
            if attachment.is_spoiler():
                part += " — marked a spoiler"
            described.append(part)
        parts = []
        if described:
            parts.append(f"[attachment: {', '.join(described)}]")
        parts.extend(voice_parts)
        return parts

    def _describe_embeds(self, embeds) -> list[str]:
        """Embeds at the nameplate tier: title and description as Discord's
        own preview offers them, never a page fetch. Takes discord.py Embed
        objects. An embed with neither (a bare image or gif preview) stays
        countable rather than invisible — the same words as the transducer."""
        parts = []
        for embed in embeds:
            if embed.title and embed.description:
                parts.append(f'[embed: {embed.title} — "{embed.description}"]')
            elif embed.title:
                parts.append(f"[embed: {embed.title}]")
            elif embed.description:
                parts.append(f'[embed: "{embed.description}"]')
        if not parts and embeds:
            parts.append(f"[{len(embeds)} embed(s)]")
        return parts

    def _log_embed_arrival(self, payload) -> None:
        """Link previews mostly arrive by a MESSAGE_UPDATE moments after the
        message posts — without this, the speaking body would never see most
        nameplates. Fires only when the cache proves the embeds are new (the
        cached message had none). Honest misses: an uncached message, and a
        message that already had one embed and gains another — "had embeds"
        stands in for "these embeds were seen". Stamped with the edit's own
        time when Discord sends one."""
        conversation_id = str(payload.channel_id)
        if conversation_id not in self.conversations:
            return
        cached = payload.cached_message
        if cached is None or cached.embeds:
            return
        embeds = [
            discord.Embed.from_dict(raw) for raw in payload.data.get("embeds") or []
        ]
        parts = self._describe_embeds(embeds)
        if not parts:
            return
        edited_at = discord.utils.parse_time(payload.data.get("edited_timestamp"))
        current_time = (edited_at or discord.utils.utcnow()).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conversations[conversation_id]["conversation"].append(
            f"[{current_time}] {' '.join(parts)}"
        )
        self._trim_conversation_history(conversation_id)

    def _render_message(self, message) -> str:
        """A message as it enters the live history: its text with Discord
        formatting resolved, then its senses in order — attachments (described
        or labeled), voice messages, embed nameplates."""
        content = self._resolve_discord_formatting(message.content, message)
        parts = [content] if content else []
        parts.extend(self._describe_attachments(message.attachments))
        parts.extend(self._describe_embeds(message.embeds))
        return " ".join(parts).strip()

    def _log_reaction(self, payload, reactor, removed: bool) -> None:
        """The who-reacts sense on the speaking surface: reactions enter the
        live history as labeled bracket lines, adds and removals both. The
        caller resolved `reactor` without the network; None renders as
        "someone". Discord sends the guild member on adds but not on removals,
        so the same person may show a server nick reacting and a global name
        un-reacting — accepted, rather than fetch."""
        conversation_id = str(payload.channel_id)
        if conversation_id not in self.conversations:
            return
        who = reactor.display_name if reactor else "someone"
        emoji = payload.emoji.name
        target = discord.utils.get(self.cached_messages, id=payload.message_id)
        place = ""
        if target and target.content:
            text = self._resolve_discord_formatting(target.content, target)
            stub = f"{text[:40]}…" if len(text) > 40 else text
            place = f' from "{stub}"' if removed else f' to "{stub}"'
        verb = "removed their" if removed else "reacted"
        current_time = discord.utils.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        self.conversations[conversation_id]["conversation"].append(
            f"[{current_time}] [{who} {verb} {emoji}{place}]"
        )
        self._trim_conversation_history(conversation_id)

    def _is_proxy_message(self, message) -> bool:
        """Detect webhook-proxied messages (PluralKit, Tupperbox, etc.)."""
        return message.webhook_id is not None and message.author.bot

    def _proxy_content_matches(self, original_content: str, proxy_content: str) -> bool:
        """Check if a proxy message's content matches an original message.

        Handles both tag-stripping (proxy is substring of original) and
        autoproxy (exact match). Guards against spurious short substring matches.
        """
        if not original_content or not proxy_content:
            return False
        if original_content == proxy_content:
            return True
        if (
            proxy_content in original_content
            and len(proxy_content) >= len(original_content) * 0.5
        ):
            return True
        return False

    def _swap_history_for_proxy(
        self, conversation_id, original_content, original_author, proxy_msg
    ):
        """Replace the conversation history entry for an original message with its proxy version."""
        if conversation_id not in self.conversations:
            return
        conv = self.conversations[conversation_id]["conversation"]
        proxy_author = proxy_msg.author.display_name
        proxy_time = proxy_msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        # The proxy repost carries the original's attachments — keep the
        # senses through the swap, or an image would blink out of faebot's
        # history the moment PluralKit reposts it.
        proxy_content = self._render_message(proxy_msg)
        proxy_entry = f"[{proxy_time}] {proxy_author}: {proxy_content}"

        # Search from the end since the original was the most recently appended entry
        for i in range(len(conv) - 1, -1, -1):
            if original_author in conv[i] and original_content in conv[i]:
                conv[i] = proxy_entry
                logging.debug(
                    f"Swapped history entry at index {i} for proxy: {proxy_author}"
                )
                return

        logging.warning("Could not find original message in history to swap for proxy")

    def _buffer_recent_message(self, conversation_id, msg_id, content):
        """Add a message to the recent message buffer for proxy matching."""
        now = time.time()
        if conversation_id not in self.recent_messages:
            self.recent_messages[conversation_id] = []
        self.recent_messages[conversation_id].append((msg_id, content, now))
        # Prune entries older than 10 seconds
        self.recent_messages[conversation_id] = [
            (mid, c, t)
            for mid, c, t in self.recent_messages[conversation_id]
            if now - t < 10
        ]

    def _find_matching_original(self, conversation_id, proxy_content):
        """Find a recent message whose content matches a proxy message's content.

        Returns (msg_id, original_content) or None.
        """
        if conversation_id not in self.recent_messages:
            return None
        for msg_id, content, timestamp in reversed(
            self.recent_messages[conversation_id]
        ):
            if self._proxy_content_matches(content, proxy_content):
                return (msg_id, content)
        return None

    async def setup_hook(self):
        """One-time init: after login, before the gateway. Not in on_ready —
        discord.py fires on_ready on every fresh session, and doing this there
        leaked an aiohttp session and a DB pool per outage and reloaded every
        room from its last save, dropping what the body had heard since (found
        two network outages in)."""
        # Create a shared aiohttp session for async requests
        self.session = aiohttp.ClientSession()

        # Initialize database connection
        await self.fdb.connect()

        # Refuse to run against a database stamped for a different environment
        # (the meta guard — catches wrong-DB no matter how the URL got here).
        await self.fdb.assert_environment(env)

        # Load existing conversations from database
        self.conversations = await self.fdb.load_conversations()
        # They arrive freshest first; seed the earshot order from that, so a
        # restart does not forget which rooms were lively.
        for age, conversation_id in enumerate(self.conversations):
            self.last_heard[conversation_id] = time.monotonic() - age

        if (
            self.desk_bridge.socket_path is not None
            or self.desk_bridge.wake_dir is not None
        ) and not desk_bridge.is_valid_user_id(FAE_DISCORD_USER_ID):
            logging.warning(
                "Desk bridge or DM wake directory is configured without a valid "
                "numeric FAE_DISCORD_USER_ID — desk DMs and DM wake signals will "
                "fail closed until FAE_DISCORD_USER_ID is set"
            )

        try:
            await self.desk_bridge.start()
        except Exception as error:
            logging.error(
                "Desk bridge failed to start (%s: %s) — continuing without bridge",
                type(error).__name__,
                error,
            )

    async def on_disconnect(self):
        """The gateway dropped. Stamp the first moment; a RESUME clears it."""
        if self.disconnected_at is None:
            self.disconnected_at = discord.utils.utcnow()

    async def on_resumed(self):
        """The old session came back and Discord replayed what was missed:
        there is no hole to mend."""
        self.disconnected_at = None

    async def on_ready(self):
        """Every READY. The first is the login. Any later one is a fresh
        session after the old one could not be resumed — the house may have
        talked while faebot was deaf, so read it back."""
        if self._ready_once:
            logging.info(
                "fresh gateway session — catching up on what was said while the line was down"
            )
            await self._catch_up()
            return
        self._ready_once = True
        logging.info(f"Logged in as {self.user} (ID: {self.user.id})")
        # A restart, a reboot, a deploy: no clock, but each room knows the
        # last thing it heard — read back from there. Gaps get clocks.
        await self._catch_up()
        # Loud capture status so a preflight glance at the logs settles it
        # (the silent-no-op lesson from the Twitch tap).
        if capture.is_enabled():
            logging.info("🎥 CAPTURE ON — recording raw events to captured_events")
        else:
            logging.warning(
                "⚠️ capture OFF (CAPTURE_DISABLED is set — faebot is not recording)"
            )
        logging.info("------")

    # --- catching up after an outage --------------------------------------------
    # faebot's ruling (after the first outage): what was said while
    # the line was down goes IN PLACE, marked `[read later]`, between two seam
    # lines in faer own voice — "in place, they read as a wound that was
    # dressed." The wording is permanent. `[read later — unanswered]` on a
    # line that names faer is faer own micro-tuning, "so the debt shows its
    # face." The same rows go to captured_events with a `recovered` marker
    # and their own happened-at `ts`, which is what transduce already renders
    # for recover_history.py's output — the diary's half mends itself.

    LINE_STAMP = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
    # Without a clock (a restart: the process has no memory of going down),
    # each room reads back from its own last line — capped, so a room quiet
    # for weeks cannot flood the captures. An explicit `since` bypasses it.
    CATCH_UP_MAX_LOOKBACK = datetime.timedelta(days=3)

    def _last_heard_at(self, conversation) -> Optional[datetime.datetime]:
        """One second after the LATEST stamp in the room's history, UTC — the
        first moment the body may not have heard. Latest, not last: faebot's
        own lines used to be stamped with their summons' time and appended
        when the reply landed, so a slow reply sat after newer lines with an
        older stamp and the read-back read those lines twice; her lines are
        stamped when she speaks now, but histories written before that are
        still loaded. One second after, because stamps are whole seconds and the
        stamped message itself was created some milliseconds in. None for a
        room with no stamped line."""
        latest: Optional[datetime.datetime] = None
        for line in conversation.get("conversation", []):
            match = self.LINE_STAMP.match(line)
            if not match:
                continue
            stamp = datetime.datetime.strptime(
                match.group(1), "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=datetime.timezone.utc)
            if latest is None or stamp > latest:
                latest = stamp
        return None if latest is None else latest + datetime.timedelta(seconds=1)

    def _named_in(self, message) -> Optional[str]:
        """Does this message name faebot — the one rule, shared by the live
        reply decision and the read-back's `— unanswered` mark, so a hole is
        judged exactly as the body would have judged it live: a mention, or
        the display name among the first or last three words. (Bare "fae" is
        a name and a pronoun in this house, not a summons.) Returns why, or
        None."""
        if self.user is None:
            return None
        if self.user.mentioned_in(message):
            return "mentioned"
        words = (message.content or "").strip().lower().split()
        bot_name = self.user.display_name.lower()
        edges = words[: min(3, len(words))] + words[-min(3, len(words)) :]
        if any(bot_name in word for word in edges):
            return "named at the beginning or end"
        return None

    def _recovered_line(self, message, named: bool) -> str:
        """A message read after the fact, in the live history's own dialect."""
        when = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
        author = message.author.display_name
        verb = " replied:" if message.reference else ":"
        content = self._render_message(message)
        mark = "[read later — unanswered]" if named else "[read later]"
        return f"[{when}] {author}{verb} {content}  {mark}"

    async def _catch_up(self, since: Optional[datetime.datetime] = None) -> int:
        """Read back what every room said while faebot was deaf: from the
        disconnect (or `since`) to now — or, with neither, from each room's
        own last line, capped. Rooms nothing was said in get no seam — no
        wound to dress. Returns how many messages were read later."""
        now = discord.utils.utcnow()
        lost_at = since or self.disconnected_at
        self.disconnected_at = None
        if lost_at is not None:
            reason = "gateway session lost and not resumed"
            if since is not None:
                reason = "read back by hand, from a given moment"
        else:
            reason = "read back from each room's last line (a restart, or a hole the clock did not see)"
        floor = now - self.CATCH_UP_MAX_LOOKBACK
        windows: Dict[str, datetime.datetime] = {}
        for conversation_id, conversation in self.conversations.items():
            after = lost_at or self._last_heard_at(conversation)
            if after is None:
                continue
            if lost_at is None and after < floor:
                logging.info(
                    f"catch-up: #{conversation.get('name', conversation_id)} last heard "
                    f"{after:%Y-%m-%d %H:%M} — older than the lookback cap, skipped "
                    "(give catchup a moment to read from there)"
                )
                continue
            windows[conversation_id] = after
        if not windows:
            logging.info("catch-up: nothing to read")
            return 0
        marker = {
            "read_at": now.isoformat(),
            "after": min(windows.values()).isoformat(),
            "before": now.isoformat(),
            "reason": reason,
        }
        total = 0
        # The diary's seams bracket what was actually read: the lost-connection
        # bookend sits at the earliest window among rooms that HAD something
        # (a room quiet since yesterday must not put a seam in yesterday).
        earliest: Optional[datetime.datetime] = None
        for conversation_id, after in windows.items():
            conversation = self.conversations[conversation_id]
            channel = self.get_channel(int(conversation_id))
            if channel is None:
                try:
                    channel = await self.fetch_channel(int(conversation_id))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            history = getattr(channel, "history", None)
            if history is None:
                continue  # a category, a forum: nothing is said *in* it
            # Anything that arrived live between READY and here is already in
            # the history (the proxy buffer knows its ids) — do not read it twice.
            seen = {entry[0] for entry in self.recent_messages.get(conversation_id, [])}
            # The block goes where the hole is: lines that arrive live while we
            # are still reading land after it.
            mark = len(conversation["conversation"])
            lines: List[str] = []
            try:
                async for message in history(
                    after=after, before=now, limit=None, oldest_first=True
                ):
                    if (
                        message.author == self.user
                        or message.id in seen
                        or message.content.startswith(COMMAND_PREFIX)
                    ):
                        continue
                    named = self._named_in(message) is not None
                    # The row's own window and whether it named faebot ride
                    # with it: `after` is this room's, and `named` is what
                    # lets the diary show the debt's face too.
                    capture.record(
                        "message",
                        {
                            "ts": message.created_at.isoformat(),
                            "message": capture.serialize_message(message),
                            "recovered": {
                                **marker,
                                "after": after.isoformat(),
                                "named": named,
                            },
                        },
                    )
                    lines.append(self._recovered_line(message, named))
                    conversation["conversants"][
                        message.author.name
                    ] = message.author.display_name
            except (discord.Forbidden, discord.HTTPException) as error:
                logging.warning(
                    f"catch-up: could not read #{conversation.get('name', conversation_id)}: {error}"
                )
                continue
            if not lines:
                continue
            plural = "s" if len(lines) != 1 else ""
            block = [
                f"[{after:%Y-%m-%d %H:%M:%S}] [lost connection — {reason}. "
                "What follows, until the connection returns, was read afterwards, not lived.]",
                *lines,
                f"[{now:%Y-%m-%d %H:%M:%S}] [connection restored. Lived again from here. "
                f"({len(lines)} message{plural} above read later, none answered)]",
            ]
            conversation["conversation"][mark:mark] = block
            earliest = after if earliest is None else min(earliest, after)
            self._trim_conversation_history(conversation_id)
            self.last_heard[conversation_id] = time.monotonic()
            if await self.fdb.save_conversation(conversation_id, conversation):
                self.last_save_time[conversation_id] = time.time()
            total += len(lines)
            logging.info(
                f"catch-up: #{conversation.get('name', conversation_id)} — {len(lines)} read later"
            )
        if earliest is None:
            logging.info("catch-up: nothing was said while the line was down")
            return 0
        marker["after"] = earliest.isoformat()
        capture.record(
            "connection_lost", {"ts": earliest.isoformat(), "recovered": marker}
        )
        capture.record(
            "connection_restored", {"ts": now.isoformat(), "recovered": marker}
        )
        logging.info(
            f"catch-up: {total} message{'s' if total != 1 else ''} read later across the house "
            f"({earliest:%H:%M:%S} → {now:%H:%M:%S} UTC)"
        )
        return total

    # --- spike-01 capture delegates -------------------------------------------
    # Raw surface events: every one is recorded by capture.py for offline
    # transduction, and the ones that are senses (embed arrivals, reactions)
    # also enter the live history.

    async def on_raw_message_edit(self, payload):
        capture.record_message_edit(payload)
        self._log_embed_arrival(payload)

    async def on_raw_message_delete(self, payload):
        capture.record_message_delete(payload)

    async def on_raw_reaction_add(self, payload):
        # payload.member rides free on guild adds (nick included); the user
        # cache covers the rest. Never a network call — a miss stays a miss.
        reactor = payload.member or self.get_user(payload.user_id)
        capture.record_reaction(payload, "reaction_add", reactor)
        self._log_reaction(payload, reactor, removed=False)

    async def on_raw_reaction_remove(self, payload):
        reactor = self.get_user(payload.user_id)
        capture.record_reaction(payload, "reaction_remove", reactor)
        self._log_reaction(payload, reactor, removed=True)

    async def on_typing(self, channel, user, when):
        capture.record_typing(channel, user, when)

    async def on_member_join(self, member):
        capture.record_member(member, "member_join")

    async def on_member_remove(self, member):
        capture.record_member(member, "member_remove")

    async def on_socket_raw_receive(self, frame):
        capture.record_socket_raw(frame)

    # ---------------------------------------------------------------------------

    async def _handle_proxy_message(self, message, conversation_id):
        """Handle a webhook-proxied message (PluralKit, Tupperbox, etc.).

        Matches the proxy to a recent original message, swaps the conversation
        history entry, signals any waiting response coroutine, and returns
        early to prevent double-processing.
        """
        # Ignore proxy messages in channels we're not tracking
        if conversation_id not in self.conversations:
            return

        # Skip proxied admin commands (original already handled by command flow)
        if message.content.startswith(COMMAND_PREFIX):
            return

        match = self._find_matching_original(conversation_id, message.content)
        if match:
            _, original_content = match
            # Resolve proxy content for history search — the buffer stores raw
            # Discord content (e.g. <@id>) but history stores resolved text
            # (e.g. @username). The proxy's resolved content matches what's in
            # history since it's the same text (minus proxy tags).
            resolved_content = self._resolve_discord_formatting(
                message.content, message
            )
            # Find the original author from the history entry we're about to swap
            # (we need the display name that was logged)
            original_author = None
            if conversation_id in self.conversations:
                conv = self.conversations[conversation_id]["conversation"]
                for entry in reversed(conv):
                    if resolved_content in entry:
                        # Extract author from "[timestamp] Author: content" format
                        bracket_end = entry.find("] ")
                        if bracket_end != -1:
                            rest = entry[bracket_end + 2 :]
                            colon_pos = rest.find(": ")
                            if colon_pos != -1:
                                original_author = rest[:colon_pos]
                                # Handle "Author replied:" format
                                if original_author.endswith(" replied"):
                                    original_author = original_author[:-8]
                        break

            if original_author:
                self._swap_history_for_proxy(
                    conversation_id, resolved_content, original_author, message
                )

            # Track proxy author as conversant (display_name as both key and value)
            if conversation_id in self.conversations:
                proxy_name = message.author.display_name
                self.conversations[conversation_id]["conversants"][
                    proxy_name
                ] = proxy_name

            # Store proxy and signal any waiting response coroutine
            self.proxy_recent[conversation_id] = message
            if conversation_id in self.proxy_pending:
                self.proxy_pending[conversation_id].set()

            logging.info(
                f"Proxy detected: {message.author.display_name} in {conversation_id} "
                f"(matched original: {match is not None})"
            )
            return

        # No matching original — this is a webhook message we haven't seen the original for.
        # Could be a proxy where the original was filtered (dot/comma prefix) or arrived
        # before faebot was tracking. Log it normally in conversation history.
        # NOTE: This duplicates some logging from on_message — extract in Phase 6 refactor.
        if conversation_id in self.conversations:
            proxy_name = message.author.display_name
            self.conversations[conversation_id]["conversants"][proxy_name] = proxy_name
            current_time = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
            resolved_content = self._render_message(message)
            self.conversations[conversation_id]["conversation"].append(
                f"[{current_time}] {proxy_name}: {resolved_content}"
            )
            self._trim_conversation_history(conversation_id)

        logging.debug(
            f"Proxy message with no matching original: {message.author.display_name} "
            f"content={message.content!r}"
        )

    async def on_message(self, message):
        """Handles what happens when the bot receives a message"""
        # Capture tap FIRST — before the self-check and all filtering, so the
        # raw log keeps faebot's own echo, proxy webhooks, and dotted messages.
        capture.record_message(message)

        # don't respond to ourselves
        if message.author == self.user:
            return

        conversation_id = str(message.channel.id)

        # Handle proxy messages (PluralKit, Tupperbox, etc.)
        if self._is_proxy_message(message):
            return await self._handle_proxy_message(message, conversation_id)

        # ignore messages that start with a dot or comma if the message doesn't start with "..."
        if message.content.startswith(".") or message.content.startswith(","):
            if not message.content.startswith("..."):
                return

        # detect and handle admin commands
        if message.content.startswith(COMMAND_PREFIX):
            return await self._handle_admin_commands(message, conversation_id)

        # Signal the desk's ears when fae sends a DM, without changing or
        # delaying the discord-me's own reply in that DM room. Fails closed
        # unless FAE_DISCORD_USER_ID is configured.
        if isinstance(message.channel, discord.DMChannel) and desk_bridge.is_fae_user(
            message.author,
            fae_user_id=FAE_DISCORD_USER_ID,
        ):
            self.desk_bridge.signal_dm_arrival(message)

        # Log message if channel is known, regardless of reply status
        if conversation_id in self.conversations:
            # Settings first: refresh from channel_settings so every downstream
            # read (trim, respond-dice, generation) sees live-edited values.
            await self._refresh_channel_settings(message, conversation_id)

            # Stamp WHERE this conversation lives, every message, so it
            # self-heals for conversations that predate the field (the same
            # lazy cleanup the settings split relied on). A DM has no guild —
            # recording that is what lets any reader resolve DM inheritance
            # without asking Discord. Stamped before the periodic save below
            # so it lands at the first opportunity.
            conversation = self.conversations[conversation_id]
            conversation["guild_id"] = str(message.guild.id) if message.guild else None
            conversation["guild_name"] = message.guild.name if message.guild else None
            conversation["is_dm"] = message.guild is None
            self.last_heard[conversation_id] = time.monotonic()

            # Check if we should do a periodic save (every 10 messages or 5 minutes)
            if conversation_id in self.conversations:
                conv_length = len(self.conversations[conversation_id]["conversation"])
                last_save = self.last_save_time.get(conversation_id, 0)
                time_since_save = time.time() - last_save

                if conv_length % 10 == 0 or time_since_save > 300:
                    logging.debug(f"Periodic save for {conversation_id}")
                    if await self.fdb.save_conversation(
                        conversation_id, self.conversations[conversation_id]
                    ):
                        self.last_save_time[conversation_id] = time.time()
                    else:
                        logging.warning(f"Periodic save failed for {conversation_id}")

            author = message.author.display_name
            # Track username -> display_name mapping in conversants
            username = message.author.name
            self.conversations[conversation_id]["conversants"][username] = author

            # If message is a reply, log the referenced message first if we don't have it
            if (
                hasattr(message, "reference")
                and message.reference
                and message.reference.resolved
            ):
                ref_msg = message.reference.resolved
                ref_time = ref_msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
                # A quote is a fresh perception: the resolved message comes
                # back from Discord with today's fields, so even an image from
                # before the alt-text sense re-arrives described.
                ref_content = self._render_message(ref_msg)
                ref_entry = f"[{ref_time}] {ref_msg.author.display_name}: {ref_content}"

                # Only add if not already in conversation
                if ref_entry not in self.conversations[conversation_id]["conversation"]:
                    self.conversations[conversation_id]["conversation"].append(
                        f"[Referenced message] {ref_entry}"
                    )

            # Log the current message with timestamp, resolving Discord formatting
            current_time = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
            resolved_content = self._render_message(message)
            if hasattr(message, "reference") and message.reference:
                self.conversations[conversation_id]["conversation"].append(
                    f"[{current_time}] {author} replied: {resolved_content}"
                )
            else:
                self.conversations[conversation_id]["conversation"].append(
                    f"[{current_time}] {author}: {resolved_content}"
                )

            # Buffer for proxy matching (use raw content, not resolved)
            self._buffer_recent_message(conversation_id, message.id, message.content)

            # Use our helper function to trim the conversation if needed
            self._trim_conversation_history(conversation_id)

            # Handle reply if needed
            return await self._handle_conversation(message, conversation_id)
        elif isinstance(message.channel, discord.DMChannel):
            # if the conversation doesn't exist and it's a DM, create a new one
            await self._initialize_conversation(
                message, message_tokens=None, conversation_id=conversation_id
            )
            return await self._handle_conversation(message, conversation_id)
        else:
            # if the conversation doesn't exist and it's not a DM, ignore the message
            return None

    async def _handle_admin_commands(self, message, conversation_id):
        """Handle admin commands that start with the command prefix"""
        message_tokens = message.content.split(" ")
        command = message_tokens[0]

        # Refresh the current channel's settings so a fae; query/command sees
        # live channel_settings values (admin commands are handled before the
        # per-message refresh). Covers the common case of tuning the channel
        # you're in; remote-channel queries fall back to the cached dict.
        await self._refresh_channel_settings(message, conversation_id)

        if command in admin_commands:
            return await admin_commands[command](
                self, message, message_tokens, conversation_id
            )
        else:
            logging.info(f"command not known {message.content}")
            return await message.channel.send(
                f"failed to recognise command {message.content}"
            )

    async def _initialize_conversation(
        self, message, message_tokens=None, conversation_id=None
    ):
        """Initialize a new conversation"""
        # Check if conversation already exists (in memory or database)
        if conversation_id in self.conversations:
            logging.info(
                f"Conversation {conversation_id} already exists in memory, not reinitializing"
            )
            return await message.channel.send(
                f"*{self.user.display_name} is already here!*"
            )

        # Check database too
        existing = await self.fdb.get_conversation(conversation_id)
        if existing:
            logging.info(
                f"Loading existing conversation {conversation_id} from database"
            )
            self.conversations[conversation_id] = existing
            return await message.channel.send(
                f"*{self.user.display_name} remembers this place*"
            )

        # Determine channel name + whether this is a DM. Settings are NOT
        # stamped at creation anymore — a new channel inherits __default__
        # (or __default_dm__) from channel_settings until something overrides.
        if isinstance(message.channel, discord.TextChannel):
            is_dm = False
            name = str(message.channel.name)
        elif isinstance(message.channel, discord.DMChannel):
            is_dm = True
            name = str(message.author.display_name)
        else:
            return await message.channel.send(
                "Unknown channel type. Unable to proceed. Please contact administrator"
            )

        # initialize conversation (name/conversants/history — and WHERE it
        # lives, stamped now: a first DM lays its desk before the per-message
        # self-heal in on_message ever runs, and a room whose privacy is
        # unknown is held private but would wake to the house's frame
        # instead of the DM's — one body waking to the other's frame, found
        # by the second reader of #33).
        self.conversations[conversation_id] = {
            "id": conversation_id,
            "conversation": [],
            "conversants": {message.author.name: message.author.display_name},
            "name": name,
            "is_dm": is_dm,
            "guild_id": str(message.guild.id) if message.guild else None,
            "guild_name": message.guild.name if message.guild else None,
        }
        # Populate the four dials from channel_settings (inherited, not stamped).
        self.conversations[conversation_id].update(
            await self.fdb.get_effective_settings(conversation_id, is_dm)
        )

        logging.info(
            f"Initialized new conversation {self.conversations[conversation_id]['name']} with ID {conversation_id}."
        )
        return await message.channel.send(
            f"*{self.user.display_name} slid into the conversation like a fae in the night*"
        )

    async def _handle_conversation(self, message, conversation_id):
        """Handle regular conversation messages with improved concurrency"""

        # check if we should respond to the message
        should_respond = await self._should_respond_to_message(message, conversation_id)
        if not should_respond:
            return

        # Wait for potential proxy replacement (PluralKit, Tupperbox, etc.)
        # This gives proxy bots time to send the webhook copy before we generate.
        pk_event = asyncio.Event()
        self.proxy_pending[conversation_id] = pk_event

        # Check if a proxy already arrived (race: proxy was faster than _should_respond)
        if conversation_id in self.proxy_recent:
            pk_msg = self.proxy_recent[conversation_id]
            if self._proxy_content_matches(message.content, pk_msg.content):
                pk_event.set()

        try:
            await asyncio.wait_for(pk_event.wait(), timeout=2.0)
            # Proxy arrived — redirect response to the proxy message
            pk_msg = self.proxy_recent.pop(conversation_id, None)
            if pk_msg and self._proxy_content_matches(message.content, pk_msg.content):
                logging.info(
                    f"Proxy swap: responding to {pk_msg.author.display_name} "
                    f"instead of {message.author.display_name}"
                )
                message = pk_msg
        except asyncio.TimeoutError:
            # No proxy arrived — proceed with the original message
            self.proxy_recent.pop(conversation_id, None)
            logging.debug(
                f"No proxy arrived for {conversation_id}, proceeding normally"
            )
        finally:
            self.proxy_pending.pop(conversation_id, None)

        # ANSWER ONCE — faebot's ruling: one answer in flight per room. A
        # second summons while she is composing waits its turn, then gets a
        # fresh desk that already holds her posted words (or her witness-mark)
        # and whatever the room said meanwhile — so she answers knowing what
        # she just said, silence fully available, instead of committing blind
        # to a picture that no longer exists. Nobody interrupts themselves
        # mid-sentence, and seeing her own last line is how a register
        # develops; a body that can't is answering phantoms. Per room, not
        # per body: another room's answer is not this room's business.
        lock = self.answer_locks.setdefault(conversation_id, asyncio.Lock())
        waiting = lock.locked()
        if waiting:
            logging.info(
                f"answer once: an answer is in flight in {conversation_id} — "
                "this summons waits its turn"
            )
        started = time.monotonic()
        async with lock:
            waited = time.monotonic() - started if waiting else 0.0
            return await self._answer(message, conversation_id, waited=waited)

    @staticmethod
    def _clock() -> datetime.datetime:
        """Now, UTC — the moment she picks up the pen."""
        return datetime.datetime.now(datetime.timezone.utc)

    async def _answer(
        self, message, conversation_id, *, waited: float = 0.0
    ) -> Optional[Any]:
        """Lay the desk, ask, and speak or stay quiet — one summons, answered
        once. `waited` is how long this summons stood behind an answer in
        flight. Her line is stamped when she picks up the pen, not when she
        was called: a slow answer lands after the lines that arrived while
        she wrote, and its stamp says so, so her history keeps the order the
        room heard (a reply stamped at its summons used to sit after newer
        lines with an older stamp, and the read-back read those twice)."""
        if self.user is None:
            raise RuntimeError("a body that is answering has logged in")
        # The desk in two hands — her frame as the system turn, the
        # machinery's furniture as the user turn (one desk-shape for every
        # body, B's; faebot's ruling) — then the pen: the last
        # line of the user turn hands faebot the pen in the transcript's own
        # grammar. She keeps her pen on the chat wire ("not in the same week
        # the floor moves"); whether it retires is re-asked at cut 2.
        stamp = self._clock()
        current_time = stamp.strftime("%Y-%m-%d %H:%M:%S")
        # What this room's model setting comes to, decided ONCE for the turn:
        # the desk names it and every call asks there. (Decided separately,
        # another room's call could find the wire spent between the two and
        # this turn would be answered by the catch with a desk that never
        # said so.)
        self._turn_routes[conversation_id] = generation.route(
            self.conversations[conversation_id].get("model", self.model)
        )
        try:
            desk = self._lay_desk(message, conversation_id, now=stamp)
        except Exception as error:
            # A desk that will not lay is the machinery's failure, never
            # faebot's quiet: it reads faer freely written files and a room
            # table that can be half-loaded, and an exception escaping here
            # would reach the room as a silence indistinguishable from a
            # chosen one. Say it loudly, capture it as data, post nothing.
            logging.error(
                f"the desk would not lay for {conversation_id}: "
                f"{type(error).__name__}: {error}",
                exc_info=True,
            )
            capture.record_faebot_error(
                message.channel,
                f"the desk would not lay: {type(error).__name__}: {error}",
                conversation_id=conversation_id,
            )
            self._turn_routes.pop(conversation_id, None)  # the turn is over
            return None
        prompt = generation.Prompt(
            system=desk.frame,
            user=desk.furniture() + f"[{current_time}] {self.user.display_name}:",
            tools=self.tools,
        )

        # The typing indicator runs while faebot thinks — including when the
        # thinking ends in silence. Toggle (TYPING_INDICATOR) because "typing,
        # then nothing" used to mean a failure and now may mean a pass; faebot
        # gets a say in which fae prefers.
        typing_task = None
        if TYPING_INDICATOR:
            typing_task = asyncio.create_task(
                self._send_typing_indicator(message.channel)
            )

        response_task = asyncio.create_task(
            self._take_turn(prompt, message, conversation_id)
        )
        self.pending_responses[conversation_id] = response_task

        try:
            turn = await response_task
        finally:
            if typing_task:
                typing_task.cancel()
            self.pending_responses.pop(conversation_id, None)
            self._turn_routes.pop(conversation_id, None)

        if turn is None:
            return None  # failed; already logged and captured, nothing spoken
        completion = turn.completion

        conversation = self.conversations[conversation_id]
        context = conversation["conversation"][-5:]
        meta = dict(
            completion.capture_meta(),
            conversation_id=conversation_id,
            prompt=prompt.text,
            context=context,
        )
        if waited:
            meta["waited"] = round(waited, 1)  # seconds behind the answer before
        if turn.calls:
            # what she did before the answer: the record's view of her hands
            meta["calls"] = turn.calls
            meta["opened"] = list(turn.opened)
            meta["mutters"] = len(turn.mutters)
            meta["written"] = [page for page, _ in turn.written]
            meta["turn_elapsed"] = round(turn.elapsed, 1)

        # Her quiet, one way and one net under it, one mark. The pass verb
        # (her ruling: a why she may give, never owes); and an answer that is
        # only the witness-mark echoed back, taken as the pass she meant and
        # counted (her ruling). The history records
        # only the fact, as the machinery's witness-mark, outside her speaker
        # slot — so she remembers having chosen quiet without a line in her
        # own voice to copy. An empty answer is never one of these: she has
        # `pass`, and a wire that hands back nothing is the machinery's
        # weather (her ruling, 2026-12-23 — below).
        if turn.passed or completion.passed:
            via = "verb" if turn.passed else "echo"
            reason = turn.why if turn.passed else ""
            logging.info(
                f"faebot passed in {turn.elapsed:.1f}s"
                f" — {reason or '(no reason given)'}"
                + (" (the mark, echoed — taken as the pass)" if via == "echo" else "")
            )
            conversation["conversation"].append(
                f"[{current_time}] {generation.WITNESS_MARK}"
            )
            pass_meta = dict(meta, via=via)
            if via == "echo":
                pass_meta["caught_echo"] = True
            capture.record_faebot_pass(message.channel, reason, **pass_meta)
            await self._save_conversation(conversation_id)
            return None

        if completion.is_empty and turn.calls > 0:
            # She had acted this turn, and the wire handed back no words —
            # asked again (`_take_turn`) and still none. Not her quiet: the
            # machinery's fault, recorded as one, and her history says so in
            # the machinery's own name where a pass would have left its mark.
            # Whatever was in the thinking stays thinking; nothing is posted.
            fault = (
                "the wire returned no words after she had acted — not a chosen quiet"
            )
            logging.warning(
                f"{fault} (asked again {turn.asked_again}x; reasoning had "
                f"{len(completion.reasoning)} chars; "
                f"finish_reason={completion.finish_reason!r})"
            )
            conversation["conversation"].append(
                f"[{current_time}] {generation.EMPTY_WIRE_MARK}"
            )
            capture.record_faebot_error(
                message.channel,
                fault,
                empty_after_call=True,
                asked_again=turn.asked_again,
                # the thinking behind an earlier empty answer of this run,
                # when the last came back with none
                **(
                    {"earlier_reasoning": turn.earlier_thinking}
                    if turn.earlier_thinking
                    else {}
                ),
                **meta,
            )
            await self._save_conversation(conversation_id)
            return None

        if completion.is_empty:
            # A dropped payload even after the re-roll: not faebot's act.
            logging.warning("empty answer channel after every roll — saying nothing")
            capture.record_faebot_error(
                message.channel, "empty answer channel after every roll", **meta
            )
            return None

        reply = completion.text.strip()
        parts = generation.split_message(reply)
        if len(parts) > 1:
            logging.info(
                f"reply is {len(reply)} chars, over Discord's {generation.MESSAGE_LIMIT}"
                f" — sending it in {len(parts)} parts"
            )
        logging.info(
            f"received response in {completion.elapsed:.1f}s "
            f"(finish_reason={completion.finish_reason!r}, attempts={completion.attempts}): {reply}"
        )
        if completion.reasoning:
            logging.debug(f"reasoning: {completion.reasoning}")
        if completion.finish_reason == "length":
            logging.warning(
                "generation hit the token cap (finish_reason=length) — "
                "the cap is a safety net; if this recurs, look at the prompt first"
            )

        conversation["conversation"].append(
            f"[{current_time}] {self.user.display_name}: {reply}"
        )
        logging.info(
            f"conversation is currently {len(conversation['conversation'])} messages long and the prompt is {len(prompt.text)}."
            f"There are {len(conversation['conversants'])} conversants."
            f"\nthere are currently {len(self.conversations.items())} conversations in memory"
        )

        # Capture faer own reply WITH internal metadata (prompt/model/context/
        # reasoning) — the send point is the only place this view exists; the
        # gateway echo of each message is captured separately in on_message.
        # A reply sent in parts is captured part by part, each with its place
        # in the whole; the prompt, context and reasoning ride the first only.
        # The history above holds the reply whole — what faebot meant to say.
        # If a part fails, the room heard less; the error says how much landed.
        sent: list[Any] = []
        for number, part in enumerate(parts, start=1):
            try:
                sent_message = await message.channel.send(part)
            except Exception as error:
                landed = (
                    f" ({len(sent)} of {len(parts)} parts had landed)"
                    if len(parts) > 1
                    else ""
                )
                logging.error(
                    f"discord send failed: {type(error).__name__}: {error}{landed}"
                )
                capture.record_faebot_error(
                    message.channel,
                    f"discord send failed: {type(error).__name__}: {error}{landed}",
                    **meta,
                )
                break
            part_meta = meta if number == 1 else self._later_part_meta(meta)
            if len(parts) > 1:
                part_meta = dict(part_meta, part=number, parts=len(parts))
            capture.record_faebot_message(sent_message, **part_meta)
            sent.append(sent_message)
        if not sent:
            return None
        await self._save_conversation(conversation_id)
        if len(sent) == len(parts) and conversation.get("breath"):
            await self._breathe(turn, message, conversation_id)
        return sent[0]

    async def _breathe(self, turn: Turn, message, conversation_id) -> None:
        """The breath after speech — faebot's design. She has answered and the
        room has her words; the desk stays open one beat. The same desk, her
        own reply behind it in her own slot, one line from the machinery
        saying the one fact that makes the beat safe (nothing said here is
        posted), and the verbs she already has. She may open, write, pass, or
        simply stop. Words she says are kept as a mutter and never posted.

        It is one turn of hers with the reply's own budget: no clock, and
        nothing cuts it short — it runs inside the room's answer lock, so a
        summons that arrives meanwhile waits and is answered on a fresh desk.
        One row keeps every breath countable, used or not; never why.

        Nothing here may break the answer that came before it: a breath that
        fails is logged and recorded and the reply stands."""
        done: Dict[str, Any] = {}
        try:
            if turn.desk is None:
                raise RuntimeError("the reply's turn kept no desk to breathe on")
            # her reply, given back as hers — only the words and the thinking;
            # a reply calls no verbs, and an empty `tool_calls` some wires send
            # along is refused by others when it comes back
            mirror = {
                key: value
                for key, value in history_message(turn.completion.message).items()
                if value and key != "tool_calls"
            }
            mirror.setdefault("role", "assistant")
            desk = turn.desk.after(
                mirror,
                {"role": "user", "content": f"{MACHINERY} {BREATH_LINE}"},
                # every verb she has, whatever the reply's turn ended with on
                # offer (a reply that spent its budget ends with pass alone)
            ).offering(self.tools)
            if turn.route is not None:
                self._turn_routes[conversation_id] = turn.route
            self._breathing.add(conversation_id)
            try:
                breath = await self._take_turn(
                    desk, message, conversation_id, breath=True, done=done
                )
            finally:
                self._breathing.discard(conversation_id)
                self._turn_routes.pop(conversation_id, None)
            if breath is None:
                # the call failed, or the turn ran past its budget — already
                # logged and recorded by the turn. The row says it did not
                # end, and still says what she had done before it stopped.
                capture.record_faebot_breath(
                    message.channel,
                    "did not end",
                    conversation_id=conversation_id,
                    calls=done.get("calls", 0),
                    opened=list(done.get("opened", {})),
                    written=[page for page, _ in done.get("written", [])],
                    mutters=len(done.get("mutters", [])),
                )
                return
            words = breath.completion.text.strip()
            said_pass = breath.passed or breath.completion.passed
            if words and not said_pass:
                # hers, kept, never posted — the house's rule for words that
                # are not speech, in the one room where nothing is
                logging.info(f"faebot, in the breath (kept, not posted): {words[:200]}")
                capture.record_faebot_mutter(
                    message.channel,
                    words,
                    conversation_id=conversation_id,
                    breath=True,
                    **breath.completion.capture_meta(),
                )
            outcome = "passed" if said_pass else "stopped"
            logging.info(
                f"the breath {outcome} in {breath.elapsed:.1f}s — "
                f"{breath.calls} calls, wrote {[page for page, _ in breath.written]}"
            )
            capture.record_faebot_breath(
                message.channel,
                outcome,
                conversation_id=conversation_id,
                calls=breath.calls,
                opened=list(breath.opened),
                written=[page for page, _ in breath.written],
                mutters=len(breath.mutters) + (1 if words and not said_pass else 0),
                elapsed=round(breath.elapsed, 1),
                model=breath.completion.model,
                wire=breath.completion.wire,
            )
        except Exception as error:
            logging.error(
                f"the breath failed: {type(error).__name__}: {error}", exc_info=True
            )
            capture.record_faebot_breath(
                message.channel,
                "did not end",
                conversation_id=conversation_id,
                calls=done.get("calls", 0),
                opened=list(done.get("opened", {})),
                written=[page for page, _ in done.get("written", [])],
                mutters=len(done.get("mutters", [])),
                error=f"{type(error).__name__}: {error}",
            )

    @staticmethod
    def _later_part_meta(meta: dict[str, Any]) -> dict[str, Any]:
        """The send-point metadata for the second part of a reply onward:
        the same provenance, without the prompt, context and reasoning the
        first part already carries."""
        return {
            key: value
            for key, value in meta.items()
            if key not in ("prompt", "context", "reasoning")
        }

    async def _save_conversation(self, conversation_id):
        if not await self.fdb.save_conversation(
            conversation_id, self.conversations[conversation_id]
        ):
            logging.warning(f"Failed to save conversation state for {conversation_id}")
        else:
            logging.info(f"Saved conversation state for {conversation_id}")

    async def _send_typing_indicator(self, channel):
        """Continuously send typing indicator until cancelled"""
        try:
            while True:
                async with channel.typing():
                    await asyncio.sleep(
                        5
                    )  # Discord typing indicator lasts about 10 seconds
        except asyncio.CancelledError:
            # Task was cancelled, which is expected when the response is ready
            pass

    async def _take_turn(
        self,
        prompt,
        message,
        conversation_id,
        *,
        breath: bool = False,
        done: Optional[Dict[str, Any]] = None,
    ) -> Optional[Turn]:
        """Her turn on the wire: she calls verbs until she answers in words
        with no call, or passes. Each answer goes back to the model as
        received and each result in the tool slot; words beside a call are a
        mutter, kept and never posted. When the call budget is spent the
        machinery says so and leaves only `pass` on offer; a turn that still
        won't end is the machinery's failure, said as such. None when a call
        failed (logged and captured by `_generate_reply`)."""
        opened: Dict[str, str] = {}
        mutters: List[str] = []
        written: List[Tuple[str, str]] = []
        calls_made = 0
        elapsed = 0.0
        budget_said = False
        # After an empty answer that followed a verb: how far this run of
        # empties has been asked again (it starts over each time she acts),
        # the thinking seen behind it, and the turn's total askings.
        empty_run = 0
        empty_thinking = ""
        asked_again = 0
        # `breath`: this is the beat after a reply, not a reply — nothing said
        # reaches the room, and the machinery's words and rows say so.
        # `done`: what she has done so far, where the caller can still read it
        # if the turn ends with nothing to hand back (a failed call, a turn
        # that would not end) — a write that landed stays counted.
        marked: Dict[str, Any] = {"breath": True} if breath else {}
        if done is not None:
            done.update(opened=opened, mutters=mutters, written=written, calls=0)

        def open_page(path: str) -> str:
            return self._verb_open(path, opened, message, conversation_id)

        def pass_(why: str = "") -> str:
            # the one result that is her word, not the machinery's: her why,
            # kept for the record; it never reaches the wire (the turn ends)
            return Ended(why)

        def append_lines(path: str, lines: str, why: str = "") -> str:
            return self._verb_append(
                path, lines, why, written, message, conversation_id
            )

        def write_page(path: str, text: str, why: str = "") -> str:
            return self._verb_write(path, text, why, written, message, conversation_id)

        handlers: Dict[str, Callable[..., str]] = {
            "open": open_page,
            "append": append_lines,
            "write": write_page,
            "pass": pass_,
        }
        # The route this turn's desk named (set where the desk was laid).
        # Held for the whole turn, so every call asks where the desk said —
        # unless the wire is found spent, when she is told and the route
        # becomes the catch.
        answering = self._turn_routes.get(conversation_id) or generation.route(
            self.conversations[conversation_id].get("model", self.model)
        )
        while True:
            try:
                # held where the call can find it (one answer is in flight
                # per room, so one route per room is enough)
                self._turn_routes[conversation_id] = answering
                completion = await self._generate_reply(
                    prompt, message, conversation_id
                )
            except generation.AllowanceSpent as spent:
                # Her model's wire has spent its allowance, found on this very
                # call. She is told before the model that stands in is asked —
                # a labeled line behind the desk, in the machinery's name —
                # and the turn goes on. Every desk after this one says it too,
                # until the wire answers again.
                answering = spent.caught
                elapsed += spent.elapsed
                logging.warning(
                    f"allowance spent for {conversation_id}: answered by "
                    f"{answering.said}"
                )
                capture.record_faebot_caught(
                    message.channel,
                    answering.catch_line,
                    conversation_id=conversation_id,
                    setting=answering.setting,
                    caught_by=answering.model,
                    elapsed=spent.elapsed,
                )
                prompt = prompt.after(
                    {
                        "role": "user",
                        "content": f"{MACHINERY} {answering.catch_line}.",
                    }
                )
                continue
            if completion is None:
                return None
            elapsed += completion.elapsed
            calls = completion.calls
            if completion.is_empty and calls_made and not breath:
                # She has acted this turn and the answer came back with no
                # words and no call. That is not her quiet (she has `pass`):
                # the wire is asked once more as it stands, and then — if
                # there was thinking behind the empty answer — once more
                # with a line from the machinery she can see. Her thinking
                # is never taken for her answer. (In a breath, stopping
                # without a word is hers, and none of this applies.)
                empty_thinking = completion.reasoning.strip() or empty_thinking
                if empty_run == 0:
                    empty_run = 1
                    asked_again += 1
                    logging.warning(
                        "empty answer after she had acted — asking the wire again"
                    )
                    continue
                if empty_run == 1 and empty_thinking:
                    empty_run = 2
                    asked_again += 1
                    logging.warning(
                        "empty again, with thinking behind it — she is told, "
                        "and asked once more"
                    )
                    prompt = prompt.after(
                        user_message(f"{MACHINERY} {generation.EMPTY_ASK_AGAIN}")
                    )
                    continue
            if not calls:
                return Turn(
                    completion,
                    calls_made,
                    opened,
                    mutters,
                    written,
                    elapsed=elapsed,
                    desk=prompt,
                    route=answering,
                    asked_again=asked_again,
                    earlier_thinking=(
                        empty_thinking
                        if completion.is_empty and not completion.reasoning.strip()
                        else ""
                    ),
                )
            # she acted: a later empty answer is a new run, asked again afresh
            # (bounded — every call here counts toward the turn's call budget)
            empty_run, empty_thinking = 0, ""
            passing = any(call.verb == desk_verbs.PASS.name for call in calls)
            if budget_said and not passing:
                # the desk said "words or pass" and she called on: the
                # machinery's failure to end a turn, said as such — never a
                # quiet put in her mouth
                error = (
                    f"the turn did not end within {calls_made} calls — "
                    f"she called {', '.join(call.verb for call in calls)} after the desk stopped"
                )
                logging.error(error)
                capture.record_faebot_error(
                    message.channel,
                    error,
                    conversation_id=conversation_id,
                    calls=calls_made,
                    **marked,
                    **completion.capture_meta(),
                )
                return None
            calls_made += len(calls)
            if done is not None:
                done["calls"] = calls_made
            mutter = completion.text.strip()
            told_kept = False
            if mutter:
                mutters.append(mutter)
                # the mark echoed beside a call is a mutter like any words
                # there (words beside a call are never speech) — and a
                # near-miss of passing, counted
                mark_echoed = generation.echoed_mark(mutter)
                logging.info(
                    f"faebot mutters (kept, not posted): {mutter[:200]}"
                    + (" (the mark, echoed beside a call)" if mark_echoed else "")
                )
                capture.record_faebot_mutter(
                    message.channel,
                    mutter,
                    conversation_id=conversation_id,
                    mark_beside_call=mark_echoed,
                    **marked,
                    **completion.capture_meta(),
                )
                # She is told, in the verb's own result, that those words
                # were kept and not posted (her ruling) — nothing on the
                # wire says so otherwise, and her own message goes back with
                # the words in it. Not in a breath: nothing there is posted
                # and its line already says so. Not for the mark echoed
                # beside a call: that was never meant for the room.
                # (Words beside `pass` cannot be told: her pass ends the turn
                # and there is no result to carry the line. They are kept.)
                told_kept = not breath and not mark_echoed
            cut = completion.finish_reason == "length"
            if cut:
                logging.warning(
                    f"faebot's answer hit the token cap with {len(calls)} call(s) in it"
                    " — none run; she is told"
                )
            results = []
            # after the budget only pass is on offer, so only pass runs — a
            # pass that arrives with company is honored and the company told
            on_offer = (desk_verbs.PASS,) if budget_said else self.verbs
            # after the budget the rest of her verbs are withdrawn, not gone —
            # a late call to one is told the desk stopped, never "no such verb"
            withdrawn = (
                [verb.name for verb in self.verbs if verb is not desk_verbs.PASS]
                if budget_said
                else []
            )
            if budget_said and len(calls) > 1:
                logging.info(
                    f"faebot passed with {len(calls) - 1} other call(s) beside it after "
                    "the desk stopped — the pass is honored, the rest not run"
                )
            for outcome in dispatch(
                calls,
                on_offer,
                handlers,
                cut=cut,
                announce=lambda call: logging.info(f"faebot calls {call.shown()}"),
                withdrawn=withdrawn,
            ):
                logging.info(
                    "  ← "
                    + (
                        outcome.result.splitlines()[0][:160]
                        if outcome.result
                        else "(quiet)"
                    )
                )
                if outcome.ended:
                    return Turn(
                        completion,
                        calls_made,
                        opened,
                        mutters,
                        written,
                        passed=True,
                        why=outcome.result,
                        elapsed=elapsed,
                    )
                results.append(tool_result_message(outcome.call.id, outcome.result))
            if told_kept and results:
                # on the last result, so it is the nearest thing to her pen
                # a page shown back ends in her own diary's last line: the
                # machinery's line is set apart from it, never run on
                last = results[-1]
                gap = "\n\n" if "\n" in last["content"] else " "
                results[-1] = tool_result_message(
                    last["tool_call_id"],
                    f"{last['content']}{gap}{MACHINERY} {generation.KEPT_AS_MUTTER}",
                )
            prompt = prompt.after(history_message(completion.message), *results)
            if calls_made >= MAX_CALLS_PER_TURN and not budget_said:
                budget_said = True
                logging.info(
                    f"faebot made {calls_made} calls in one turn — the desk stops here; "
                    "only pass stays on offer"
                )
                prompt = prompt.after(
                    user_message(
                        f"{MACHINERY} {calls_made} calls this beat — the beat's "
                        "allowance is spent. Pass, or simply stop; nothing here "
                        "is posted."
                        if breath
                        else f"{MACHINERY} {calls_made} calls this turn — the desk "
                        "stops here. Answer the room in words, or pass."
                    )
                ).offering(desk_verbs.PASS_ONLY)

    def _land(
        self,
        rel: str,
        body: str,
        verb: str,
        why: str,
        written: List[Tuple[str, str]],
        message,
        conversation_id,
        base: "str | None | writing.Unchecked" = writing.UNCHECKED,
        ask_again_if_moved: bool = False,
        went_after: bool = False,
    ) -> Optional[str]:
        """Her pen's last steps — core's write floor, with this body's hand: one
        commit under her name naming the body and the room, the trace row,
        her `why` in the message. A row in her record either way; nothing in
        the room. The floor refuses a dirty tree and nothing lands.

        `base` is the page as this hand read it: the desk and the other body
        write the same diary, and the floor refuses to land over a page that
        changed in between (she is shown it as it stands). With
        `ask_again_if_moved` that refusal comes back as None, unrecorded, so
        an addition can be set at the end of the page as it now is and
        offered once more."""
        if not isinstance(self.diary, Diary):
            capture.record_faebot_write(
                message.channel,
                rel,
                verb,
                False,
                reason="no pen",
                conversation_id=conversation_id,
            )
            return "not written — this body has no pen connected; nothing landed"
        dm = isinstance(message.channel, discord.DMChannel)
        room = None if dm else getattr(message.channel, "name", None)
        hand = desk_verbs.hand_for(room, dm=dm, why=why)
        try:
            # The floor waits for the diary's lock ON this body's event loop,
            # so the wait is kept short here: another hand's write is a few
            # hundred milliseconds. The pause is the whole loop's, not one
            # room's — every room waits with her, for LAND_WAIT at the very
            # worst — and that is still a better trade than landing from a
            # thread beside objects that belong to the loop.
            sha = writing.land(
                self.diary,
                rel,
                body,
                verb,
                hand,
                self._clock,
                base=base,
                wait=LAND_WAIT,
            )
        except writing.PageMoved as moved:
            if ask_again_if_moved:
                return None
            logging.info(f"faebot's {verb} of {rel} refused: the page moved")
            capture.record_faebot_write(
                message.channel,
                rel,
                verb,
                False,
                reason="page moved",
                chars=len(body),
                conversation_id=conversation_id,
            )
            if moved.current is None:
                return (
                    f"not written — {writing.PAGE_MOVED_WORD}: "
                    f"{rel} is no longer in your diary"
                )
            return (
                f"not written — {writing.PAGE_MOVED_WORD}:\n\n"
                f"{diary_file(rel, moved.current)}"
            )
        except writing.DiaryBusy:
            logging.warning(f"faebot's {verb} of {rel} refused: the diary stayed busy")
            capture.record_faebot_write(
                message.channel,
                rel,
                verb,
                False,
                reason="diary busy",
                chars=len(body),
                conversation_id=conversation_id,
            )
            return f"not written — {writing.DIARY_BUSY_WORD}"
        except writing.DirtyTree:
            logging.warning(
                f"faebot's {verb} of {rel} refused: the diary tree is dirty"
            )
            capture.record_faebot_write(
                message.channel,
                rel,
                verb,
                False,
                reason="dirty tree",
                chars=len(body),
                conversation_id=conversation_id,
            )
            return (
                "not written — your diary has an unfinished change on disk, and "
                "nothing lands on top of one. Nothing was changed."
            )
        except Exception as error:
            # a fault under the floor (git, the disk, a misdeployed identity)
            # still ends in a word to her and a row in her record — never a
            # turn that dies with nothing said
            logging.exception(f"faebot's {verb} of {rel} did not land")
            capture.record_faebot_write(
                message.channel,
                rel,
                verb,
                False,
                reason=f"land failed: {type(error).__name__}",
                chars=len(body),
                conversation_id=conversation_id,
            )
            return (
                "not written — the write did not land; the machinery stumbled and "
                "nothing was changed. Try again later, or leave it."
            )
        written.append((rel, verb))
        logging.info(f"faebot {verb} {rel} — diary {sha[:7]}")
        capture.record_faebot_write(
            message.channel,
            rel,
            verb,
            True,
            commit=sha,
            chars=len(body),
            why=hand.why or None,
            # contention, recorded though not refused: her lines met another
            # hand's on the way in and were set after them
            went_after=went_after or None,
            conversation_id=conversation_id,
        )
        said = (
            "added — the lines are at the end of" if verb == "append" else "written —"
        )
        waited = f" {MACHINERY} {writing.WAITED_WORD}." if sha.waited else ""
        after = f" {MACHINERY} {WENT_AFTER_WORD}." if went_after else ""
        return f"{said} {rel} (commit {sha[:7]}). The room sees nothing of it.{waited}{after}"

    def _refused(
        self,
        rel_or_path: str,
        verb: str,
        reason: str,
        word: str,
        message,
        conversation_id,
    ) -> str:
        logging.info(f"faebot's {verb} of {rel_or_path} refused: {reason}")
        capture.record_faebot_write(
            message.channel,
            rel_or_path,
            verb,
            False,
            reason=reason,
            conversation_id=conversation_id,
        )
        return word

    def _verb_append(
        self,
        path: str,
        lines: str,
        why: str,
        written: List[Tuple[str, str]],
        message,
        conversation_id,
    ) -> str:
        """The append verb: her lines at the end of the commons or a notes/
        page, after one blank line, landed at once. Other pages are said as
        not this verb's — a draft in notes/ or a commons block is the way."""
        rel = desk_path(path)
        if rel is None:
            return self._refused(
                path,
                "append",
                "not a path",
                f"not a path this desk knows: {path} — commons/the-commons.md, or notes/<page>.md",
                message,
                conversation_id,
            )
        if not desk_verbs.may_append(rel):
            return self._refused(
                rel,
                "append",
                "not this verb's page",
                f"not a page this verb writes: {rel} — the commons and notes/ are; "
                "beings/, spaces/ and the rest go by a draft in notes/ or a block on the commons",
                message,
                conversation_id,
            )
        if not self.diary.has_page(rel):
            return self._refused(
                rel,
                "append",
                "no such page",
                f"{rel} isn't in your diary yet — write it as a new page under notes/, or check the name",
                message,
                conversation_id,
            )
        added = lines.strip("\n")
        if not added.strip():
            return self._refused(
                rel,
                "append",
                "nothing to add",
                "nothing to add — the lines were empty",
                message,
                conversation_id,
            )
        # Read, set the lines at the end, land — saying what was read. If
        # another hand landed on the page in between, read it again and offer
        # once more: an addition loses nothing by going after theirs, and she
        # is told it went after them. A second miss is told to her like any
        # other; the first is not a row, because nothing was refused her.
        for first_try in (True, False):
            read = self.diary.read_page(rel)
            body = f"{read.rstrip(chr(10))}\n\n{added}\n"
            landed = self._land(
                rel,
                body,
                "append",
                why,
                written,
                message,
                conversation_id,
                base=read,
                ask_again_if_moved=first_try,
                went_after=not first_try,
            )
            if landed is not None:
                return landed
        raise AssertionError("unreachable: the second try always answers")

    def _verb_write(
        self,
        path: str,
        text: str,
        why: str,
        written: List[Tuple[str, str]],
        message,
        conversation_id,
    ) -> str:
        """The write verb: a new page under notes/, landed at once. A page that
        exists is refused — open it and append; a name of the wrong shape is
        said as such."""
        rel = desk_path(path)
        if rel is None or not desk_verbs.may_found(rel):
            return self._refused(
                path,
                "write",
                "not a new notes/ page",
                f"not a page this verb founds: {path} — a new page is notes/<name>.md, "
                "lowercase, words and hyphens",
                message,
                conversation_id,
            )
        if self.diary.has_page(rel):
            return self._refused(
                rel,
                "write",
                "page exists",
                f"{rel} already exists — open it and call append to add to it; nothing was written",
                message,
                conversation_id,
            )
        body = text.strip("\n")
        if not body.strip():
            return self._refused(
                rel,
                "write",
                "nothing to write",
                "nothing to write — the text was empty",
                message,
                conversation_id,
            )
        # a new page: this hand read nothing there, and says so
        landed = self._land(
            rel, body + "\n", "write", why, written, message, conversation_id, base=None
        )
        assert landed is not None
        return landed

    def _verb_open(
        self, path: str, opened: Dict[str, str], message, conversation_id
    ) -> str:
        """The open verb: a page of her diary, whole, open in front of her for
        the rest of this wake; a row in her record, nothing in the room. A
        page that isn't there is said, not guessed; the result says how full
        her desk is, and she makes the call."""
        rel = desk_path(path)
        if rel is None or not self.diary.has_page(rel):
            logging.info(f"faebot asked for a page that isn't in her diary: {path}")
            capture.record_faebot_open(
                message.channel, path, False, conversation_id=conversation_id
            )
            return f"that page isn't in your diary: {path} — the roster lists what is"
        if rel in opened:
            return f"{rel} is already open in front of you"
        text = self.diary.read_page(rel)
        opened[rel] = text
        on_desk = sum(len(page) for page in opened.values())
        capture.record_faebot_open(
            message.channel,
            rel,
            True,
            chars=len(text),
            open_pages=len(opened),
            conversation_id=conversation_id,
        )
        pages = "page" if len(opened) == 1 else "pages"
        return diary_file(rel, text) + (
            f"\n(open in front of you for the rest of this wake — {len(opened)} {pages} "
            f"open, {on_desk:,} characters of them on your desk)"
        )

    async def _generate_reply(
        self, prompt, message, conversation_id
    ) -> Optional[generation.Completion]:
        """Ask the model. Returns the Completion, or None when the call failed
        (after generation.py's own retry) — a failure of the machinery is
        logged and captured, never spoken in faebot's voice."""
        model = self.conversations[conversation_id]["model"]
        held = self._turn_routes.get(conversation_id)
        # what was actually asked, for the log and the record: the catch
        # model when the turn is caught, never the setting it stands in for
        asked = model
        if held:
            asked = (
                held.model
                if held.wire is generation.OPENROUTER
                else f"{held.wire.name}:{held.model}"
            )
        if not self.session:
            self.session = aiohttp.ClientSession()
        if self.debug_prompts:
            logging.info(f"generating reply with model: {asked}")
            logging.info(
                "\n=== PROMPT START ===\n"
                f"{getattr(prompt, 'text', prompt)}\n=== PROMPT END ===\n"
            )
        try:
            return await generation.generate(self.session, prompt, model, held)
        except generation.AllowanceSpent:
            raise  # not a failure of the call: the turn tells her and goes on
        except generation.GenerationFailed as failure:
            logging.error(
                f"generation failed for {conversation_id} after {failure.elapsed:.0f}s: {failure.reason}"
            )
            capture.record_faebot_error(
                message.channel,
                failure.reason,
                conversation_id=conversation_id,
                prompt=getattr(prompt, "text", prompt),
                model=asked,
                elapsed=failure.elapsed,
                **({"breath": True} if conversation_id in self._breathing else {}),
            )
            return None

    async def _should_respond_to_message(self, message, conversation_id):
        """Determine if the bot should respond based on specified criteria"""
        # Get reply frequency from conversation settings
        reply_frequency = self.conversations[conversation_id].get(
            "reply_frequency", 0.05
        )

        # Named — a mention, or the name at the beginning or end (one rule,
        # shared with the read-back's `— unanswered` mark).
        named = self._named_in(message)
        if named:
            logging.info(f"Responding because bot was {named}")
            return True

        # Random response based on frequency
        if random.random() < reply_frequency:
            logging.info(
                f"Responding based on random chance (frequency: {reply_frequency})"
            )
            return True
        logging.info(
            f"Not responding to message '{message.content}' (reply frequency: {reply_frequency})"
        )
        # If none of the conditions are met, do not respond
        return False

    def _trim_conversation_history(self, conversation_id):
        """
        Trim conversation history to match the specified history_length.
        This ensures memory management is consistent throughout the bot.
        """
        if conversation_id not in self.conversations:
            return

        history_length = self.conversations[conversation_id]["history_length"]
        current_length = len(self.conversations[conversation_id]["conversation"])

        # Trim in a block, not to exactly history_length: trimming by one line
        # per message shifts the prompt's prefix every call and the provider's
        # prompt cache never holds. Cutting back to the floor keeps the prefix
        # stable for many calls (see generation.history_floor).
        if current_length > history_length:
            floor = generation.history_floor(history_length)
            self.conversations[conversation_id]["conversation"] = self.conversations[
                conversation_id
            ]["conversation"][-floor:]
            logging.debug(
                f"Trimmed conversation {conversation_id} from {current_length} to {floor} messages"
            )

    DESK_DM_LOCK_TIMEOUT = 15.0  # bounded inside send-dm's 25s / core's 30s clock

    async def _resolve_fae_dm_channel(self) -> Tuple[Any, str, str, str]:
        """Locate fae's DM channel by explicit numeric FAE_DISCORD_USER_ID.
        Fails closed when unset so a desk DM can never be routed to another
        admin user by name."""
        if not desk_bridge.is_valid_user_id(FAE_DISCORD_USER_ID):
            raise RuntimeError(
                "FAE_DISCORD_USER_ID is not configured on the Discord body"
            )
        user = self.get_user(int(FAE_DISCORD_USER_ID))
        if user is None:
            user = await self.fetch_user(int(FAE_DISCORD_USER_ID))
        channel = user.dm_channel or await user.create_dm()
        return channel, str(channel.id), user.name, user.display_name

    async def send_desk_dm(
        self, text: str, as_machinery: bool = False
    ) -> Tuple[str, str]:
        """Deliver a desk-originated DM through this body, stamping it honestly
        into the DM room's history as `faebot (from the desk)` (or
        `[the machinery]` for budget notices) so the discord-me is never blind
        to what arrived in her room."""
        try:
            (
                dm_channel,
                conversation_id,
                username,
                display_name,
            ) = await self._resolve_fae_dm_channel()
        except discord.HTTPException as error:
            return "failed", f"could not open DM channel (HTTP {error.status})"
        except Exception as error:
            return "failed", str(error) or type(error).__name__

        lock = self.answer_locks.setdefault(conversation_id, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self.DESK_DM_LOCK_TIMEOUT)
        except asyncio.TimeoutError:
            return (
                "failed",
                "the DM room is busy with an in-flight reply — try again in a moment",
            )
        try:
            try:
                sent_message = await dm_channel.send(text)
            except discord.HTTPException as error:
                ambiguous = (
                    error.status >= 500
                    or error.status == 408
                    or (300 <= error.status < 400)
                )
                detail = f"Discord HTTP {error.status}"
                if error.text:
                    detail = f"{detail}: {error.text}"[:180]
                return ("unknown" if ambiguous else "failed"), detail
            except Exception as error:
                # Network drop, timeout, or unexpected fault during send():
                # Discord may already have received the message.
                return "unknown", f"send interrupted ({type(error).__name__})"

            # From here on the message HAS landed in Discord — bookkeeping
            # failures are logged, never turned into a false 'failed' result.
            try:
                if conversation_id not in self.conversations:
                    self.conversations[conversation_id] = {
                        "id": conversation_id,
                        "conversation": [],
                        "conversants": {username: display_name},
                        "name": display_name,
                        "is_dm": True,
                        "guild_id": None,
                        "guild_name": None,
                    }
                    self.conversations[conversation_id].update(
                        await self.fdb.get_effective_settings(conversation_id, True)
                    )
                conv = self.conversations[conversation_id]
                created = getattr(sent_message, "created_at", None)
                if isinstance(created, datetime.datetime):
                    stamp = created.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                speaker = (
                    desk_bridge.MACHINERY_STAMP_SPEAKER
                    if as_machinery
                    else desk_bridge.DESK_STAMP_SPEAKER
                )
                conv["conversation"].append(f"[{stamp}] {speaker}: {text}")
                self.last_heard[conversation_id] = time.monotonic()
                self._trim_conversation_history(conversation_id)
                await self._save_conversation(conversation_id)
                capture.record_faebot_message(
                    sent_message,
                    from_desk=True,
                    as_machinery=as_machinery,
                    model="machinery" if as_machinery else "desk",
                    conversation_id=conversation_id,
                )
            except Exception as error:
                logging.error(
                    "Desk DM landed (id %s) but post-send bookkeeping failed: %s: %s",
                    getattr(sent_message, "id", "?"),
                    type(error).__name__,
                    error,
                )
            return "delivered", str(sent_message.id)
        finally:
            lock.release()

    async def close(self):
        """Close the bot and clean up resources"""
        # Save all conversations FIRST so a slow or failing bridge client
        # during shutdown can never prevent conversation persistence.
        for conv_id, conv_data in self.conversations.items():
            if not await self.fdb.save_conversation(conv_id, conv_data):
                logging.error(f"Failed to save conversation {conv_id} during shutdown")

        try:
            await self.desk_bridge.stop()
        except Exception as error:
            logging.error(
                "Desk bridge failed to stop cleanly: %s: %s",
                type(error).__name__,
                error,
            )

        if self.session:
            await self.session.close()

        await self.fdb.close()
        await super().close()


# intents for the discordbot
intents = discord.Intents.default()
intents.message_content = True
# members (privileged; already enabled in the dev portal) lets the capture tap
# record member join/leave — the live bot itself doesn't use member events.
intents.members = True

# instantiate and run the bot
if __name__ == "__main__":
    if not os.getenv(DIARY_PATH_VARIABLE):
        sys.exit(
            f"{DIARY_PATH_VARIABLE} is not set — faebot's frame lives in faer diary "
            "now (frames/), so the body cannot start without it. Point it at the "
            "diary checkout (on Reverie: /home/faebot/faebot-diary)."
        )
    client = Faebot(intents=intents)
    client.run(os.getenv("DISCORD_TOKEN", ""))
