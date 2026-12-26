"""Finds personal data by its shape and replaces it: email, PAN, phone and Aadhaar.

Matching is loose on purpose. Hiding a harmless number costs little; letting a real one
reach a provider cannot be undone. So check digits are not verified, for example.
"""

import json
import re
from collections import Counter
from typing import Any

_GAP = r"[ \u00a0\u2010-\u2015-]"  # a space or any kind of hyphen
_PHONE_GAP = r"[ \u00a0\u2010-\u2015.-]{1,2}"
_MOBILE = (rf"(?:[6-9]\d{{9}}|[6-9]\d{{4}}{_PHONE_GAP}\d{{5}}"
           rf"|[6-9]\d{{2}}{_PHONE_GAP}\d{{3}}{_PHONE_GAP}\d{{4}}"
           rf"|[6-9]\d{{3}}{_PHONE_GAP}\d{{3}}{_PHONE_GAP}\d{{3}})(?!\d)")

_EMAIL = re.compile(r"(?<![\w.%+-])[\w.%+-]++@(?:[\w-]+\.)+[^\W\d_]{2,}")
# In this order: a number with a country code would otherwise look like an Aadhaar.
_OTHERS = [
    ("pan", re.compile(rf"(?<![A-Za-z0-9])(?:[A-Za-z]{{5}}\d{{4}}[A-Za-z]"
                       rf"|[A-Z]{{5}}{_GAP}?\d{{4}}{_GAP}?[A-Z])(?![A-Za-z0-9])")),
    ("phone", re.compile(rf"(?<!\d)\(?(?:\+|00)?91\)?(?:{_PHONE_GAP})?{_MOBILE}")),
    ("phone", re.compile(r"(?<!\d)\+\d(?:[ ().-]{0,2}\d){7,13}(?!\d)")),
    ("aadhaar", re.compile(rf"(?<!\d)\d{{4}}{_GAP}?\d{{4}}{_GAP}?\d{{4}}(?!\d)")),
    ("phone", re.compile(rf"(?<!\d)(?<!\d\.)(?:0{_GAP}?)?{_MOBILE}")),
]
# The digits inside a UUID can look like a phone number or an Aadhaar.
_UUID = re.compile(r"(\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b)")

# Parts of a message that are not text: changing them would break the request.
_NOT_TEXT = {"role", "type", "id", "tool_call_id", "extra_content", "image_url", "input_audio",
             "file"}


class Redactor:
    """Labels are stable within one request: the same phone is [PHONE_1] every time."""

    def __init__(self):
        self._labels: dict[tuple[str, str], str] = {}

    @property
    def counts(self) -> dict[str, int]:
        """How many different values of each kind were hidden."""
        return dict(Counter(kind for kind, _ in self._labels))

    def text(self, text: str) -> str:
        text = _EMAIL.sub(lambda match: self._label("email", match), text)
        parts = _UUID.split(text)  # every second part is a UUID
        for i in range(0, len(parts), 2):
            for kind, pattern in _OTHERS:
                parts[i] = pattern.sub(lambda match, kind=kind: self._label(kind, match), parts[i])
        return "".join(parts)

    def payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """A copy of a chat request with every text in it redacted."""
        return {
            key: value if key == "model"
            else self._walk(value, _NOT_TEXT if key == "messages" else frozenset())
            for key, value in payload.items()
        }

    def _walk(self, value: Any, skip: set[str] | frozenset[str]) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self._walk(item, skip) for item in value]
        if isinstance(value, dict):
            return {
                key: item if key in skip
                else self._arguments(item) if skip and key == "arguments" and isinstance(item, str)
                else self._walk(item, skip)
                for key, item in value.items()
            }
        return value

    def _arguments(self, arguments: str) -> str:
        """Tool arguments are JSON in a string, and have to stay valid JSON."""
        try:
            before = json.loads(arguments)
        except ValueError:
            return self.text(arguments)
        after = self._json(before)
        return arguments if after == before else json.dumps(after, ensure_ascii=False)

    def _json(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: self._json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._json(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, int) and not isinstance(value, bool):
            redacted = self.text(str(value))
            return value if redacted == str(value) else redacted
        return value

    def _label(self, kind: str, match: re.Match) -> str:
        value = match[0].lower()
        if kind != "email":
            value = re.sub(r"[\W_]", "", value)
        if kind == "phone":
            value = value[-10:]  # with or without the country code, it is the same phone
        if (kind, value) not in self._labels:
            number = self.counts.get(kind, 0) + 1
            self._labels[kind, value] = f"[{kind.upper()}_{number}]"
        return self._labels[kind, value]


def redact(text: str) -> str:
    return Redactor().text(text)
