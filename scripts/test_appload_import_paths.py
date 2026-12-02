"""Import paths: ``--app`` and ``--seed`` read by one reader, refused by name.

# hyper-test: unit

Run: uv run hyper-test appload_import_paths

``hyper setup --seed module:func`` was parsed inline in ``cli.py`` beside
``hyperdjango.appload``: a second ``:`` reader with its own default, and a
seed path naming nothing ended the command in a raw traceback after the
tables were created. ``appload.split_import_path`` is now the one reader,
``load_callable`` loads the seed with ``load_app``'s refusals, and ``hyper
setup`` loads it before touching the database, exiting 2 with the path named.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import get_args

from hyperdjango.appload import (
    DEFAULT_SEED_FUNCTION,
    BadImportPath,
    ImportPath,
    NotCallable,
    load_callable,
    load_object,
    split_import_path,
    split_object_path,
)
from hyperdjango.auth.validators import MinLengthValidator
from hyperdjango.services_registry import get_service
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.settings import native_build_env
from hyperdjango.validation.core.special_types import ImportString
from hyperdjango.validation.core.validator import ValidationError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _refused(path: str) -> tuple[str, str]:
    try:
        load_callable(path, default=DEFAULT_SEED_FUNCTION)
    except (BadImportPath, NotCallable, ImportError, AttributeError) as exc:
        return type(exc).__name__, str(exc)
    return "", ""


def test_the_reader() -> None:
    for text, default, want in (
        ("app:app", "app", ImportPath("app", "app")),
        (
            "services.rest_api.app:app",
            "app",
            ImportPath("services.rest_api.app", "app"),
        ),
        ("seed", "run", ImportPath("seed", "run")),
        ("pkg.seed:populate", "run", ImportPath("pkg.seed", "populate")),
    ):
        got = split_import_path(text, default=default)
        check(f"{text!r} reads as {want}", got == want, repr(got))
    for bad in ("", ":run", "seed:", "a:b:c", "my-app:app", "seed:run()", "seed:\n"):
        refused = False
        try:
            split_import_path(bad, default="run")
        except BadImportPath:
            refused = True
        check(f"{bad!r} is refused as an import path", refused)


def test_load_callable() -> None:
    fn = load_callable("os.path:join", default=DEFAULT_SEED_FUNCTION)
    check("a function loads", fn("a", "b") == "a/b")
    for path, kind in (
        ("no_such_module_xyz:run", "ModuleNotFoundError"),
        ("os.path:no_such_function", "AttributeError"),
        ("os:sep", "NotCallable"),
        ("seed:run:extra", "BadImportPath"),
    ):
        got, why = _refused(path)
        check(f"{path!r} is refused ({kind})", got == kind, f"{got}: {why}")


def test_the_registry_reads_through_it() -> None:
    service = get_service("rest_api")
    check(
        "a registry app path splits by the one reader",
        (service.module, service.attribute)
        == (split_import_path(service.app_path, default="app").module, "app"),
    )


def test_setup_refuses_a_bad_seed_before_the_database() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "setup",
            "--app",
            "services.hello.app:app",
            "--seed",
            "no_such_seed_module:run",
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path.home()),
            "HYPER_SECRET_KEY": "s" * 40,
            **native_build_env(),
        },
    )
    combined = result.stdout + result.stderr
    check("exits 2", result.returncode == 2, f"{result.returncode}: {combined[-400:]}")
    check(
        "names the seed path",
        "--seed" in combined and "no_such_seed_module" in combined,
        combined[-400:],
    )
    check("no traceback", "Traceback" not in combined, combined[-400:])


def _load_refusal(path: str) -> str:
    try:
        load_object(path)
    except (BadImportPath, ImportError, AttributeError) as exc:
        return type(exc).__name__
    return ""


def test_load_object() -> None:
    """The dotted spelling a setting writes, module:attribute, a module and a
    submodule its package has not imported -- one loader, the validators'
    and ImportString's."""
    check(
        "dotted path",
        split_object_path("hyperdjango.auth.validators.MinLengthValidator")
        == ImportPath("hyperdjango.auth.validators", "MinLengthValidator"),
    )
    check(
        "a dotted path loads its object",
        load_object("hyperdjango.auth.validators.MinLengthValidator")
        is MinLengthValidator,
    )
    check(
        "module:attribute loads its object",
        load_object("hyperdjango.auth.validators:MinLengthValidator")
        is MinLengthValidator,
    )
    check("a single name is the module", load_object("json") is json)
    check("a dotted module", load_object("os.path") is os.path)
    check(
        "a submodule not yet imported",
        load_object("xml.dom.minidom").__name__ == "xml.dom.minidom",
    )
    check(
        "a missing attribute is AttributeError",
        _load_refusal("hyperdjango.auth.validators.NoSuch") == "AttributeError",
        _load_refusal("hyperdjango.auth.validators.NoSuch"),
    )
    check(
        "a missing module is ImportError",
        _load_refusal("hyper_no_such_module_9f.Thing")
        in ("ImportError", "ModuleNotFoundError"),
        _load_refusal("hyper_no_such_module_9f.Thing"),
    )
    for bad in ("", "a..b", "a.b:c:d", "1x.y", "a.b-c"):
        check(
            f"{bad!r} is no path",
            _load_refusal(bad) == "BadImportPath",
            _load_refusal(bad),
        )
    imported = get_args(ImportString)[1]
    check(
        "ImportString loads through it",
        imported.validate("hyperdjango.auth.validators:MinLengthValidator")
        is MinLengthValidator,
    )
    try:
        imported.validate("hyperdjango.auth.validators.NoSuch", "target")
        refused = False
    except ValidationError:
        refused = True
    check("ImportString refuses a missing name", refused)


def main() -> bool:
    test_the_reader()
    test_load_callable()
    test_load_object()
    test_the_registry_reads_through_it()
    test_setup_refuses_a_bad_seed_before_the_database()
    return finish()


if __name__ == "__main__":
    run_main(main)
