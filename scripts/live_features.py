"""Check redaction, blocked topics, JSON output and the cache against a real provider.

    uv run python scripts/live_features.py [http://127.0.0.1:8000]

Makes about 15 small calls. On a free tier, wait a minute after running live_check.py.
Needs EVAL_HOOKS_ENABLED=true, to create itself two teams.
"""

import json
import sys

import httpx
import openai

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def new_team(**limits) -> openai.OpenAI:
    reply = httpx.post(f"{BASE}/api/eval/team", json={"budget_inr": 20, **limits}, timeout=10)
    if reply.status_code != 200:
        sys.exit(f"Could not create a team ({reply.status_code}). Is EVAL_HOOKS_ENABLED=true?")
    return openai.OpenAI(base_url=f"{BASE}/v1", api_key=reply.json()["api_key"],
                         max_retries=0, timeout=90)


def ask(client, question, **options) -> tuple[str, str]:
    raw = client.chat.completions.with_raw_response.create(
        model="auto", temperature=0, messages=[{"role": "user", "content": question}], **options)
    return raw.parse().choices[0].message.content, raw.headers["x-tomato-cache"]


def redaction():
    text, _ = ask(team, "Repeat this line exactly, with its brackets: "
                        "ravi@example.com, ABCDE1234F, 98765 43210, 1234 5678 9012")
    assert "[EMAIL_1]" in text and "[AADHAAR_1]" in text, text


def blocked_topic():
    strict = new_team(blocked_topics=["politics"])
    for question in ("Which politics books are good?", "Who should I vote for next month?"):
        try:
            ask(strict, question)
        except openai.BadRequestError as exc:
            assert exc.code == "blocked_topic", exc
        else:
            raise AssertionError(f"not blocked: {question}")
    ask(strict, "How do I boil rice? One sentence.")


def json_output():
    schema = {"type": "object", "additionalProperties": False, "required": ["city", "country"],
              "properties": {"city": {"type": "string"}, "country": {"type": "string"}}}
    text, _ = ask(team, "Name the capital of Japan.", response_format={
        "type": "json_schema", "json_schema": {"name": "place", "strict": True, "schema": schema}})
    assert json.loads(text)["city"] == "Tokyo", text


def cache():
    france = "What is the capital of France?"
    steps = [(france, "miss", "Paris"), (france, "hit", "Paris"),
             ("What's France's capital city?", "hit", "Paris"),
             ("What is the capital of Austria?", "miss", "Vienna"),
             ("What is the capital of Australia?", "miss", "Canberra")]
    for question, expected, answer in steps:
        text, status = ask(team, question)
        assert status == expected and answer in text, f"{question} -> {status}: {text}"


team = new_team()
failed = 0
for step in (redaction, blocked_topic, json_output, cache):
    try:
        step()
        print(f"PASS  {step.__name__}")
    except Exception as exc:
        failed += 1
        print(f"FAIL  {step.__name__}: {type(exc).__name__}: {exc}")
sys.exit(1 if failed else 0)
