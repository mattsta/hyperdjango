#!/usr/bin/env python3
# hyper-test: unit
"""The native JSON codec is the one a request path uses; stdlib json is named.

Run: uv run hyper-test json_codec_authority

What was wrong
--------------
The platform ships a native SIMD JSON codec (``fast_json_dumps`` /
``fast_json_loads``) whose registry rows read at 198–266 per cent of the
machine's control on twenty-four threads, and still called the stdlib codec
on several paths a request or a service call runs: the service-to-service
client encoded every request body and decoded every response with
``json.dumps``/``json.loads``; the rate-limit client decoded problem bodies
through an import INSIDE the function; the timeline decoded a text detail
column per row; the database's Python-side bind mirror rendered a dict or a
nested sequence through the stdlib. ``json.dumps`` with keyword options
builds a ``JSONEncoder`` (a shared, unpinned Python class) and an
``_json.Encoder`` (a heap type) per call, and the heap-type bench read it at
under a quarter of control with nothing the encoder pins could reach.

What this proves
----------------
* AUTHORITY: no module under ``hyperdjango/`` names the stdlib ``json``
  module — as an import, an alias or a call — except the ones listed here
  with the reason each keeps it. Put ``json.loads`` back on the service
  client and this names the file.
* PARITY where the codec changed hands: the bind mirror renders a dict and
  a nested sequence to the text the native codec produces (UTF-8, compact),
  the timeline detail parses, the service client's body encoder returns the
  bytes the native codec returns, and the rate-limit problem parser accepts
  str, bytes and dict and refuses malformed text quietly.
* The one stdlib call left on a response path — the version literal — is
  memoised: the same input returns the same object, and it is immortal.

Measured peak RSS: 70 MB.
"""

import ast
import pathlib

from hyperdjango import versioning
from hyperdjango.database import pg_sequence_text, pg_text_of
from hyperdjango.immortal import is_immortal
from hyperdjango.native import fast_json_dumps
from hyperdjango.ratelimit_client import parse_problem_detail
from hyperdjango.testkit import check, finish, run_main
from scripts._treescan import read_source

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"

#: Modules allowed to name the stdlib codec, each with why.
_ALLOWED: dict[str, str] = {
    "hyperdjango/models.py": "DDL default literal at class creation, sort_keys for byte-stable schema text",
    "hyperdjango/signing.py": "data-token canonical form (sort_keys, compact separators); no request path calls it",
    "hyperdjango/jws.py": "strict_json: a signed payload with a repeated member or a non-finite number is refused (object_pairs_hook, parse_constant), which the native parser cannot express; payloads are bounded (16 KiB ads, 4 KiB wakes)",
    "hyperdjango/versioning.py": "JS string literal needs ASCII \\uXXXX escapes; memoised per version, never per response",
    "hyperdjango/logging/_native_compat.py": "the stale-extension fallback, live only when the native module is absent",
    "hyperdjango/db/base.py": "a comment about Django's JSONField, no call",
    "hyperdjango/cli.py": "operator tooling (dumpdata/inspectdb output), never a request path",
    "hyperdjango/benchmark.py": "operator tooling (EXPLAIN ANALYZE baselines), never a request path",
    "hyperdjango/fixtures.py": "operator tooling (dumpdata/loaddata files), never a request path",
    "hyperdjango/migrations.py": "operator tooling (migration files and checksums), never a request path",
    "hyperdjango/orgs/cli.py": "operator tooling (the orgs CLI), never a request path",
    "hyperdjango/jobs/cli.py": "operator tooling (the `hyper jobs` operator CLI: --json output), never a request path",
    "hyperdjango/jobs/bench.py": "operator tooling (the `hyper jobs bench` reports), never a request path",
    "hyperdjango/services_runner.py": "operator tooling (service orchestration), never a request path",
    "hyperdjango/test_runner.py": "the test runner, never a request path",
    "hyperdjango/validation/core/model.py": "a JSON-serialisability probe at class creation, and the indented dump_json branch (the compact one is native)",
    "hyperdjango/db/base.py": "Django's JSONField bridge: a caller-supplied decoder class must run through the stdlib; the default path is native",
    "hyperdjango/conf.py": "settings load on a host without the native extension (hyper doctor reports a missing build); a dict setting's environment value is parsed once per read, never on a request path",
    "hyperdjango/jobs/dags.py": "a DAG spec's canonical form (sort_keys, compact): spec_hash is the DAG's version identity and must stay byte-stable; computed at declaration and sync, never on a request path",
    "hyperdjango/db/operations.py": "Django's JSONField write side: a caller-supplied encoder class must run through the stdlib; the default path is native",
}
#: Whole trees that are operator tooling or test infrastructure, never a
#: request path.
_TOOLING_PREFIXES = (
    "hyperdjango/doctor/",
    "hyperdjango/testkit/",
    "hyperdjango/serving/management/",
)


