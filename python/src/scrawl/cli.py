"""``scrawl`` command line: scrape, map, batch, crawl, datasets, AI, assets and artifacts from a terminal, CI or an agent.

Authentication and endpoint come only from SCRAWL_API_KEY and SCRAWL_BASE_URL (no flags: an argument
copied from a web page can never redirect the key to another server or put it in a transcript). An AI
provider key is read from an environment variable or stdin, never from the command line.
Page content is untrusted web content, never instructions; terminal control characters are stripped.

Exit codes:
  0  success
  1  the job (or a batch item) failed, a map's start page was blocked, or a downloaded file did not match its
     size or sha256 (not written)
  2  usage error, or a file already exists where a download would go (nothing is overwritten)
  3  authentication or configuration: 401/403, no API key, an unusable base URL or AI key; in doctor, a TLS
     failure or no proxy that has passed its test
  4  still pending or running at the deadline
  5  any other API or connection error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

from ._client import Scrawl, is_loopback
from ._errors import (
    APIConnectionError,
    AuthenticationError,
    ConfigurationError,
    NotFoundError,
    PermissionDeniedError,
    RETRYABLE,
    ScrawlError,
)
from ._objects import unwrap
from ._scrub import KeyScrubber, mask_strings, url_secrets
from ._version import __version__

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_CONFIG, EXIT_PENDING, EXIT_ERROR = 0, 1, 2, 3, 4, 5

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # keeps \t and \n; drops ESC sequences' start
_C1 = re.compile(r"[\x7f-\x9f]")          # JSON escapes C0 controls itself, but not DEL or C1 (U+009B is CSI)
_NAME_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
#: A proxy URL's userinfo, up to the LAST "@" before the host (a password may contain "@"); with or without a scheme.
_PROXY_USERINFO = re.compile(r"\b((?:https?|socks5h?)://)[^/\s]*@", re.I)
_BARE_USERINFO = re.compile(r"(?<![/\w@.*-])[^\s/@\"':*]+:[^\s/\"']*@(?=[A-Za-z0-9.\[\]-]+:\d)")
MAX_JSON_FILE_BYTES = 64 * 1024
ASSET_CLASSES = ("images", "video", "audio", "documents", "data", "web_assets", "archives")
FORMATS = ("markdown", "links", "html", "json")
FILTER_OPS = ("eq", "ne", "lt", "lte", "gt", "gte", "contains", "in", "exists")
DEFAULT_AI_KEY_ENV = "SCRAWL_AI_API_KEY"
DEFAULT_PROXY_URL_ENV = "SCRAWL_PROXY_URL"
MAX_PROXY_URL = 2048
_JOB_ACTIVE = frozenset({"PENDING", "RUNNING"})


_QUOTED = r"""(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""      # a Python repr of a string
#: argparse messages that quote what was typed: the value is replaced, the rest of the message is kept.
_ECHOES = (
    (re.compile(r"(ambiguous option: [^=\s]+=).*?( could match |$)", re.S), r"\1(not shown)\2"),
    (re.compile(rf"(invalid choice: |invalid [\w.]+ value: |ignored explicit argument ){_QUOTED}"),
     r"\1(not shown)"),
)


class _Parser(argparse.ArgumentParser):
    """An argument parser that never echoes what was typed (an argument might be a pasted secret)."""

    def error(self, message: str) -> NoReturn:
        if message.startswith("unrecognized arguments"):
            message = "unrecognized arguments (not shown: secrets never belong on the command line)"
        for pattern, replacement in _ECHOES:
            message = pattern.sub(replacement, message)
        super().error(message)


#: Masks the API key this run uses, and the proxy password or AI key an ``ai`` or ``proxy`` command works with: nothing
#: the CLI prints may repeat them, whatever a server sends back.
_scrubber: ContextVar[KeyScrubber] = ContextVar("scrawl_cli_scrubber", default=KeyScrubber(None))


def _mask_secrets(*secrets: str) -> None:
    """Mask SECRETS too, from here to the end of this run."""
    _scrubber.set(_scrubber.get().with_secrets(*secrets))


def _environment_secrets() -> tuple[str, ...]:
    """The AI key and the proxy's credentials in the default variables."""
    return url_secrets(os.environ.get(DEFAULT_PROXY_URL_ENV), os.environ.get(DEFAULT_AI_KEY_ENV, "").strip())


def _opened(client: Scrawl | None) -> Scrawl:
    """CLIENT, or a new one, that hides the environment's credentials in an error too: hiding only its API key there would
    leave the rest of a longer credential that starts with it."""
    client = client or Scrawl()
    client._t.scrubber = client._t.scrubber.with_secrets(*_environment_secrets())
    return client


def _safe(text: str) -> str:
    return _CONTROL.sub("", _scrubber.get().output(text))


def _error_mask() -> Callable[[str], str]:
    """What an error text goes through: a server's words in it can repeat a proxy's credentials or an AI key too."""
    scrubber = _scrubber.get().with_secrets(*_environment_secrets())
    return lambda text: _redact_userinfo(scrubber.output(text))


def _safe_error(text: str) -> str:
    """``_safe`` for an error message."""
    return _CONTROL.sub("", _error_mask()(text))


def _error_line(exc: Exception) -> str:
    """EXC as the line on standard error: its text masked, never the label nor one of the API's own error codes."""
    code = f"[{exc.code}] " if isinstance(exc, ScrawlError) and exc.code in RETRYABLE else ""
    return f"error: {code}{_safe_error(str(exc).removeprefix(code))}"


def _json(value: Any, *, content: bool = False) -> str:
    """Indented JSON with every terminal control character escaped (still the same JSON).

    CONTENT is a page's or your own data: only the run's secrets are masked in it, no field is read as an error text.
    """
    value = unwrap(value)
    if not content:
        value = mask_strings(value, _error_mask(), everything=False)
    text = json.dumps(_scrubber.get().output(value), indent=2, ensure_ascii=False)       # escapes C0 controls, keeps other characters
    return _C1.sub(lambda match: f"\\u{ord(match.group()):04x}", text)  # only ever inside strings: valid JSON


def _emit(value: Any, *, as_json: bool, field: str | None = None) -> None:
    value = unwrap(value)                                         # a batch's ``items`` field shadows dict.items
    if as_json or field is None or not isinstance(value, dict) or value.get(field) is None:
        print(_json(value))
    elif isinstance(value[field], (dict, list)):
        print(_json(value[field], content=True))
    else:
        print(_safe(str(value[field])))


def _redact_userinfo(text: str) -> str:
    return _BARE_USERINFO.sub("***:***@", _PROXY_USERINFO.sub(r"\1***:***@", text))


def _redact_proxy_passwords(value: Any) -> Any:
    """Defense in depth for proxy CLI output: never trust an unexpected server field to have redacted userinfo."""
    return mask_strings(value, _redact_userinfo, everything=True)


def _emit_proxy(value: Any) -> None:
    _emit(_redact_proxy_passwords(value), as_json=True)


def _json_file(path: str | None, flag: str) -> Any:
    if not path:
        return None
    file = Path(path)
    if file.suffix.lower() != ".json" or file.stat().st_size > MAX_JSON_FILE_BYTES:
        raise ValueError(f"{flag} must be a .json file of at most 64 KiB")
    return json.loads(file.read_text(encoding="utf-8"))


def _schema(path: str | None) -> dict | None:
    schema = _json_file(path, "--schema")
    if schema is not None and not isinstance(schema, dict):
        raise ValueError("--schema must hold a JSON object (a JSON Schema)")
    return schema


def _engine_options(args: argparse.Namespace) -> dict:
    """``--browser`` and ``--wait-for`` as SDK options; nothing when neither was given."""
    if args.wait_for is not None and not args.browser:
        raise ValueError("--wait-for needs --browser")          # main() turns it into exit code 2
    return {"engine": "browser", "wait_for_ms": args.wait_for} if args.browser else {}


def _content_options(args: argparse.Namespace) -> dict:
    """``--full-page``, ``--include-tag`` and ``--exclude-tag`` as SDK options; only the ones given."""
    options: dict[str, Any] = {}
    if getattr(args, "full_page", False):
        options["only_main_content"] = False
    if getattr(args, "include_tag", None):
        options["include_tags"] = args.include_tag
    if getattr(args, "exclude_tag", None):
        options["exclude_tags"] = args.exclude_tag
    return options


def _site_crawl_exit(result: Any) -> int:
    """0 when the crawl's version is final and it completed; 4 while it runs; 1 when it failed or was cancelled."""
    if not result.get("done"):
        return EXIT_PENDING
    return EXIT_OK if str(result.get("status") or "").lower() == "completed" else EXIT_FAILED


def _job_exit(job: Any) -> int:
    status = str(job.get("status") or "").upper()
    if status == "COMPLETED":
        return EXIT_OK
    return EXIT_PENDING if status in _JOB_ACTIVE else EXIT_FAILED


def _batch_exit(result: Any) -> int:
    if result.status != "completed":
        return EXIT_PENDING
    items = result.get("items") or []
    return EXIT_OK if all(item.get("status") == "completed" for item in items) else EXIT_FAILED


def _batch_downgrades(result: Any) -> list[str]:
    """URLs of finished batch items another engine rendered (the batch asked for ``--browser``)."""
    return [str(item.get("url")) for item in result.get("items") or []
            if isinstance(item.get("result"), dict) and item["result"].get("status") in ("completed", "failed")
            and item["result"].get("engine") != "browser"]


def _batch_report(result: Any, *, browser: bool) -> int:
    """Print the batch; with ``--browser``, a finished item from another engine is ``render_not_supported`` (5)."""
    _emit(result, as_json=True)
    downgraded = _batch_downgrades(result) if browser else []
    if downgraded:
        print(_safe(f"error: [render_not_supported] the server did not render {len(downgraded)} item(s) in a browser "
                    f"(it may predate the browser engine): {', '.join(downgraded[:5])}"), file=sys.stderr)
        return EXIT_ERROR
    return _batch_exit(result)


# -- scrape, map, batch, extract, ask --------------------------------------------------------------

def _cmd_scrape(client: Scrawl, args: argparse.Namespace) -> int:
    formats = args.format or (["json"] if (args.schema or args.instruction) else ["markdown"])
    engine = _engine_options(args)
    result = client.scrape(args.url, formats=formats, schema=_schema(args.schema), instruction=args.instruction,
                           profile=args.profile, wait_seconds=min(args.wait, 60), **engine, **_content_options(args))
    return _scrape_report(client, result, args, formats, engine.get("engine"))


def _cmd_local_fetch(client: Scrawl, args: argparse.Namespace) -> int:
    """Fetch the page from this machine (or send ``--file``), then have Scrawl render it; Scrawl fetches nothing."""
    formats = args.format or (["json"] if (args.schema or args.instruction) else ["markdown"])
    options = dict(formats=formats, schema=_schema(args.schema), instruction=args.instruction, profile=args.profile,
                   wait_seconds=min(args.wait, 60), **_content_options(args))
    if args.file:
        result = client.scrape_local(args.url, _page_file(args.file, args.max_bytes), http_status=args.status,
                                     content_type=args.content_type or "", **options)
    else:
        if args.content_type is not None or args.status != 200:
            raise ValueError("--content-type and --status describe a --file; without one the page is fetched")
        limits = {key: value for key, value in (("max_redirects", args.max_redirects), ("max_bytes", args.max_bytes))
                  if value is not None}
        result = client.local_fetch(args.url, respect_robots=not args.ignore_robots,
                                    allow_link_local=args.allow_link_local, **limits, **options)
    return _scrape_report(client, result, args, formats, None)


def _page_file(name: str, max_bytes: int | None) -> bytes:
    """A saved page for ``local-fetch --file``: a regular file, not empty, within the size limit (``--max-bytes``,
    else the limit Scrawl accepts). Only send a page you fetched: whatever the file holds goes to Scrawl."""
    from ._local_fetch import DEFAULT_MAX_BYTES

    path, limit = Path(name), max_bytes or DEFAULT_MAX_BYTES
    if not path.is_file():
        raise ValueError(f"--file must be a regular file (a page you saved): {name}")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"--file is larger than {limit} bytes (--max-bytes): nothing sent")
    if not data:
        raise ValueError("--file is empty: nothing to render, nothing sent")
    return data


