"""Keep the configured API key, and a proxy password or AI provider key you send, out of what an answer can show you.

A server, or whatever answers in its place, can repeat what it was sent. ``KeyScrubber`` replaces it with ``***`` in an
error, in the error texts of a successful answer, and (for the CLI) in all output.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import unquote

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
#: A secret you send is masked wherever it appears, inside a longer word too. One of one or two characters is masked only
#: where no letter or digit touches it: "a" is a password too, but masking it in every word would leave no message to
#: read, and a letter inside an ordinary word gives nothing away.
MIN_SECRET_INSIDE_WORDS = 3
_INVISIBLE = "[\\x00-\\x1f\\x7f-\\x9f\\u00ad\\u200b-\\u200f\\u2060\\ufeff]"
#: What may sit between two characters of a key without hiding it from a reader: control and zero-width characters.
_BETWEEN = _INVISIBLE + "*"
_BACKSLASH = r"(?:\\|%(?:25)*5c)"
_HTML_NAMES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;"}
_HOST_AND_PORT = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[^:/?#\s]*)(?::\d*)?(?:[/?#].*)?", re.S)


def _character(char: str) -> str:
    """CHAR as itself, percent-encoded or backslash-escaped (JSON)."""
    return char if char.isalnum() else rf"(?:\\?{re.escape(char)}|%{ord(char):02x})"


def _secret_character(char: str) -> str:
    """CHAR, in either letter case, as itself or as a URL (encoded once or more), a JSON string or an HTML page writes it."""
    if char.isascii() and char.isalnum():
        return char
    forms = []
    for form in sorted({char, *(other for other in (char.lower(), char.upper()) if len(other) == 1)}):
        utf16 = form.encode("utf-16-be", "surrogatepass").hex()
        forms += [re.escape(form), "".join(f"%(?:25)*{byte:02x}" for byte in form.encode("utf-8", "surrogatepass")),
                  "".join(f"{_BACKSLASH}u{utf16[at:at + 4]}" for at in range(0, len(utf16), 4)),
                  rf"&\#0*{ord(form)};", rf"&\#x0*{ord(form):x};"]
    if char in _HTML_NAMES:
        forms.append(_HTML_NAMES[char])
    if char == " ":
        forms.append(r"\+")
    return ("" if char == "\\" else f"{_BACKSLASH}?") + f"(?:{'|'.join(forms)})"


def _secret_pattern(secret: str) -> str:
    pattern = _BETWEEN.join(map(_secret_character, secret))
    if len(secret) >= MIN_SECRET_INSIDE_WORDS:
        return pattern
    return rf"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{{2}})){pattern}(?![A-Za-z0-9])"


def url_secrets(url: str | None, *more: str | None) -> tuple[str, ...]:
    """What no message may repeat of a URL with credentials: its password, or its user name when it has no password.

    MORE holds credentials given on their own. A URL without credentials has none. Text that is no such URL (a provider's
    ``host:port:user:pass`` line) is secret as a whole and in each of its parts: any of them may be the password.
    """
    rest = re.sub(r"^[a-z][a-z0-9+.-]*:/{1,2}", "", str(url or "").strip(), flags=re.IGNORECASE)
    found = [str(secret) for secret in more if secret]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    for address in (authority, rest):                      # a password may hold an unescaped "@", "/", "?" or "#"
        userinfo, at, _ = address.rpartition("@")
        if not at:
            continue
        user, _, password = userinfo.partition(":")
        secret = password or user
        found += [secret, *(part for part in re.split(r"[/?#@]", secret) if part)]
    if "@" not in rest and not _HOST_AND_PORT.fullmatch(rest):
        found += [rest, *re.split(r"[:\s]+", rest)]
    return tuple(dict.fromkeys(form for secret in found for form in (secret, unquote(secret)) if form))


def _masked_names(names: Iterable[Any], mask: Callable[[str], str]) -> dict[Any, Any]:
    """Each of NAMES with its masked form, no two alike: where "***" is taken, the next is "*** (2)", so no field is lost."""
    masked = {name: mask(name) if isinstance(name, str) else name for name in names}
    taken = {name for name, shown in masked.items() if shown == name}
    count: dict[str, int] = {}
    for name, shown in masked.items():
        if shown == name:
            continue
        unique = shown
        while unique in taken:
            count[shown] = count.get(shown, 1) + 1
            unique = f"{shown} ({count[shown]})"
        taken.add(unique)
        masked[name] = unique
    return masked


def mask_strings(root: Any, mask: Callable[[str], str], *, everything: bool) -> Any:
    """A copy of ROOT with MASK applied to its strings: EVERYTHING (a mapping's keys included), or only its error texts.

    A list of what is left, not recursion: a hostile answer can nest without limit.
    """
    left: list[tuple[Any, Any, bool]] = []

    def copied(item: Any, scrub: bool) -> Any:
        if isinstance(item, str):
            return mask(item) if scrub else item
        if isinstance(item, (dict, list, tuple)):
            target: Any = {} if isinstance(item, dict) else []
            left.append((item, target, scrub))
            return target
        return item

    result = copied(root, everything)
    while left:
        source, target, scrub = left.pop()
        if not isinstance(source, dict):
            target.extend(copied(item, scrub) for item in source)
            continue
        names = _masked_names(dict.keys(source), mask) if scrub else {}
        for key, item in dict.items(source):
            if scrub:
                target[names[key]] = copied(item, True)
            else:
                target[key] = item if key in CONTENT_FIELDS else copied(item, key in ERROR_FIELDS)
    return result


def _stretches(pattern: re.Pattern[str], text: str) -> Iterator[tuple[int, int]]:
    """Where PATTERN matches TEXT, in order. The next search starts one character on, not behind the match: "aba" covers "ababa"."""
    match = pattern.search(text)
    if match is None:
        return
    start, end = match.span()
    while match := pattern.search(text, match.start() + 1):
        if match.start() >= end:
            yield start, end
            start = match.start()
        end = max(end, match.end())
    yield start, end


def _masked(patterns: tuple[re.Pattern[str], ...], text: str) -> str:
    """TEXT with every stretch that PATTERNS match masked. Each looks at the whole text, and matches that overlap become one
    stretch: a credential that starts with another, or is written in another form, leaves no rest of itself behind."""
    spans = sorted(span for pattern in patterns for span in _stretches(pattern, text))
    if not spans:
        return text
    parts, done = [], 0
    start, end = spans[0]
    for next_start, next_end in spans[1:]:
        if next_start < end:
            end = max(end, next_end)
            continue
        parts += [text[done:start], MASK]
        done = end
        start, end = next_start, next_end
    return "".join([*parts, text[done:start], MASK, text[end:]])


class KeyScrubber:
    """Replaces one API key, in any letter case, also percent-encoded, JSON-escaped or split by invisible characters.

    ``with_secrets`` adds what one request sends (a proxy password, an AI provider key): masked at any length
    (``MIN_SECRET_INSIDE_WORDS`` says where). Where credentials overlap in a text, all they cover is masked as one.
    """

    def __init__(self, api_key: str | None) -> None:
        self._key: re.Pattern[str] | None = None
        self._secrets: tuple[str, ...] = ()
        self._key_in_output = False
        if api_key and KEY_CHARS.fullmatch(api_key):
            self._key = re.compile(_BETWEEN.join(map(_character, api_key)), re.IGNORECASE)
            self._key_in_output = len(api_key) >= MIN_LENGTH
        self._compile()

    def _compile(self) -> None:
        forms = {form for secret in self._secrets for form in (secret, secret.replace("\\", "\\\\"))}
        secrets = tuple(re.compile(_secret_pattern(form), re.IGNORECASE) for form in sorted(forms))
        key = (self._key,) if self._key else ()
        self._patterns = key + secrets
        self._output_patterns = (key if self._key_in_output else ()) + secrets

    def with_secrets(self, *secrets: str | None) -> KeyScrubber:
        """A scrubber that masks SECRETS too."""
        visible = (re.sub(_INVISIBLE, "", str(secret)).strip() for secret in secrets if secret)
        added = tuple(secret for secret in visible if secret)
        if not added:
            return self
        scrubber = copy.copy(self)
        scrubber._secrets = tuple(dict.fromkeys(self._secrets + added))
        scrubber._compile()
        return scrubber

    @staticmethod
    def _mask(patterns: tuple[re.Pattern[str], ...], value: Any, everything: bool) -> Any:
        return mask_strings(value, lambda text: _masked(patterns, text), everything=everything) if patterns else value

    def text(self, value: str) -> str:
        return _masked(self._patterns, value)

    def all(self, value: Any) -> Any:
        """VALUE with every string in it scrubbed, a mapping's keys included."""
        return self._mask(self._patterns, value, True)

    def output(self, value: Any) -> Any:
        """``all`` for what the CLI prints or names a file after; a dummy key is left alone."""
        return self._mask(self._output_patterns, value, True)

    def errors(self, value: Any) -> Any:
        """A successful answer with only its error texts scrubbed (``ERROR_FIELDS``, never inside ``CONTENT_FIELDS``)."""
        return self._mask(self._output_patterns, value, False)