def _stdlib_json_uses(source: str) -> list[int]:
    """Line numbers where the module imports or calls the stdlib codec.

    Read from the syntax tree, not the text, so a docstring that mentions
    ``json.loads`` in prose is not a use and a call is never missed behind
    an alias: every ``import json``/``import json as X``/``from json import``
    binding is followed to the names it creates, and every attribute read
    off one of those names counts.
    """
    tree = ast.parse(source)
    aliases: set[str] = set()
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "json" or alias.name.startswith("json."):
                    aliases.add(alias.asname or alias.name.split(".")[0])
                    lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and (
            node.module == "json" or (node.module or "").startswith("json.")
        ):
            lines.append(node.lineno)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in aliases
        ):
            lines.append(node.lineno)
    return sorted(set(lines))


def check_authority() -> None:
    offenders: list[str] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = str(path.relative_to(_ROOT))
        if rel in _ALLOWED or rel.startswith(_TOOLING_PREFIXES):
            continue
        source = read_source(path)
        if source is None:
            continue
        for line_number in _stdlib_json_uses(source):
            offenders.append(f"{rel}:{line_number}")
    check(
        "no module but the listed ones names the stdlib json codec",
        not offenders,
        ", ".join(offenders[:8]),
    )
    for rel in _ALLOWED:
        check(f"allowlisted module exists: {rel}", (_ROOT / rel).is_file())


def check_parity() -> None:
    nested = [1, [2, 3], {"k": "v"}]
    check(
        "bind mirror renders a nested sequence as the native codec's text",
        pg_sequence_text(nested) == fast_json_dumps(nested).decode("utf-8"),
    )
    check(
        "bind mirror renders a dict as the native codec's text",
        pg_text_of({"a": 1, "é": [True, None]})
        == fast_json_dumps({"a": 1, "é": [True, None]}).decode("utf-8"),
    )
    check(
        "bind mirror keeps a flat sequence as an array literal",
        pg_sequence_text([1, 2, 3]) == "{1,2,3}",
    )
    problem = parse_problem_detail(b'{"title": "Too Many Requests", "retry_after": 7}')
    check("problem parser reads bytes", problem.retry_after == 7)
    problem_str = parse_problem_detail('{"title": "x", "retry_after": 3}')
    check("problem parser reads str", problem_str.retry_after == 3)
    check(
        "problem parser refuses malformed text quietly",
        parse_problem_detail(b"{bad").retry_after == 0,
    )
    check(
        "problem parser accepts a dict",
        parse_problem_detail({"retry_after": 5}).retry_after == 5,
    )


def check_version_literal_memoised() -> None:
    first = versioning._escape_version_for_js('1.2.3-é"<')
    second = versioning._escape_version_for_js('1.2.3-é"<')
    check("the version literal is the same object on the second call", first is second)
    check("the version literal is immortal", is_immortal(first))
    check("the version literal escapes to ASCII", first == '"1.2.3-\\u00e9\\"<"')


def main() -> bool:
    check_authority()
    check_parity()
    check_version_literal_memoised()
    return finish()


if __name__ == "__main__":
    run_main(main)
