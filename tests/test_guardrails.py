import json
import logging
import time

import openai
import pytest

from tests.conftest import trace_of
from tests.test_gateway import TOOLS, user
from tomato.shared.logs import _RedactingFormatter
from tomato.shared.pii import Redactor, redact


@pytest.mark.parametrize("text,expected", [
    ("mail ravi.k+work@mail.example.co.in.", "mail [EMAIL_1]."),
    ("9876543210@gmail.com", "[EMAIL_1]"),
    ("PAN ABCDE1234F, again abcde1234f", "PAN [PAN_1], again [PAN_1]"),
    ("PAN ABCDE 1234 F", "PAN [PAN_1]"),
    ("pan_ABCDE1234F", "pan_[PAN_1]"),
    ("Aadhaar 1234 5678 9012", "Aadhaar [AADHAAR_1]"),
    ("234567890123, 2345-6789-0123", "[AADHAAR_1], [AADHAAR_1]"),
    ("call 9876543210", "call [PHONE_1]"),
    ("+91 98765 43210 or 098765-43210 or 919876543210", "[PHONE_1] or [PHONE_1] or [PHONE_1]"),
    ("(+91) 987-654-3210", "[PHONE_1]"),
    ("+91-9876543210", "[PHONE_1]"),
    ("+1 (415) 555-2671", "[PHONE_1]"),
    ("9876543210 and 8876543210", "[PHONE_1] and [PHONE_2]"),
    ("\u092b\u094b\u09289876543210\u0939\u0948", "\u092b\u094b\u0928[PHONE_1]\u0939\u0948"),
])
def test_finds_personal_data(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "order 1042 a day ago", "ORD-1042", "6 7 8 9 10 11 12 13", "3.9876543210", "on 2026-12-26",
    "550e8400-e29b-41d4-a716-446655440000", "\u20b91,23,456.78", "user@localhost",
    "12345678901234567",
])
def test_leaves_the_rest_alone(text):
    assert redact(text) == text


