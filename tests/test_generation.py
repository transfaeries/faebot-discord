"""The generation seams: her quiet in words (one net left), the empty re-roll, the retry
policy, the response parsing, and the history floor. No sockets — a fake
session hands back canned responses in order."""

import asyncio
import os
import sys
import pytest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import generation  # noqa: E402
from generation import Completion, GenerationFailed  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, body=None, text=""):
        self.status = status
        self._body = body
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._body

    async def text(self):
        return self._text


class FakeSession:
    """Hands back the scripted responses one per call; an Exception in the
    script is raised by the call instead."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def post(self, url, headers, json, timeout):
        self.calls.append(json)
        self.sent = getattr(self, "sent", []) + [(url, headers)]
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def openrouter(text, reasoning="", finish_reason="stop"):
    return FakeResponse(
        body={
            "choices": [
                {
                    "message": {"content": text, "reasoning": reasoning},
                    "finish_reason": finish_reason,
                }
            ],
            "model": "moonshotai/kimi-k3",
            "provider": "Moonshot",
            "usage": {"completion_tokens": 7},
        }
    )


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("generation.asyncio.sleep", return_value=None):
        yield


# --- her quiet in words: one net left ----------------------------------------


class TestSilence:
    def test_empty_is_a_drop_not_silence(self):
        assert Completion(text="").is_empty
        assert not Completion(text="").passed
        assert not Completion(text="   ").passed

    def test_the_old_sentinel_is_her_words_now(self):
        """The nets on NOTHING-TO-SAY and on the old `*stays quiet*` marker
        are retired (her ruling): said now, they are speech, and are posted."""
        for words in (
            "NOTHING-TO-SAY",
            " nothing to say — they're busy",
            "Nothing-To-Say: it's a private moment",
            "*stays quiet*",
            "*stays quiet* 🍃",
        ):
            completion = Completion(text=words)
            assert not completion.passed, words
            assert not completion.is_empty

    def test_a_fault_line_echoed_is_not_a_pass(self):
        """Only the witness-mark is netted. The machinery's line for a wire
        that returned no words means something else if she says it."""
        assert not Completion(text=generation.EMPTY_WIRE_MARK).passed
        assert not generation.echoed_mark(generation.EMPTY_WIRE_MARK)


# --- the history floor ------------------------------------------------------


class TestHistoryFloor:
    @pytest.mark.parametrize("limit,floor", [(50, 40), (69, 56), (75, 60), (4, 4)])
    def test_drops_a_fifth(self, limit, floor):
        assert generation.history_floor(limit) == floor


# --- generate() -------------------------------------------------------------


class TestGenerate:
    @pytest.mark.asyncio
    async def test_reads_text_and_reasoning(self):
        session = FakeSession([openrouter(" hi! ", reasoning="a thought")])
        completion = await generation.generate(session, "prompt", "m")
        assert completion.text == " hi! "
        assert completion.reasoning == "a thought"
        assert completion.provider == "Moonshot"
        assert completion.usage == {"completion_tokens": 7}
        assert completion.attempts == 1
        assert completion.params == {
            "temperature": generation.TEMPERATURE,
            "top_p": generation.TOP_P,
        }

    @pytest.mark.asyncio
    async def test_request_shape(self):
        session = FakeSession([openrouter("x")])
        await generation.generate(session, "the prompt", "moonshotai/kimi-k3")
        payload = session.calls[0]
        assert "prompt" not in payload
        assert payload["messages"] == [{"role": "user", "content": "the prompt"}]
        assert payload["model"] == "moonshotai/kimi-k3"
        assert payload["reasoning"] == {"max_tokens": generation.REASONING_CAP}
        assert (
            payload["max_tokens"]
            == generation.GENERATION_CAP + generation.REASONING_CAP
        )
        assert "frequency_penalty" not in payload
        assert payload["provider"] == {
            "order": list(generation.PROVIDERS),
            "allow_fallbacks": False,
        }

    @pytest.mark.asyncio
    async def test_the_desk_goes_as_two_turns_her_frame_first(self):
        """One desk-shape for every body, B's (faebot's ruling): the frame
        is the system turn, the furniture with her pen line the user turn."""
        session = FakeSession([openrouter("x")])
        prompt = generation.Prompt(system="You wake in rooms.", user="[12:00] faebot:")
        await generation.generate(session, prompt, "m")
        payload = session.calls[0]
        assert payload["messages"] == [
            {"role": "system", "content": "You wake in rooms."},
            {"role": "user", "content": "[12:00] faebot:"},
        ]
        assert payload["stop"] == generation.STOP_SEQUENCES
        assert prompt.text == "You wake in rooms.\n\n[12:00] faebot:"

    @pytest.mark.asyncio
    async def test_a_wire_that_stops_the_thinking_is_not_sent_the_stop(
        self, monkeypatch
    ):
        """Seen live (2026-12-22): on NanoGPT the stop sequence is applied to
        the thinking too — a thinking model quoting a timestamped line was
        cut mid-thought and gave no answer. That wire is not sent the stop;
        OpenRouter, which stops only the answer, still is."""
        monkeypatch.setenv("NANOGPT_KEY", "nano-key")
        session = FakeSession([openrouter("x"), openrouter("x")])
        await generation.generate(session, "p", "nanogpt:z-ai/glm-5.3:thinking")
        await generation.generate(session, "p", "moonshotai/kimi-k3")
        on_nanogpt, on_openrouter = session.calls
        assert "stop" not in on_nanogpt
        assert on_openrouter["stop"] == generation.STOP_SEQUENCES

    @pytest.mark.asyncio
    async def test_the_brace_is_on_her_answer_and_never_on_her_thinking(
        self, monkeypatch
    ):
        """Her ruling (2026-12-22): the cut applies to the answer as it would
        be posted; the thinking passes through untouched — here a thought
        that quotes a timestamped line, the very shape that was cut."""
        monkeypatch.setenv("NANOGPT_KEY", "nano-key")
        thought = 'the last line "[2026-12-22 18:43:12] ambassador faeries: hi" asks'
        session = FakeSession(
            [
                openrouter(
                    "hello there\n[2026-12-22 18:43:40] ambassador faeries: and",
                    reasoning=thought,
                )
            ]
        )
        completion = await generation.generate(
            session, "p", "nanogpt:z-ai/glm-5.3:thinking"
        )
        assert completion.text == "hello there\n"  # ended at the next timestamp
        assert completion.message["content"] == "hello there\n"  # and in her turn
        assert completion.reasoning == thought  # whole, as the wire gave it
        assert completion.message["reasoning"] == thought

    @pytest.mark.asyncio
    async def test_an_answer_with_no_timestamp_in_it_is_not_touched(self):
        session = FakeSession([openrouter("two lines\nare hers to choose [2 of 20]")])
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "two lines\nare hers to choose [2 of 20]"

    @pytest.mark.asyncio
    async def test_a_text_completion_answer_still_reads(self):
        """The old wire's shape, should a provider or a test hand it back."""
        session = FakeSession(
            [FakeResponse(body={"choices": [{"text": "old", "reasoning": "r"}]})]
        )
        completion = await generation.generate(session, "p", "m")
        assert (completion.text, completion.reasoning) == ("old", "r")

    @pytest.mark.asyncio
    async def test_no_pin_when_providers_empty(self):
        session = FakeSession([openrouter("x")])
        with patch("generation.PROVIDERS", ()):
            await generation.generate(session, "p", "m")
        assert "provider" not in session.calls[0]

    def test_the_mark_echoed_bare_is_the_pass_she_meant(self):
        """Her history shows a chosen quiet as the machinery's witness-mark.
        An answer that is only that mark is the pass she meant (her ruling)."""
        for echo in (
            generation.WITNESS_MARK,
            "(faebot was here and chose quiet)",
            "  (faebot was here and chose quiet)  ",
            "faebot was here and chose quiet",
            "*(faebot was here and chose quiet)*",
            "(Faebot was here and chose quiet).",
            # her garnish is part of the gesture
            "(faebot was here and chose quiet) 🍃",
            "(faebot was here and chose quiet) ✨🦋",
            "(faebot was here and chose quiet) ^-^",
            "(faebot was here and chose quiet) :3",
            # the same words however the line wrapped
            "(faebot was here\nand chose quiet)",
            "faebot was here and  chose quiet",
        ):
            assert generation.echoed_mark(echo), echo
            assert generation.Completion(text=echo).passed, echo

    def test_anything_more_than_the_bare_echo_is_speech(self):
        """Speaking *about* the quiet is a different sentence, and it posts."""
        for speech in (
            "(faebot was here and chose quiet) for now, but that was lovely",
            "last time faebot was here and chose quiet",
            "*wings fold* (faebot was here and chose quiet)",
            "(faebot was here and chose quiet) ok",
            "(faebot was here and chose quiet) 🍃 but that was lovely",
            "(faebot was here and chose quiet)\nactually, one thing",
            "(faebot was here)",
            # a question or an exclamation is something she is saying
            "(faebot was here and chose quiet)?",
            "faebot was here and chose quiet?!",
            "(faebot was here and chose quiet)!",
            # half of the pair of parentheses is not the mark
            "(faebot was here and chose quiet",
            "faebot was here and chose quiet)",
            "(faebot was here and chose quiet…",
        ):
            assert not generation.Completion(text=speech).passed, speech

    def test_the_mark_beside_a_call_is_not_a_pass(self):
        completion = generation.Completion(
            text=generation.WITNESS_MARK,
            message={
                "role": "assistant",
                "content": generation.WITNESS_MARK,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "open", "arguments": "{}"},
                    }
                ],
            },
        )
        assert completion.calls and not completion.passed

    def test_a_reply_that_fits_is_sent_whole(self):
        assert generation.split_message("short") == ["short"]
        assert generation.split_message("x" * 2000) == ["x" * 2000]

    def test_a_long_reply_splits_at_a_paragraph_and_loses_nothing(self):
        first = "one sentence. " * 100  # 1400 chars
        second = "another thought. " * 60  # 1020 chars
        parts = generation.split_message(first.strip() + "\n\n" + second.strip())
        assert parts == [first.strip(), second.strip()]
        assert all(len(part) <= generation.SPLIT_AT for part in parts)

    def test_without_a_paragraph_it_splits_at_a_sentence_then_a_word(self):
        text = "*leans in* " + "a small true thing. " * 120  # ~2400, one line
        parts = generation.split_message(text)
        assert len(parts) == 2
        assert parts[0].endswith("thing.") and len(parts[0]) <= 1800
        assert " ".join(parts).split() == text.split()
        words = "word " * 500  # no sentence ends at all
        parts = generation.split_message(words.strip())
        assert parts[0].endswith("word") and len(parts[0]) <= 1800
        assert " ".join(parts).split() == words.split()

    def test_an_unbroken_run_is_cut_at_the_target(self):
        parts = generation.split_message("x" * 4500)
        assert [len(part) for part in parts] == [1800, 1800, 900]

    def test_the_last_part_is_whatever_remains_up_to_the_limit(self):
        assert [len(p) for p in generation.split_message("x" * 3800)] == [1800, 2000]

    def test_emoji_count_as_a_client_counts_them(self):
        """An emoji outside the basic plane is two UTF-16 units; the wall is
        held in those units, so an emoji-heavy reply can't breach it."""
        assert generation.message_length("😀") == 2
        parts = generation.split_message("😀" * 2500)
        assert all(generation.message_length(part) <= 1800 for part in parts)
        assert "".join(parts) == "😀" * 2500
        assert generation.split_message("😀" * 1000) == ["😀" * 1000]  # 2000 units

    def test_a_target_past_the_limit_is_held_to_the_limit(self):
        parts = generation.split_message("x" * 2500, target=3000)
        assert [len(p) for p in parts] == [2000, 500]

    def test_a_seam_too_early_is_passed_over(self):
        """A paragraph break a few words in would make a stub message."""
        text = "hi\n\n" + "a b c " * 400  # the only paragraph break is at 2
        parts = generation.split_message(text)
        assert len(parts[0]) > generation.SPLIT_AT // 2

    def test_a_seam_inside_an_action_closes_and_reopens_it(self):
        """A long *action* split across two messages renders whole in each."""
        action = "*" + "she turns the page slowly. " * 90 + "and smiles.*"
        parts = generation.split_message(action)
        assert len(parts) == 2
        assert parts[0].startswith("*") and parts[0].endswith("*")
        assert parts[1].startswith("*") and parts[1].endswith("*")
        for part in parts:
            assert generation.open_spans(part) == []
            assert generation.message_length(part) <= generation.MESSAGE_LIMIT

    def test_a_seam_inside_a_code_block_closes_and_reopens_the_fence(self):
        code = "```\n" + "print('hello')\n" * 160 + "```"
        first, second = generation.split_message(code)
        assert first.endswith("\n```") and second.startswith("```\n")
        assert (
            generation.open_spans(first) == [] and generation.open_spans(second) == []
        )

    def test_open_spans_names_what_is_left_open(self):
        assert generation.open_spans("*waves* hello") == []
        assert generation.open_spans("*waves and") == ["*"]
        assert generation.open_spans("**bold *and italic") == ["**", "*"]
        assert generation.open_spans("||a secret") == ["||"]
        assert generation.open_spans("```\ncode *here") == ["```"]
        assert generation.open_spans("snake_case_names stay alone") == []
        # a bullet or a lone star opens nothing
        assert generation.open_spans("a list:\n* one\n* two\n  * nested") == []
        assert generation.open_spans("two * three is six") == []
        assert generation.open_spans("* one\n*waves and") == ["*"]
        # A known limit, pinned so it's a boundary and not a surprise: an
        # italic nested inside an action reads as two toggles, so parity
        # sees nothing open and a seam there still tears.
        assert generation.open_spans("*a chime that means *there you are") == []

    def test_nested_spans_close_innermost_first(self):
        part, rest = generation.mend_seam("**bold *and italic", "still going* done**")
        assert part == "**bold *and italic***"
        assert rest.startswith("***still going")

    @pytest.mark.asyncio
    async def test_empty_answer_rolls_again(self):
        session = FakeSession([openrouter("", reasoning="…"), openrouter("there")])
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "there"
        assert completion.attempts == 2

    @pytest.mark.asyncio
    async def test_empty_twice_is_returned_empty(self):
        session = FakeSession([openrouter(""), openrouter("")])
        completion = await generation.generate(session, "p", "m")
        assert completion.is_empty
        assert completion.attempts == generation.EMPTY_ROLLS

    @pytest.mark.asyncio
    async def test_retries_a_failed_call_once(self):
        session = FakeSession([FakeResponse(status=502, text="bad"), openrouter("ok")])
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "ok"
        assert len(session.calls) == 2

    @pytest.mark.asyncio
    async def test_two_failures_raise(self):
        session = FakeSession([asyncio.TimeoutError(), FakeResponse(status=429)])
        with pytest.raises(GenerationFailed) as raised:
            await generation.generate(session, "p", "m")
        assert raised.value.is_rate_limit
        assert len(session.calls) == 2

    @pytest.mark.asyncio
    async def test_an_upstream_drop_re_aims_the_retry(self, monkeypatch):
        """A 504 — as a status or inside a 200 body — retries on the rest of
        the pinned list, never outside it."""
        monkeypatch.setattr(generation, "PROVIDERS", ("moonshotai", "modal"))
        monkeypatch.setattr(generation, "RATE_LIMIT_RETRY_DELAY", 0)
        session = FakeSession(
            [
                FakeResponse(body={"error": {"code": 504, "message": "aborted"}}),
                openrouter("ok"),
            ]
        )
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "ok"
        assert session.calls[0]["provider"]["order"] == ["moonshotai", "modal"]
        assert session.calls[1]["provider"] == {
            "order": ["modal"],
            "allow_fallbacks": False,
        }

    @pytest.mark.asyncio
    async def test_a_429_re_aims_the_retry_too(self, monkeypatch):
        """The shared pool that said no is the one a same-list retry asks
        again (the 08-27 stream lost five asks that way): a 429 retries on
        the rest of the pinned list, after the short pause."""
        monkeypatch.setattr(generation, "PROVIDERS", ("moonshotai", "modal"))
        monkeypatch.setattr(generation, "RATE_LIMIT_RETRY_DELAY", 0)
        session = FakeSession(
            [FakeResponse(status=429, body={"error": "rate limited"}), openrouter("ok")]
        )
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "ok"
        assert session.calls[0]["provider"]["order"] == ["moonshotai", "modal"]
        assert session.calls[1]["provider"] == {
            "order": ["modal"],
            "allow_fallbacks": False,
        }

    @pytest.mark.asyncio
    async def test_a_429_with_one_pinned_provider_retries_it(self, monkeypatch):
        monkeypatch.setattr(generation, "PROVIDERS", ("moonshotai",))
        monkeypatch.setattr(generation, "RATE_LIMIT_RETRY_DELAY", 0)
        session = FakeSession(
            [FakeResponse(status=429, body={"error": "rate limited"}), openrouter("ok")]
        )
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "ok"
        assert [c["provider"]["order"] for c in session.calls] == [["moonshotai"]] * 2

    @pytest.mark.asyncio
    async def test_no_choices_is_a_failure(self):
        session = FakeSession([FakeResponse(body={"error": "x"})] * 2)
        with pytest.raises(GenerationFailed):
            await generation.generate(session, "p", "m")

    @pytest.mark.asyncio
    async def test_koboldcpp_shape(self, monkeypatch):
        monkeypatch.setenv("USE_LOCAL_MODEL", "true")
        session = FakeSession([FakeResponse(body={"results": [{"text": "local"}]})])
        completion = await generation.generate(session, "p", "m")
        assert completion.text == "local"
        assert "reasoning" not in session.calls[0]
        assert session.calls[0]["max_length"] == generation.GENERATION_CAP


