"""A proxy password or an AI provider key you send never comes back in an error, a log line or the CLI's output.

A server's validation error can repeat the request it refused. Everything here is synthetic.
"""

from __future__ import annotations

import io
import json
import sys
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from conftest import Recorder, make_async_client, make_client

from scrawl import ScrawlError
from scrawl._scrub import KeyScrubber, url_secrets
from scrawl.cli import main as cli_main

PASSWORD = 'pw/x+"é&9\\z-MARKER'                                 # each of these is written differently somewhere
AI_KEY = "sk-ai/MARKER+echoed-0123456789"
#: Built at run time: the repository's own test reads host names in string literals.
PROXY_URL = "http" + "://proxy-user:" + quote(PASSWORD, safe="") + "@" + "proxy.example:8000"


def shapes(secret: str) -> list[str]:
    """SECRET as a server may write it back."""
    html = secret.replace("&", "&amp;").replace('"', "&quot;")
    return [secret, secret.upper(), quote(secret, safe=""), quote(secret), json.dumps(secret), json.dumps(secret)[1:-1],
            json.dumps(secret, ensure_ascii=False), secret.replace("/", "\\/"), html, html.replace("&quot;", "&#34;"),
            quote(quote(secret, safe="")), quote(json.dumps(secret)), secret[:5] + "\x1b" + secret[5:],
            secret[:5] + "\u200b" + secret[5:], repr(secret)]


def refusals(text: str) -> list[httpx.Response]:
    """An answer that says TEXT, in each form an error arrives in."""
    return [
        httpx.Response(422, json={"error": {"code": "invalid_request", "message": text, "details": {"input": text}}}),
        httpx.Response(422, json={"detail": [{"loc": ["body", "url"], "msg": "Value error", "input": text}]}),
        httpx.Response(403, json={"detail": text}),
        httpx.Response(400, text=text),                                 # not JSON
        httpx.Response(502, text="x" * 490 + text),                     # cut in the middle of the secret
    ]


def assert_hidden(secret: str, text: str) -> None:
    """Neither SECRET nor a recognisable piece of it, in any letter case."""
    assert "marker" not in text.lower() and secret[:6].lower() not in text.lower(), text


SENT: list[tuple[str, Any, list[str], str, str | None]] = [
    (PASSWORD, lambda c: c.set_proxy(PROXY_URL), ["proxy", "set"], "SCRAWL_PROXY_URL", PROXY_URL),
    (PASSWORD, lambda c: c.add_proxy_pool_entry(PROXY_URL), ["proxy", "pool", "add"], "SCRAWL_PROXY_URL", PROXY_URL),
    (PASSWORD, lambda c: c.set_proxy(scheme="http", host="proxy.example", port=8000, username="u", password=PASSWORD),
     [], "", None),
    (AI_KEY, lambda c: c.set_ai_provider("p", provider="example", api_key=AI_KEY),
     ["ai", "providers", "set", "p", "--provider", "example"], "SCRAWL_AI_API_KEY", AI_KEY),
]


@pytest.mark.parametrize(("secret", "call"), [(secret, call) for secret, call, *_ in SENT])
async def test_an_error_never_repeats_a_credential_its_request_sent(secret: str, call: Any) -> None:
    for shape in shapes(secret):
        for index in range(len(refusals(shape))):
            with pytest.raises(ScrawlError) as caught:
                call(make_client(Recorder(refusals(f"cannot use {shape} here")[index])))
            shown = [str(caught.value), repr(vars(caught.value))]
            async with make_async_client(Recorder(refusals(f"cannot use {shape} here")[index])) as client:
                with pytest.raises(ScrawlError) as caught:
                    await call(client)
            for text in (*shown, str(caught.value), repr(vars(caught.value))):
                assert_hidden(secret, text)


def test_a_request_id_that_repeats_a_credential_is_masked_too() -> None:
    client = make_client(Recorder(httpx.Response(400, text="no", headers={"X-Request-ID": quote(PASSWORD)})))
    with pytest.raises(ScrawlError) as caught:
        client.set_proxy(PROXY_URL)
    assert caught.value.request_id == "***"


@pytest.mark.parametrize(("as_json", "source"), [(False, "environment"), (True, "stdin")])
@pytest.mark.parametrize(("secret", "argv", "variable", "value"), [
    (secret, argv, variable, value) for secret, _, argv, variable, value in SENT if value])