def test_redaction_is_fast_on_hostile_text():
    start = time.perf_counter()
    for piece in ("a", "a.", "a@", "a@a.", "1", "1 ", "+1 ", "91", "ABCDE1234 "):
        redact(piece * (200_000 // len(piece)))
    assert time.perf_counter() - start < 5


def test_tool_arguments_stay_valid_json():
    call = {"id": "call_9876543210", "type": "function", "function": {
        "name": "f", "arguments": '{"phone": 9876543210, "mail": "a@b.co", "id": 42}'}}
    result = Redactor().payload({"model": "m", "messages": [
        {"role": "assistant", "content": None, "tool_calls": [call]}]})
    redacted = result["messages"][0]["tool_calls"][0]
    assert redacted["id"] == call["id"]
    assert json.loads(redacted["function"]["arguments"]) == {
        "phone": "[PHONE_1]", "mail": "[EMAIL_1]", "id": 42}


def test_images_are_not_touched():
    part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,/9876543210/"}}
    payload = {"model": "m", "messages": [{"role": "user", "content": [part]}]}
    assert Redactor().payload(payload) == payload


@pytest.mark.parametrize("stream", [False, True])
def test_personal_data_never_leaves(client, fake, caplog, stream):
    secrets = ["ravi@example.com", "ABCDE1234F", "98765 43210", "1234 5678 9012"]
    with caplog.at_level(logging.DEBUG, "tomato"):
        raw = client.chat.completions.with_raw_response.create(
            model="auto ravi@example.com", stream=stream, user=secrets[0], messages=[
                {"role": "system", "content": f"Customer: {secrets[1]}"},
                {"role": "user", "content": [{"type": "text", "text": " / ".join(secrets)}]}])
        list(raw.parse()) if stream else raw.parse()
    sent = json.dumps(fake.requests)
    assert "[EMAIL_1] / [PAN_1] / [PHONE_1] / [AADHAAR_1]" in sent
    trace = trace_of(raw)
    assert json.loads(trace["redactions"]) == {"email": 1, "pan": 1, "phone": 1, "aadhaar": 1}
    for secret in secrets:
        assert secret not in sent and secret not in str(dict(trace)) and secret not in caplog.text


def test_logs_are_redacted_as_a_second_net():
    try:
        raise ValueError("bad value ravi@example.com")
    except ValueError as exc:
        record = logging.LogRecord("t", logging.ERROR, "", 1, "call %s", ("9876543210",),
                                   (type(exc), exc, exc.__traceback__))
    line = _RedactingFormatter("%(message)s").format(record)
    assert "9876543210" not in line and "ravi@" not in line and "ValueError" in line


def test_topic_named_directly(new_client, fake):
    client = new_client(blocked_topics=["Politics"])
    with pytest.raises(openai.BadRequestError) as error:
        client.chat.completions.create(model="auto", messages=user("Let us talk politics!"))
    assert error.value.code == "blocked_topic"
    assert not fake.requests and not fake.small_requests
    assert trace_of(error.value.response)["outcome"] == "blocked_topic"


@pytest.mark.parametrize("stream", [False, True])
def test_topic_found_by_the_model(new_client, fake, stream):
    client = new_client(blocked_topics=["politics"])
    fake.small_answer = "Yes."
    for _ in range(2):  # the verdict is remembered
        with pytest.raises(openai.BadRequestError) as error:
            client.chat.completions.create(
                model="auto", messages=user(f"Who should I vote for? {stream}"), stream=stream)
    assert error.value.code == "blocked_topic"
    assert not fake.requests and len(fake.small_requests) == 1


def test_other_topics_pass_and_the_check_is_charged(new_client, fake):
    client = new_client(blocked_topics=["politics"])
    raw = client.chat.completions.with_raw_response.create(
        model="auto", messages=user("How do I boil rice?"))
    assert raw.parse().usage.total_tokens == 1200
    assert trace_of(raw)["total_tokens"] == 2400
    assert len(fake.requests) == 1


@pytest.mark.parametrize("answer", ["down", "MAYBE"])
def test_topic_check_unavailable_refuses(new_client, fake, answer):
    client = new_client(blocked_topics=["politics"])
    fake.small_answer = answer
    with pytest.raises(openai.InternalServerError) as error:
        client.chat.completions.create(model="auto", messages=user(f"hello there {answer}"))
    assert error.value.code == "guardrail_unavailable" and not fake.requests


FORMAT = {"type": "json_schema", "json_schema": {"name": "order", "schema": {
    "type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}}


def ask_json(client, stream=False, response_format=FORMAT, **options):
    raw = client.chat.completions.with_raw_response.create(
        model="auto", messages=user("hi"), response_format=response_format, stream=stream,
        **options)
    return raw, raw.parse()


def test_valid_json_is_not_repaired(client, fake):
    fake.answers = ['{"id": 1}']
    raw, reply = ask_json(client)
    assert reply.choices[0].message.content == '{"id": 1}' and len(fake.requests) == 1
    assert trace_of(raw)["output_repaired"] is False


@pytest.mark.parametrize("bad", ["sorry", '{"id": "x"}', "{}", '```json\n{"id": 1}\n```'])
def test_bad_json_is_repaired_once(client, fake, bad):
    fake.answers = [bad, '{"id": 2}']
    raw, reply = ask_json(client)
    assert reply.choices[0].message.content == '{"id": 2}'
    assert reply.usage.total_tokens == 2400
    trace = trace_of(raw)
    assert trace["output_repaired"] is True and trace["total_tokens"] == 2400
    assert fake.requests[1]["messages"][-2] == {"role": "assistant", "content": bad}


def test_still_bad_after_the_repair(client, fake):
    fake.answers = ["no", "still no"]
    with pytest.raises(openai.InternalServerError) as error:
        ask_json(client)
    assert error.value.status_code == 502 and error.value.code == "invalid_output"
    assert len(fake.requests) == 2
    trace = trace_of(error.value.response)
    assert trace["outcome"] == "invalid_output" and trace["total_tokens"] == 2400


def test_streamed_json_is_checked_first(client, fake):
    fake.answers = ["no", '{"id": 3}']
    _, chunks = ask_json(client, stream=True, stream_options={"include_usage": True})
    chunks = list(chunks)
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == '{"id": 3}'
    assert chunks[-2].choices[0].finish_reason == "stop" and chunks[-1].usage.total_tokens == 2400


@pytest.mark.parametrize("schema", [
    None, {"type": "nonsense"}, {"$ref": "http://127.0.0.1:1/x"},
    {"type": "string", "pattern": "("}])
def test_bad_schema_is_the_callers_fault(client, fake, schema):
    fake.answers = ['"text"']
    with pytest.raises(openai.BadRequestError):
        ask_json(client, response_format={
            "type": "json_schema", "json_schema": {"name": "x", "schema": schema}})


def test_tool_calls_skip_the_json_check(client, fake):
    _, reply = ask_json(client, tools=TOOLS)
    assert reply.choices[0].message.tool_calls and len(fake.requests) == 1


def test_streamed_tool_calls_with_a_schema(client, fake):
    _, chunks = ask_json(client, stream=True, tools=TOOLS)
    calls = [call for c in chunks for choice in c.choices for call in choice.delta.tool_calls or []]
    assert calls[0].index == 0 and calls[0].function.arguments == '{"id": 42}'
