"""Repository consistency: documented CLI commands parse, versions agree, packaged license files match."""

from __future__ import annotations

import argparse
import inspect
import json
import re
import shlex
from collections.abc import Callable

import pytest
from conftest import REPO

import scrawl
from scrawl.cli import build_parser

DOCS = [REPO / "README.md", REPO / "python" / "README.md", *sorted((REPO / "docs").glob("*.md"))]


def _documented_commands() -> list[tuple[str, str]]:
    """Every ``scrawl ...`` line inside a fenced bash block of the docs (comments and pipes stripped)."""
    found = []
    for doc in DOCS:
        in_bash = False
        for line in doc.read_text(encoding="utf-8").splitlines():
            if line.startswith("```"):
                in_bash = line.strip() in ("```bash", "```sh")
                continue
            if not in_bash:
                continue
            command = line.split(" #", 1)[0].strip()
            for part in re.split(r"\s*(?:&&|\|\||;)\s*", command):
                part = part.split(" < ", 1)[0].split(" > ", 1)[0].strip()
                if part.startswith("scrawl "):
                    found.append((doc.name, part))
    return found


COMMANDS = _documented_commands()


def test_the_docs_show_the_cli() -> None:
    assert len(COMMANDS) > 40


@pytest.mark.parametrize(("doc", "command"), COMMANDS, ids=[f"{d}:{c}" for d, c in COMMANDS])
def test_every_documented_command_parses(doc: str, command: str) -> None:
    argv = shlex.split(command)[1:]
    try:
        build_parser().parse_args(argv)
    except SystemExit as exc:                     # --version / --help exit 0; anything else is a usage error
        assert exc.code == 0, f"{doc}: {command}"


def test_python_versions_agree() -> None:
    pyproject = (REPO / "python" / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"', pyproject, re.M)
    assert declared and declared.group(1) == scrawl.__version__


def test_typescript_versions_agree() -> None:
    package = json.loads((REPO / "typescript" / "package.json").read_text(encoding="utf-8"))
    version_js = (REPO / "typescript" / "src" / "version.js").read_text(encoding="utf-8")
    assert f'"{package["version"]}"' in version_js
    assert package["name"] == "@apexaiofficial/scrawl" and package["license"] == "Apache-2.0"
    assert not package.get("private"), "the npm package must be publishable"


def _package_versions() -> dict[str, str]:
    package = json.loads((REPO / "typescript" / "package.json").read_text(encoding="utf-8"))
    return {"py": scrawl.__version__, "ts": package["version"]}


def test_the_readme_installs_the_current_versions() -> None:
    """An old pin outlives its release: 0.1.5 of the TypeScript SDK was still installed after 0.1.6 fixed a leak."""
    readme, versions = (REPO / "README.md").read_text(encoding="utf-8"), _package_versions()
    pins = re.findall(r"\b(py|ts)-v(\d+\.\d+\.\d+)", readme)
    assert {kind for kind, _ in pins} == {"py", "ts"}
    assert {(kind, version) for kind, version in pins} == set(versions.items())
    files = {("py", v) for v in re.findall(r"scrawl_sdk-(\d+\.\d+\.\d+)-", readme)}
    files |= {("ts", v) for v in re.findall(r"apexaiofficial-scrawl-(\d+\.\d+\.\d+)\.tgz", readme)}
    files |= {("py", v) for v in re.findall(r"(?:Python SDK |scrawl-python/)(\d+\.\d+\.\d+)", readme)}
    files |= {("ts", v) for v in re.findall(r"(?:TypeScript SDK |scrawl-ts/)(\d+\.\d+\.\d+)", readme)}
    assert files == set(versions.items())
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    newest = {name: re.search(rf"^## .*\b{name} (\d+\.\d+\.\d+)", changelog, re.M) for name in ("Python", "TypeScript")}
    assert {name: found and found.group(1) for name, found in newest.items()} == \
        {"Python": versions["py"], "TypeScript": versions["ts"]}


def test_the_readme_counts_the_covered_operations() -> None:
    operations = json.loads((REPO / "coverage.json").read_text(encoding="utf-8"))["operations"]
    left_out = {name for name, row in operations.items() if "excluded" in row}
    administrative = {name for name in left_out if operations[name]["excluded"].startswith("Administrative")}
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
    assert (f"cover the same {len(operations) - len(left_out)} of the API's {len(operations)} operations. The "
            f"{len(left_out)} left out are {len(administrative)} administrative routes") in readme
    assert f"and {len(left_out - administrative)} legacy routes" in readme


def _public_methods() -> set[str]:
    return {name for name in dir(scrawl.Scrawl) if not name.startswith("_")} - {"close"}


def _camel(name: str) -> str:
    return re.sub(r"_(\w)", lambda match: match.group(1).upper(), name)


@pytest.mark.parametrize(("guide", "spelling"), [
    ("README.md", str), ("docs/python.md", str), ("docs/typescript.md", _camel)])
def test_the_method_tables_name_every_method(guide: str, spelling: Callable[[str], str]) -> None:
    table = [line for line in (REPO / guide).read_text(encoding="utf-8").splitlines() if line.startswith("| ")]
    named = set(re.findall(r"`(\w+)", "\n".join(table)))
    assert {spelling(name) for name in _public_methods()} - named == set()


def test_the_python_guide_shows_every_option_of_the_signatures_it_spells_out() -> None:
    guide = (REPO / "docs" / "python.md").read_text(encoding="utf-8")
    shown = re.findall(r"`(\w+)\(([^`]*)\)`", "\n".join(line for line in guide.splitlines() if line.startswith("| ")))
    checked = 0
    for name, arguments in shown:
        listed = {part.split("=")[0].strip(" *") for part in arguments.split(",") if part.strip()}
        if "..." in listed or not hasattr(scrawl.Scrawl, name):
            continue
        parameters = set(inspect.signature(getattr(scrawl.Scrawl, name)).parameters) - {"self", "idempotency_key"}
        assert listed - {"scrape_options"} == parameters - {"options"}, name
        checked += 1
    assert checked > 20


def test_the_wait_table_names_every_wait_helper_with_its_default() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    for name in (name for name in _public_methods() if name.startswith("wait_for_")):
        row = re.search(rf"^\| `{name}` / `{_camel(name)}` \|.*\| (\d+) s \|$", readme, re.MULTILINE)
        assert row and float(row.group(1)) == inspect.signature(getattr(scrawl.Scrawl, name)).parameters["timeout"].default


def test_the_readme_lists_every_command_and_every_keyed_submit() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    usage = readme[readme.index("## Usage"):readme.index("Method signatures and options")]
    commands = next(action.choices for action in build_parser()._actions if isinstance(action, argparse._SubParsersAction))
    assert {name for name in commands if not re.search(rf"`{name}[` ]", usage)} == set()
    operations = json.loads((REPO / "coverage.json").read_text(encoding="utf-8"))["operations"].values()
    keyed = {row["python"] for row in operations if "excluded" not in row and row["sends"].get("idempotency_key")}
    said = re.search(r"^Submits that start work \((.*?)\)", readme, re.MULTILINE | re.DOTALL)
    assert said and set(re.findall(r"`(\w+)`", said.group(1))) == keyed


@pytest.mark.parametrize("name", ["LICENSE", "NOTICE"])
def test_packaged_license_files_match_the_repository(name: str) -> None:
    root = (REPO / name).read_bytes()
    assert (REPO / "python" / name).read_bytes() == root
    assert (REPO / "typescript" / name).read_bytes() == root


def test_the_notice_names_the_copyright_holder() -> None:
    assert "Copyright 2026 ApexAiOfficial" in (REPO / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License" in (REPO / "LICENSE").read_text(encoding="utf-8")


def test_examples_and_tests_use_reserved_domains_only() -> None:
    """Hosts in examples and tests are .example / .test / loopback / TEST-NET, never a real or private name."""
    allowed = re.compile(r"^(?:[a-z0-9-]+\.)*(?:example|test|localhost)$|^127\.0\.0\.1$|^\[::1\]$|^192\.0\.2\.\d+$")
    files = [*(REPO / "python").glob("examples/*.py"), *(REPO / "python").glob("tests/**/*.py"),
             *(REPO / "typescript").glob("examples/*.mjs"), *(REPO / "typescript").glob("test/**/*.js"),
             *(REPO / "typescript").glob("test/**/*.mts"), REPO / "tools" / "fake_apexapi.py"]
    # The destinations local fetch refuses, named only by the tests that prove it refuses them before connecting.
    refused = {"169.254.169.254", "[fe80::1]", "[fd00:ec2::254]", "[::ffff:169.254.169.254]",
               "metadata.google.internal", "metadata.google.internal.", "metadata"}
    refused_in = {"python/tests/test_local_fetch.py", "python/tests/test_cli.py", "typescript/test/local-fetch.test.js"}
    for file in files:
        name = str(file.relative_to(REPO))
        for netloc in re.findall(r"https?://([^/\s\"'`)]+)", file.read_text(encoding="utf-8")):
            host = netloc if netloc.startswith("[") and netloc.endswith("]") else re.sub(r":[^:\]]*$", "", netloc)
            if host in ("example.com",) or "$" in host or "{" in netloc:   # RFC 2606; template placeholders
                continue
            if name in refused_in and host.lower() in refused:
                continue
            assert allowed.match(host.lower()), f"{name}: {netloc}"


def test_no_build_output_or_virtualenv_is_tracked() -> None:
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".venv/", "build/", "dist/", "*.egg-info/", "node_modules/", ".env"):
        assert pattern in ignored
