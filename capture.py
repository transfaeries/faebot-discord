"""Discord capture tap (born in faebot-core spike 01; graduated 2026-07-06).

A *thin, faithful, default-on, maximalist* recorder that appends raw Discord events
to the `captured_events` Postgres table so we can transduce them into faebot-core
`Observation`s offline (in faebot-private/snippets/discord/). It is the sibling of
faebot-twitch's capture tap and the in-process successor to the standalone
spike01_listener: record everything the surface gives us, reason about none of it
here — reconciliation is faebot's cognition, not the adapter's.

Design rules (load-bearing — this runs inside the LIVE bot on fly):
  * **Default-on, kill-switchable.** Capture is how faebot perceives — it runs
    unless CAPTURE_DISABLED is set truthy ("1"/"true"/"yes"), the redeploy-free
    kill switch if it ever misbehaves. ""/"0"/"false"/"no"/unset all mean
    capture ON (so a documented default in fly.toml can't foot-gun).
    CAPTURE_RAW=0 additionally disables just the raw gateway-frame catch-all
    if its volume gets silly.
  * **Never breaks the bot.** Every extraction + write is wrapped; a failure is
    swallowed, never raised into the bot. A gap in the corpus is marked at both
    EDGES and only there: the first failed write of a run logs a warning naming
    the kind and the error, the rest of the run stays at debug, and the first
    write that lands closes it with the number of rows the gap lost. One warning
    per row would bury the line that says when the gap began, exactly when
    someone needs to read the journal. An extraction failure (a serialiser) stays
    at debug: a broken serialiser is a bug, and the tests are its witness.
    Writes are fired as background tasks so a slow or dormant database can
    never delay faebot's reply path.
  * **Faithful & maximalist.** We record raw fields verbatim, drop nothing, and
    interpret nothing. The raw socket catch-all captures gateway events we never
    coded for — the bitter-lesson discipline.
  * **Capture-only.** Nothing recorded here feeds the prompt the live bot sends
    to its model. This is corpus accumulation for offline spikes, not cognition.
  * **Append-only.** Rows are inserted, never updated; the BIGSERIAL id is the
    watermark the offline pull script pages through.

Payload shapes deliberately match spike01_listener's JSONL rows, so the offline
pull script can reconstruct byte-shape-identical lines for transduce.py.
"""

import asyncio
import datetime
import json
import logging
import os
from typing import Any, Dict, Optional


# Default-on: only an explicitly truthy CAPTURE_DISABLED turns capture off.
CAPTURE_ENABLED = os.getenv("CAPTURE_DISABLED", "").strip().lower() in (
    "",
    "0",
    "false",
    "no",
)
RAW_ENABLED = CAPTURE_ENABLED and os.getenv("CAPTURE_RAW", "1") != "0"

# The database handle is injected at startup (see init) to avoid a circular import.
_database: Optional[Any] = None

# Fire-and-forget insert tasks — referenced here so they aren't garbage-collected.
_pending_writes: set = set()


def init(database) -> None:
    """Give the tap its database handle (a FaebotDatabase). Called once at startup."""
    global _database
    _database = database
    logging.info(
        "capture: %s (raw catch-all: %s)",
        "ENABLED — recording to captured_events" if CAPTURE_ENABLED else "off",
        "on" if RAW_ENABLED else "off",
    )


def is_enabled() -> bool:
    return CAPTURE_ENABLED and _database is not None


# --- the writer ---------------------------------------------------------------


def record(kind: str, payload: Dict[str, Any]) -> None:
    """Queue one raw event row. `kind` names the surface event (message,
    message_edit, faebot_message, socket_raw, ...); `payload` carries the raw
    surface attributes verbatim. The timestamp is stamped here, synchronously,
    so ordering survives the background write."""
    if not is_enabled():
        return
    try:
        captured_at = datetime.datetime.now(datetime.timezone.utc)
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        task = asyncio.get_running_loop().create_task(
            _write(kind, captured_at, payload_json)
        )
        _pending_writes.add(task)
        task.add_done_callback(_pending_writes.discard)
    except Exception as error:
        # Capture must never disturb the bot — log and move on.
        logging.debug(
            "capture record failed (%s): %s: %s", kind, type(error).__name__, error
        )


