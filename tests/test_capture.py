"""Capture serialisation and the write path's gap-marking.

The serialisers are the small senses (alt text, who-reacts, embeds); capture.py
had no tests before these. The background writer stays fire-and-forget by design
— it must never disturb the bot — but a run of failed writes is a gap in the
corpus, and a gap is marked at its two EDGES: one warning when it opens, silence
while it runs, one line with the count when it closes. The last tests pin that
shape, because the obvious wrong version — a warning per row — floods the
journal at exactly the moment someone needs to read it.

What these pin is the shape for writes that resolve ONE AFTER ANOTHER. In the
bot the writes are concurrent background tasks; the gap's state is safe there
(no await between its reads and writes) but a late failure after the first
landing opens a second, small gap — see the comment above the gap's state.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import capture
import database


def make_attachment(**overrides):
    attachment = SimpleNamespace(
        filename="photo.png",
        content_type="image/png",
        size=1234,
        description=None,
        title=None,
        width=640,
        height=480,
        duration=None,
        url="https://cdn.example/photo.png",
    )
    attachment.is_spoiler = lambda: False
    for key, value in overrides.items():
        setattr(attachment, key, value)
    return attachment


def make_message(**overrides):
    message = SimpleNamespace(
        id=1,
        content="hello",
        author=SimpleNamespace(
            id=2, name="user", display_name="User", bot=False, system=False
        ),
        channel=SimpleNamespace(id=3, name="general", type="text", guild=None),
        guild=None,
        created_at=datetime(2026, 8, 31, tzinfo=timezone.utc),
        edited_at=None,
        webhook_id=None,
        type="MessageType.default",
        reference=None,
        mentions=[],
        role_mentions=[],
        channel_mentions=[],
        mention_everyone=False,
        attachments=[],
        embeds=[],
        stickers=[],
        reactions=[],
    )
    for key, value in overrides.items():
        setattr(message, key, value)
    return message


class TestAttachmentSenses:
    def test_alt_text_is_captured_when_offered(self):
        message = make_message(
            attachments=[make_attachment(description="a cat on a windowsill")]
        )
        [attachment] = capture.serialize_message(message)["attachments"]
        assert attachment["description"] == "a cat on a windowsill"

    def test_a_missing_description_is_captured_as_none_not_dropped(self):
        # None (field live, nothing offered) must reach the row — downstream
        # renders it as a labeled hole, distinct from pre-sense rows that
        # lack the key entirely.
        message = make_message(attachments=[make_attachment()])
        [attachment] = capture.serialize_message(message)["attachments"]
        assert "description" in attachment
        assert attachment["description"] is None

    def test_voice_message_duration_and_spoiler_ride_along(self):
        voice_note = make_attachment(
            filename="voice-message.ogg",
            content_type="audio/ogg",
            duration=4.2,
        )
        voice_note.is_spoiler = lambda: True
        [attachment] = capture.serialize_message(
            make_message(attachments=[voice_note])
        )["attachments"]
        assert attachment["duration_secs"] == 4.2
        assert attachment["spoiler"] is True
        assert attachment["url"] == "https://cdn.example/photo.png"


class TestEmbedCapture:
    def test_embeds_capture_their_content_not_just_a_count(self):
        embed = SimpleNamespace(
            type="link",
            title="An article",
            description="Its preview text",
            url="https://example.org/article",
            provider=SimpleNamespace(name="Example News"),
        )
        serialized = capture.serialize_message(make_message(embeds=[embed]))
        assert serialized["embeds"] == [
            {
                "type": "link",
                "title": "An article",
                "description": "Its preview text",
                "url": "https://example.org/article",
                "provider": "Example News",
            }
        ]


class TestWhoReacts:
    def _recorded(self, monkeypatch, reactor):
        rows = []
        monkeypatch.setattr(
            capture, "record", lambda kind, payload: rows.append((kind, payload))
        )
        monkeypatch.setattr(capture, "is_enabled", lambda: True)
        payload = SimpleNamespace(
            user_id=42, message_id=7, channel_id=3, guild_id=9, emoji=Mock()
        )
        capture.record_reaction(payload, "reaction_add", reactor=reactor)
        return rows[0][1]

    def test_the_reactor_is_captured_when_resolved(self, monkeypatch):
        reactor = SimpleNamespace(
            id=42, name="berry", display_name="Berry", bot=False, system=False
        )
        payload = self._recorded(monkeypatch, reactor)
        assert payload["user"]["display_name"] == "Berry"
        assert payload["user_id"] == 42

    def test_an_unresolved_reactor_stays_an_honest_none(self, monkeypatch):
        payload = self._recorded(monkeypatch, None)
        assert payload["user"] is None
        assert payload["user_id"] == 42


class TestQuotedAttachments:
    def _attachment(self, **overrides):
        attachment = SimpleNamespace(
            filename="photo.png",
            content_type="image/png",
            description="a lake at dusk",
            duration=None,
            is_spoiler=lambda: False,
        )
        for key, value in overrides.items():
            setattr(attachment, key, value)
        return attachment

    def test_an_unresolved_reference_is_none_not_an_empty_list(self):
        message = make_message(reference=SimpleNamespace(message_id=9, resolved=None))
        assert capture.serialize_message(message)["reply_to_attachments"] is None

    def test_a_resolved_quote_carries_what_both_renderers_read(self):
        quoted = SimpleNamespace(
            attachments=[
                self._attachment(is_spoiler=lambda: True),
                self._attachment(
                    filename="voice-message.ogg",
                    content_type="audio/ogg",
                    description=None,
                    duration=12.2,
                ),
            ]
        )
        message = make_message(reference=SimpleNamespace(message_id=9, resolved=quoted))
        [image, voice] = capture.serialize_message(message)["reply_to_attachments"]
        assert image["spoiler"] is True and image["description"] == "a lake at dusk"
        assert voice["duration_secs"] == 12.2 and voice["spoiler"] is False


@pytest.fixture(autouse=True)
def no_gap_left_open():
    """The gap's state is the module's: each test starts and ends with none
    open, so one test's outage is never another's middle-of-a-run."""
    capture._gap_reset()
    yield
    capture._gap_reset()


async def test_a_run_of_failed_writes_is_marked_at_both_edges(caplog, monkeypatch):
    """A gap is one event, not thousands. The first failure of a run warns and
    names the kind and the error; the rest of the run stays quiet; the first
    write that lands closes it with the count. A real outage drops thousands of
    rows, and one warning per row would bury the line that says when it began."""

    async def boom(*args, **kwargs):
        raise ConnectionError("the pool is flapping")

    flapping = database.FaebotDatabase()
    monkeypatch.setattr(flapping, "save_captured_event", boom)
    monkeypatch.setattr(capture, "_database", flapping)

    when = datetime.now(timezone.utc)
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            await capture._write("message", when, "{}")

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, "five failures, one opening warning"
        assert "capture write failed" in warnings[0].getMessage()
        assert "ConnectionError" in warnings[0].getMessage()

        # the middle of the run is quiet, but not silent to a debug reader
        caplog.clear()
        await capture._write("message", when, "{}")
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
        assert any(
            r.levelno == logging.DEBUG and "capture write failed" in r.getMessage()
            for r in caplog.records
        )

        # the first write that lands closes the gap, with the count
        async def lands(*args, **kwargs):
            return True

        monkeypatch.setattr(flapping, "save_captured_event", lands)
        caplog.clear()
        await capture._write("message", when, "{}")
        closing = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(closing) == 1
        assert "gap closed" in closing[0].getMessage()
        assert "rows lost: 6" in closing[0].getMessage()

        # and a healthy write after a closed gap says nothing at all
        caplog.clear()
        await capture._write("message", when, "{}")
        assert [r for r in caplog.records if r.name == "root"] == []


async def test_a_row_dropped_for_a_missing_pool_opens_the_gap_too(caplog, monkeypatch):
    """The body's own guard returns False without raising (the retry wrapper
    reconnects first, so it is mostly a race). The tap reads that False as a gap
    and marks it at the edges like any other — which is why the body's own line
    can stay at debug rather than warning once per dropped row."""

    pool_less = database.FaebotDatabase()
    assert pool_less.pool is None
    save = getattr(database.FaebotDatabase.save_captured_event, "__wrapped__")

    async def drops(*args, **kwargs):
        return await save(pool_less, *args, **kwargs)

    monkeypatch.setattr(
        capture, "_database", SimpleNamespace(save_captured_event=drops)
    )

    when = datetime.now(timezone.utc)
    caplog.set_level(logging.DEBUG)
    await capture._write("message", when, "{}")
    await capture._write("message", when, "{}")

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "no database pool" in warnings[0].getMessage()

    # the body's own line is a debug whisper, not a second warning
    assert all(
        "cannot save captured event" not in r.getMessage() or r.levelno == logging.DEBUG
        for r in caplog.records
    )


async def test_a_late_failure_after_the_gap_closed_opens_a_small_gap_of_its_own(
    caplog, monkeypatch
):
    """The edges are writes, so a write already in flight that fails after
    another has landed is told as its own one-row gap, not folded into the one
    that just closed. No row goes uncounted; one outage may be two lines."""
    outcomes = iter([ConnectionError("down"), True, ConnectionError("down"), True])

    async def scripted(*args, **kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(
        capture, "_database", SimpleNamespace(save_captured_event=scripted)
    )
    when = datetime.now(timezone.utc)
    with caplog.at_level(logging.WARNING):
        for _ in range(4):
            await capture._write("message", when, "{}")
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert [("gap from here" in line, "rows lost: 1" in line) for line in said] == [
        (True, False),
        (False, True),
        (True, False),
        (False, True),
    ]


async def test_the_retry_wrapper_is_quiet_for_capture_writes(caplog, monkeypatch):
    """The tap marks its own gap. The wrapper under it would otherwise log
    several lines per failed event — each attempt, each pool rebuild, the final
    failure — and bury the tap's opening line. The error still raises."""

    class Down(database.FaebotDatabase):
        async def connect(self):
            raise ConnectionRefusedError("the database is away")

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(database.asyncio, "sleep", no_wait)
    down = Down()
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ConnectionRefusedError):
            await down.save_captured_event("message", datetime.now(timezone.utc), "{}")
    assert any("failed after 3 attempts" in r.getMessage() for r in caplog.records)
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []
