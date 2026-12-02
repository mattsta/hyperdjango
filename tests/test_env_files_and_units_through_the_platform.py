"""Gate: env files go through ``hyperdjango.envfile``; systemd units through ``services_systemd.render_unit``.

Env files. The platform carried five ``KEY=value`` codecs and no two agreed:
``services_systemd._env_line`` quoted and escaped, ``services_runner``'s
``write_env_file`` and ``systemd._render_env_file`` wrote raw values,
``services_runner.read_env_file`` kept the quotes and ``conf._parse_env_file``
stripped them but kept the escapes (and ``secrets_run`` had a sixth writer). A
secret the installer quoted reached ``hyper pager-oncall`` with literal quote
marks in it. ``hyperdjango.envfile`` (systemd's ``EnvironmentFile`` grammar,
lossless or refused by name) is now the one codec. Refused outside it:

* a function named like an env-file codec (``read_env_file``,
  ``_env_line``, ``_format_env_value``, ``_parse_env_file`` ...);
* splitting text lines on ``=`` (``.partition("=")`` / ``.split("=", 1)``
  inside a loop over ``splitlines()``/``readlines()`` or an open file) in
  ``hyperdjango/`` and ``services/``.

Units. ``hyper systemd install`` kept its own unit template beside
``hyper service install``'s generator: an unquoted EnvironmentFile, four
hardening lines to seven, a hard-coded ``postgresql.service`` and no readiness
gate. ``services_systemd.render_unit`` is now the one generator. Refused
outside ``hyperdjango/services_systemd.py``: a string (not a docstring) in
``hyperdjango/`` or ``services/`` holding unit-file text -- ``[Service]``,
``ExecStart=``, ``WantedBy=``, ``NoNewPrivileges=``.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ENV_OWNER = "hyperdjango/envfile.py"
_UNIT_OWNER = "hyperdjango/services_systemd.py"
_THIS = "tests/test_env_files_and_units_through_the_platform.py"

#: Every tree a codec could be re-written in (the name rule).
_NAME_ROOTS = ("hyperdjango", "services", "scripts", "tests", "benchmarks")
#: Shipped trees (the line-splitting and unit-text rules). Tests and scripts
#: read unit files back line by line to assert on them, which is not a codec.
_SHIPPED_ROOTS = ("hyperdjango", "services")

_CODEC_NAME = re.compile(
    r"^_?(read|write|render|parse|load|format)_env_?(file|line|value)s?(_from_text)?$"
    r"|^_?env_line$"
)
_UNIT_TEXT = ("[Service]", "ExecStart=", "WantedBy=", "NoNewPrivileges=")


def _is_eq_split(node: ast.AST) -> bool:
    """``x.partition("=")`` or ``x.split("=", 1)``."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr not in ("partition", "split") or not node.args:
        return False
    first = node.args[0]
    return isinstance(first, ast.Constant) and first.value == "="


def _file_handles(func: ast.AST) -> set[str]:
    """Names bound by ``with open(...) as name`` / ``with p.open(...) as name``."""
    names: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and isinstance(item.optional_vars, ast.Name)
                    and (
                        (isinstance(call.func, ast.Name) and call.func.id == "open")
                        or (
                            isinstance(call.func, ast.Attribute)
                            and call.func.attr == "open"
                        )
                    )
                ):
                    names.add(item.optional_vars.id)
    return names


def _reads_lines(loop: ast.For, handles: set[str]) -> bool:
    text = ast.unparse(loop.iter)
    if "splitlines" in text or "readlines" in text:
        return True
    return any(isinstance(n, ast.Name) and n.id in handles for n in ast.walk(loop.iter))


def _in_loop_body(loop: ast.For) -> list[ast.AST]:
    """Every node of ``loop``'s body, not descending into a nested loop: a
    split inside ``for pair in line.split(",")`` parses the pairs of one line
    (a label set, a cookie), not the lines of a file."""
    out: list[ast.AST] = []
    stack: list[ast.AST] = [*loop.body]
    while stack:
        node = stack.pop()
        out.append(node)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def _docstrings(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                ids.add(id(body[0].value))
    return ids


def violations_in(source: str, label: str, *, shipped_tree: bool) -> list[str]:
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and label != _ENV_OWNER
            and _CODEC_NAME.match(node.name)
        ):
            found.append(f"{label}:{node.lineno}: def {node.name} (an env-file codec)")
    if not shipped_tree:
        return found
    if label != _ENV_OWNER:
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            handles = _file_handles(func)
            for loop in ast.walk(func):
                if isinstance(loop, ast.For) and _reads_lines(loop, handles):
                    for call in _in_loop_body(loop):
                        if _is_eq_split(call):
                            found.append(
                                f"{label}:{call.lineno}: KEY=value lines split by "
                                "hand (read them with hyperdjango.envfile)"
                            )
    if label != _UNIT_OWNER:
        docs = _docstrings(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docs
                and any(marker in node.value for marker in _UNIT_TEXT)
            ):
                found.append(
                    f"{label}:{node.lineno}: systemd unit text outside "
                    "services_systemd.render_unit"
                )
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _NAME_ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            if relative == _THIS:
                continue  # plants every shape in its detector test
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, relative, shipped_tree=root in _SHIPPED_ROOTS)
    return out


def test_the_gate_refuses_a_hand_rolled_codec_and_unit() -> None:
    reader = (
        "def load(path):\n"
        "    out = {}\n"
        "    for raw in path.read_text().splitlines():\n"
        "        k, _, v = raw.partition('=')\n"
        "        out[k] = v\n"
        "    return out\n"
    )
    assert violations_in(reader, "a.py", shipped_tree=True), "a line reader"
    handle = (
        "def load(path):\n"
        "    with open(path) as f:\n"
        "        for line in f:\n"
        "            k, v = line.split('=', 1)\n"
    )
    assert violations_in(handle, "b.py", shipped_tree=True), "a file loop"
    assert violations_in("def _env_line(k, v):\n    pass\n", "c.py", shipped_tree=False)
    assert violations_in(
        "def write_env_file(p, v):\n    pass\n", "d.py", shipped_tree=False
    )
    unit = "TEMPLATE = '[Service]\\nExecStart={python}\\n'\n"
    assert violations_in(unit, "e.py", shipped_tree=True), "a unit template"
    assert not violations_in(unit, _UNIT_OWNER, shipped_tree=True)
    assert not violations_in(reader, _ENV_OWNER, shipped_tree=True)
    cookie = (
        "def parse(header):\n"
        "    for part in header.split(';'):\n"
        "        k, _, v = part.partition('=')\n"
    )
    assert not violations_in(cookie, "f.py", shipped_tree=True), "not lines"
    doc = '"""Runs as ``ExecStart=`` under systemd."""\n'
    assert not violations_in(doc, "g.py", shipped_tree=True), "a docstring"


def test_env_files_and_units_go_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} env-file codec or unit generator copies. Read and write "
        "KEY=value files with hyperdjango.envfile (render_env_file / "
        "parse_env_file / write_env_file / read_env_file); render a systemd "
        "unit with hyperdjango.services_systemd.render_unit:\n" + "\n".join(found)
    )
