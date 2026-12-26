import time

import openai
import pytest

from tests.conftest import CHUNK_GAP_S

ONE_PER_PROVIDER = {
    "openai": "gpt-6-luna",
    "gemini": "gemini-helium",
    "groq": "openai/gpt-oss-20b",
}
TOOLS = [{"type": "function", "function": {"name": "get_order", "parameters": {
    "type": "object", "properties": {"id": {"type": "integer"}}}}}]


def user(text: str) -> list[dict]:
    return [{"role": "user", "content": text}]


def tool_history(**extra) -> list[dict]:
    call = {"id": "call_1", "type": "function",
            "function": {"name": "get_order", "arguments": "{}"}, **extra}
    return [*user("where is my order?"),
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "delivered"}]


@pytest.mark.parametrize("provider,model", ONE_PER_PROVIDER.items())
def test_chat_reaches_the_right_provider(client, fake, provider, model):
    reply = client.chat.completions.create(model=model, messages=user("hi"))
    assert reply.choices[0].message.content == f"hello from {provider}"
    assert reply.usage.total_tokens == 1200
    assert fake.requests[0]["auth"] == f"Bearer key-{provider}"
    assert fake.requests[0]["model"] == model


def test_unknown_model_uses_the_default(client, fake):
    raw = client.chat.completions.with_raw_response.create(model="auto", messages=user("hi"))
    assert raw.headers["x-tomato-provider"] == "openai"
    assert fake.requests[0]["model"] == "gpt-6-luna"


@pytest.mark.parametrize("model", ONE_PER_PROVIDER.values())
def test_streaming_arrives_piece_by_piece(client, model):
    start = time.monotonic()
    times, text = [], ""
    for chunk in client.chat.completions.create(model=model, messages=user("hi"), stream=True):
        times.append(time.monotonic() - start)
        text += chunk.choices[0].delta.content or ""
    assert text == "".join(f"नमस्ते\u2028{i} " for i in range(4))
    # Buffered output would arrive all at once.
    assert times[-1] - times[0] > 2 * CHUNK_GAP_S


@pytest.mark.parametrize("model", ONE_PER_PROVIDER.values())
def test_tool_calls(client, model):
    reply = client.chat.completions.create(model=model, messages=user("hi"), tools=TOOLS)
    call = reply.choices[0].message.tool_calls[0]
    assert (call.function.name, call.function.arguments) == ("get_order", '{"id": 42}')


@pytest.mark.parametrize("model,expected", [
    ("gpt-6-luna", {0: '{"id": 42}'}),
    ("openai/gpt-oss-20b", {0: '{"id": 42}'}),
    ("gemini-helium", {0: '{"id": 42}', 1: '{"id": 7}'}),  # two calls in parallel
])
def test_streamed_tool_calls(client, model, expected):
    arguments, finish = {}, None
    for chunk in client.chat.completions.create(
        model=model, messages=user("hi"), tools=TOOLS, stream=True
    ):
        finish = chunk.choices[0].finish_reason or finish
        for call in chunk.choices[0].delta.tool_calls or []:
            arguments[call.index] = arguments.get(call.index, "") + call.function.arguments
    assert arguments == expected
    assert finish == "tool_calls"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("command,reason", [
    ("status:429", "rate_limited"),
    ("status:500", "server_error"),
    ("status:401", "auth"),
    ("status:404", "server_error"),
    ("gemini bad key", "auth"),
    ("slow", "timeout"),
])
def test_error_when_every_model_fails(client, command, reason, stream):
    with pytest.raises(openai.APIStatusError) as caught:
        client.chat.completions.create(model="auto", messages=user(command), stream=stream)
    assert caught.value.status_code == 503
    assert caught.value.code == "all_models_failed"
    assert f"gpt-6-luna ({reason})" in caught.value.message
    assert "secret" not in str(caught.value)


def test_bad_request_is_returned_without_trying_other_models(client, fake):
    with pytest.raises(openai.BadRequestError, match="upstream says no"):
        client.chat.completions.create(model="auto", messages=user("status:400"))
    assert len(fake.requests) == 1


def test_stream_cut_short_is_not_mistaken_for_a_full_answer(client):
    stream = client.chat.completions.create(model="auto", messages=user("drop"), stream=True)
    with pytest.raises(openai.APIError, match="ended the stream early"):
        list(stream)


def test_caller_hanging_up_stops_the_provider(client, fake):
    stream = client.chat.completions.create(model="auto", messages=user("endless"), stream=True)
    next(iter(stream))
    stream.close()
    assert fake.closed_early.wait(3)


@pytest.mark.parametrize("bad", [{"model": "auto"}, {"model": "auto", "messages": []}])
def test_invalid_request_uses_openai_error_shape(client, bad):
    with pytest.raises(openai.BadRequestError) as caught:
        client.post("/chat/completions", body=bad, cast_to=object)
    assert caught.value.code == "bad_request"
    assert "messages" in caught.value.message


def test_openai_parameter_rules(client, fake):
    client.chat.completions.create(
        model="gpt-6-luna", messages=user("hi"), max_tokens=50, tools=TOOLS,
        reasoning_effort="high",
    )
    sent = fake.requests[0]
    assert sent["max_completion_tokens"] == 50 and "max_tokens" not in sent
    assert sent["reasoning_effort"] == "none"


def test_groq_unsupported_fields_are_removed(client, fake):
    messages = [{"role": "user", "content": "hi", "name": "asha"}]
    client.chat.completions.create(
        model="openai/gpt-oss-20b", messages=messages, logprobs=True, logit_bias={"1": 1}
    )
    sent = fake.requests[0]
    assert "logprobs" not in sent and "logit_bias" not in sent
    assert sent["messages"] == user("hi")


def test_gemini_signature_is_filled_kept_or_removed(client, fake):
    signed = {"extra_content": {"google": {"thought_signature": "real"}}}

    def sent_call(model, **extra):
        client.chat.completions.create(model=model, messages=tool_history(**extra))
        return fake.requests[-1]["messages"][1]["tool_calls"][0]

    placeholder = {"google": {"thought_signature": "skip_thought_signature_validator"}}
    assert sent_call("gemini-helium")["extra_content"] == placeholder
    assert sent_call("gemini-helium", **signed)["extra_content"] == signed["extra_content"]
    assert "extra_content" not in sent_call("gpt-6-luna", **signed)
    assert "extra_content" not in sent_call("openai/gpt-oss-20b", **signed)


def finished(caplog, request_id: str) -> list[str]:
    """Log lines of one request, once its last line has been written."""
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        lines = [r.getMessage() for r in caplog.records
                 if getattr(r, "request_id", None) == request_id]
        if any(line.startswith("request finished") for line in lines):
            return lines
        time.sleep(0.01)
    raise AssertionError(f"request {request_id} never finished: {lines}")


@pytest.mark.parametrize("stream", [False, True])
def test_logs_follow_a_request_by_id(client, caplog, stream):
    raw = client.chat.completions.with_raw_response.create(
        model="auto", messages=user("hi"), stream=stream)
    if stream:
        list(raw.parse())
    lines = "\n".join(finished(caplog, raw.headers["x-request-id"]))
    assert "requested='auto' policy=cheapest provider=openai" in lines
    assert "provider responded provider=openai model=gpt-6-luna status=200" in lines
    assert "status=200" in lines
    assert ("stream ended outcome=ok" in lines) == stream


@pytest.mark.parametrize("command,expected", [
    ("status:429", "result=rate_limited"),
    ("slow", "result=timeout"),
    ("status:400", "result=bad_request"),
])
def test_failures_are_logged(client, caplog, command, expected):
    with pytest.raises(openai.APIStatusError) as caught:
        client.chat.completions.create(model="auto", messages=user(command))
    lines = "\n".join(finished(caplog, caught.value.response.headers["x-request-id"]))
    assert f"attempt failed provider=openai model=gpt-6-luna {expected}" in lines


def test_hang_up_is_logged(client, caplog):
    raw = client.chat.completions.with_raw_response.create(
        model="auto", messages=user("endless"), stream=True)
    stream = raw.parse()
    next(iter(stream))
    stream.close()
    lines = "\n".join(finished(caplog, raw.headers["x-request-id"]))
    assert "stream ended outcome=disconnected" in lines


def test_logs_never_contain_content_or_keys(client, caplog):
    caplog.set_level("DEBUG", logger="tomato")
    secret = "my number is 9876543210"
    for text in (secret, "status:400", "gemini bad key"):
        messages = [{"role": "system", "content": secret}, *user(text)]
        try:
            client.chat.completions.create(model="auto", messages=messages, tools=TOOLS)
        except openai.APIStatusError:
            pass
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("tomato"))
    assert ours.count("request finished") >= 2
    for leak in ("9876543210", "key-openai", client.api_key, "upstream says no", "AIza"):
        assert leak not in ours
