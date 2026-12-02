"""The job engine's pages' examples, read from the pages themselves.

A page prints a complete example as fenced ``python`` blocks, each under an
``<!-- <marker>: <path> -->`` comment naming the file of the example it is
(``<!-- dags-example: etl/jobs.py -->``). A test reads those blocks from the
page -- never a copy -- with :class:`ExamplePage`, writes them as packages under its
``tmp_path`` with :class:`ExamplePackages` (the ``example`` fixture in
``conftest.py``), imports them and runs them. So an API change that breaks a
page's example breaks its test first.

Blocks without a marker -- another tool's code shown for comparison, a
fragment of a signature -- are not files of the example and are not read.
"""

from __future__ import annotations

import importlib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

import pytest
from hyperdjango.jobs.assets import asset_registry
from hyperdjango.jobs.dags import dag_registry
from hyperdjango.jobs.registry import registry
from hyperdjango.jobs.stored_results import result_stores

#: The engine's reference pages (services/pyjobby/docs/).
DOCS = Path(__file__).resolve().parents[2] / "docs"
#: The platform's pages (docs/).
REPO_DOCS = Path(__file__).resolve().parents[4] / "docs"


@dataclass(frozen=True, slots=True)
class ExamplePage:
    """A page whose fenced blocks under ``<!-- <marker>: <path> -->`` are
    the files of its example."""

    path: Path
    marker: str

    def files(self) -> dict[str, str]:
        """The example's files, by path, as the page prints them."""
        pattern = re.compile(
            rf"<!-- {self.marker}: ([\w/]+\.py) -->\n```python\n(.*?)\n```", re.DOTALL
        )
        return dict(pattern.findall(self.path.read_text(encoding="utf-8")))


@dataclass(slots=True)
class ExamplePackages:
    """Writes a page's files as packages under ``root`` (on ``sys.path``),
    and forgets afterwards every job, DAG, asset and result store they
    declared -- so the next test, or a re-import, declares them afresh."""

    root: Path
    monkeypatch: pytest.MonkeyPatch
    #: module name -> the file it was written from
    written: dict[str, str] = field(default_factory=dict)
    #: the result stores declared before any example was imported
    stores_before: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        self.monkeypatch.syspath_prepend(str(self.root))
        self.stores_before = frozenset(result_stores.names())

    def install(self, files: dict[str, str]) -> None:
        """Write ``files`` (path -> source), each directory a package, and
        drop any module of theirs an earlier import left in ``sys.modules``."""
        for path, source in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            (target.parent / "__init__.py").touch()
            target.write_text(source + "\n")
            module = path.removesuffix(".py").replace("/", ".")
            self.written[module] = path
            self.monkeypatch.delitem(sys.modules, module, raising=False)
            self.monkeypatch.delitem(sys.modules, module.split(".")[0], raising=False)

    def forget(self) -> None:
        """Forget what the written modules declared."""
        for module in self.written:
            registry.forget_module(module)
            dag_registry.forget_module(module)
            asset_registry.forget_module(module)
        for name in set(result_stores.names()) - self.stores_before:
            result_stores.unregister(name)


def import_example(name: str) -> ModuleType:
    """The example module ``name``, imported from the package just written."""
    return importlib.import_module(name)