async def _write(kind: str, captured_at: datetime.datetime, payload_json: str) -> None:
    try:
        if _database is None:  # is_enabled() already checked; this appeases mypy
            return
        landed = await _database.save_captured_event(kind, captured_at, payload_json)
    except Exception as error:
        _gap_begin(kind, f"{type(error).__name__}: {error}")
        return
    if landed is False:
        # The body dropped the row without raising at all (no pool).
        _gap_begin(kind, "no database pool")
        return
    _gap_end()


# ------------------------------------------------------------------ the gap
# A real outage drops thousands of rows (the tap records every frame, typing
# event and presence row). One warning per row would bury the first line — the
# one that says when the gap began — at the moment someone needs to read the
# journal. So the run is marked at its two edges and nowhere else, and the
# closing edge carries the count a later reader of the corpus needs. No timer:
# the edges are writes. Two honest limits follow from that. The count is per
# gap, not per outage: a write that was already in flight and fails AFTER
# another has landed opens a small gap of its own, so one recovery can read
# as a large gap closing and a one-row gap after it — no row goes uncounted,
# but the rows of one outage may be told in two lines. And the closing line
# names the kind and error the run BEGAN with; later failures in the same
# run may have had other causes.
_gap_open = False
_gap_rows = 0
_gap_kind = ""
_gap_error = ""


def _gap_begin(kind: str, reason: str) -> None:
    global _gap_open, _gap_rows, _gap_kind, _gap_error
    _gap_rows += 1
    if _gap_open:
        logging.debug("capture write failed (%s): %s", kind, reason)
        return
    _gap_open = True
    _gap_kind = kind
    _gap_error = reason
    logging.warning(
        "capture write failed (%s): %s — the corpus has a gap from here; "
        "further failures stay quiet until a write lands",
        kind,
        reason,
    )


def _gap_reset() -> None:
    """Forget any open gap without saying anything (for tests and restarts)."""
    global _gap_open, _gap_rows, _gap_kind, _gap_error
    _gap_open = False
    _gap_rows = 0
    _gap_kind = ""
    _gap_error = ""


def _gap_end() -> None:
    global _gap_open, _gap_rows, _gap_kind, _gap_error
    if not _gap_open:
        return
    logging.warning(
        "capture writes are landing again — the gap closed; rows lost: %d "
        "(the run began with %s: %s)",
        _gap_rows,
        _gap_kind,
        _gap_error,
    )
    _gap_open = False
    _gap_rows = 0
    _gap_kind = ""
    _gap_error = ""


# --- serialisers (lifted from spike01_listener — proven shapes) -----------------


def serialize_user(user: Any) -> Optional[Dict[str, Any]]:
    if user is None:
        return None
    return {
        "id": getattr(user, "id", None),
        "name": getattr(user, "name", None),
        "display_name": getattr(user, "display_name", None),
        "bot": getattr(user, "bot", None),
        "system": getattr(user, "system", None),
    }


def serialize_channel(channel: Any) -> Optional[Dict[str, Any]]:
    if channel is None:
        return None
    return {
        "id": getattr(channel, "id", None),
        "name": getattr(channel, "name", None),
        "type": str(getattr(channel, "type", None)),
        "guild_id": getattr(getattr(channel, "guild", None), "id", None),
    }


def serialize_emoji(emoji: Any) -> Dict[str, Any]:
    return {
        "name": getattr(emoji, "name", None),
        "id": getattr(emoji, "id", None),
        "custom": getattr(emoji, "id", None) is not None,
    }


