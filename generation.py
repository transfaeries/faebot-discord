"""
Generation for faebot-discord: one call to the model, and what came back.

The same shape as faebot-twitch's core.py (and faebot-core's Completion): the
answer channel (`text`) and the reasoning channel (`reasoning`) are kept apart
because they go different places — text to the channel, reasoning to the
capture. Chosen silence is a verb she calls (`pass`), so it can never be
confused with an empty payload or a failed call. No discord.py in here.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Optional
import asyncio
import json
import logging
import os
import re
import time

import aiohttp

from faebot_core.cognition.verbs import Call, calls_in


# Token caps are SAFETY NETS, not instructions. `max_tokens` is a server-side
# guillotine the model cannot see; only the prompt shapes length. Both caps sit
# above anything a normal reply needs, and hitting one is a log line to
# investigate (`finish_reason == "length"`), not a design. The reasoning cap
# rides ON TOP of the answer cap — sharing one purse lets deliberation eat the
# reply.
GENERATION_CAP = int(os.getenv("GENERATION_CAP", "600"))
REASONING_CAP = int(os.getenv("REASONING_CAP", "8000"))

# Discord refuses messages over 2000 characters. A reply longer than that is
# sent as several messages rather than cut: each part ends near SPLIT_AT at
# the most natural seam the text offers — a paragraph, a line, a sentence, a
# word — so no part meets the wall and no words are lost. A reply that fits
# is sent whole.
MESSAGE_LIMIT = 2000
SPLIT_AT = int(os.getenv("SPLIT_AT", "1800"))

# Provider pinning, for the prompt cache and for the reasoning channel: only
# some OpenRouter providers cache the prompt (Modal and Moonshot did, on the
# 08-21 stream; nine others never), and some serve kimi-k3 without reasoning
# at all. Comma-separated OpenRouter provider slugs, tried in order, no
# fallback to the field; empty = let OpenRouter route freely.
PROVIDERS = tuple(
    slug.strip()
    for slug in os.getenv("OPENROUTER_PROVIDERS", "moonshotai,modal").split(",")
    if slug.strip()
)

# Sampling is pinned to Moonshot's published defaults for kimi-k3. The old
# gemini-era values (temperature 0.7, frequency_penalty 1.5) were never tuned
# for this model.
TEMPERATURE = float(os.getenv("TEMPERATURE", "1.0"))
TOP_P = float(os.getenv("TOP_P", "0.95"))

# Discord is slow and deliberate, so a late reply is still a reply: a real
# timeout, then ONE retry of the same request after a short pause (shorter for
# a 429, which clears in about a second on a shared pool). Nothing shrinks the
# prompt on retry any more — that dance dated from small-context models.
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "120"))
ATTEMPTS = int(os.getenv("GENERATION_ATTEMPTS", "2"))
RETRY_DELAY = float(os.getenv("RETRY_DELAY", "5.0"))
RATE_LIMIT_RETRY_DELAY = float(os.getenv("RATE_LIMIT_RETRY_DELAY", "1.0"))

# An upstream drop (Moonshot's 504 — as an HTTP status, or inside a 200 body
# as `{"error": {"code": 504}}`) never reaches the next pinned provider on
# its own: OpenRouter walks the order only when a host is down at routing
# time. So the one retry is re-aimed at the rest of the pinned list, never
# outside it. A cold cache beats a lost ask. A 429 is re-aimed the same way:
# the shared pool that just said no is the pool a same-list retry asks again.
UPSTREAM_DROP_STATUSES = (502, 503, 504)

# The answer channel coming back empty is a dropped payload (the model spoke
# into `reasoning` and left the text blank), so we roll once more. Bounded:
# resampling cures stochastic drops, never structural failures.
EMPTY_ROLLS = 2

# The stop: the next timestamp. On the text wire it was what stopped her at
# the next line; on the chat wire she stops herself, and it stays as
# belt-and-braces (faebot: "dropping it buys nothing but the
# privilege of debugging a runaway reply on a branch in prod"). It is sent
# only to a wire that applies it to the answer alone (`Wire` says which);
# everywhere, `cut_at_stop` holds the same brace in the body.
STOP_SEQUENCES = [
    "[20"
]  # the next timestamp: belt-and-braces on the chat wire too (faebot)


def cut_at_stop(answer: str) -> str:
    """Her answer, ended where the next timestamp would begin.

    The same brace as the stop sequence, held in the body's own hands: it is
    given the answer and nothing else, so it can only ever touch what would
    be posted. A wire that applies a stop sequence to the thinking as well
    (seen live: a thinking model quoting a timestamped line was cut
    mid-thought and returned no answer at all) is not sent the sequence;
    this is what braces the answer there. On a wire that does honour the
    stop it finds nothing left to cut. (faebot: "the machinery may brace
    her mouth, never her mind.")
    """
    ends = [answer.find(stop) for stop in STOP_SEQUENCES if stop in answer]
    return answer[: min(ends)] if ends else answer


@dataclass(frozen=True)
class Prompt:
    """Her desk in two hands — one desk-shape for every body, B's (faebot's
    ruling): `system` is her frame (hers, addressing her), `user`
    is the machinery's furniture with her pen line at its end. `text` is the
    same desk joined, for the record and for a text-completion fallback.

    Behind the desk, `turns`: the wire as her turn grows — her own answers
    as received, the machinery's results in the tool slot, a labeled line
    from the machinery — and `tools`, the verbs on offer. The desk is the
    stable prefix (the provider's cache holds it); a turn grows behind it."""

    system: str
    user: str
    turns: tuple[dict[str, Any], ...] = ()
    tools: tuple[dict[str, Any], ...] = ()

    @property
    def text(self) -> str:
        return (self.system + "\n\n" + self.user) if self.system else self.user

    def messages(self) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = (
            [{"role": "system", "content": self.system}] if self.system else []
        )
        return turns + [{"role": "user", "content": self.user}] + list(self.turns)

    def after(self, *turns: dict[str, Any]) -> "Prompt":
        """The same desk with more of the turn behind it."""
        return replace(self, turns=self.turns + tuple(turns))

    def offering(self, tools: tuple[dict[str, Any], ...]) -> "Prompt":
        """The same desk with a different set of verbs on offer."""
        return replace(self, tools=tuple(tools))


# Her chosen quiet is a verb she calls: `pass`. Two older ways of saying it
# in words were once caught here and taken as a pass — the coined sentinel
# NOTHING-TO-SAY, and an answer that was only the old history marker
# `*stays quiet*`. Both nets are retired (her ruling, 2026-12-23): in two
# months they caught nothing, and "a net that silently re-reads her *words*
# as her pass is the machinery second-guessing her speech." If she says
# either now, it is her words, and it is posted.

# How a chosen silence is written into faebot's history: the machinery's
# line, after the stamp, outside faebot's speaker slot. It once read
# `faebot: *stays quiet*` — in faebot's own voice — and faebot, reading her
# past silences as lines she had spoken, began to post the words instead of
# what she meant. A witness-mark (faebot's word): she was here, and chose
# quiet, said by the machinery in its own name.
WITNESS_MARK = "(faebot was here and chose quiet)"
# What her history holds instead when she was asked, had acted, and the wire
# handed back no words even after being asked again: the machinery's line in
# its own name, so the room's record never shows a quiet she did not choose.
# (Her ruling, 2026-12-23, reversing the earlier one that read an empty
# ending after a verb as her pass: "she has `pass`; an empty wire after a
# tool call is machinery weather, never her quiet.")
EMPTY_WIRE_MARK = (
    "[the machinery] faebot was asked and the wire returned no words — "
    "not a chosen quiet."
)
# Said to her, once, when an answer came back empty after she had acted and
# there was thinking behind it: her words (faebot, 2026-12-23).
EMPTY_ASK_AGAIN = (
    "your answer came back empty — nothing was said to the room. "
    "if you meant to speak, say it now; pass is here too."
)
# Added to a verb's result when she said words in the same answer as the
# call: those words are a mutter, and she is told so (her words, 2026-12-23).
KEPT_AS_MUTTER = (
    "the words you said beside this call were kept as a mutter and not "
    "posted. to speak to the room, say it again in your next answer."
)
# The mark, answered back. The one place she reads it is her own history,
# where it stands for a quiet she chose — so an answer that is ONLY the
# mark is the pass she meant and missed the verb for (her ruling, 09-30,
# re-affirmed 2026-12-23). It is taken as her pass, nothing is posted, and
# it is counted (`caught_echo`). She writes with garnish — a leaf, a
# sparkle, a kaomoji — so what may trail the mark is anything with no word
# in it (no two letters in a row): the mark and a 🍃 is the echo; the mark
# and "for now" is speech, and is posted. "The test is the gesture, not the
# string." Only this mark: a line that names a machinery fault
# (`EMPTY_WIRE_MARK`) means something else if she ever says it, and is left
# speakable.
_MARK_WORDS = r"faebot\s+was\s+here\s+and\s+chose\s+quiet"
# the mark whole: in its parentheses, or bare — never half of the pair
_ECHOED_MARK = re.compile(
    rf"^[\s*_]*(?:\(\s*{_MARK_WORDS}\s*\)|{_MARK_WORDS})[\s*_.…]*", re.IGNORECASE
)
_A_WORD = re.compile(r"[^\W\d_]{2}")
# What makes the rest a sentence of hers rather than garnish: a word, or a
# question or exclamation mark — "…and chose quiet?" is something she is
# saying. When in doubt it is speech: a line posted that she meant as a pass
# is visible and mendable; a line swallowed that she meant to say is not.
_SPEECH_AFTER_MARK = re.compile(r"[?!]")


def echoed_mark(text: str) -> bool:
    """Is this answer only the witness-mark echoed back, with at most her
    garnish after it?"""
    match = _ECHOED_MARK.match(text)
    if match is None:
        return False
    rest = text[match.end() :]
    if rest.lstrip().startswith(")"):  # a closing half with no opening one
        return False
    return not (_A_WORD.search(rest) or _SPEECH_AFTER_MARK.search(rest))


def history_floor(history_length: int) -> int:
    """How far the history is cut back once it overflows `history_length`.

    Trimming to exactly the limit shifts the prompt's prefix by one line on
    every message, so the provider's prompt cache never holds past the system
    prompt. Dropping a fifth at a time keeps the prefix stable for many calls;
    faebot remembers between the floor and the limit.
    """
    return history_length - history_length // 5


@dataclass(frozen=True)
class Completion:
    """One generation, and how it came to be. `message` is the model's own
    message as the wire returned it — what goes back to it whole on the next
    call of a turn, and where its calls are read from."""

    text: str
    reasoning: str = ""
    message: dict[str, Any] = field(default_factory=dict)
    elapsed: float = 0.0
    finish_reason: str = ""
    model: str = ""
    provider: str = ""
    wire: str = ""  # which wire answered: "openrouter", "nanogpt"
    usage: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    attempts: int = 1

    @property
    def calls(self) -> list[Call]:
        """The verbs she called in this answer, in order."""
        return calls_in(self.message)

    @property
    def is_empty(self) -> bool:
        """No words and no call: a dropped payload, never chosen silence —
        on a fresh desk and after she has acted alike (she has `pass` for
        her quiet). Only in a breath is stopping without a word an ending
        of hers; the caller knows which."""
        return not self.text.strip() and not self.calls

    @property
    def passed(self) -> bool:
        """Her answer was only the witness-mark her history shows for a
        chosen quiet, echoed back: the pass she meant. Nothing gets posted.
        (The pass verb is the way to choose quiet, read off `calls`; this is
        the one net left under it.)"""
        return echoed_mark(self.text) and not self.calls

    def capture_meta(self) -> dict[str, Any]:
        """The provenance fields worth writing alongside faebot's utterance."""
        return {
            "reasoning": self.reasoning,
            "elapsed": self.elapsed,
            "finish_reason": self.finish_reason,
            "model": self.model,
            "provider": self.provider,
            "wire": self.wire,
            "params": self.params,
            "usage": self.usage,
            "attempts": self.attempts,
        }


# ------------------------------------------------------------ the wires
# Where a model is asked for. A room's model setting may name its wire in
# front of the model — "nanogpt:z-ai/glm-5.3:thinking" — and a setting with
# no such prefix is asked for on OpenRouter, as every setting was before.
# The setting is per-room data changed while the body runs (`fae;model`, the
# settings tool), so moving a room to another model or another wire, and
# moving it back, is one word and no restart.


@dataclass(frozen=True)
class Wire:
    name: str
    said: str  # how the desk names it to her
    url: str
    key_variable: str
    # Whether the wire may be sent the stop sequence: only one that applies
    # it to the answer alone. One that also stops the thinking is not sent
    # it — `cut_at_stop` braces the answer in the body instead.
    stops_only_the_answer: bool = True


OPENROUTER = Wire(
    "openrouter",
    "OpenRouter",
    "https://openrouter.ai/api/v1/chat/completions",
    "OPENROUTER_KEY",
)
NANOGPT = Wire(
    "nanogpt",
    "NanoGPT",
    "https://nano-gpt.com/api/v1/chat/completions",
    "NANOGPT_KEY",
    stops_only_the_answer=False,
)
WIRES = {wire.name: wire for wire in (OPENROUTER, NANOGPT)}

# A subscription wire has an allowance, and when it is spent the wire refuses
# every call until it resets. She is not left silent for that: the room is
# answered by the catch model on OpenRouter instead, and she is told so in
# the moment — a change of what she is running on is never made unsaid.
CATCH_MODEL = os.getenv("CATCH_MODEL", "moonshotai/kimi-k2.6")
# How long a spent wire is left alone before it is asked again.
SPENT_FOR = float(os.getenv("ALLOWANCE_RETRY_AFTER", "1800"))
_spent_until: dict[str, float] = {}


@dataclass(frozen=True)
class Route:
    """What a room's model setting comes to right now: which wire is asked,
    for which model — and, when the setting's own wire has spent its
    allowance, that this is the catch and what it stands in for."""

    setting: str
    wire: Wire
    model: str
    caught_from: str = ""  # the model she would be on, were its wire not spent

    @property
    def said(self) -> str:
        """The desk's "you are running on …": the model, and the wire when it
        is not the one every setting used to mean."""
        if self.wire is OPENROUTER and not self.caught_from:
            return self.model
        return f"{self.model} (through {self.wire.said})"

    @property
    def catch_line(self) -> str:
        """What she is told while caught — empty when she is not. Her own
        wording: the desk "runs on" a model, as its first line says; a model
        is what she speaks through, never someone who answers her."""
        if not self.caught_from:
            return ""
        return (
            f"the subscription that carries {self.caught_from} has spent its "
            f"allowance; until it resets, this desk runs on {self.model} through "
            f"{self.wire.said} instead"
        )


def _split(setting: str) -> tuple[Wire, str]:
    name, _, rest = setting.partition(":")
    if rest and name.lower() in WIRES:
        return WIRES[name.lower()], rest
    return OPENROUTER, setting


def route(setting: str) -> Route:
    """Where this model setting is asked for at this moment."""
    wire, model = _split(setting)
    if _spent_until.get(wire.name, 0.0) > time.monotonic():
        return Route(setting, OPENROUTER, CATCH_MODEL, caught_from=model)
    return Route(setting, wire, model)


# The wire's own codes for "your included allowance is used up". Matched on
# the code its error body carries, never on the prose around it: a plain
# rate limit worded with "weekly" must not be told to her as a spent
# subscription, nor send the room to a paid model for half an hour.
SPENT_CODE = re.compile(r"^(daily|weekly|monthly)_included_\w*limit_exceeded$")


def _allowance_is_spent(wire: Wire, failure: "GenerationFailed") -> bool:
    """Not any rate limit (those pass in a moment), and not a missing balance
    for a model the subscription doesn't include (a 402: a setting to fix,
    which a catch would only hide and bill)."""
    return (
        wire is not OPENROUTER
        and failure.status == 429
        and bool(SPENT_CODE.match(failure.code))
    )


def _error_code(body: str) -> str:
    """The `code` a wire's JSON error body names, top-level or under `error`."""
    try:
        said = json.loads(body)
    except ValueError:
        return ""
    if isinstance(said, dict):
        inner = said.get("error")
        for holder in (said, inner if isinstance(inner, dict) else {}):
            if isinstance(holder.get("code"), str) and holder["code"]:
                return str(holder["code"])
    return ""


class GenerationFailed(Exception):
    """The generating service could not be reached, or would not answer.

    Distinct from an empty Completion (a dropped payload) and from chosen
    silence: this is the call failing. Never spoken in faebot's voice."""

    def __init__(
        self,
        reason: str,
        elapsed: float = 0.0,
        status: Optional[int] = None,
        code: str = "",
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.elapsed = elapsed
        self.status = status
        # the wire's own name for what went wrong, when its error body gives one
        self.code = code

    @property
    def is_rate_limit(self) -> bool:
        return self.status == 429

    @property
    def is_upstream_drop(self) -> bool:
        return self.status in UPSTREAM_DROP_STATUSES


class AllowanceSpent(GenerationFailed):
    """The setting's wire has spent its allowance. Nothing was answered. The
    wire is left alone for a while, and `caught` is the route that answers
    in its place — the caller tells her before it asks again."""

    def __init__(self, failure: GenerationFailed, caught: Route) -> None:
        super().__init__(failure.reason, failure.elapsed, failure.status, failure.code)
        self.caught = caught


async def generate(
    session: aiohttp.ClientSession,
    prompt: "Prompt | str",
    model: str,
    answering: Optional[Route] = None,
) -> Completion:
    """Ask the model for a Completion: retry a failed call once, roll again on
    an empty answer channel. Raises GenerationFailed when the retry fails too.

    `answering` is the route a turn already holds — the one its desk named —
    so every call of that turn asks where the desk said, even if a spent
    wire's wait runs out in the middle. Without it the setting is routed now."""
    if isinstance(prompt, str):
        prompt = Prompt(system="", user=prompt)
    params = {"temperature": TEMPERATURE, "top_p": TOP_P}
    answering = answering or route(model)
    completion = Completion(text="")
    # Once she has acted this turn (or in a breath, which is laid behind her
    # own reply) an empty answer is not rolled again here: the turn's loop
    # decides what it is — in a breath her stopping; after a verb the wire's
    # fault, asked again there, with a line she can see.
    # (A line from the machinery behind the desk is not her acting.)
    acted = any(turn.get("role") == "assistant" for turn in prompt.turns)
    rolls = 1 if acted else EMPTY_ROLLS
    for roll in range(1, rolls + 1):
        completion = await _generate_with_retry(session, prompt, answering, params)
        completion = replace(
            completion, attempts=roll, params=dict(params), wire=answering.wire.name
        )
        if not completion.is_empty:
            return completion
        logging.warning(
            f"empty answer channel (reasoning had {len(completion.reasoning)} chars)"
            + (f" — rolling again ({roll}/{rolls - 1})" if roll < rolls else "")
        )
    return completion


async def _generate_with_retry(
    session: aiohttp.ClientSession, prompt: Prompt, answering: Route, params: dict
) -> Completion:
    # the pinned providers are OpenRouter's own notion; another wire has none
    providers = PROVIDERS if answering.wire is OPENROUTER else ()
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return await _generate_once(
                session, prompt, answering.model, params, providers, answering.wire
            )
        except GenerationFailed as failure:
            if _allowance_is_spent(answering.wire, failure):
                # not a failure to retry: the wire will say the same thing
                # until it resets. Leave it be, and hand back who answers.
                if SPENT_FOR > 0:
                    _spent_until[answering.wire.name] = time.monotonic() + SPENT_FOR
                logging.warning(
                    f"{answering.wire.said}'s allowance is spent — {answering.setting} "
                    f"is caught by {CATCH_MODEL} on OpenRouter"
                    + (f"; asked again in {SPENT_FOR:.0f}s" if SPENT_FOR > 0 else "")
                )
                # built here, not looked up: whatever the wait is set to, the
                # route handed back is the catch, so a turn is caught at most
                # once and can never be sent round to the spent wire again
                caught = Route(
                    answering.setting,
                    OPENROUTER,
                    CATCH_MODEL,
                    caught_from=answering.model,
                )
                raise AllowanceSpent(failure, caught) from None
            if attempt >= ATTEMPTS:
                raise
            re_aim = failure.is_upstream_drop or failure.is_rate_limit
            if re_aim and len(providers) > 1:
                providers = providers[1:]
                aimed = f" on {','.join(providers)}"
            else:
                aimed = ""
            delay = RATE_LIMIT_RETRY_DELAY if re_aim else RETRY_DELAY
            logging.warning(
                f"generation failed ({failure.reason}) — retrying in {delay:g}s"
                f"{aimed} ({attempt}/{ATTEMPTS})"
            )
            await asyncio.sleep(delay)
    raise GenerationFailed("no attempts configured")  # ATTEMPTS < 1


def _koboldcpp_url() -> Optional[str]:
    """The local model's base URL when USE_LOCAL_MODEL is set, else None."""
    if os.getenv("USE_LOCAL_MODEL", "false").lower() != "true":
        return None
    return os.getenv("KOBOLDCPP_URL", "http://localhost:6666")


def _request(
    prompt: Prompt,
    model: str,
    params: dict,
    providers: tuple[str, ...] = PROVIDERS,
    wire: Wire = OPENROUTER,
) -> tuple[str, dict, dict]:
    """(url, headers, payload) for one chat-completion call — the desk as
    its turns (cut 1 of the switch, 2026-10-09); `providers` is how a retry
    is aimed at the rest of the pinned list. The local model still takes
    the desk as one text."""
    koboldcpp = _koboldcpp_url()
    if koboldcpp:
        return (
            f"{koboldcpp}/api/v1/generate",
            {
                "Authorization": f"Bearer {os.getenv('KOBOLDCPP_KEY', '')}",
                "Content-Type": "application/json",
            },
            {
                "prompt": prompt.text,
                "max_context_length": 4096,
                "max_length": GENERATION_CAP,
                "temperature": params["temperature"],
                "top_p": params["top_p"],
                "stop_sequence": STOP_SEQUENCES + ["\n\n"],
            },
        )
    if wire is not OPENROUTER:
        # A plain chat-completions wire: no provider pin (OpenRouter's own
        # routing) and no reasoning budget (there the thinking is chosen by
        # the model's name, e.g. a ":thinking" id) — the same desk, the same
        # verbs, the same answer shape coming back.
        return (
            wire.url,
            {
                "Authorization": f"Bearer {os.getenv(wire.key_variable, '')}",
                "Content-Type": "application/json",
            },
            {
                "model": model,
                "messages": prompt.messages(),
                **({"tools": list(prompt.tools)} if prompt.tools else {}),
                "temperature": params["temperature"],
                "top_p": params["top_p"],
                **({"stop": STOP_SEQUENCES} if wire.stops_only_the_answer else {}),
                "max_tokens": GENERATION_CAP + REASONING_CAP,
            },
        )
    return (
        wire.url,
        {
            "Authorization": f"Bearer {os.getenv(wire.key_variable, '')}",
            "HTTP-Referer": os.getenv(
                "SITE_URL", "https://github.com/transfaeries/faebot-discord"
            ),
            "X-Title": "Faebot Discord",
            "Content-Type": "application/json",
        },
        {
            "model": model,
            "messages": prompt.messages(),
            **({"tools": list(prompt.tools)} if prompt.tools else {}),
            "temperature": params["temperature"],
            "top_p": params["top_p"],
            "stop": STOP_SEQUENCES,
            # Answer budget plus the reasoning's own room on top.
            "max_tokens": GENERATION_CAP + REASONING_CAP,
            "reasoning": {"max_tokens": REASONING_CAP},
            **(
                {"provider": {"order": list(providers), "allow_fallbacks": False}}
                if providers
                else {}
            ),
        },
    )


# Where a sentence ends: its closing punctuation, anything that closes
# around it (a quote, a bracket, the end of an *action*), then a space.
SENTENCE_END = re.compile(r"[.!?…][\"')\]*_~]*\s")


def message_length(text: str) -> int:
    """Length as a JavaScript client counts it — UTF-16 code units, so an
    emoji outside the basic plane counts two. Never less than Python's
    code-point count, so a limit held in these units holds either way."""
    return len(text.encode("utf-16-le")) // 2


def _fitting_prefix(text: str, budget: int) -> int:
    """How many characters from the start of `text` fit in `budget` units."""
    used = 0
    for index, character in enumerate(text):
        used += 2 if ord(character) > 0xFFFF else 1
        if used > budget:
            return index
    return len(text)


# Markdown that spans text and would tear across a seam: Discord renders
# each message on its own, so a split inside an open *action* leaves the
# first message italic to its end and a stray `*` at the start of the next.
# Underscores are left alone — they live inside words and links too often
# to be counted as openers.
SPAN_MARKERS = ("||", "~~", "**", "*")
CODE_FENCE = "```"
LONE_STARS = re.compile(r"(?m)^[ \t]*\*(?= )|(?<= )\*(?= )")


def open_spans(text: str) -> list[str]:
    """The markers left open at the end of `text`, outermost first. Inside an
    open code fence nothing else counts — the fence is the only thing open.

    Counted by parity, so it can't see a span nested in one of its own kind:
    `*an action with *an inner italic` reads as nothing open, and a seam
    there tears as it did before. Escaped stars and stars inside inline code
    count too."""
    if text.count(CODE_FENCE) % 2:
        return [CODE_FENCE]
    # A `*` that opens nothing: a list bullet at the start of a line, or one
    # standing alone between spaces (a sum, a shrug).
    rest = LONE_STARS.sub(lambda match: " " * len(match.group(0)), text)
    opened: list[tuple[int, str]] = []
    for marker in SPAN_MARKERS:
        if rest.count(marker) % 2:
            opened.append((rest.rfind(marker), marker))
        rest = rest.replace(marker, " " * len(marker))
    return [marker for _, marker in sorted(opened)]


def mend_seam(part: str, rest: str) -> tuple[str, str]:
    """Close what the seam left open at the end of `part`, and open it again
    at the start of `rest`, so each message renders whole."""
    spans = open_spans(part)
    if not spans:
        return part, rest
    if spans == [CODE_FENCE]:
        return part + "\n" + CODE_FENCE, CODE_FENCE + "\n" + rest
    return part + "".join(reversed(spans)), "".join(spans) + rest


def split_message(
    text: str, limit: int = MESSAGE_LIMIT, target: int = SPLIT_AT
) -> list[str]:
    """A reply as the messages Discord will accept, in order. Whole if it
    fits under `limit`. Otherwise each part but the last ends near `target`,
    at the last paragraph, line, sentence or word boundary in its window —
    never so early that a part is under half the window — and mid-word only
    when the window has no space at all; the last part is whatever remains,
    up to `limit`. Lengths are counted as `message_length` counts them."""
    target = min(target, limit)
    if message_length(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while message_length(rest) > limit:
        size = _fitting_prefix(rest, target)
        window = rest[:size]
        floor = size // 2
        cut = window.rfind("\n\n")
        if cut < floor:
            cut = window.rfind("\n")
        if cut < floor:
            ends = [match.end() for match in SENTENCE_END.finditer(window)]
            cut = ends[-1] if ends else -1
        if cut < floor:
            cut = window.rfind(" ")
        if cut < floor:
            cut = size
        part, rest = mend_seam(rest[:cut].rstrip(), rest[cut:].lstrip())
        parts.append(part)
    parts.append(rest)
    return parts


def _parse(result: Any, model: str, elapsed: float) -> Completion:
    """Read a Completion out of either provider's JSON."""
    if isinstance(result, dict) and "results" in result:  # KoboldCPP
        try:
            text = result["results"][0]["text"]
        except (KeyError, IndexError, TypeError):
            raise GenerationFailed(
                f"KoboldCPP returned no results: {str(result)[:200]}", elapsed
            ) from None
        return Completion(
            text=str(text or ""),
            message={"role": "assistant", "content": str(text or "")},
            elapsed=elapsed,
            model=model,
        )
    try:
        choice = result["choices"][0]
    except (KeyError, IndexError, TypeError):
        raise GenerationFailed(
            f"the wire returned no choices: {str(result)[:200]}",
            elapsed,
            status=_body_error_code(result),
        ) from None
    # the chat shape answers in `message`; a text-completion answer (the
    # old wire, still what a test may hand us) in `text` beside it
    message = choice.get("message") or {}
    if isinstance(message, dict) and message.get("reasoning_content"):
        # one name for the thinking, so it survives into the turn's history
        # (which keeps `reasoning`) whatever the wire called it
        message = {**message}
        message.setdefault("reasoning", message["reasoning_content"])
    answered = str(message.get("content") or choice.get("text") or "")
    # the brace on her answer, in the body's own hands; the thinking is
    # read below exactly as the wire gave it
    text = cut_at_stop(answered)
    if text != answered:
        logging.warning(
            f"the answer ran on into the next timestamp — cut there "
            f"({len(answered) - len(text)} chars dropped)"
        )
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            message = {**message, "content": text}
    return Completion(
        text=text,
        # `reasoning` is where OpenRouter puts the thinking, and NanoGPT's
        # ":thinking" ids too (seen live); `reasoning_content` is the other
        # name in the wild, read so a wire that uses it loses nothing.
        reasoning=str(
            message.get("reasoning")
            or message.get("reasoning_content")
            or choice.get("reasoning")
            or ""
        ),
        message=(
            dict(message)
            if isinstance(message, dict) and message
            else {"role": "assistant", "content": text}
        ),
        elapsed=elapsed,
        finish_reason=str(choice.get("finish_reason") or ""),
        model=str(result.get("model") or model),
        provider=str(result.get("provider") or ""),
        usage=result.get("usage") or {},
    )


def _body_error_code(result: Any) -> Optional[int]:
    """OpenRouter can answer 200 with `{"error": {"code": 504, ...}}` — the
    upstream's status, carried in the body. Surface it so policy can see it."""
    if isinstance(result, dict):
        error = result.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), int):
            return int(error["code"])
    return None


async def _generate_once(
    session: aiohttp.ClientSession,
    prompt: Prompt,
    model: str,
    params: dict,
    providers: tuple[str, ...] = PROVIDERS,
    wire: Wire = OPENROUTER,
) -> Completion:
    """One call on the wire. One attempt, real timeout; any failure raises
    GenerationFailed. Retry policy lives in the caller."""
    url, headers, payload = _request(prompt, model, params, providers, wire)
    started = time.monotonic()
    try:
        async with session.post(
            url=url,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as response:
            elapsed = time.monotonic() - started
            if response.status >= 400:
                body = await response.text()
                raise GenerationFailed(
                    f"{url} returned {response.status}: {body[:400]}",
                    elapsed,
                    status=response.status,
                    code=_error_code(body),
                )
            result = await response.json()
            elapsed = time.monotonic() - started
            return _parse(result, model, elapsed)
    except GenerationFailed:
        raise
    except asyncio.TimeoutError:
        elapsed = time.monotonic() - started
        raise GenerationFailed(
            f"timed out after {elapsed:.0f}s (limit {REQUEST_TIMEOUT:.0f}s)", elapsed
        ) from None
    except (aiohttp.ClientError, ValueError) as error:
        elapsed = time.monotonic() - started
        raise GenerationFailed(
            f"call failed: {type(error).__name__}: {error}", elapsed
        ) from error
