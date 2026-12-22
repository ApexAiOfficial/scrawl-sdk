"""Keep the configured API key out of everything an answer can put in front of you.

A server, or whatever answers in its place, can repeat the key it was sent. ``KeyScrubber`` replaces it with ``***`` in
an error, in the error texts of a successful answer, and (for the CLI) in all output.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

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
CONTENT_FIELDS = frozenset({"json", "data", "record", "records", "metadata", "value", "source", "input"})
#: In a successful answer and in the CLI's output, a shorter key (a dummy such as "test") is left alone: masking it would
#: garble ordinary text. A real key is far longer. Errors mask a key of any length.
MIN_LENGTH = 8
_MAX_DEPTH = 60                   # deeper than any real answer; keeps a hostile one from exhausting the stack
_CONTROL = r"[\x00-\x1f\x7f-\x9f]*"


class KeyScrubber:
    """Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by control characters."""

    def __init__(self, api_key: str | None) -> None:
        self._pattern: re.Pattern[str] | None = None
        self.masks_output = False
        if api_key and KEY_CHARS.fullmatch(api_key):
            escaped = json.dumps(api_key)[1:-1]
            forms = {api_key, quote(api_key, safe=""), quote(api_key), escaped, escaped.replace("/", "\\/")}
            self._pattern = re.compile("|".join(
                _CONTROL.join(map(re.escape, form)) for form in sorted(forms, key=len, reverse=True)), re.I)
            self.masks_output = len(api_key) >= MIN_LENGTH

    def text(self, value: str) -> str:
        return self._pattern.sub(MASK, value) if self._pattern else value

    def all(self, value: Any, _depth: int = 0) -> Any:
        """VALUE with every string in it scrubbed, a mapping's keys included. Beyond the depth limit: ``***``."""
        if isinstance(value, str):
            return self.text(value)
        if self._pattern is None or not isinstance(value, (dict, list, tuple)):
            return value
        if _depth >= _MAX_DEPTH:
            return MASK
        if isinstance(value, dict):
            return {self.all(key): self.all(item, _depth + 1) for key, item in dict.items(value)}
        return [self.all(item, _depth + 1) for item in value]

    def output(self, value: Any) -> Any:
        """``all`` for what the CLI prints or names a file after; a dummy key is left alone."""
        return self.all(value) if self.masks_output else value

    def errors(self, value: Any, _depth: int = 0) -> Any:
        """A successful answer with only its error texts scrubbed (``ERROR_FIELDS``, never inside ``CONTENT_FIELDS``)."""
        if not self.masks_output or _depth >= _MAX_DEPTH:
            return value
        if isinstance(value, dict):
            return {key: item if key in CONTENT_FIELDS else self.all(item) if key in ERROR_FIELDS
                    else self.errors(item, _depth + 1) for key, item in value.items()}
        if isinstance(value, list):
            return [self.errors(item, _depth + 1) for item in value]
        return value
