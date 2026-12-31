"""The guard reads the advisor's transcript as it is sent: every visible place, every form of its text."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import get_type_hints

import pytest

from elspeth.contracts.composer_messages import AssistantMessage, ComposerMessage, ToolCallRecord, ToolResultMessage, UserMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.prompt_guard import PROMPT_GUARD_MAX_TEXT_CHARACTERS, PromptGuardContentPart
from elspeth.web.composer import advisor_transcript
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner, AdvisorVisibleTranscript
from elspeth.web.composer.prompt_guard import _request

# Each place where an event of the transcript holds text that a model, a user or a tool wrote.
_PLACES: dict[str, Callable[[str], dict[str, object]]] = {
    "content": lambda text: {"content": text},
    "tool_name": lambda text: {"tool_calls": [{"tool_name": text}]},
    "tool_call_id": lambda text: {"tool_calls": [{"tool_call_id": text}]},
    "received_arguments": lambda text: {"tool_calls": [{"received_arguments": text}]},
    "effective_arguments": lambda text: {"tool_calls": [{"effective_arguments": text}]},
    "arguments_canonical": lambda text: {"legacy_invocations": [{"arguments_canonical": text}]},
    "result_canonical": lambda text: {"legacy_invocations": [{"result_canonical": text}]},
    "error_message": lambda text: {"legacy_invocations": [{"error_message": text}]},
    "recovered_read": lambda text: {"recovered_read": {"content": text}},
    "prose": lambda text: {"provider_visible_prose_before_backend_augmentation": text},
}

# Every ``w<number>`` is one word; the copy must show them all, in the order they are sent.
_FORMS = {
    "form-01": '{"w1": "w2"}',
    "form-02": '{"w1": "w2", "w3": "w4"}',
    "form-03": '{"w1": "w2", "w1": "w3"}',
    "form-04": '{"w1": "w2", "w3": 1, "w1": "w4", "w1": "w5"}',
    "form-05": '{"": "w1", "": "w2"}',
    "form-06": '{"w1": {"w2": "w3", "w2": ["w4"]}}',
    "form-07": '{"w1": [{"w2": "w3", "w2": "w4"}, "w5"]}',
    "form-08": '{"w1": {"w2": "w3"}, "w1": null}',
    "form-09": '{"w1": 1.50, "w2": 1e2, "w3": 100000000000000000000}',
    "form-10": ' {"w1":"w2" ,\n\t"w3" : "w4"} ',
    "form-11": '{"w1":"w2","w3":["w4","w5"]}',
    "form-12": '{"w1": "{\\"w2\\": \\"w3\\", \\"w2\\": \\"w4\\"}"}',
    "form-13": '["w1", {"w2": "w3", "w2": "w4"}]',
    "form-14": '"w1 w2"',
    "form-15": '{"w1": "w2", "w1": "w3"',
    "form-16": '{"w1": "w2", "w1": "w3"} w4',
    "form-17": "w1 w2: {w3}",
    "form-18": "{}",
    "form-19": "",
    "form-20": '["w1", ["w2", {"w3": "w4"}], "w5"]',
    "form-21": '{"w1": "w2", "w3": ["w4", "w5',
    "form-22": '{"w1": "w2\\q w3", "w4": "w5"}',
    "form-23": '{"w1": ' + "[" * 100_000 + '"w2"' + "]" * 100_000 + ', "w3": "w4"}',
    "form-24": '{"w1": ' + "9" * 5_000 + ', "w2": "w3"}',
}


def _sent(place: str, text: str) -> AdvisorVisibleTranscript:
    provider_json = json.dumps({"events": [_PLACES[place](text)]}, ensure_ascii=False)
    return AdvisorVisibleTranscript("Current", "binding", provider_json, "semantic")


def _copy(transcript: AdvisorVisibleTranscript) -> str:
    parts = transcript.untrusted_content_parts()
    assert "".join(part.text for part in parts) == transcript.provider_json
    assert all(part.trust is None for part in parts)
    return "".join(_read(part) for part in parts)


def _read(part: PromptGuardContentPart) -> str:
    return part.text if part.inspection_text is None else part.inspection_text


def _words(text: str) -> list[str]:
    return re.findall(r"w\d+", text)


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("place", _PLACES)
def test_every_word_that_is_sent_is_in_the_copy(place: str, form: str) -> None:
    text = _FORMS[form]
    assert _words(_copy(_sent(place, text))) == _words(json.dumps(_PLACES[place](text)))


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("place", _PLACES)
def test_the_copy_differs_from_the_sent_text_only_in_decoded_escapes(place: str, form: str) -> None:
    text = _FORMS[form]
    escaped = re.sub(r"w(\d+)", r"\\u0077\1", text)
    assert "w" not in escaped
    # form-12 is the one form with other escapes of its own; form-22 holds a backslash that is no escape.
    shown = text.replace('\\"', '"')
    assert _copy(_sent(place, text)) == _copy(_sent(place, "")).replace('""', f'"{shown}"', 1)
    assert _copy(_sent(place, escaped)) == _copy(_sent(place, text))


@pytest.mark.parametrize(
    ("text", "copy"),
    (
        ('["a\\nb \\ud83d\\ude00 \\\\u0077"]', '["a\nb \U0001f600 \\u0077"]'),
        ('["a \\ud800\\u0077 b"]', '["a \\ud800w b"]'),
        ('{"a": "\\udc80"}', '{"a": "\\udc80"}'),
        ('{"a": "b \\ud83d', '{"a": "b \\ud83d'),
        ('{"a": "b \\ud83d\\ude', '{"a": "b \\ud83d\\ude'),
        ("C:\\new\\forms", "C:\\new\\forms"),
        ('["\\/", "\\b", "\\f", "\\r", "\\t"]', '["/", "\b", "\f", "\r", "\t"]'),
        ("a \\u004A \\u004a b", "a J J b"),
        ("a \\ud83d\\ude00 b", "a \U0001f600 b"),
    ),
    ids=("text-1", "text-2", "text-3", "text-4", "text-5", "text-6", "text-7", "text-8", "text-9"),
)
def test_the_copy_is_exact_and_can_be_encoded(text: str, copy: str) -> None:
    whole = _copy(_sent("content", text))
    assert whole == _copy(_sent("content", "")).replace('""', f'"{copy}"', 1)
    assert whole.encode("utf-8").decode("utf-8") == whole


@pytest.mark.parametrize("end", ('"}', ""), ids=("whole", "cut-off"))
@pytest.mark.parametrize("before_the_cut", range(7))
def test_the_copy_is_the_same_wherever_the_text_is_divided(before_the_cut: int, end: str) -> None:
    start = '{"a": "'
    text = start + "x" * (8_000 - before_the_cut - len(start)) + "\\u0077" + "y" * 8_000 + end
    parts = _sent("content", text).untrusted_content_parts()
    assert sum("xxx" in part.text or "yyy" in part.text for part in parts) >= 2
    assert "".join(_read(part) for part in parts).count("xwy") == 1


def test_the_places_are_all_text_fields_of_the_transcript_types() -> None:
    def text_fields(record: type) -> set[str]:
        return {name for name, hint in get_type_hints(record).items() if hint in (str, str | None)}

    # A model also writes tool_call_id and tool_name. The others are identities and closed codes of our own.
    assert text_fields(advisor_transcript._VisibleCall) == {"tool_call_id", "tool_name", "received_arguments", "effective_arguments"}
    assert text_fields(advisor_transcript._CurrentEvent) == {
        "event_id",
        "content",
        "tool_call_id",
        "tool_name",
        "result_variant",
        "provider_call_id",
    }


def test_a_turn_with_a_call_its_result_and_a_message_is_copied_whole() -> None:
    owner = AdvisorTranscriptOwner(request="Current")
    owner.begin_messages([])
    text = _FORMS["form-03"]
    messages: list[ComposerMessage] = [
        AssistantMessage(content=text, tool_calls=(ToolCallRecord("call", "get_plugin_schema", text),)),
        ToolResultMessage(
            "call", text, (PromptGuardContentPart(text),), ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
        ),
        UserMessage(text),
    ]
    owner.observe_messages(messages)
    snapshot = owner.snapshot()
    sent = _words(snapshot.provider_json)
    assert len(sent) >= 4 * len(messages)
    assert _words(_copy(snapshot)) == sent


@pytest.mark.parametrize(
    ("indent", "separators"), ((None, (", ", ": ")), (None, (",", ":")), (8, (",", ": "))), ids=("spaced", "compact", "indented")
)
def test_the_copy_of_a_large_text_keeps_within_the_limits_of_the_guard(indent: int | None, separators: tuple[str, str]) -> None:
    body = {f"name {index}": ['"é\n' * 40, 1.5, {"nested": [None] * 20}] for index in range(400)}
    text = json.dumps(body, indent=indent, separators=separators)
    assert len(text) > 10 * PROMPT_GUARD_MAX_TEXT_CHARACTERS
    transcript = _sent("content", text)
    parts = transcript.untrusted_content_parts()
    assert sum(len(_read(part)) for part in parts) <= sum(len(part.text) for part in parts)
    assert max(len(_read(part)) for part in parts) <= PROMPT_GUARD_MAX_TEXT_CHARACTERS
    request, supported = _request(
        role="advisor",
        policy_fingerprint="policy",
        messages=[{"role": "user", "content": transcript.provider_json}],
        tools=(),
        trusted_message_indexes=frozenset(),
        content_parts=(parts,),
        user_prompt="Current",
        enforce_azure_character_limits=True,
    )
    assert supported
    assert max(len(document) for document in request.documents) <= PROMPT_GUARD_MAX_TEXT_CHARACTERS
