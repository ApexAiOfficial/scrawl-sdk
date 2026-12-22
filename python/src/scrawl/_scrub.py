"""Keep the configured API key out of everything an answer can put in front of you.

A server, or whatever answers in its place, can repeat the key it was sent. ``KeyScrubber`` replaces it with ``***`` in
an error, in the error texts of a successful answer, and (for the CLI) in all output.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "***"
#: What an API key may contain: visible ASCII, the characters an HTTP header value can carry as a token. Any other key is
#: refused before a request is sent, so no answer can repeat it.
KEY_CHARS = re.compile(r"[\x21-\x7e]+")
#: The fields of a successful answer that say what happened, as text or as details.
ERROR_FIELDS = frozenset({
    "error", "errors", "error_code", "error_kind", "last_error", "index_error", "reason", "failure_reason",
    "partial_reason", "block_reason", "skip_reason", "stop_reason", "message", "detail", "details", "warning", "warnings",
    "hint", "notes",
})
#: The fields that hold your own or a page's data: nothing in them is ever changed.
CONTENT_FIELDS = frozenset({"json", "data", "record", "records", "metadata", "value", "source", "input",
                            "examples", "top", "provenance", "parameters"})
#: In a successful answer and in the CLI's output, a shorter key (a dummy such as "test") is left alone: masking it would
#: garble ordinary text. A real key is far longer. Errors mask a key of any length.
MIN_LENGTH = 8
#: What may sit between two characters of a key without hiding it from a reader: control and zero-width characters.
_BETWEEN = "[\\x00-\\x1f\\x7f-\\x9f\\u00ad\\u200b-\\u200f\\u2060\\ufeff]*"


def _character(char: str) -> str:
    """CHAR as itself, percent-encoded or backslash-escaped (JSON)."""
    return char if char.isalnum() else rf"(?:\\?{re.escape(char)}|%{ord(char):02x})"


class KeyScrubber:
    """Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by invisible characters."""

    def __init__(self, api_key: str | None) -> None:
        self._pattern: re.Pattern[str] | None = None
        self.masks_output = False
        if api_key and KEY_CHARS.fullmatch(api_key):
            self._pattern = re.compile(_BETWEEN.join(map(_character, api_key)), re.I)
            self.masks_output = len(api_key) >= MIN_LENGTH

    def text(self, value: str) -> str:
        return self._pattern.sub(MASK, value) if self._pattern else value

    def all(self, value: Any) -> Any:
        """VALUE with every string in it scrubbed, a mapping's keys included."""
        return self._walk(value, True) if self._pattern else value

    def output(self, value: Any) -> Any:
        """``all`` for what the CLI prints or names a file after; a dummy key is left alone."""
        return self._walk(value, True) if self.masks_output else value

    def errors(self, value: Any) -> Any:
        """A successful answer with only its error texts scrubbed (``ERROR_FIELDS``, never inside ``CONTENT_FIELDS``)."""
        return self._walk(value, False) if self.masks_output else value

    def _walk(self, root: Any, everything: bool) -> Any:
        """A scrubbed copy of ROOT. A list of what is left, not recursion: a hostile answer can nest without limit."""
        left: list[tuple[Any, Any, bool]] = []

        def copy(item: Any, scrub: bool) -> Any:
            if isinstance(item, str):
                return self.text(item) if scrub else item
            if isinstance(item, (dict, list, tuple)):
                target: Any = {} if isinstance(item, dict) else []
                left.append((item, target, scrub))
                return target
            return item

        result = copy(root, everything)
        while left:
            source, target, scrub = left.pop()
            if not isinstance(source, dict):
                target.extend(copy(item, scrub) for item in source)
                continue
            for key, item in dict.items(source):
                if scrub:
                    target[self.text(key) if isinstance(key, str) else key] = copy(item, True)
                else:
                    target[key] = item if key in CONTENT_FIELDS else copy(item, key in ERROR_FIELDS)
        return result