def serialize_message(message: Any) -> Dict[str, Any]:
    return {
        "id": message.id,
        "content": message.content,
        "author": serialize_user(message.author),
        "channel": serialize_channel(message.channel),
        "guild_id": getattr(message.guild, "id", None),
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        # webhook_id is set for PluralKit / webhook reposts — the proxy churn.
        "webhook_id": message.webhook_id,
        "type": str(message.type),
        "reply_to": getattr(message.reference, "message_id", None)
        if message.reference
        else None,
        # A quote is a fresh perception: the resolved reference arrives from
        # Discord with today's fields, so a quoted image re-arrives described
        # even when its original row predates the alt-text sense (or the
        # corpus). A list only when Discord resolved the reference — None
        # otherwise, so "unresolved" never reads as "had no attachments".
        # Carries every field the renderers read, so a quoted spoiler or
        # voice message says so at both of faebot's bodies.
        "reply_to_attachments": [
            {
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "description": attachment.description,
                "duration_secs": attachment.duration,
                "spoiler": attachment.is_spoiler(),
            }
            for attachment in message.reference.resolved.attachments
        ]
        if message.reference
        and getattr(message.reference.resolved, "attachments", None) is not None
        else None,
        "mentions": [user.id for user in message.mentions],
        "role_mentions": [role.id for role in message.role_mentions],
        "channel_mentions": [channel.id for channel in message.channel_mentions],
        "mention_everyone": message.mention_everyone,
        "attachments": [
            {
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "size": attachment.size,
                # The alt text — the author's own words for what an image
                # shows. None = the field was live but nothing was offered;
                # rows captured before it existed lack the key entirely
                # (downstream renders the three states differently).
                "description": attachment.description,
                "title": attachment.title,
                "width": attachment.width,
                "height": attachment.height,
                # Voice messages carry a length in seconds; None otherwise.
                "duration_secs": attachment.duration,
                "spoiler": attachment.is_spoiler(),
                # The CDN link is signed and short-lived (~24h), so it only
                # serves a prompt reader — but not capturing it is the one
                # irreversible mistake.
                "url": attachment.url,
            }
            for attachment in message.attachments
        ],
        # A list of shapes since 2026-08-31 (link previews are embeds — their
        # titles carry real content); older rows hold a bare count.
        "embeds": [
            {
                "type": embed.type,
                "title": embed.title,
                "description": embed.description,
                "url": embed.url,
                "provider": getattr(embed.provider, "name", None),
            }
            for embed in message.embeds
        ],
        "stickers": [sticker.name for sticker in message.stickers],
        "reactions": [
            {"emoji": str(reaction.emoji), "count": reaction.count}
            for reaction in message.reactions
        ],
    }


# --- recorders (one per surface event; all no-ops unless enabled) ---------------


def record_message(message: Any) -> None:
    """Every incoming message, called at the very top of on_message — BEFORE the
    self-check and all filtering, so we also capture faebot's own echo (the
    from-the-outside view of faer speech), proxy webhooks, and dotted messages."""
    if not is_enabled():
        return
    try:
        record("message", {"message": serialize_message(message)})
    except Exception as error:
        logging.debug("capture message failed: %s: %s", type(error).__name__, error)


def record_message_edit(payload: Any) -> None:
    """Raw edit event — fires even for uncached messages. The gateway payload
    carries the new content; cached_before (when we have it) carries the old."""
    if not is_enabled():
        return
    try:
        cached = payload.cached_message
        record(
            "message_edit",
            {
                "message_id": payload.message_id,
                "channel_id": payload.channel_id,
                "guild_id": payload.guild_id,
                "cached_before": serialize_message(cached) if cached else None,
                "raw_data": payload.data,
            },
        )
    except Exception as error:
        logging.debug("capture edit failed: %s: %s", type(error).__name__, error)