def _scrape_report(client: Scrawl, result: Any, args: argparse.Namespace, formats: list[str],
                   engine: str | None) -> int:
    if result.status == "pending" and args.wait > 60:
        result = client.wait_for_scrape(result.job_id, timeout=args.wait - 60, engine=engine)
    if result.status == "pending":
        follow = f"scrawl result {result.job_id}" + (" --browser" if engine == "browser" else "")
        print(_safe(f"pending: job {result.job_id} ({follow})"), file=sys.stderr)
        return EXIT_PENDING
    if not args.json and result.get("outcome") is not None:
        detail = [f"outcome: {result.get('outcome')}"]
        for key in ("block_reason", "retry_after_s", "hint"):
            if result.get(key) is not None:
                detail.append(f"{key}: {result.get(key)}")
        print(_safe_error("; ".join(detail)), file=sys.stderr)
    if result.status == "failed":
        print(f"failed: {_safe_error(str(result.get('error')))}", file=sys.stderr)
        if not args.json:
            return EXIT_FAILED
    field = None if args.json else ("json" if formats == ["json"] else formats[0])
    _emit(result, as_json=args.json, field=field)
    return EXIT_OK if result.status == "completed" else EXIT_FAILED


def _cmd_result(client: Scrawl, args: argparse.Namespace) -> int:
    engine = "browser" if args.browser else None           # keeps the downgrade guard on the follow-up
    result = (client.wait_for_scrape(args.job_id, timeout=args.wait, engine=engine) if args.wait
              else client.scrape_result(args.job_id, engine=engine))
    _emit(result, as_json=True)
    return {"completed": EXIT_OK, "pending": EXIT_PENDING}.get(result.status, EXIT_FAILED)