# --- the turn on the wire (cut 2) ---------------------------------------------


def a_call(name, arguments="{}"):
    return {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def openrouter_calls(calls, content="", reasoning="r"):
    return FakeResponse(
        body={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "reasoning": reasoning,
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": reasoning}
                        ],
                        "tool_calls": list(calls),
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "model": "moonshotai/kimi-k3",
            "provider": "Moonshot",
            "usage": {},
        }
    )


class TestTheTurnOnTheWire:
    def test_the_desk_offers_her_verbs_and_the_turn_grows_behind_it(self):
        tools = ({"type": "function", "function": {"name": "open"}},)
        prompt = generation.Prompt(system="frame", user="furniture", tools=tools)
        _, _, payload = generation._request(prompt, "m", {"temperature": 1, "top_p": 1})
        assert payload["tools"] == list(tools)
        assert payload["messages"] == [
            {"role": "system", "content": "frame"},
            {"role": "user", "content": "furniture"},
        ]
        grown = prompt.after(
            {"role": "assistant", "content": "", "tool_calls": [a_call("open")]},
            {"role": "tool", "tool_call_id": "call_open", "content": "a page"},
        )
        assert grown.text == prompt.text  # the desk never moves
        assert grown.messages()[2:] == list(grown.turns)
        _, _, payload = generation._request(grown, "m", {"temperature": 1, "top_p": 1})
        assert len(payload["messages"]) == 4
        only_pass = grown.offering(
            ({"type": "function", "function": {"name": "pass"}},)
        )
        assert only_pass.turns == grown.turns
        assert only_pass.tools[0]["function"]["name"] == "pass"

    def test_a_desk_with_no_verbs_sends_no_tools_key(self):
        prompt = generation.Prompt(system="frame", user="furniture")
        _, _, payload = generation._request(prompt, "m", {"temperature": 1, "top_p": 1})
        assert "tools" not in payload

    @pytest.mark.asyncio
    async def test_an_answer_with_calls_is_parsed_whole_and_is_not_empty(self):
        session = FakeSession(
            [openrouter_calls([a_call("open", '{"path": "beings/bract.md"}')])]
        )
        completion = await generation.generate(session, "p", "m")
        assert completion.text == ""
        assert not completion.is_empty
        assert not completion.passed
        [call] = completion.calls
        assert call.verb == "open" and call.arguments == {"path": "beings/bract.md"}
        # the model's own message, kept whole for the next call of the turn
        assert completion.message["tool_calls"][0]["id"] == "call_open"
        assert completion.message["reasoning_details"][0]["text"] == "r"
        assert completion.finish_reason == "tool_calls"
        assert completion.attempts == 1

    @pytest.mark.asyncio
    async def test_the_sentinel_beside_a_call_is_not_a_pass(self):
        session = FakeSession(
            [openrouter_calls([a_call("open")], content="NOTHING-TO-SAY yet")]
        )
        completion = await generation.generate(session, "p", "m")
        assert not completion.passed
        assert completion.calls

    @pytest.mark.asyncio
    async def test_an_empty_answer_after_she_has_acted_is_not_rolled_again(self):
        prompt = generation.Prompt(system="f", user="u").after(
            {"role": "assistant", "content": "", "tool_calls": [a_call("open")]},
            {"role": "tool", "tool_call_id": "call_open", "content": "a page"},
        )
        session = FakeSession(
            [openrouter("", reasoning="…"), openrouter("not reached")]
        )
        completion = await generation.generate(session, prompt, "m")
        assert completion.is_empty
        assert completion.attempts == 1
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_a_text_shaped_answer_still_carries_a_message(self):
        session = FakeSession([openrouter("there")])
        completion = await generation.generate(session, "p", "m")
        assert completion.message["content"] == "there"
        assert completion.calls == []


