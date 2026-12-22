"""What a server can put into an error: a redirect with an empty body, or the caller's own API key echoed back.

Both need a misbehaving server, a proxy or a wrong base URL; the client must still say what happened, without the key.
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from conftest import Recorder

import scrawl
from scrawl import AsyncScrawl, AuthenticationError, ConfigurationError, Scrawl, ScrawlError
from scrawl.cli import main

KEY = "sk-marker/echoed+back-0123456789"          # synthetic; "/" and "+" change when percent-encoded
PAGE = "https://e.example/BODY_SECRET"
TARGET = "https://elsewhere.example:8443/leak/path?token=QUERY_SECRET#FRAGMENT_SECRET"


def client_for(*responses: httpx.Response, key: str = KEY, base_url: str = "https://scrawl.test") -> tuple[Scrawl, Recorder]:
    recorder = Recorder(*responses)
    http = httpx.Client(transport=httpx.MockTransport(recorder))
    return Scrawl(key, base_url=base_url, http_client=http), recorder


def shown(error: BaseException) -> str:
    """Everything a log or a traceback can show of ERROR."""
    return "\n".join([str(error), repr(error), repr(vars(error)), "".join(traceback.format_exception(error))])


def assert_no_key(text: str) -> None:
    for form in (KEY, quote(KEY, safe="")):
        assert form not in text


# -- redirects -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("body", [b"", b"<html>moved</html>", b'{"status": "completed"}'])
def test_a_redirect_is_an_error_never_an_empty_result(status: int, body: bytes) -> None:
    for call in (lambda c: c.scrape(PAGE), lambda c: c.get_job("j1"), lambda c: c.health(),
                 lambda c: c.download_asset("j1", "a1")):
        client, recorder = client_for(httpx.Response(status, content=body, headers={"Location": TARGET}))
        with pytest.raises(ScrawlError) as caught:
            call(client)
        error = caught.value
        assert error.code == "redirect_refused" and error.status == status
        assert error.details == {"origin": "https://elsewhere.example:8443"}
        assert str(status) in error.message and "https://elsewhere.example:8443;" in error.message
        assert "base_url must be the API's final address" in error.message
        for secret in ("QUERY_SECRET", "FRAGMENT_SECRET", "/leak/path", "BODY_SECRET", KEY):
            assert secret not in shown(error)
        assert len(recorder.requests) == 1, "a redirect is never retried"


async def test_the_async_client_refuses_a_redirect_too() -> None:
    recorder = Recorder(httpx.Response(307, headers={"Location": TARGET}))
    async with AsyncScrawl(KEY, base_url="https://scrawl.test",
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(recorder))) as client:
        with pytest.raises(ScrawlError) as caught:
            await client.scrape("https://e.example/")
    assert caught.value.code == "redirect_refused" and len(recorder.requests) == 1


@pytest.mark.parametrize(("location", "origin"), [
    ("/v2/scrape", "https://scrawl.test"), ("//other.example/x", "https://other.example"),
    ("https://" + "user:PASS_SECRET@" + "other.example/x", "https://other.example"), ("http://[::1]:9/x", "http://[::1]:9"),
    ("https://other.example:99999/x", None), ("http" + "://[broken", None), ("ftp://other.example/x", None), (None, None), ("https://other.example:abc/x", None),
    ("https" + "://[::1", None), ("https://other.example/\x7f", None), ("https://other.example/" + "a" * 70_000, None),
    ("https" + "://xn--/x", None), ("localhost:8080/v1/scrape", None), ("other.example:8443/x", None), ("mailto:x@y", None),
])
def test_a_redirect_names_only_a_readable_origin(location: str | None, origin: str | None) -> None:
    client, recorder = client_for(httpx.Response(302, headers={"Location": location} if location else {}))
    with pytest.raises(ScrawlError) as caught:
        client.get_job("j1")
    assert caught.value.code == "redirect_refused" and len(recorder.requests) == 1, "never retried"
    assert caught.value.details == ({"origin": origin} if origin else None)
    assert (f"redirecting to {origin};" if origin else "an address this client cannot read") in caught.value.message
    assert "PASS_SECRET" not in shown(caught.value)


async def test_a_redirect_is_not_followed_even_by_your_own_following_client() -> None:
    page = httpx.Response(200, json={"status": "completed"})
    recorder = Recorder(httpx.Response(307, headers={"Location": TARGET}), page)
    client = Scrawl(KEY, base_url="https://scrawl.test",
                    http_client=httpx.Client(transport=httpx.MockTransport(recorder), follow_redirects=True))
    with pytest.raises(ScrawlError) as caught:
        client.scrape(PAGE)
    assert caught.value.code == "redirect_refused" and len(recorder.requests) == 1
    recorder = Recorder(httpx.Response(307, headers={"Location": TARGET}), page)
    async_client = AsyncScrawl(KEY, base_url="https://scrawl.test", http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), follow_redirects=True))
    with pytest.raises(ScrawlError) as caught:
        await async_client.scrape(PAGE)
    assert caught.value.code == "redirect_refused" and len(recorder.requests) == 1


def test_an_empty_answer_and_a_304_stay_as_they_were() -> None:
    for status in (200, 204, 304):
        client, _ = client_for(httpx.Response(status))
        assert client.get_job("j1") is None


# -- the key, echoed back ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"error": {"code": "unauthorized", "message": f"bad key {KEY}", "details": {KEY: [f"x{KEY}y", {"k": KEY}]}}},
    {"error": {"code": KEY, "message": "no", "request_id": KEY}},
    {"detail": f"bad key {quote(KEY, safe='')}", "code": "unauthorized"},
    {"detail": [{"loc": ["header"], "input": KEY}]},
    {"detail": f"bad key {KEY.upper()}"},
    {"detail": f"bad key {quote(KEY, safe='').lower()}"},
    {"detail": f"bad key {KEY[:9]}\n{KEY[9:]}"},
    {"detail": f"bad key {KEY[:9]}\u200b{KEY[9:]}"},
    {"detail": f"bad key {KEY.replace('+', '%2B')}"},
])
def test_an_error_never_repeats_the_key(body: Any) -> None:
    client, _ = client_for(httpx.Response(401, json=body))
    with pytest.raises(AuthenticationError) as caught:
        client.get_job("j1")
    assert_no_key(shown(caught.value))
    assert "***" in shown(caught.value)


def test_an_error_that_is_not_json_never_repeats_the_key_even_cut_short() -> None:
    for text in (f"<p>{KEY}</p>", "x" * 490 + KEY,             # the second is cut in the middle of the key
                 KEY.replace("/", "\\/")):
        client, _ = client_for(httpx.Response(401, text=text, headers={"X-Request-ID": f"rq-{KEY}"}))
        with pytest.raises(AuthenticationError) as caught:
            client.get_job("j1")
        assert_no_key(shown(caught.value))
        assert KEY[:10] not in shown(caught.value)
        assert caught.value.request_id == "rq-***"


def test_a_redirect_to_a_host_named_after_the_key_does_not_show_it() -> None:
    key = "sk_LiveMarker0123456789abcdef"
    client, _ = client_for(httpx.Response(302, headers={"Location": f"https://{key}.example/"}), key=key)
    with pytest.raises(ScrawlError) as caught:
        client.get_job("j1")
    assert key.lower() not in shown(caught.value).lower()


def test_a_successful_answer_that_becomes_an_error_never_shows_the_key() -> None:
    client, _ = client_for(httpx.Response(200, json={"status": "completed", "engine": KEY}))
    with pytest.raises(ScrawlError) as caught:
        client.scrape("https://e.example/", engine="browser")
    assert caught.value.code == "render_not_supported"
    assert_no_key(shown(caught.value))
    client, _ = client_for(httpx.Response(200, text=f"<p>{KEY}</p>"))
    with pytest.raises(ScrawlError, match="not JSON") as caught:
        client.get_job("j1")
    assert caught.value.__context__ is None, "the parser's error holds the whole body"


@pytest.mark.parametrize("field", ["error", "failure_reason", "index_error", "hint", "block_reason", "skip_reason",
                                   "partial_reason", "stop_reason", "error_code", "error_kind", "last_error", "reason"])
def test_every_error_text_of_a_result_is_masked(field: str) -> None:
    client, _ = client_for(httpx.Response(200, json={"status": "failed", "pages": [{field: f"refused {KEY}"}]}))
    assert client.get_job("j1").pages[0][field] == "refused ***"


def test_your_data_is_never_changed() -> None:
    answer = {"status": "completed", "json": {"details": f"d {KEY}"}, "data": [{"message": KEY}],
              "records": [{"record": {"error": KEY}}], "markdown": KEY, "metadata": {"reason": KEY}}
    client, _ = client_for(httpx.Response(200, json=answer))
    assert client.get_dataset("d1").to_dict() == answer
    short = {"status": "completed", "message": "the latest test"}
    client, _ = client_for(httpx.Response(200, json=short), key="test")
    assert client.get_job("j1").message == short["message"]


def test_a_deeply_nested_error_is_still_the_typed_error() -> None:
    deep = b'{"detail":' + b"[" * 900 + b'"' + KEY.encode() + b'"' + b"]" * 900 + b"}"
    client, _ = client_for(httpx.Response(401, content=deep))
    with pytest.raises(AuthenticationError) as caught:
        client.get_job("j1")
    inner = caught.value.details
    while isinstance(inner, list):
        inner = inner[0]
    assert inner == "***"


def test_a_deep_value_is_neither_lost_nor_shown(capsys: pytest.CaptureFixture[str]) -> None:
    value: Any = {"price": 42, "error": KEY}
    for _ in range(100):
        value = {"level": value}
    client, _ = client_for(httpx.Response(200, json=value), httpx.Response(200, json=value))
    inner = client.get_dataset("d1")
    while "level" in inner:
        inner = inner.level
    assert inner == {"price": 42, "error": "***"}
    assert main(["datasets", "get", "d1"], client=client) == 0
    assert '"price": 42' in capsys.readouterr().out


@pytest.mark.parametrize("key", ["sk-caf\u00e9-0123456789", "sk_abcdefgh\udcff123"])
def test_a_key_no_header_can_carry_is_a_configuration_error(key: str, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    client, _ = client_for(httpx.Response(200, json={"status": "ok"}, headers={"X-Request-ID": "r1"}), key=key)
    assert client.health().status == "ok"
    monkeypatch.setenv("SCRAWL_API_KEY", key)
    assert main(["job", "j1"], client=client) == 3
    assert "not shown" in capsys.readouterr().err


def test_a_failed_result_never_repeats_the_key_and_data_is_untouched() -> None:
    answer = {"status": "failed", "error": {"message": f"refused {KEY}"}, "markdown": f"a page that shows {KEY}",
              "items": [{"error": KEY, "url": "https://e.example/"}]}
    client, _ = client_for(httpx.Response(200, json=answer))
    job = client.get_job("j1")
    assert job.error.message == "refused ***" and job.get("items")[0].error == "***"
    assert job.markdown == answer["markdown"], "content is what the API sent"


def test_the_cli_never_prints_the_key(capsys: pytest.CaptureFixture[str]) -> None:
    refused = httpx.Response(401, json={"error": {"code": "unauthorized", "message": f"bad key {KEY}"}})
    for argv, response, code in (
        (["job", "j1"], refused, 3),
        (["--json", "doctor"], refused, 5),
        (["doctor"], refused, 5),
        (["job", "j1"], httpx.Response(200, json={"job_id": "j1", "status": "completed", "note": {KEY: KEY}}), 0),
    ):
        client, _ = client_for(response)
        assert main(argv, client=client) == code
        out = capsys.readouterr()
        assert_no_key(out.out + out.err)
        assert "***" in out.out + out.err


def test_the_cli_masks_a_key_that_control_characters_split(capsys: pytest.CaptureFixture[str]) -> None:
    split = KEY[:9] + "\x1b" + KEY[9:]
    client, _ = client_for(httpx.Response(401, json={"detail": f"bad key {split}"}))
    assert main(["job", "j1"], client=client) == 3
    assert_no_key(capsys.readouterr().err)


def test_a_downloaded_files_name_never_holds_a_piece_of_the_key(tmp_path: Any) -> None:
    from scrawl import cli
    from scrawl._scrub import KeyScrubber

    token = cli._scrubber.set(KeyScrubber(KEY))
    try:
        for name in (f"{KEY}.txt", "n" * 100 + KEY + ".txt"):
            for path in (cli._artifact_path(tmp_path, name, markdown=False),
                         cli._asset_path(tmp_path, {"filename": name, "asset_id": KEY, "class": "images"})):
                assert KEY[:9] not in str(path) and "echoed" not in str(path)
    finally:
        cli._scrubber.reset(token)


def test_the_cli_leaves_ordinary_output_alone_with_a_short_dummy_key(capsys: pytest.CaptureFixture[str]) -> None:
    client, _ = client_for(httpx.Response(200, json={"job_id": "j1", "url": "https://test.example/"}), key="test")
    assert main(["job", "j1"], client=client) == 0
    assert json.loads(capsys.readouterr().out)["url"] == "https://test.example/"


# -- a SOCKS proxy in the environment -----------------------------------------------------------------------------------

@pytest.fixture
def socks_without_support(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://user:PROXY_SECRET@127.0.0.1:9")
    monkeypatch.setitem(sys.modules, "socksio", None)          # as when it is not installed


@pytest.mark.usefixtures("socks_without_support")
def test_a_socks_proxy_without_support_is_our_own_clear_error(capsys: pytest.CaptureFixture[str]) -> None:
    for kind in (Scrawl, AsyncScrawl):
        with pytest.raises(ConfigurationError) as caught:
            kind(KEY, base_url="https://scrawl.test")
        assert "SOCKS" in str(caught.value) and 'pip install "httpx[socks]"' in str(caught.value)
        assert "PROXY_SECRET" not in shown(caught.value)
    assert main(["job", "j1"]) == 3
    assert "SOCKS" in capsys.readouterr().err


@pytest.mark.usefixtures("socks_without_support")
def test_a_proxy_the_client_cannot_use_is_our_own_clear_error(monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ALL_PROXY", "socks4://user:PROXY_SECRET@127.0.0.1:9")
    with pytest.raises(ConfigurationError, match="a proxy this client cannot use") as caught:
        Scrawl(KEY, base_url="https://scrawl.test")
    assert "PROXY_SECRET" not in shown(caught.value)
    monkeypatch.setenv("ALL_PROXY", "http://" + "user:PROXY_SECRET/tail@127.0.0.1:9")
    with pytest.raises(ConfigurationError, match="a proxy this client cannot use") as caught:
        Scrawl(KEY, base_url="https://scrawl.test")
    assert "PROXY_SECRET" not in shown(caught.value)
    assert main(["doctor"]) == 3
    assert "proxy_env" in capsys.readouterr().out


@pytest.mark.usefixtures("socks_without_support")
def test_your_own_http_client_needs_no_socks_support() -> None:
    client = Scrawl(KEY, base_url="https://scrawl.test", http_client=httpx.Client(trust_env=False))
    assert client.base_url == "https://scrawl.test" and scrawl.__version__
    client.close()


def test_another_import_error_is_not_called_a_socks_problem() -> None:
    from scrawl._client import _new_http_client

    def broken(**_: Any) -> None:
        raise ImportError("No module named 'h2'")

    with pytest.raises(ImportError, match="h2"):
        _new_http_client(broken, 1.0)