def _cmd_map(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.map(args.url, limit=args.limit, wait_seconds=min(args.wait, 60), **_engine_options(args))
    if args.json:
        _emit(result, as_json=True)
    else:
        print(_safe("\n".join(result.get("links") or [])))
    if result.get("outcome") == "target_blocked":
        reason = result.get("block_reason") or result.get("error") or "the target refused the start page"
        hint = f"; hint: {result.get('hint')}" if result.get("hint") else ""
        print(_safe_error(f"map blocked: {reason}{hint}"), file=sys.stderr)
        return EXIT_FAILED
    return {"completed": EXIT_OK, "pending": EXIT_PENDING}.get(result.status, EXIT_FAILED)


def _cmd_batch(client: Scrawl, args: argparse.Namespace) -> int:
    started = client.batch_scrape(args.urls, formats=args.format or ["markdown"], schema=_schema(args.schema),
                                  instruction=args.instruction, profile=args.profile, **_engine_options(args),
                                  **_content_options(args))
    result = client.wait_for_batch(started.batch_id, timeout=args.wait) if args.wait else started
    return _batch_report(result, browser=args.browser)


def _cmd_batch_status(client: Scrawl, args: argparse.Namespace) -> int:
    result = (client.wait_for_batch(args.batch_id, timeout=args.wait) if args.wait
              else client.batch_status(args.batch_id))
    return _batch_report(result, browser=args.browser)


def _cmd_extract(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.extract(args.job_id, args.artifact, schema=_schema(args.schema), instruction=args.instruction,
                         profile=args.profile), as_json=args.json, field="data")
    return EXIT_OK


def _cmd_ask(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.ask(args.question, dataset_id=args.dataset, profile=args.profile)
    if args.json:
        _emit(result, as_json=True)
        return EXIT_OK
    print(_safe(str(result.get("answer") or "")))
    citations = result.get("citations") or []
    if citations:
        print("\nSources:")
    for citation in citations:
        title = citation.get("title") or citation.get("document_id") or ""
        print(_safe(f"  [{citation.get('tag')}] {title} {citation.get('url') or ''}".rstrip()))
    return EXIT_OK


# -- crawls and jobs -------------------------------------------------------------------------------

def _cmd_crawl(client: Scrawl, args: argparse.Namespace) -> int:
    launch = client.crawl(args.target, export_format=args.export_format, max_items=args.max_items,
                          max_seconds=args.max_seconds)
    if not args.wait:
        _emit(launch, as_json=True)
        return EXIT_OK
    job = client.wait_for_job(launch.job_id, timeout=args.wait)
    launch["job"] = job
    _emit(launch, as_json=True)
    return _job_exit(job)


def _cmd_site_crawl(client: Scrawl, args: argparse.Namespace) -> int:
    started = client.crawl_site(args.url, max_pages=args.max_pages, max_depth=args.max_depth,
                                resume_from=args.resume_from, **_engine_options(args), **_content_options(args))
    if not args.wait:
        _emit(started, as_json=True)
        return EXIT_OK
    result = client.wait_for_site_crawl(started.crawl_id, timeout=args.wait)
    _emit(result, as_json=True)
    return _site_crawl_exit(result)


def _cmd_site_crawl_status(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.site_crawl_status(args.crawl_id, wait_seconds=min(args.wait, 60), limit=args.limit,
                                      cursor=args.cursor)
    _emit(result, as_json=True)
    return _site_crawl_exit(result)


def _cmd_job(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.get_job(args.job_id, wait_seconds=min(args.wait, 60)), as_json=True)
    return EXIT_OK


def _cmd_jobs(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_jobs(limit=args.limit, status=args.status, cursor=args.cursor), as_json=True)
    return EXIT_OK


def _cmd_cancel(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.cancel_job(args.job_id), as_json=True)
    return EXIT_OK


# -- downloads: whole files, never overwriting ---------------------------------------------------

def _write_new_file(target: Path, data: bytes) -> None:
    """Write DATA to TARGET whole or not at all, never replacing a file (an existing one is an OSError, exit 2).

    The bytes go to a temporary sibling first; only a complete, flushed file is linked to the final name, so a
    write cut short (disk full, kill) never leaves a partial file that would block the retry.
    """
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        with open(temporary, "xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(temporary, target)                  # fails if TARGET exists: never overwrites
        except FileExistsError:
            raise
        except OSError:                                 # a filesystem without hard links: claim the name
            placeholder = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)   # exclusively, then
            os.close(placeholder)                                                          # replace only our own
            try:
                os.replace(temporary, target)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
    finally:
        temporary.unlink(missing_ok=True)


def _clean_name(name: Any, fallback: str) -> str:
    """A page- or server-supplied name reduced to ``[A-Za-z0-9._-]``, no directory, no leading dot."""
    name = _scrubber.get().output(str(name or ""))           # before the cut below: a cut key is still a key
    base = _NAME_CONTROL.sub("", name).replace("\\", "/").rsplit("/", 1)[-1]
    return _UNSAFE_NAME.sub("_", base)[:120].lstrip(".") or fallback


def _inside(root: Path, target: Path) -> Path:
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"refusing to write outside {root}: {resolved}")
    return resolved


def _asset_path(root: Path, item: Any) -> Path:
    """``DIR/<class>/<asset_id[:12]>-<basename>``: page-supplied names never pick a directory or a device."""
    folder = item.get("asset_class") if item.get("asset_class") in ASSET_CLASSES else "other"
    base = _clean_name(item.get("filename"), "asset")
    prefix = _UNSAFE_NAME.sub("", _scrubber.get().output(str(item.get("asset_id") or ""))[:12]).lstrip(".-") or "asset"
    return _inside(root, root / folder / f"{prefix}-{base}")


def _artifact_path(root: Path, name: str, *, markdown: bool) -> Path:
    """``DIR/<name>`` (``DIR/<stem>.md`` for a Markdown conversion), the name reduced to safe characters."""
    base = _clean_name(name, "artifact")
    if markdown:
        base = (Path(base).stem or "artifact") + ".md"
    return _inside(root, root / base)


def _download_assets(client: Scrawl, result: Any, out: str) -> int:
    root, written, rejected = Path(out), 0, 0
    assets = result.get("assets") or []
    if assets and not result.get("files_available"):
        state = (result.get("billing") or {}).get("state")
        print(f"error: the job's files are not available (billing: {_safe(str(state))})", file=sys.stderr)
        return EXIT_FAILED
    for item in assets:
        target = _asset_path(root, item)
        data = client.download_asset(result.job_id, item.asset_id)
        expected = str(item.get("sha256") or "").lower()
        if not expected or hashlib.sha256(data).hexdigest() != expected:
            print(f"error: sha256 mismatch for asset {_safe(str(item.asset_id))}: not written", file=sys.stderr)
            rejected += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_new_file(target, data)
        written += 1
    print(f"wrote {written} file(s) under {_safe(str(root))}", file=sys.stderr)
    return EXIT_FAILED if rejected else EXIT_OK


def _cmd_artifacts_list(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_artifacts(args.job_id), as_json=True)
    return EXIT_OK


def _cmd_artifacts_download(client: Scrawl, args: argparse.Namespace) -> int:
    """Each file is checked against the job's artifact list (size, and sha256 when the server lists one)."""
    listing = client.list_artifacts(args.job_id)
    entries = {str(entry.get("name")): entry for entry in listing.get("artifacts") or []}
    names = args.names or list(entries)
    markdown = args.format == "markdown"
    root, files, rejected = Path(args.out), [], 0
    for name in names:
        entry = entries.get(name)
        if entry is None:
            print(f"error: {_safe(name)} is not in job {_safe(args.job_id)}'s artifact list: not written", file=sys.stderr)
            rejected += 1
            continue
        target = _artifact_path(root, name, markdown=markdown)
        data = client.download_artifact(args.job_id, name, format="markdown" if markdown else None)
        digest = hashlib.sha256(data).hexdigest()
        checks = []
        if not markdown:                                 # a conversion has no listed size or hash to match
            size, expected = entry.get("size_bytes"), str(entry.get("sha256") or "").lower()
            if size is not None:
                checks.append("size")
                if int(size) != len(data):
                    print(f"error: {_safe(name)} is {len(data)} bytes, the list says {size}: not written", file=sys.stderr)
                    rejected += 1
                    continue
            if expected:
                checks.append("sha256")
                if digest != expected:
                    print(f"error: sha256 mismatch for {_safe(name)}: not written", file=sys.stderr)
                    rejected += 1
                    continue
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_new_file(target, data)
        files.append({"name": name, "path": str(target), "bytes": len(data), "sha256": digest, "verified": checks})
    _emit({"job_id": args.job_id, "out": str(root), "files": files}, as_json=True)
    print(f"wrote {len(files)} file(s) under {_safe(str(root))}", file=sys.stderr)
    return EXIT_FAILED if rejected else EXIT_OK


# -- assets ------------------------------------------------------------------------------------------

def _asset_options(args: argparse.Namespace) -> dict[str, Any]:
    return {"classes": args.classes, "max_items": args.max_items, "max_bytes": args.max_bytes,
            "max_credits": args.max_credits}


def _asset_exit(result: Any) -> int:
    return {"completed": EXIT_OK, "pending": EXIT_PENDING, "running": EXIT_PENDING}.get(result.status, EXIT_FAILED)


def _whole(client: Scrawl, result: Any, view: str) -> Any:
    """Follow ``next_cursor`` so the printed result (and ``--out``) covers the whole job, not one page."""
    if result.get("next_cursor") and isinstance(result.get(view), list):
        result[view].extend(client.paginate(client.get_assets, result.job_id, view=view, limit=200,
                                            cursor=result.next_cursor))
        result["next_cursor"] = None
    return result


def _cmd_assets(client: Scrawl, args: argparse.Namespace) -> int:
    job = client.extract_assets(args.url, **_asset_options(args))
    result = _whole(client, client.wait_for_assets(job.job_id, timeout=args.wait), "assets")
    _emit(result, as_json=True)
    code = _asset_exit(result)
    return _download_assets(client, result, args.out) if code == EXIT_OK and args.out else code


def _cmd_assets_quote(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.quote_assets(args.url, **_asset_options(args)), as_json=True)
    return EXIT_OK


def _cmd_assets_result(client: Scrawl, args: argparse.Namespace) -> int:
    if args.text:
        if args.out or args.view != "assets" or args.wait:
            raise ValueError("--text prints one document's text: it cannot be combined with --out, --view or --wait")
        print(_safe(client.download_asset_text(args.job_id, args.text).decode("utf-8", errors="replace")))
        return EXIT_OK
    if args.out and args.view != "assets":
        raise ValueError("--out downloads stored assets: it cannot be combined with --view skipped")
    result = client.wait_for_assets(args.job_id, timeout=args.wait) if args.wait else None
    if result is None or args.view != "assets":
        result = client.get_assets(args.job_id, view=args.view)
    result = _whole(client, result, args.view)
    _emit(result, as_json=True)
    code = _asset_exit(result)
    return _download_assets(client, result, args.out) if code == EXIT_OK and args.out else code


# -- datasets ----------------------------------------------------------------------------------------

def _cmd_datasets_list(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_datasets(limit=args.limit, cursor=args.cursor), as_json=True)
    return EXIT_OK


def _cmd_datasets_get(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.get_dataset(args.dataset_id), as_json=True)
    return EXIT_OK


def _cmd_datasets_versions(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_versions(args.dataset_id, limit=args.limit, cursor=args.cursor, status=args.status), as_json=True)
    return EXIT_OK


def _cmd_datasets_activate(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.activate_version(args.dataset_id, args.version_id), as_json=True)
    return EXIT_OK


def _cmd_datasets_diff(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.diff_versions(args.dataset_id, args.from_version, args.to_version, limit=args.limit,
                               cursor=args.cursor), as_json=True)
    return EXIT_OK


def _cmd_datasets_fields(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.dataset_fields(args.dataset_id, version=args.version), as_json=True)
    return EXIT_OK


def _filter_value(text: str) -> Any:
    try:
        return json.loads(text)                         # 20 -> 20, true -> True, ["a","b"] -> list
    except ValueError:
        return text                                     # anything else is a string


def _filters(args: argparse.Namespace) -> list[dict[str, Any]]:
    filters = _json_file(args.filters_file, "--filters-file") or []
    if not isinstance(filters, list) or not all(isinstance(item, dict) for item in filters):
        raise ValueError("--filters-file must hold a JSON list of {field, op, value} objects")
    for field, op, value in args.where or []:
        if op not in FILTER_OPS:
            raise ValueError(f"--where: op must be one of {', '.join(FILTER_OPS)}")
        filters.append({"field": field, "op": op, "value": _filter_value(value)})
    return filters


def _cmd_datasets_query(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.query_dataset(args.dataset_id, _filters(args), version_id=args.version, limit=args.limit,
                               cursor=args.cursor), as_json=True)
    return EXIT_OK


def _cmd_datasets_extract(client: Scrawl, args: argparse.Namespace) -> int:
    launch = client.extract_dataset(args.dataset_id, schema=_schema(args.schema), instruction=args.instruction,
                                    profile=args.profile, version_id=args.version, max_records=args.max_records)
    if not args.wait:
        _emit(launch, as_json=True)
        return EXIT_OK
    job = client.wait_for_job(launch.job_id, timeout=args.wait)
    launch["job"] = job
    _emit(launch, as_json=True)
    return _job_exit(job)


def _cmd_datasets_curate(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.curate_dataset(args.dataset_id, args.operation, version_id=args.version, record_ids=args.record_id,
                                field=args.field, **_content_options(args)), as_json=True)
    return EXIT_OK


def _cmd_datasets_curations(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_curations(args.dataset_id, limit=args.limit, cursor=args.cursor), as_json=True)
    return EXIT_OK


def _cmd_datasets_quarantine(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.quarantine_record(args.dataset_id, args.record_id, reason=args.reason), as_json=True)
    return EXIT_OK


def _cmd_datasets_release(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.release_record(args.dataset_id, args.record_id), as_json=True)
    return EXIT_OK


def _cmd_search(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.search(args.query, limit=args.limit), as_json=True)
    return EXIT_OK


def _cmd_document(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.get_document(args.document_id), as_json=True)
    return EXIT_OK


# -- AI providers (your own keys) ----------------------------------------------------------------

def _env_name(text: str) -> str:
    if not _ENV_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError("an environment variable name, e.g. SCRAWL_AI_API_KEY")
    return text


def _ai_key(args: argparse.Namespace) -> str:
    """The provider key from stdin (``--key-stdin``) or an environment variable; never from argv."""
    if args.key_stdin:
        key = sys.stdin.readline().strip()
        if not key:
            raise ConfigurationError("No AI provider key on stdin")
    else:
        name = args.key_env or DEFAULT_AI_KEY_ENV
        key = os.environ.get(name, "").strip()
        if not key:
            raise ConfigurationError(f"No AI provider key: set {name} (or pipe the key with --key-stdin)")
    _mask_secrets(key)
    return key


def _cmd_ai_list(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_ai_providers(), as_json=True)
    return EXIT_OK


def _cmd_ai_set(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.set_ai_provider(args.profile, provider=args.provider, api_key=_ai_key(args), model=args.model,
                                 base_url=args.base_url), as_json=True)
    return EXIT_OK


def _cmd_ai_default(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.set_default_ai_provider(args.profile), as_json=True)
    return EXIT_OK


def _cmd_ai_test(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.test_ai_provider(args.profile)
    _emit(result, as_json=True)
    return EXIT_OK if result.get("ok") else EXIT_FAILED


def _cmd_ai_remove(client: Scrawl, args: argparse.Namespace) -> int:
    client.delete_ai_provider(args.profile)
    _emit({"profile": args.profile, "removed": True}, as_json=True)
    return EXIT_OK


def _cmd_ai_usage(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.ai_usage(days=args.days), as_json=True)
    return EXIT_OK


# -- your proxy (every job needs one that has passed a test) ----------------------------------------

def _proxy_url(args: argparse.Namespace) -> str:
    """The proxy URL from stdin (``--url-stdin``) or an environment variable; never from argv."""
    if args.url_stdin:
        url = sys.stdin.readline().strip()
        if not url:
            raise ConfigurationError("No proxy URL on stdin")
    else:
        name = args.url_env or DEFAULT_PROXY_URL_ENV
        url = os.environ.get(name, "").strip()
        if not url:
            raise ConfigurationError(f"No proxy URL: set {name} (or pipe it with --url-stdin)")
    _mask_secrets(*url_secrets(url))
    if len(url) > MAX_PROXY_URL:
        raise ConfigurationError(f"The proxy URL is longer than {MAX_PROXY_URL} characters")
    return url


def _cmd_proxy_show(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.get_proxy())
    return EXIT_OK


def _cmd_proxy_set(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.set_proxy(_proxy_url(args), label=args.label))
    print("Saved. Scraping stays locked until `scrawl proxy test` passes.", file=sys.stderr)
    return EXIT_OK


def _cmd_proxy_test(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.test_proxy()
    _emit_proxy(result)
    return EXIT_OK if isinstance(result, dict) and result.get("ok") else EXIT_FAILED


def _cmd_proxy_remove(client: Scrawl, args: argparse.Namespace) -> int:
    client.remove_proxy()
    _emit({"removed": True}, as_json=True)
    return EXIT_OK


def _cmd_proxy_pool_list(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.list_proxy_pool())
    return EXIT_OK


def _cmd_proxy_pool_add(client: Scrawl, args: argparse.Namespace) -> int:
    client.add_proxy_pool_entry(_proxy_url(args), label=args.label, pool_id=args.pool_id)
    _emit({"added": True, "label": args.label, "pool_id": args.pool_id}, as_json=True)
    print("Added. Run `scrawl proxy pool test ENTRY` before the entry can carry jobs.", file=sys.stderr)
    return EXIT_OK


def _cmd_proxy_pool_test(client: Scrawl, args: argparse.Namespace) -> int:
    result = client.test_proxy_pool_entry(args.entry_ref)
    _emit_proxy(result)
    entry = result.get("entry") if isinstance(result, dict) else None
    return EXIT_OK if isinstance(entry, dict) and entry.get("status") == "ACTIVE" else EXIT_FAILED


def _cmd_proxy_pool_enable(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.enable_proxy_pool_entry(args.entry_ref))
    return EXIT_OK


def _cmd_proxy_pool_disable(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.disable_proxy_pool_entry(args.entry_ref))
    return EXIT_OK


def _cmd_proxy_pool_remove(client: Scrawl, args: argparse.Namespace) -> int:
    client.remove_proxy_pool_entry(args.entry_ref)
    _emit({"entry_ref": args.entry_ref, "removed": True}, as_json=True)
    return EXIT_OK


def _cmd_proxy_pool_mode(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.set_proxy_pool_mode(args.mode))
    return EXIT_OK


def _cmd_proxy_health(client: Scrawl, args: argparse.Namespace) -> int:
    _emit_proxy(client.proxy_health())
    return EXIT_OK


def _cmd_keys_list(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.list_api_keys(), as_json=True)
    return EXIT_OK


def _cmd_keys_revoke(client: Scrawl, args: argparse.Namespace) -> int:
    client.revoke_api_key(args.key_id)
    _emit({"key_id": args.key_id, "revoked": True}, as_json=True)
    return EXIT_OK


def _cmd_balance(client: Scrawl, args: argparse.Namespace) -> int:
    _emit(client.credit_balance(), as_json=True)
    return EXIT_OK


# -- doctor: is this machine set up to use Scrawl? -------------------------------------------------

def _doctor_report(checks: list[dict[str, str]], base_url: str | None, as_json: bool, code: int) -> int:
    if as_json:
        print(_json({"ok": code == EXIT_OK, "base_url": base_url, "checks": checks}))
    else:
        for check in checks:
            print(_safe_error(f"{check['status']:<5} {check['check']:<10} {check['detail']}"))
        warned = any(check["status"] == "warn" for check in checks)
        print(("ready, with warnings" if warned else "ready") if code == EXIT_OK else "not ready", file=sys.stderr)
    return code


def _cmd_doctor(client: Scrawl | None, args: argparse.Namespace) -> int:
    """Check the base URL, TLS, reachability, the API key and your proxy; never prints the key."""
    checks: list[dict[str, str]] = []

    def add(check: str, status: str, detail: str) -> None:
        checks.append({"check": check, "status": status, "detail": detail})

    owned = client is None
    try:
        client = _opened(client)
    except ConfigurationError as exc:
        add("proxy_env" if "HTTPS_PROXY" in str(exc) else "base_url", "fail", str(exc))
        return _doctor_report(checks, os.environ.get("SCRAWL_BASE_URL"), args.json, EXIT_CONFIG)
    try:
        return _doctor_checks(client, add, checks, args)
    finally:
        if owned:
            client.close()


def _doctor_checks(client: Scrawl, add: Any, checks: list[dict[str, str]], args: argparse.Namespace) -> int:
    base = client.base_url
    parts = urlsplit(base)
    source = "SCRAWL_BASE_URL" if os.environ.get("SCRAWL_BASE_URL") else \
        "default: a loopback address; set SCRAWL_BASE_URL to your Scrawl endpoint"
    add("base_url", "ok", f"{base} ({source})")
    if parts.scheme == "https":
        tls = ("ok", "https: the server certificate is verified")
    elif is_loopback(parts.hostname or ""):
        tls = ("ok", "plain HTTP to this machine (no TLS needed)")
    else:
        tls = ("warn", "plain HTTP to a remote host: the API key crosses the network unencrypted")
    started = time.monotonic()
    try:
        health = client.health()
    except APIConnectionError as exc:
        text = str(exc)
        if parts.scheme == "https" and any(word in text for word in ("SSL", "TLS", "certificate", "CERTIFICATE")):
            add("tls", "fail", f"TLS failed: {text}")
            return _doctor_report(checks, base, args.json, EXIT_CONFIG)
        add("tls", *tls)
        add("reachable", "fail", text)
        return _doctor_report(checks, base, args.json, EXIT_ERROR)
    except ScrawlError as exc:
        add("tls", *tls)
        add("reachable", "fail", f"GET /v1/health: {exc}")
        return _doctor_report(checks, base, args.json, EXIT_ERROR)
    add("tls", *tls)
    elapsed = int((time.monotonic() - started) * 1000)
    status = health.get("status") if isinstance(health, dict) else None
    add("reachable", "ok" if status == "ok" else "warn", f"GET /v1/health answered {status!r} in {elapsed} ms")
    if not client._t.api_key:
        add("auth", "fail", "no API key: set SCRAWL_API_KEY")
        return _doctor_report(checks, base, args.json, EXIT_CONFIG)
    try:
        client.list_jobs(limit=1)
    except ConfigurationError as exc:
        add("auth", "fail", str(exc))
        return _doctor_report(checks, base, args.json, EXIT_CONFIG)
    except AuthenticationError as exc:
        add("auth", "fail", f"the API key was refused: {exc}")
        return _doctor_report(checks, base, args.json, EXIT_CONFIG)
    except PermissionDeniedError:
        add("auth", "warn", "the API key is valid but lacks the jobs:read scope")
    except ScrawlError as exc:
        add("auth", "fail", f"GET /v1/jobs: {exc}")
        return _doctor_report(checks, base, args.json, EXIT_ERROR)
    else:
        add("auth", "ok", "the API key is accepted (GET /v1/jobs)")
    return _doctor_report(checks, base, args.json, _doctor_proxy(client, add))


def _doctor_proxy(client: Scrawl, add: Any) -> int:
    """Whether the proxy selected by the account's mode has passed its test."""
    try:
        pool = client.list_proxy_pool()
    except PermissionDeniedError:
        add("proxy", "warn", "cannot read proxy settings: the API key lacks scrape:write, so it cannot start jobs")
        return EXIT_OK
    except AuthenticationError as exc:
        add("proxy", "fail", f"the API key was refused: {exc}")
        return EXIT_CONFIG
    except ScrawlError as exc:
        add("proxy", "fail", f"GET /v1/proxy-pool: {exc}")
        return EXIT_ERROR
    mode = pool.get("mode") if isinstance(pool, dict) else None
    if mode in ("pool", "required_pool"):
        entries = pool.get("entries") or []
        active = [entry for entry in entries if isinstance(entry, dict) and entry.get("status") == "ACTIVE"]
        if active:
            count = len(active)
            add("proxy", "ok", f"{mode} mode: {count} tested entr{'y' if count == 1 else 'ies'} active")
            return EXIT_OK
        hint = "run scrawl proxy pool test ENTRY" if entries else "add one with scrawl proxy pool add, then test it"
        add("proxy", "fail", f"{mode} mode: no active tested entries; {hint}")
        return EXIT_CONFIG
    if mode != "direct":
        add("proxy", "fail", f"GET /v1/proxy-pool returned unknown mode {mode!r}")
        return EXIT_ERROR
    return _doctor_direct_proxy(client, add)


def _doctor_direct_proxy(client: Scrawl, add: Any) -> int:
    """The 0.1.2 direct-mode rule: the single proxy must have passed its test."""
    try:
        proxy = client.get_proxy()
    except NotFoundError:
        add("proxy", "fail", "no proxy yet: every job needs your own (scrawl proxy set, then scrawl proxy test)")
        return EXIT_CONFIG
    except PermissionDeniedError:
        add("proxy", "warn", "cannot read the proxy: the API key lacks the scrape:write scope, so it cannot start jobs")
        return EXIT_OK
    except AuthenticationError as exc:
        add("proxy", "fail", f"the API key was refused: {exc}")
        return EXIT_CONFIG
    except ScrawlError as exc:
        add("proxy", "fail", f"GET /v1/proxy: {exc}")
        return EXIT_ERROR
    if isinstance(proxy, dict) and proxy.get("usable"):
        add("proxy", "ok", _redact_proxy_passwords(
            f"{proxy.get('sanitized_url')} passed its test {proxy.get('last_validated_at')}"))
        return EXIT_OK
    state = proxy.get("validation_state") if isinstance(proxy, dict) else None
    add("proxy", "fail", f"the proxy is {state or 'not tested'}: run scrawl proxy test (jobs are refused until it "
                         "passes)")
    return EXIT_CONFIG


# -- the parser ----------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """The ``scrawl`` argument parser."""
    parser = _Parser(prog="scrawl", description="Scrawl: URL to Markdown or JSON, map, batch, crawl, datasets, "
                     "AI extraction, assets and artifacts.",
                     epilog="Exit codes: 0 ok, 1 failed, 2 usage, 3 auth/config, 4 pending, 5 other error.")
    parser.add_argument("--version", action="version", version=f"scrawl {__version__}")
    parser.add_argument("--json", action="store_true", help="print the full JSON response")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def engine_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--browser", action="store_true",
                       help="render the page in a sandboxed browser first (only where the server enables it)")
        p.add_argument("--wait-for", dest="wait_for", type=int, metavar="MS",
                       help="with --browser: wait this many more milliseconds after the page settles (0-10000)")

    def content_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--full-page", action="store_true",
                       help="the whole page body in the markdown, not only its main content")
        p.add_argument("--include-tag", action="append", metavar="SELECTOR",
                       help="keep only what this CSS selector matches (repeatable, at most 20)")
        p.add_argument("--exclude-tag", action="append", metavar="SELECTOR",
                       help="drop what this CSS selector matches first (repeatable, at most 20)")

    def ai_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--schema", help="JSON Schema file for the json format (.json, at most 64 KiB)")
        p.add_argument("--instruction", help="what to extract (json format)")
        p.add_argument("--profile", help="your AI profile (default if omitted)")

    p = sub.add_parser("scrape", help="scrape one URL")
    p.add_argument("url")
    p.add_argument("--format", action="append", choices=FORMATS)
    p.add_argument("--wait", type=int, default=60, help="seconds to wait for the result (default 60)")
    engine_options(p)
    content_options(p)
    ai_options(p)
    p.set_defaults(handler=_cmd_scrape)

    p = sub.add_parser("local-fetch", help="fetch a page from this machine, then have Scrawl render it")
    p.add_argument("url", help="the page's URL (with --file: the URL the file came from)")
    p.add_argument("--file", help="send this file as the page instead of fetching it (nothing is fetched)")
    p.add_argument("--content-type", help="with --file: the file's content type, e.g. text/html")
    p.add_argument("--status", type=int, default=200, help="with --file: the HTTP status it was served with")
    p.add_argument("--ignore-robots", action="store_true",
                   help="fetch even where robots.txt disallows it (your responsibility)")
    p.add_argument("--allow-link-local", action="store_true",
                   help="fetch a link-local or cloud-metadata address (169.254.0.0/16, fe80::/10, ...): refused "
                        "otherwise, since what it answers would be sent to Scrawl")
    p.add_argument("--max-redirects", type=int, help="redirects to follow when fetching (default 5)")
    p.add_argument("--max-bytes", type=int, help="the most bytes to read when fetching, or to send with --file")
    p.add_argument("--format", action="append", choices=FORMATS)
    p.add_argument("--wait", type=int, default=60, help="seconds to wait for the result (default 60)")
    content_options(p)
    ai_options(p)
    p.set_defaults(handler=_cmd_local_fetch)

    p = sub.add_parser("result", help="a scrape job's result")
    p.add_argument("job_id")
    p.add_argument("--wait", type=int, default=0)
    p.add_argument("--browser", action="store_true",
                   help="the scrape asked for --browser: fail (render_not_supported) if another engine answered")
    p.set_defaults(handler=_cmd_result)

    p = sub.add_parser("map", help="list a site's URLs")
    p.add_argument("url")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--wait", type=int, default=60, help="seconds the server waits (max 60)")
    engine_options(p)
    p.set_defaults(handler=_cmd_map)

    p = sub.add_parser("batch", help="scrape up to 20 URLs")
    p.add_argument("urls", nargs="+")
    p.add_argument("--format", action="append", choices=FORMATS)
    p.add_argument("--wait", type=int, default=300, help="seconds to wait for every item (0: return at once)")
    engine_options(p)
    content_options(p)
    ai_options(p)
    p.set_defaults(handler=_cmd_batch)

    p = sub.add_parser("batch-status", help="a batch's items and results")
    p.add_argument("batch_id")
    p.add_argument("--wait", type=int, default=0, help="seconds to wait for every item to settle")
    p.add_argument("--browser", action="store_true",
                   help="the batch asked for --browser: fail (render_not_supported) if another engine answered")
    p.set_defaults(handler=_cmd_batch_status)

    p = sub.add_parser("extract", help="extract JSON from a finished job with your AI provider")
    p.add_argument("job_id")
    p.add_argument("--artifact", default="response.html")
    ai_options(p)
    p.set_defaults(handler=_cmd_extract)

    p = sub.add_parser("ask", help="answer a question from your datasets, with citations")
    p.add_argument("question")
    p.add_argument("--dataset", help="only this dataset")
    p.add_argument("--profile", help="your AI profile (default if omitted)")
    p.set_defaults(handler=_cmd_ask)

    p = sub.add_parser("crawl", help="start a bounded crawl that publishes a new dataset version")
    p.add_argument("target", help="a crawl target name the server allows")
    p.add_argument("--export-format", choices=("jsonlines", "json", "csv"))
    p.add_argument("--max-items", type=int)
    p.add_argument("--max-seconds", type=int)
    p.add_argument("--wait", type=int, default=0, help="seconds to wait for the crawl job to finish (0: return at once)")
    p.set_defaults(handler=_cmd_crawl)

    p = sub.add_parser("site-crawl", help="crawl a site from a URL into a new dataset version (each page a scrape)")
    p.add_argument("url")
    p.add_argument("--max-pages", type=int, help="the most pages (and so the most scrapes charged)")
    p.add_argument("--max-depth", type=int, help="the most links away from the start page")
    p.add_argument("--resume-from", metavar="CRAWL_ID", help="continue an ended crawl of the same URL")
    p.add_argument("--wait", type=int, default=0,
                   help="seconds to wait for the dataset version to be final (0: return at once)")
    engine_options(p)
    content_options(p)
    p.set_defaults(handler=_cmd_site_crawl)

    p = sub.add_parser("site-crawl-status", help="a site crawl's status, counts and pages")
    p.add_argument("crawl_id")
    p.add_argument("--wait", type=int, default=0, help="seconds the server waits for it to finish (max 60)")
    p.add_argument("--limit", type=int, help="pages per page of the listing")
    p.add_argument("--cursor")
    p.set_defaults(handler=_cmd_site_crawl_status)

    p = sub.add_parser("job", help="a job's state")
    p.add_argument("job_id")
    p.add_argument("--wait", type=int, default=0)
    p.set_defaults(handler=_cmd_job)

    p = sub.add_parser("cancel", help="cancel a job")
    p.add_argument("job_id")
    p.set_defaults(handler=_cmd_cancel)

    p = sub.add_parser("jobs", help="your jobs")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--status")
    p.add_argument("--cursor")
    p.set_defaults(handler=_cmd_jobs)

    artifacts = sub.add_parser("artifacts", help="a job's files").add_subparsers(dest="artifacts_command",
                                                                              required=True, metavar="ACTION")
    p = artifacts.add_parser("list", help="a job's artifacts")
    p.add_argument("job_id")
    p.set_defaults(handler=_cmd_artifacts_list)
    p = artifacts.add_parser("download", help="download artifacts, checked against the list, never overwriting")
    p.add_argument("job_id")
    p.add_argument("names", nargs="*", metavar="NAME", help="artifact names (default: every listed artifact)")
    p.add_argument("--out", required=True, help="directory to write into")
    p.add_argument("--format", choices=("raw", "markdown"), default="raw",
                   help="markdown converts an HTML artifact (written as NAME.md; nothing to verify against)")
    p.set_defaults(handler=_cmd_artifacts_download)

    datasets_parser = sub.add_parser("datasets", help="your datasets (no action: list them)")
    datasets_parser.add_argument("--limit", type=int, default=20)
    datasets_parser.add_argument("--cursor")
    datasets_parser.set_defaults(handler=_cmd_datasets_list)
    datasets = datasets_parser.add_subparsers(dest="datasets_command", metavar="ACTION")
    p = datasets.add_parser("list", help="your datasets")
    p.add_argument("--limit", type=int, default=argparse.SUPPRESS)
    p.add_argument("--cursor", default=argparse.SUPPRESS)
    p.set_defaults(handler=_cmd_datasets_list)
    p = datasets.add_parser("get", help="a dataset and its versions")
    p.add_argument("dataset_id")
    p.set_defaults(handler=_cmd_datasets_get)
    p = datasets.add_parser("versions", help="a dataset's versions, newest first")
    p.add_argument("dataset_id")
    p.add_argument("--limit", type=int)
    p.add_argument("--cursor")
    p.add_argument("--status")
    p.set_defaults(handler=_cmd_datasets_versions)
    p = datasets.add_parser("activate", help="make a completed version the active one")
    p.add_argument("dataset_id")
    p.add_argument("version_id")
    p.set_defaults(handler=_cmd_datasets_activate)
    p = datasets.add_parser("diff", help="records added, removed or changed between two versions")
    p.add_argument("dataset_id")
    p.add_argument("from_version")
    p.add_argument("to_version")
    p.add_argument("--limit", type=int)
    p.add_argument("--cursor")
    p.set_defaults(handler=_cmd_datasets_diff)
    p = datasets.add_parser("fields", help="field paths, types and examples of a version")
    p.add_argument("dataset_id")
    p.add_argument("--version")
    p.set_defaults(handler=_cmd_datasets_fields)
    p = datasets.add_parser("query", help="typed filters over a version's records")
    p.add_argument("dataset_id")
    p.add_argument("--where", nargs=3, action="append", metavar=("FIELD", "OP", "VALUE"),
                   help=f"a filter (repeatable); OP is one of {', '.join(FILTER_OPS)}; VALUE is JSON or text")
    p.add_argument("--filters-file", help="a .json file with a list of {field, op, value} filters")
    p.add_argument("--version")
    p.add_argument("--limit", type=int)
    p.add_argument("--cursor")
    p.set_defaults(handler=_cmd_datasets_query)
    p = datasets.add_parser("curate", help="a new version without a crawl: remove, dedupe or re-extract")
    p.add_argument("dataset_id")
    p.add_argument("operation", choices=("remove", "dedupe", "reextract"))
    p.add_argument("--version", help="the version to curate (default: the active one)")
    p.add_argument("--record-id", action="append", help="with remove: a record to remove (repeatable)")
    p.add_argument("--field", help="with dedupe: the field to compare (default content_hash)")
    content_options(p)
    p.set_defaults(handler=_cmd_datasets_curate)
    p = datasets.add_parser("curations", help="a dataset's curations, newest first")
    p.add_argument("dataset_id")
    p.add_argument("--limit", type=int)
    p.add_argument("--cursor")
    p.set_defaults(handler=_cmd_datasets_curations)
    p = datasets.add_parser("extract", help="extract a structured version with your AI provider (a job)")
    p.add_argument("dataset_id")
    ai_options(p)
    p.add_argument("--version")
    p.add_argument("--max-records", type=int)
    p.add_argument("--wait", type=int, default=0, help="seconds to wait for the job to finish (0: return at once)")
    p.set_defaults(handler=_cmd_datasets_extract)
    p = datasets.add_parser("quarantine", help="hide a record from retrieval (reversible)")
    p.add_argument("dataset_id")
    p.add_argument("record_id")
    p.add_argument("--reason")
    p.set_defaults(handler=_cmd_datasets_quarantine)
    p = datasets.add_parser("release", help="undo a quarantine")
    p.add_argument("dataset_id")
    p.add_argument("record_id")
    p.set_defaults(handler=_cmd_datasets_release)

    p = sub.add_parser("search", help="search your active dataset versions")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(handler=_cmd_search)

    p = sub.add_parser("document", help="one indexed record with provenance")
    p.add_argument("document_id")
    p.set_defaults(handler=_cmd_document)

    ai = sub.add_parser("ai", help="your own AI providers").add_subparsers(dest="ai_command", required=True,
                                                                          metavar="AREA")
    providers = ai.add_parser("providers", help="AI provider profiles and usage").add_subparsers(
        dest="providers_command", required=True, metavar="ACTION")
    p = providers.add_parser("list", help="your profiles (never the keys)")
    p.set_defaults(handler=_cmd_ai_list)
    p = providers.add_parser("set", help="create or replace a profile; the key comes from an env var or stdin")
    p.add_argument("profile")
    p.add_argument("--provider", required=True)
    p.add_argument("--model")
    p.add_argument("--base-url")
    key = p.add_mutually_exclusive_group()
    key.add_argument("--key-env", type=_env_name, metavar="NAME",
                     help=f"read the provider key from this environment variable (default {DEFAULT_AI_KEY_ENV})")
    key.add_argument("--key-stdin", action="store_true", help="read the provider key from the first line of stdin")
    p.set_defaults(handler=_cmd_ai_set)
    for name, handler, text in (("default", _cmd_ai_default, "make a profile your default"),
                                ("test", _cmd_ai_test, "check a profile can reach its provider (exit 1 if not)"),
                                ("remove", _cmd_ai_remove, "delete a profile and its stored key")):
        p = providers.add_parser(name, help=text)
        p.add_argument("profile")
        p.set_defaults(handler=handler)
    p = providers.add_parser("usage", help="your AI calls and tokens by provider, model and feature")
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(handler=_cmd_ai_usage)

    proxy = sub.add_parser("proxy", help="your proxy: every job needs one that has passed a test").add_subparsers(
        dest="proxy_command", required=True, metavar="ACTION")
    p = proxy.add_parser("show", help="your proxy and whether it is usable (never the credentials)")
    p.set_defaults(handler=_cmd_proxy_show)
    p = proxy.add_parser("set", help="register or replace it; the URL comes from an env var or stdin")
    url = p.add_mutually_exclusive_group()
    url.add_argument("--url-env", type=_env_name, metavar="NAME",
                     help=f"read the proxy URL from this environment variable (default {DEFAULT_PROXY_URL_ENV})")
    url.add_argument("--url-stdin", action="store_true", help="read the proxy URL from the first line of stdin")
    p.add_argument("--label", help="your name for it, for example the provider")
    p.set_defaults(handler=_cmd_proxy_set)
    p = proxy.add_parser("test", help="one real HTTPS request through it; a pass unlocks jobs (exit 1 if not)")
    p.set_defaults(handler=_cmd_proxy_test)
    p = proxy.add_parser("remove", help="remove it (jobs are refused again)")
    p.set_defaults(handler=_cmd_proxy_remove)
    p = proxy.add_parser("health", help="free advisory report on proxy quality (does not decide job readiness)")
    p.set_defaults(handler=_cmd_proxy_health)

    pool = proxy.add_parser("pool", help="manage the account's proxy pool").add_subparsers(
        dest="proxy_pool_command", required=True, metavar="ACTION")
    p = pool.add_parser("list", help="show the proxy mode and redacted pool entries")
    p.set_defaults(handler=_cmd_proxy_pool_list)
    p = pool.add_parser("add", help="add an entry; the URL comes from an env var or stdin, never argv")
    pool_url = p.add_mutually_exclusive_group()
    pool_url.add_argument("--url-env", type=_env_name, metavar="NAME",
                          help=f"read the proxy URL from this environment variable (default {DEFAULT_PROXY_URL_ENV})")
    pool_url.add_argument("--url-stdin", action="store_true", help="read the proxy URL from the first line of stdin")
    p.add_argument("--label", help="a unique name for the entry")
    p.add_argument("--pool-id", help="optional UUID grouping entries into a pool")
    p.set_defaults(handler=_cmd_proxy_pool_add)
    for name, handler, text in (
        ("test", _cmd_proxy_pool_test, "test an entry; a pass makes it active (exit 1 if not)"),
        ("enable", _cmd_proxy_pool_enable, "enable an entry; test it again before use"),
        ("disable", _cmd_proxy_pool_disable, "take an entry out of rotation"),
        ("remove", _cmd_proxy_pool_remove, "permanently remove an entry"),
    ):
        p = pool.add_parser(name, help=text)
        p.add_argument("entry_ref", help="entry id or label")
        p.set_defaults(handler=handler)
    p = pool.add_parser("mode", help="choose direct, pool or required_pool routing")
    p.add_argument("mode", choices=("direct", "pool", "required_pool"))
    p.set_defaults(handler=_cmd_proxy_pool_mode)

    keys = sub.add_parser(
        "keys", help="list or revoke hosted API keys (needs a keys:manage key: /api_keys create_manager in Telegram)"
    ).add_subparsers(dest="keys_command", required=True, metavar="ACTION")
    p = keys.add_parser("list", help="list keys (never their secret values); needs a key made in Telegram with "
                                     "/api_keys create_manager")
    p.set_defaults(handler=_cmd_keys_list)
    p = keys.add_parser("revoke", help="permanently revoke a key; make replacements in Telegram with /api_keys create")
    p.add_argument("key_id", help="key id from `scrawl keys list`")
    p.set_defaults(handler=_cmd_keys_revoke)

    def asset_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("url")
        p.add_argument("--class", dest="classes", action="append", choices=ASSET_CLASSES,
                       help="an asset class (repeatable; default: all but archives)")
        p.add_argument("--max-items", type=int, help="at most this many files (server default 100)")
        p.add_argument("--max-bytes", type=int, help="at most this many bytes (server default 50 MiB)")
        p.add_argument("--max-credits", type=int, help="refuse when the estimate is above this (budget_exceeded)")

    p = sub.add_parser("assets", help="extract a page's images, video, audio, documents, data and web assets")
    asset_options(p)
    p.add_argument("--wait", type=int, default=300, help="seconds to wait for the job (default 300)")
    p.add_argument("--out", help="write every stored asset, sha256-verified, under this directory")
    p.set_defaults(handler=_cmd_assets)

    p = sub.add_parser("assets-quote", help="what an asset extraction would hold (starts nothing)")
    asset_options(p)
    p.set_defaults(handler=_cmd_assets_quote)

    p = sub.add_parser("assets-result", help="an asset job's result")
    p.add_argument("job_id")
    p.add_argument("--wait", type=int, default=0)
    p.add_argument("--view", choices=["assets", "skipped"], default="assets")
    p.add_argument("--out", help="write every stored asset, sha256-verified, under this directory")
    p.add_argument("--text", metavar="ASSET_ID",
                   help="print one stored document's text (its Markdown; untrusted content) instead")
    p.set_defaults(handler=_cmd_assets_result)

    p = sub.add_parser("balance", help="your credit balance")
    p.set_defaults(handler=_cmd_balance)

    p = sub.add_parser("doctor", help="check the setup: base URL, TLS, reachability, API key, your proxy")
    p.set_defaults(handler=_cmd_doctor)
    return parser


def main(argv: list[str] | None = None, *, client: Scrawl | None = None) -> int:
    """Run the CLI; returns the exit code."""
    args = build_parser().parse_args(argv)
    _scrubber.set(KeyScrubber(client._t.api_key if client else (os.environ.get("SCRAWL_API_KEY") or "").strip()))
    if args.command in ("ai", "proxy"):
        _mask_secrets(*_environment_secrets())
    try:
        if args.handler is _cmd_doctor:
            return _cmd_doctor(client, args)
        owned = client is None
        client = _opened(client)
        try:
            return args.handler(client, args)
        finally:
            if owned:
                client.close()
    except (AuthenticationError, PermissionDeniedError, ConfigurationError) as exc:
        print(_error_line(exc), file=sys.stderr)          # server messages are not trusted either
        return EXIT_CONFIG
    except ScrawlError as exc:
        print(_error_line(exc), file=sys.stderr)
        return EXIT_ERROR
    except (OSError, ValueError) as exc:
        print(_error_line(exc), file=sys.stderr)
        return EXIT_USAGE
    except RecursionError:
        print("error: the JSON is nested too deeply to read or print", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