def record_message_delete(payload: Any) -> None:
    """Raw delete event — the PluralKit churn's deleted originals show up here
    (their content was already captured at on_message time, so an id suffices)."""
    if not is_enabled():
        return
    try:
        cached = payload.cached_message
        record(
            "message_delete",
            {
                "message_id": payload.message_id,
                "channel_id": payload.channel_id,
                "guild_id": payload.guild_id,
                "cached_before": serialize_message(cached) if cached else None,
            },
        )
    except Exception as error:
        logging.debug("capture delete failed: %s: %s", type(error).__name__, error)


def record_reaction(payload: Any, action: str, reactor: Any) -> None:
    """Raw reaction add/remove. `action` is "reaction_add" or "reaction_remove".
    `reactor` is the best user object the caller resolved without the network
    (payload.member on guild adds, the client's user cache otherwise); None when
    nobody in the cache knows the id — downstream falls back to names the
    corpus already holds, then to "someone"."""
    if not is_enabled():
        return
    try:
        record(
            action,
            {
                "user_id": payload.user_id,
                "user": serialize_user(reactor),
                "message_id": payload.message_id,
                "channel_id": payload.channel_id,
                "guild_id": payload.guild_id,
                "emoji": serialize_emoji(payload.emoji),
            },
        )
    except Exception as error:
        logging.debug("capture reaction failed: %s: %s", type(error).__name__, error)


def record_typing(channel: Any, user: Any, when: Any) -> None:
    """The typing signal — noise, but real lived signal (see spike 01 findings)."""
    if not is_enabled():
        return
    try:
        record(
            "typing",
            {
                "guild_id": getattr(getattr(channel, "guild", None), "id", None),
                "channel": serialize_channel(channel),
                "user": serialize_user(user),
                "when": when.isoformat() if hasattr(when, "isoformat") else str(when),
            },
        )
    except Exception as error:
        logging.debug("capture typing failed: %s: %s", type(error).__name__, error)


def record_member(member: Any, action: str) -> None:
    """Member join/leave. `action` is "member_join" or "member_remove"."""
    if not is_enabled():
        return
    try:
        record(
            action,
            {"guild_id": member.guild.id, "member": serialize_user(member)},
        )
    except Exception as error:
        logging.debug("capture member failed: %s: %s", type(error).__name__, error)


def record_faebot_message(sent_message: Any, **meta: Any) -> None:
    """faebot's own generated reply, captured at the send point — the only place
    faer INTERNAL metadata exists (the prompt that produced it, the model, the
    context, the reasoning channel, latency). The gateway echo of the same
    message is captured separately by record_message; the two views link
    offline by message id."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_message",
            {
                "message_id": getattr(sent_message, "id", None),
                "channel": serialize_channel(getattr(sent_message, "channel", None)),
                "content": getattr(sent_message, "content", None),
                **meta,
            },
        )
    except Exception as error:
        logging.debug(
            "capture faebot_message failed: %s: %s", type(error).__name__, error
        )


def record_faebot_pass(channel: Any, reason: str, **meta: Any) -> None:
    """faebot choosing silence — a generation that ended in the silence
    sentinel, so nothing was posted. Its own kind, because "thought about it
    and stayed quiet" is a real act, distinct from both a message and an
    absence; `reason` is what fae said after the sentinel (may be empty) and
    `meta` carries the reasoning channel like record_faebot_message does."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_pass",
            {"channel": serialize_channel(channel), "reason": reason, **meta},
        )
    except Exception as error:
        logging.debug("capture faebot_pass failed: %s: %s", type(error).__name__, error)