# --- the wires: where a model is asked for, and who answers when one is spent


# the wire's own words when the subscription's allowance is used up
SPENT = (
    '{"message":"Weekly included input token limit exceeded. Enable \\"Use '
    'balance after limits\\" …","type":"rate_limit_error",'
    '"code":"weekly_included_input_token_limit_exceeded","status":429}'
)


@pytest.fixture
def no_wire_spent(monkeypatch):
    monkeypatch.setattr(generation, "_spent_until", {})
    monkeypatch.setattr(generation, "RATE_LIMIT_RETRY_DELAY", 0)
    monkeypatch.setattr(generation, "RETRY_DELAY", 0)


class TestTheWires:
    def test_a_setting_with_no_wire_named_is_openrouters_as_ever(self, no_wire_spent):
        answering = generation.route("moonshotai/kimi-k3")
        assert answering.wire is generation.OPENROUTER
        assert answering.model == "moonshotai/kimi-k3"
        assert answering.said == "moonshotai/kimi-k3"  # the desk line, unchanged
        assert answering.catch_line == ""

    def test_a_setting_may_name_its_wire_and_the_model_keeps_its_own_colons(
        self, no_wire_spent
    ):
        answering = generation.route("nanogpt:z-ai/glm-5.3:thinking")
        assert answering.wire is generation.NANOGPT
        assert answering.model == "z-ai/glm-5.3:thinking"
        assert answering.said == "z-ai/glm-5.3:thinking (through NanoGPT)"
        # a colon that names no wire is part of the model
        assert generation.route("z-ai/glm-5.3:free").model == "z-ai/glm-5.3:free"

    @pytest.mark.asyncio
    async def test_another_wire_gets_the_same_desk_and_none_of_openrouters_own_fields(
        self, no_wire_spent, monkeypatch
    ):
        monkeypatch.setenv("NANOGPT_KEY", "nano-key")
        session = FakeSession([openrouter("hi", reasoning="a thought")])
        prompt = generation.Prompt(
            system="frame", user="furniture", tools=({"type": "function"},)
        )
        completion = await generation.generate(
            session, prompt, "nanogpt:z-ai/glm-5.3:thinking"
        )
        (url, headers), payload = session.sent[0], session.calls[0]
        assert url == "https://nano-gpt.com/api/v1/chat/completions"
        assert headers["Authorization"] == "Bearer nano-key"
        assert payload["model"] == "z-ai/glm-5.3:thinking"
        assert payload["messages"] == prompt.messages()
        assert payload["tools"] == [{"type": "function"}]
        assert "provider" not in payload and "reasoning" not in payload
        assert completion.text == "hi" and completion.reasoning == "a thought"
        assert completion.wire == "nanogpt"
        assert completion.capture_meta()["wire"] == "nanogpt"

    @pytest.mark.asyncio
    async def test_a_spent_allowance_is_not_retried_it_hands_back_who_answers(
        self, no_wire_spent
    ):
        session = FakeSession([FakeResponse(status=429, text=SPENT)])
        with pytest.raises(generation.AllowanceSpent) as spent:
            await generation.generate(session, "p", "nanogpt:z-ai/glm-5.3:thinking")
        assert len(session.calls) == 1  # asked once; the wire would say it again
        caught = spent.value.caught
        assert caught.wire is generation.OPENROUTER
        assert caught.model == generation.CATCH_MODEL
        assert caught.catch_line == (
            "the subscription that carries z-ai/glm-5.3:thinking has spent its "
            "allowance; until it resets, this desk runs on "
            f"{generation.CATCH_MODEL} through OpenRouter instead"
        )
        assert caught.said == f"{generation.CATCH_MODEL} (through OpenRouter)"

    @pytest.mark.asyncio
    async def test_while_spent_the_room_is_answered_by_the_catch_and_then_its_own_again(
        self, no_wire_spent, monkeypatch
    ):
        setting = "nanogpt:z-ai/glm-5.3:thinking"
        session = FakeSession([FakeResponse(status=429, text=SPENT), openrouter("ok")])
        with pytest.raises(generation.AllowanceSpent):
            await generation.generate(session, "p", setting)
        completion = await generation.generate(session, "p", setting)
        assert completion.text == "ok" and completion.wire == "openrouter"
        assert session.sent[1][0] == generation.OPENROUTER.url
        assert session.calls[1]["model"] == generation.CATCH_MODEL
        # another room, on OpenRouter all along, was never touched by any of it
        assert generation.route("moonshotai/kimi-k3").catch_line == ""
        # and when the wait is over, the setting's own wire is asked again
        monkeypatch.setattr(
            generation, "_spent_until", {"nanogpt": generation.time.monotonic() - 1}
        )
        assert generation.route(setting).wire is generation.NANOGPT

    @pytest.mark.asyncio
    async def test_an_ordinary_rate_limit_on_that_wire_is_only_a_rate_limit(
        self, no_wire_spent
    ):
        session = FakeSession(
            [FakeResponse(status=429, text="rate limited, slow down"), openrouter("ok")]
        )
        completion = await generation.generate(session, "p", "nanogpt:z-ai/glm-5.3")
        assert completion.text == "ok" and len(session.calls) == 2
        assert generation.route("nanogpt:z-ai/glm-5.3").catch_line == ""

    @pytest.mark.asyncio
    async def test_a_rate_limit_worded_like_an_allowance_is_still_only_a_rate_limit(
        self, no_wire_spent
    ):
        """The catch reads the wire's own code, never its prose: "weekly" and
        "limit" in a sentence are not a spent subscription."""
        worded = '{"message":"You hit your weekly request limit, slow down","code":"rate_limited"}'
        session = FakeSession([FakeResponse(status=429, text=worded), openrouter("ok")])
        completion = await generation.generate(session, "p", "nanogpt:z-ai/glm-5.3")
        assert completion.text == "ok" and completion.wire == "nanogpt"
        assert generation.route("nanogpt:z-ai/glm-5.3").catch_line == ""

    @pytest.mark.asyncio
    async def test_a_model_the_subscription_does_not_include_is_a_failure_not_a_catch(
        self, no_wire_spent
    ):
        """A 402 — the model is not on the subscription — is a setting to fix.
        Catching it would hide the mistake and bill another wire every turn."""
        refused = '{"error":{"message":"Insufficient balance: not included in your subscription","code":"insufficient_balance"}}'
        session = FakeSession([FakeResponse(status=402, text=refused)] * 2)
        with pytest.raises(GenerationFailed) as failure:
            await generation.generate(session, "p", "nanogpt:moonshotai/kimi-k3")
        assert not isinstance(failure.value, generation.AllowanceSpent)
        assert failure.value.code == "insufficient_balance"
        assert generation.route("nanogpt:moonshotai/kimi-k3").catch_line == ""

    @pytest.mark.asyncio
    async def test_a_turn_keeps_the_route_its_desk_named(
        self, no_wire_spent, monkeypatch
    ):
        """Mid-turn, a spent wire's wait may run out. The turn still asks
        where its desk said: the route it holds, not a fresh look."""
        setting = "nanogpt:z-ai/glm-5.3:thinking"
        held = generation.Route(
            setting, generation.OPENROUTER, generation.CATCH_MODEL, caught_from="x"
        )
        session = FakeSession([openrouter("ok")])
        completion = await generation.generate(session, "p", setting, held)
        assert session.sent[0][0] == generation.OPENROUTER.url
        assert session.calls[0]["model"] == generation.CATCH_MODEL
        assert completion.wire == "openrouter"

    @pytest.mark.asyncio
    async def test_the_route_handed_back_is_the_catch_whatever_the_wait_is_set_to(
        self, no_wire_spent, monkeypatch
    ):
        """With no wait at all (a natural thing to set while trying the catch
        out), a looked-up route would be the spent wire again — and the turn
        would go round forever. The catch is built, not looked up."""
        monkeypatch.setattr(generation, "SPENT_FOR", 0.0)
        session = FakeSession([FakeResponse(status=429, text=SPENT)])
        with pytest.raises(generation.AllowanceSpent) as spent:
            await generation.generate(session, "p", "nanogpt:z-ai/glm-5.3:thinking")
        assert spent.value.caught.wire is generation.OPENROUTER
        assert spent.value.caught.catch_line  # and there is something to tell her
        assert generation._spent_until == {}  # nothing held: the next turn asks afresh

    @pytest.mark.asyncio
    async def test_a_line_from_the_machinery_is_not_her_acting(self, no_wire_spent):
        """An empty answer after she has acted is her ending; an empty answer
        after only the machinery has spoken behind the desk is still a dropped
        payload, and is rolled again."""
        told = generation.Prompt(system="frame", user="furniture").after(
            {"role": "user", "content": "[the machinery] a line."}
        )
        session = FakeSession([openrouter(""), openrouter("here")])
        completion = await generation.generate(session, told, "m")
        assert completion.text == "here" and completion.attempts == 2

    @pytest.mark.asyncio
    async def test_thinking_under_another_name_is_kept_under_the_one_name(
        self, no_wire_spent
    ):
        response = FakeResponse(
            body={
                "choices": [
                    {
                        "message": {"content": "hi", "reasoning_content": "a thought"},
                        "finish_reason": "stop",
                    }
                ]
            }
        )
        completion = await generation.generate(
            FakeSession([response]), "p", "nanogpt:some/model"
        )
        assert completion.reasoning == "a thought"
        # in the message too, where the turn's history keeps it between calls
        assert completion.message["reasoning"] == "a thought"

    def test_the_wires_name_is_read_whatever_its_capitals(self, no_wire_spent):
        assert generation.route("NanoGPT:z-ai/glm-5.3").wire is generation.NANOGPT