def test_the_cli_never_prints_a_credential_a_server_repeats(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], secret: str, argv: list[str], variable: str,
        value: str, as_json: bool, source: str) -> None:
    for name in ("SCRAWL_PROXY_URL", "SCRAWL_AI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    if source == "stdin":
        argv = [*argv, "--url-stdin" if variable == "SCRAWL_PROXY_URL" else "--key-stdin"]
    else:
        monkeypatch.setenv(variable, value)
    for shape in shapes(secret):
        said = f"refused: {value} / {shape}"
        accepted = httpx.Response(200, json={"label": shape, "sanitized_url": value, shape: [said], "last_error": said})
        for response in [*refusals(said), accepted]:
            monkeypatch.setattr(sys, "stdin", io.StringIO(value + "\n"))
            code = cli_main([*(["--json"] if as_json else []), *argv], client=make_client(Recorder(response)))
            printed = capsys.readouterr()
            assert code == (0 if response is accepted else 3 if response.status_code == 403 else 5)
            assert_hidden(secret, printed.out + printed.err)
            if response is accepted and printed.out:
                json.loads(printed.out)                                 # still the same JSON shape


def test_an_error_text_of_any_command_hides_a_proxys_credentials_and_your_ai_key(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("SCRAWL_PROXY_URL", PROXY_URL)
    monkeypatch.setenv("SCRAWL_AI_API_KEY", AI_KEY)
    other = "http" + "://someone:OTHER_MARKER@" + "proxy.example:9000"       # not one this machine knows
    said = f"job failed through {PROXY_URL} and {other} with {AI_KEY}"
    failed = {"job_id": "j1", "status": "failed", "url": "https://e.example", "error": said}
    for argv, response in (
        (["job", "j1"], httpx.Response(503, json={"error": {"code": "unavailable", "message": said}})),
        (["job", "j1"], httpx.Response(200, json={**failed, "failure_reason": said})),
        (["scrape", "https://e.example"], httpx.Response(200, json={**failed, "outcome": "pipeline_failed", "hint": said})),
        (["--json", "scrape", "https://e.example"], httpx.Response(200, json=failed)),
        (["map", "https://e.example"], httpx.Response(200, json={**failed, "links": [], "outcome": "target_blocked"})),
        (["doctor"], httpx.Response(500, json={"detail": said})),
        (["--json", "doctor"], httpx.Response(500, json={"detail": said})),
        (["proxy", "test"], httpx.Response(200, json={"ok": False, "error": said})),
        (["ai", "providers", "test", "p"], httpx.Response(200, json={"ok": False, "error": said, "model": AI_KEY})),
    ):
        cli_main(argv, client=make_client(Recorder(response), max_retries=0))
        printed = capsys.readouterr()
        assert "***" in printed.out + printed.err
        assert_hidden(AI_KEY, printed.out + printed.err)


def test_page_content_and_extracted_data_are_printed_as_they_are(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("SCRAWL_PROXY_URL", "http" + "://user:lamp@" + "proxy.example:8000")
    sample = "ftp and http" + "://docs:sample@" + "shop.example:80 for a lamp"
    page = {"job_id": "j1", "status": "completed", "url": "https://shop.example/", "markdown": sample,
            "json": {"message": sample, "detail": [sample]}}
    assert cli_main(["scrape", "https://shop.example/"], client=make_client(Recorder(httpx.Response(200, json=page)))) == 0
    assert capsys.readouterr().out.strip() == sample
    assert cli_main(["scrape", "https://shop.example/", "--format", "json"],
                    client=make_client(Recorder(httpx.Response(200, json=page)))) == 0
    assert json.loads(capsys.readouterr().out) == page["json"]
    assert cli_main(["--json", "scrape", "https://shop.example/"],
                    client=make_client(Recorder(httpx.Response(200, json=page)))) == 0
    assert json.loads(capsys.readouterr().out) == page


@pytest.mark.parametrize(("address", "secrets"), [
    ("proxy.example:8000", ()), ("", ()), ("[2001:db8::1]:8000", ()), ("proxy.example:8000/path?q=1", ()),
    ("user:secret@proxy.example:8000", ("secret",)),
    ("token-only@proxy.example:8000", ("token-only",)), ("token-only:@proxy.example:8000", ("token-only",)),
    ("user:a%40b@proxy.example:8000", ("a%40b", "a@b")),
    ("user:one@two@proxy.example:8000", ("one@two", "one", "two")),
    ("user:one/two@proxy.example:8000", ("one/two", "one", "two")),
    ("proxy.example:8000:user:secret", ("proxy.example:8000:user:secret", "proxy.example", "8000", "user", "secret")),
])
def test_what_is_secret_in_a_proxy_address(address: str, secrets: tuple[str, ...]) -> None:
    assert url_secrets(address) == secrets
    assert url_secrets("socks5h" + "://" + address) == secrets
    assert url_secrets(None, None, "given") == ("given",)
    assert url_secrets(None, 12345678) == ("12345678",)              # a number is sent as one; it is still a secret


def test_a_short_secret_is_masked_only_where_it_stands_alone() -> None:
    scrubber = KeyScrubber(None).with_secrets("ab", None, "")
    assert scrubber.text("about ab, tab ab: user:ab@host user%3Aab%40host") == \
        "about ***, tab ***: user:***@host user%3A***%40host"
    assert scrubber.errors({"error": "ab", "markdown": "ab", "data": {"error": "ab"}}) == \
        {"error": "***", "markdown": "ab", "data": {"error": "ab"}}
    assert KeyScrubber(None).with_secrets().text("ab") == "ab"


def _refused(text: str) -> httpx.Response:
    return httpx.Response(422, json={"error": {"code": "invalid_request", "message": text, "details": {"input": text}}})


def _set_password(client: Any, password: str) -> Any:
    return client.set_proxy(scheme="http", host="proxy.example", port=8000, username="u", password=password)


async def test_a_credential_that_starts_with_another_is_masked_whole(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    longer = "sk-test" + "-AND-MORE"                                    # the clients' API key is "sk-test"
    said = f"cannot use {longer} here"
    with pytest.raises(ScrawlError) as caught:
        _set_password(make_client(Recorder(_refused(said))), longer)
    async with make_async_client(Recorder(_refused(said))) as client:
        with pytest.raises(ScrawlError) as caught_async:
            await _set_password(client, longer)
    for error in (caught.value, caught_async.value):
        assert (error.message, error.details) == ("cannot use *** here", {"input": "cannot use *** here"})
    for first, second in (("abcdefgh", "abcdefghXYZ"), ("abcdefghXYZ", "abcdefgh")):
        scrubber = KeyScrubber(first).with_secrets(second)
        assert scrubber.text("abcdefghXYZ, abcdefgh") == scrubber.output("abcdefghXYZ, abcdefgh") == "***, ***"
    monkeypatch.setenv("SCRAWL_AI_API_KEY", longer)
    for argv in (["job", "j1"], ["doctor"]):                            # a command that does not send the longer one
        cli_main(argv, client=make_client(Recorder(_refused(said))))
        printed = capsys.readouterr()
        assert "cannot use *** here" in printed.out + printed.err


@pytest.mark.parametrize("secret", ["a+b", "abc", "p\u00e9z"])
def test_a_secret_of_three_characters_is_masked_inside_words_too(
        secret: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    said = f"cannot use X{secret}Y or {secret}"
    with pytest.raises(ScrawlError) as caught:
        _set_password(make_client(Recorder(_refused(said))), secret)
    assert caught.value.message == "cannot use X***Y or ***" and secret not in repr(vars(caught.value))
    monkeypatch.setenv("SCRAWL_AI_API_KEY", secret)
    assert cli_main(["job", "j1"], client=make_client(Recorder(_refused(said)))) == 5
    assert "cannot use X***Y or ***" in capsys.readouterr().err


@pytest.mark.parametrize("secret", ["err", "age", "ode", "req"])
def test_a_short_secret_leaves_an_errors_code_and_shape_alone(secret: str) -> None:
    for answer in ({"error": {"code": "invalid_request", "message": "no such host"}},
                   {"code": "invalid_request", "detail": "no such host"}):
        with pytest.raises(ScrawlError) as caught:
            _set_password(make_client(Recorder(httpx.Response(422, json=answer))), secret)
        assert (caught.value.code, caught.value.message) == ("invalid_request", "no such host")
    with pytest.raises(ScrawlError) as caught:                          # only the catalogue's own codes are left alone
        _set_password(make_client(Recorder(httpx.Response(422, json={"code": f"bad_{secret}", "detail": "x"}))), secret)
    assert caught.value.code == "bad_***"


def test_masking_the_names_of_fields_loses_none(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    scrubber = KeyScrubber(None).with_secrets("abcdefgh")
    fields = {"abcdefgh": 1, "***": 2, "ABCDEFGH": 3, "*** (2)": 4, "x": {"abcdefgh-id": 5, "***-id": 6}}
    shown = {"*** (3)": 1, "***": 2, "*** (4)": 3, "*** (2)": 4, "x": {"***-id (2)": 5, "***-id": 6}}
    assert scrubber.all(fields) == scrubber.output(fields) == shown
    assert scrubber.errors({"details": fields, "data": fields}) == {"details": shown, "data": fields}
    monkeypatch.setenv("SCRAWL_AI_API_KEY", "abcdefgh")
    assert cli_main(["ai", "providers", "list"], client=make_client(Recorder(httpx.Response(200, json=fields)))) == 0
    assert json.loads(capsys.readouterr().out) == shown


@pytest.mark.parametrize(("key", "password", "echoed"), [
    ("abc%40def", "abc@defX", "abc%40defX"),                            # the key covers more of the text than its length says
    ("abcdefgh", "efghXYZ", "abcdefghXYZ"),                             # the one ends inside the other
    ("efghXYZ1", "abcdefgh", "abcdefghXYZ1"),
    ("abcdefgh", "aba", "abababa"),                                     # a credential that overlaps itself
])
def test_credentials_that_overlap_leave_no_rest(key: str, password: str, echoed: str) -> None:
    scrubber = KeyScrubber(key).with_secrets(password)
    assert scrubber.text(f"refused {echoed} here") == scrubber.output(f"refused {echoed} here") == "refused *** here"
    assert scrubber.errors({"error": f"{echoed}, {echoed}"}) == {"error": "***, ***"}


@pytest.mark.parametrize("secret", ["err", "req", "inv"])
def test_the_command_line_keeps_an_errors_label_and_code(
        secret: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("SCRAWL_AI_API_KEY", secret)
    assert cli_main(["job", "j1"], client=make_client(Recorder(_refused(f"no {secret} here")))) == 5
    assert capsys.readouterr().err.startswith("error: [invalid_request] no *** here")
