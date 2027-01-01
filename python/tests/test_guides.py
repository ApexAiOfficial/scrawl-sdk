"""Every Python example in the README and the guides runs, in page order, against the fake ApexAPI."""

from __future__ import annotations

import ast
import asyncio
import inspect
import re
from pathlib import Path
from typing import Any

import pytest
from conftest import REPO

from scrawl import Scrawl

GUIDES = ["README.md", "docs/quickstart.md", "docs/python.md", "python/README.md"]
# Values the guides' prose leaves to the reader.
GIVEN = {"dataset_id": "ds-1", "job_id": "job-1", "url": "https://shop.example/products/lamp"}


def _blocks(guide: str) -> list[tuple[int, str]]:
    """Each ``python`` block of a guide: (the line it starts on, its code)."""
    text = (REPO / guide).read_text(encoding="utf-8")
    return [(text.count("\n", 0, match.start(1)) + 1, match.group(1))
            for match in re.finditer(r"^```python\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)]


def _run(guide: str, line: int, code: str, names: dict[str, Any]) -> None:
    """Run one block as a reader would: top-level ``await`` allowed, line numbers those of the guide."""
    compiled = compile("\n" * (line - 1) + code, guide, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    result = eval(compiled, names)                      # the repository's own examples
    if inspect.iscoroutine(result):
        asyncio.run(result)


@pytest.mark.parametrize("guide", GUIDES)
def test_a_guides_python_examples_run(guide: str, fake_api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fake_apexapi import API_KEY

    base_url, fake = fake_api
    monkeypatch.setenv("SCRAWL_BASE_URL", base_url)
    monkeypatch.setenv("SCRAWL_API_KEY", API_KEY)
    monkeypatch.chdir(tmp_path)
    blocks = _blocks(guide)
    assert blocks, f"{guide} has no Python example"
    names: dict[str, Any] = {"__name__": "__main__", **GIVEN}
    for line, code in blocks:
        with Scrawl() as client:
            names["client"] = client
            _run(guide, line, code, names)
    assert fake.problems == []
    if guide == "README.md":
        # The dataset example's calls come after its status check: each one was made, none was skipped.
        routes = {entry["route"] for entry in fake.requests}
        assert {"GET /v1/datasets/{dataset_id}/fields", "GET /v1/datasets/{dataset_id}/diff",
                "POST /v1/datasets/{dataset_id}/active-version", "POST /v1/search"} <= routes