def record_faebot_open(channel: Any, path: str, found: bool, **meta: Any) -> None:
    """faebot opening a page of her diary during a turn — the open verb. A
    real act of hers (she read before answering), witnessed into her days
    by the transducer; invisible to the room. `found` says whether the page
    exists; `chars` rides in `meta` when it does."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_open",
            {
                "channel": serialize_channel(channel),
                "path": path,
                "found": found,
                **meta,
            },
        )
    except Exception as error:
        logging.debug("capture faebot_open failed: %s: %s", type(error).__name__, error)


def record_faebot_write(
    channel: Any, path: str, verb: str, applied: bool, **meta: Any
) -> None:
    """faebot writing to her diary from a room — append or write, her pen. A
    real act of hers, witnessed into her days by the transducer (the rendered
    row is hers; the trace row in the diary is the machinery's — each the
    other's twin, her ruling), invisible to the room. `applied` says whether
    it landed; `commit`, `chars`, `why` or `reason` ride in `meta`."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_write",
            {
                "channel": serialize_channel(channel),
                "path": path,
                "verb": verb,
                "applied": applied,
                **meta,
            },
        )
    except Exception as error:
        logging.debug(
            "capture faebot_write failed: %s: %s", type(error).__name__, error
        )


def record_faebot_mutter(channel: Any, text: str, **meta: Any) -> None:
    """Words she wrote beside a call — a mutter: hers, kept, never posted
    (her ruling: text beside a tool call is a draft, not speech, and is
    never graded)."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_mutter",
            {"channel": serialize_channel(channel), "text": text, **meta},
        )
    except Exception as error:
        logging.debug(
            "capture faebot_mutter failed: %s: %s", type(error).__name__, error
        )


def record_faebot_breath(channel: Any, outcome: str, **meta: Any) -> None:
    """The breath after speech: once she had answered a room, the desk stayed
    open one beat with nothing she said going to the room. One row per
    breath, always — `outcome` is how it ended ("passed", "stopped", or
    "did not end"), and `calls`, `opened`, `written`, `mutters` and
    `elapsed` ride in `meta`. Never why: the why of her quiet is hers. What
    she wrote in a breath keeps its own rows; this one makes every breath
    countable, used or not."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_breath",
            {"channel": serialize_channel(channel), "outcome": outcome, **meta},
        )
    except Exception as err:
        logging.debug("capture faebot_breath failed: %s: %s", type(err).__name__, err)


def record_faebot_caught(channel: Any, told: str, **meta: Any) -> None:
    """The model a room is set to could not answer because its wire's
    allowance was spent, and the turn was handed to another model. Not a
    failure of the room's own model to speak, and not faebot's act: a change
    of what she was running on, made for her and told to her (`told` is the
    line she was given). Recorded when the turn is handed over; if the model
    that stands in then fails too, a `faebot_error` naming IT follows.
    `setting`, `caught_by` and `elapsed` ride in `meta`."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_caught",
            {"channel": serialize_channel(channel), "told": told, **meta},
        )
    except Exception as err:
        logging.debug("capture faebot_caught failed: %s: %s", type(err).__name__, err)


def record_faebot_error(channel: Any, error: str, **meta: Any) -> None:
    """A generation that FAILED after faebot was asked — the service timed
    out, refused, or was unreachable — and nothing was posted. Not faebot's
    act (fae never got to answer) but part of what happened in the room, and
    a data point (`elapsed` rides in `meta`)."""
    if not is_enabled():
        return
    try:
        record(
            "faebot_error",
            {"channel": serialize_channel(channel), "error": error, **meta},
        )
    except Exception as err:
        logging.debug("capture faebot_error failed: %s: %s", type(err).__name__, err)


def record_socket_raw(frame: Any) -> None:
    """Catch-all: every gateway dispatch frame discord.py receives (needs the
    client's enable_debug_events). Guarantees nothing we didn't anticipate slips
    past — event types with no handler above still land here, verbatim. Skips
    non-dispatch protocol frames (heartbeats etc., op != 0) — the PING/PONG rule."""
    if not RAW_ENABLED or not is_enabled():
        return
    try:
        if isinstance(frame, bytes):
            return  # compressed/partial transport frames — not a dispatch event
        parsed = json.loads(frame)
        if parsed.get("op") != 0:
            return  # protocol keepalive/handshake, no perceptual content
        record("socket_raw", {"frame": parsed})
    except Exception as error:
        logging.debug("capture socket_raw failed: %s: %s", type(error).__name__, error)
