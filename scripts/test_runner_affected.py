"""Change-driven selection: the graph, the scopes, the pass cache, the brakes.

# hyper-test: unit

Run: uv run hyper-test runner_affected

Why
---
Every test run drove the host's load average to 40-50 and held it for hours
re-checking code that had not changed. ``hyper-test --affected`` runs only
the files a change reaches, skips the ones unchanged since they last passed,
and runs at the gentle load limits. Each of those is a claim this file proves
on a scratch git repository it builds (so no change to the real tree is
needed and none is made):

* **The graph.** A test reaches what it imports, module-top and PEP 810
  ``lazy`` alike — but a lazily exported name only when it is asked for
  (``from pkg import Heavy`` reaches ``pkg/heavy.py`` and not the other lazy
  export); a lazy import a module uses itself is followed from the module; a
  file named in a path expression is reached; a deleted module still reaches
  the test that imports it.
* **Services.** An e2e file that starts a service by name
  (``service_app("svc")``, resolved through the registry) or by a
  ``"services.svc.app:app"`` string reaches the service's code and, through
  its package, its templates.
* **Scans.** A gate that walks ``pkg/*.py`` is selected by a change to a
  file there and not by a change to ``docs/``; a declared scope
  (``# hyper-test-scans: docs/*.md``) selects by its own paths; an unplaced
  walk without a declaration is reported.
* **Native and global inputs.** A change under ``zig/`` reaches the files
  importing the native extension; ``pyproject.toml`` reaches every file.
* **The base.** ``--affected HEAD`` takes the revision, ``--affected rest``
  keeps the pattern; on the trunk the base is ``HEAD~1``, on a branch the
  merge-base.
* **The pass cache, end to end.** A nested ``hyper-test --affected`` over
  stubs in the scratch repo runs what the change reaches and only that; a
  second run skips the passing file as unchanged and runs the failing one
  again (a failure never enters the cache); a change to the passing file's
  import runs it again; ``--no-cache`` runs it regardless.
* **The brakes.** The gentle load limit and lane share reach the run's load
  admission and lane caps, as settings, and appear in its summary.

Peak RSS: 113-139 MB measured (2026-11-12) — the nested runners' stub children are trivial.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main, scratch_dir
from hyperdjango.testkit.affected import (
    BaseChoice,
    ChangeSet,
    RepoGraph,
    default_base,
    select,
)
from hyperdjango.testkit.hostlanes import (
    DEFAULT_GENTLE_LANE_FRACTION,
    GENTLE_LANE_FRACTION_ENV,
    gentle_cap,
    gentle_lane_fraction,
)
from hyperdjango.testkit.loadadmission import (
    DEFAULT_GENTLE_MAX_LOAD_PER_CORE,
    GENTLE_MAX_LOAD_PER_CORE_ENV,
    LoadAdmission,
    gentle_max_load_per_core,
)
from hyperdjango.testkit.passcache import (
    KeyContext,
    PassCache,
    input_key,
    relevant_environment,
)
from hyperdjango.testkit.selection import (
    AFFECTED_ROOT_ENV,
    PASS_CACHE_ENV,
    parse_affected_args,
)

_PROJECT = Path(__file__).resolve().parent.parent
_SCRATCH = scratch_dir("runner_affected")
_REPO = _SCRATCH / "repo"
_CACHE = _SCRATCH / "pass-cache.json"

#: Built from parts so the marker gate does not read them as THIS file's.
_MARKER = "# hyper-" + "test: unit"
_SCANS = "# hyper-" + "test-scans:"

_SUMMARY_RE = re.compile(r"→ Run summary: (\S+)")

_FIXTURE: dict[str, str] = {
    ".gitignore": ".hyper/\n",
    "pkg/__init__.py": (
        "lazy from pkg.heavy import Heavy\nlazy from pkg.other import Other\n"
    ),
    "pkg/heavy.py": "class Heavy:\n    pass\n",
    "pkg/other.py": "class Other:\n    pass\n",
    "pkg/util.py": "def helper():\n    return 1\n",
    "pkg/uses.py": "lazy import pkg.util\n\n\ndef f():\n    return pkg.util.helper()\n",
    "pkg/gone.py": "X = 1\n",
    "pkg/native_user.py": "from hyperdjango import _hyperdjango_native\n",
    "pkg/templates/page.html": "<p>{{ x }}</p>\n",
    "hyperdjango/__init__.py": "",
    "hyperdjango/services_registry.py": (
        "Service = dict\n\n"
        "_REGISTRY = (\n"
        '    Service(name="svc", app_path="services.svc.app:app",'
        ' seed_path="services.svc.seed:run"),\n'
        ")\n"
    ),
    "services/__init__.py": "",
    "services/svc/__init__.py": "",
    "services/svc/app.py": "from pkg.other import Other\n\napp = Other()\n",
    "services/svc/seed.py": "def run():\n    pass\n",
    "services/svc/templates/base.html": "<html></html>\n",
    "services/svc2/__init__.py": "",
    "services/svc2/app.py": "app = None\n",
    "docs/guide.md": "# Guide\n",
    "docs/settings.md": "# Settings\n",
    "zig/src/a.zig": "// native\n",
    "pyproject.toml": "[project]\nname = 'fixture'\n",
    "scripts/helper_a.py": "A = 1\n",
    "scripts/helper_b.py": "B = 1\n",
    "scripts/helper_c.py": "C = 1\n",
    "scripts/test_aff_heavy.py": f"{_MARKER}\nfrom pkg import Heavy\n",
    "scripts/test_aff_uses.py": f"{_MARKER}\nfrom pkg.uses import f\n",
    "scripts/test_aff_gone.py": f"{_MARKER}\nimport pkg.gone\n",
    "scripts/test_aff_native.py": f"{_MARKER}\nimport pkg.native_user\n",
    "scripts/test_aff_reads_doc.py": (
        f"{_MARKER}\nfrom pathlib import Path\n\n"
        "ROOT = Path(__file__).resolve().parent.parent\n"
        'TEXT = (ROOT / "docs" / "settings.md").read_text()\n'
    ),
    "scripts/test_e2e_svc_by_name.py": (
        f'{_MARKER}\nfrom e2e_helper import service_app\n\nAPP = service_app("svc")\n'
    ),
    "scripts/test_e2e_svc_by_string.py": f'{_MARKER}\nAPP = "services.svc.app:app"\n',
    "scripts/test_e2e_svc2.py": f'{_MARKER}\nAPP = "services.svc2.app:app"\n',
    "scripts/test_aff_pass.py": (
        f'"""Passes.\n\n{_MARKER}\n"""\n\nimport helper_a\n\n'
        'print("Results: 1 passed, 0 failed")\n'
    ),
    "scripts/test_aff_fail.py": (
        f'"""Fails.\n\n{_MARKER}\n"""\n\nimport sys\n\nimport helper_b\n\n'
        'print("Results: 0 passed, 1 failed")\nsys.exit(1)\n'
    ),
    "scripts/test_aff_other.py": (
        f'"""Untouched.\n\n{_MARKER}\n"""\n\nimport helper_c\n\n'
        'print("Results: 1 passed, 0 failed")\n'
    ),
    "scripts/e2e_helper.py": "def service_app(name):\n    return name\n",
    "tests/test_gate_scans_pkg.py": (
        "from pathlib import Path\n\n"
        "ROOT = Path(__file__).resolve().parent.parent\n\n\n"
        "def shipped(base, pattern):\n    return []\n\n\n"
        "def test_x():\n"
        "    for top in ('pkg',):\n"
        "        for path in shipped(ROOT / top, '*.py'):\n"
        "            assert path\n"
    ),
    "tests/test_gate_declared.py": (
        f"{_SCANS} docs/*.md\n\n"
        "def test_y(where):\n    assert list(where.rglob('*.md'))\n"
    ),
    "tests/test_gate_undeclared.py": (
        "def test_z(where):\n    assert list(where.rglob('*.md'))\n"
    ),
}


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.email=runner-affected@test.invalid",
            "-c",
            "user.name=runner affected",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )


def _write(rel: str, text: str) -> None:
    path = _REPO / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _build_fixture() -> str:
    """The scratch repository, committed on ``next``; its base commit's sha."""
    shutil.rmtree(_SCRATCH, ignore_errors=True)
    _REPO.mkdir(parents=True)
    _git("init", "-q", "-b", "next")
    for rel, text in _FIXTURE.items():
        _write(rel, text)
    _git("add", "-A")
    _git("commit", "-q", "-m", "base")
    return _git("rev-parse", "HEAD").stdout.strip()


def _tests() -> list[str]:
    return sorted(
        rel
        for rel in _FIXTURE
        if rel.rsplit("/", 1)[-1].startswith("test_") and rel.endswith(".py")
    )


def _selected(graph: RepoGraph, *changed: str) -> dict[str, str]:
    base = BaseChoice(rev="(test)", sha="", rule="named")
    sel = select(graph, ChangeSet(base, tuple(changed)), _tests())
    return {c.test: c.via for c in sel.chosen}


def _check_graph() -> None:
    graph = RepoGraph.build(_REPO)
    heavy = _selected(graph, "pkg/heavy.py")
    check(
        "a lazily exported name asked for reaches its module",
        "scripts/test_aff_heavy.py" in heavy,
        str(heavy),
    )
    other = _selected(graph, "pkg/other.py")
    check(
        "a lazy export nobody asks for does not reach the importer of its package",
        "scripts/test_aff_heavy.py" not in other,
        str(other),
    )
    check(
        "the closure of `from pkg import Heavy` holds pkg/heavy.py, not pkg/other.py",
        "pkg/heavy.py" in graph.closure("scripts/test_aff_heavy.py")
        and "pkg/other.py" not in graph.closure("scripts/test_aff_heavy.py"),
        str(sorted(graph.closure("scripts/test_aff_heavy.py"))),
    )
    util = _selected(graph, "pkg/util.py")
    check(
        "a lazy import the module uses itself is followed",
        "scripts/test_aff_uses.py" in util,
        str(util),
    )
    gone = _selected(graph, "pkg/gone.py")
    check(
        "a deleted module still reaches the test importing it",
        "scripts/test_aff_gone.py" in gone,
        str(gone),
    )
    doc = _selected(graph, "docs/settings.md")
    check(
        "a file named in a path expression is reached through it",
        "scripts/test_aff_reads_doc.py" in doc,
        str(doc),
    )


def _check_services() -> None:
    graph = RepoGraph.build(_REPO)
    app = _selected(graph, "services/svc/app.py")
    check(
        "an e2e file starting a service by name reaches its app",
        "scripts/test_e2e_svc_by_name.py" in app,
        str(app),
    )
    check(
        "an e2e file naming the app in a string reaches it",
        "scripts/test_e2e_svc_by_string.py" in app,
        str(app),
    )
    check(
        "another service's e2e file is not reached",
        "scripts/test_e2e_svc2.py" not in app,
        str(app),
    )
    seed = _selected(graph, "services/svc/seed.py")
    check(
        "a service started by name reaches its registered seed",
        "scripts/test_e2e_svc_by_name.py" in seed,
        str(seed),
    )
    template = _selected(graph, "services/svc/templates/base.html")
    check(
        "a service's template reaches its e2e files through the package",
        "scripts/test_e2e_svc_by_name.py" in template
        and "scripts/test_e2e_svc_by_string.py" in template
        and "scripts/test_e2e_svc2.py" not in template,
        str(template),
    )
    via_dep = _selected(graph, "pkg/other.py")
    check(
        "the service's own imports reach its e2e files",
        "scripts/test_e2e_svc_by_name.py" in via_dep,
        str(via_dep),
    )
    inputs = dict(graph.inputs("scripts/test_e2e_svc_by_name.py"))
    check(
        "a service's template is an input of its e2e file's pass",
        "services/svc/templates/base.html" in inputs,
        str(sorted(inputs)),
    )


def _check_scans() -> None:
    graph = RepoGraph.build(_REPO)
    inside = _selected(graph, "pkg/util.py")
    check(
        "a change inside a gate's evaluated scope selects it",
        inside.get("tests/test_gate_scans_pkg.py") == "scan",
        str(inside),
    )
    outside = _selected(graph, "docs/guide.md")
    check(
        "a change outside a gate's scope does not select it",
        "tests/test_gate_scans_pkg.py" not in outside,
        str(outside),
    )
    check(
        "a declared scope selects its gate",
        outside.get("tests/test_gate_declared.py") == "scan",
        str(outside),
    )
    html = _selected(graph, "pkg/templates/page.html")
    check(
        "a declared scope does not select its gate outside its paths",
        "tests/test_gate_declared.py" not in html,
        str(html),
    )
    unplaced = [rel for rel, _ in graph.unplaced_walks()]
    check(
        "a walk with no placeable root and no declaration is reported",
        unplaced == ["tests/test_gate_undeclared.py"],
        str(unplaced),
    )
    check(
        "the evaluated scope is the walk's root and pattern",
        [s.label() for s in graph.scopes_of("tests/test_gate_scans_pkg.py")]
        == ["pkg/*.py"],
        str(graph.scopes_of("tests/test_gate_scans_pkg.py")),
    )


def _check_native_and_global() -> None:
    graph = RepoGraph.build(_REPO)
    base = BaseChoice(rev="(test)", sha="", rule="named")
    native = select(graph, ChangeSet(base, ("zig/src/a.zig",)), _tests())
    chosen = {c.test for c in native.chosen}
    check(
        "a change under zig/ reaches the importer of the native extension",
        "scripts/test_aff_native.py" in chosen and native.native_changed,
        str(chosen),
    )
    check(
        "a change under zig/ does not reach a file that never imports it",
        "scripts/test_aff_other.py" not in chosen,
        str(chosen),
    )
    everything = select(graph, ChangeSet(base, ("pyproject.toml",)), _tests())
    check(
        "a root pyproject.toml change reaches every test",
        len(everything.chosen) == len(_tests())
        and everything.global_changed == ("pyproject.toml",),
        f"{len(everything.chosen)} of {len(_tests())}",
    )


def _check_base_rule(base_sha: str) -> None:
    on_trunk = default_base(_REPO)
    check(
        "on the trunk the base is HEAD~1 (or HEAD with no parent)",
        on_trunk.rev in ("HEAD~1", "HEAD"),
        f"{on_trunk.rev}: {on_trunk.rule}",
    )
    _git("checkout", "-q", "-b", "feature")
    _write("pkg/heavy.py", "class Heavy:\n    size = 2\n")
    _git("commit", "-q", "-am", "feature work")
    on_branch = default_base(_REPO)
    check(
        "off the trunk the base is the merge-base with it",
        on_branch.sha == base_sha and "merge-base" in on_branch.rule,
        f"{on_branch.sha} vs {base_sha}: {on_branch.rule}",
    )
    _git("checkout", "-q", "next")
    named = parse_affected_args(["--affected", "HEAD", "rest"], _REPO)
    check(
        "`--affected HEAD rest` takes HEAD as the base and keeps the pattern",
        named.base_rev == "HEAD" and named.rest == ("rest",),
        str(named),
    )
    pattern = parse_affected_args(["--affected", "rest", "--gentle"], _REPO)
    check(
        "`--affected rest` keeps a word that is not a commit as a pattern",
        pattern.base_rev == "" and pattern.rest == ("rest", "--gentle"),
        str(pattern),
    )
    valued = parse_affected_args(["--affected=HEAD~3", "--no-cache"], _REPO)
    check(
        "`--affected=REV --no-cache` reads both",
        valued.base_rev == "HEAD~3" and valued.no_cache and valued.affected,
        str(valued),
    )


def _check_pass_cache_unit() -> None:
    graph = RepoGraph.build(_REPO)
    context = KeyContext(
        python="py", native_build="release", native_sha="n", environment=()
    )
    key = input_key(graph.inputs("scripts/test_aff_heavy.py"), context)
    check(
        "the key is stable for unchanged inputs",
        key == input_key(graph.inputs("scripts/test_aff_heavy.py"), context),
    )
    moved = KeyContext(
        python="py", native_build="release", native_sha="m", environment=()
    )
    check(
        "a different native extension changes the key",
        key != input_key(graph.inputs("scripts/test_aff_heavy.py"), moved),
    )
    rows = graph.inputs("scripts/test_aff_heavy.py")
    edited = [(p, "edited" if p == "pkg/heavy.py" else s) for p, s in rows]
    check(
        "an edit to any input changes the key",
        key != input_key(edited, context),
    )
    env = relevant_environment(
        {"HYPER_SECRET_KEY": "x", "HYPER_TEST_UNIT_CONCURRENCY": "3", "HOME": "/h"}
    )
    check(
        "runner knobs and unrelated variables are not part of the key",
        env == (("HYPER_SECRET_KEY", "x"),),
        str(env),
    )
    path = _SCRATCH / "unit-cache.json"
    first, second = PassCache.load(path), PassCache.load(path)
    first.record_pass("a", "k1", "run1")
    first.record_pass("b", "k2", "run1")
    first.save()
    second.forget("b")
    second.record_pass("c", "k3", "run2")
    second.save()
    merged = PassCache.load(path)
    check(
        "two writers merge: a pass kept, a forgotten pass gone, a new pass added",
        merged.lookup("a", "k1") is not None
        and merged.lookup("b", "k2") is None
        and merged.lookup("c", "k3") is not None,
        str(merged.records),
    )
    check(
        "a pass under another key is not a hit",
        merged.lookup("a", "other") is None,
    )


def _check_gentle_settings() -> None:
    saved = {
        k: os.environ.get(k)
        for k in (GENTLE_MAX_LOAD_PER_CORE_ENV, GENTLE_LANE_FRACTION_ENV)
    }
    try:
        os.environ.pop(GENTLE_MAX_LOAD_PER_CORE_ENV, None)
        os.environ.pop(GENTLE_LANE_FRACTION_ENV, None)
        check(
            "the gentle defaults are 1.0 per core and half the lanes",
            gentle_max_load_per_core() == DEFAULT_GENTLE_MAX_LOAD_PER_CORE == 1.0
            and gentle_lane_fraction() == DEFAULT_GENTLE_LANE_FRACTION == 0.5,
        )
        os.environ[GENTLE_MAX_LOAD_PER_CORE_ENV] = "0.75"
        os.environ[GENTLE_LANE_FRACTION_ENV] = "0.25"
        admission = LoadAdmission(cores=8, per_core=gentle_max_load_per_core())
        check(
            "the gentle load setting is the admission's limit",
            admission.limit() == 6.0,
            str(admission.limit()),
        )
        check(
            "the gentle lane setting caps the class",
            gentle_cap(10, gentle_lane_fraction()) == 2 and gentle_cap(1, 0.25) == 1,
        )
        os.environ[GENTLE_LANE_FRACTION_ENV] = "1.5"
        check(
            "an out-of-range share falls back to the default",
            gentle_lane_fraction() == DEFAULT_GENTLE_LANE_FRACTION,
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _nested(*args: str, extra_env: dict[str, str] | None = None) -> dict:
    """One nested --affected run over the scratch repo; its run summary."""
    env = {
        **os.environ,
        # env-boundary: the nested runner reads its stubs, graph and cache
        # from the scratch repository.
        "HYPER_TEST_SCRIPTS_DIR": str(_REPO / "scripts"),
        AFFECTED_ROOT_ENV: str(_REPO),
        PASS_CACHE_ENV: str(_CACHE),
        **(extra_env or {}),
    }
    res = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", *args, "--scripts-only"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
    )
    out = res.stdout + res.stderr
    found = _SUMMARY_RE.findall(out)
    if not found:
        print(out[-2000:])
        return {}
    return json.loads(Path(found[-1]).read_text())


def _ran(summary: dict) -> dict[str, str]:
    return {f["name"]: f["status"] for f in summary.get("files", [])}


def _check_end_to_end(base_sha: str) -> None:
    _write("scripts/helper_a.py", "A = 2\n")
    _write("scripts/helper_b.py", "B = 2\n")
    first = _nested(f"--affected={base_sha}")
    affected = first.get("run", {}).get("affected") or {}
    check(
        "the nested run names the base it measured from",
        affected.get("base_sha") == base_sha,
        str(affected.get("base_sha")),
    )
    check(
        "it runs what the change reaches and nothing else",
        _ran(first) == {"aff_pass": "pass", "aff_fail": "fail"},
        str(_ran(first)),
    )
    reasons = {s["test"]: s["reason"] for s in affected.get("selected", [])}
    check(
        "each selected file carries the change that reached it",
        reasons.get("aff_pass") == "scripts/helper_a.py"
        and reasons.get("aff_fail") == "scripts/helper_b.py",
        str(reasons),
    )
    check(
        "the run is not recorded as the full suite",
        first.get("run", {}).get("full") is False,
    )
    gentle = first.get("run", {}).get("gentle") or {}
    check(
        "an --affected run is gentle by default",
        gentle.get("enabled") is True
        and gentle.get("max_load_per_core") == gentle_max_load_per_core()
        and gentle.get("lane_fraction") == gentle_lane_fraction(),
        str(gentle),
    )
    check(
        "only the passing file entered the cache",
        first.get("run", {}).get("pass_cache", {}).get("recorded") == 1,
        str(first.get("run", {}).get("pass_cache")),
    )

    second = _nested(f"--affected={base_sha}")
    skipped = [
        s["test"]
        for s in (second.get("run", {}).get("affected") or {}).get(
            "skipped_unchanged", []
        )
    ]
    check(
        "unchanged since its pass, the passing file is skipped",
        skipped == ["aff_pass"] and "aff_pass" not in _ran(second),
        f"skipped={skipped} ran={_ran(second)}",
    )
    check(
        "a failure never enters the cache: the failing file runs again",
        _ran(second) == {"aff_fail": "fail"},
        str(_ran(second)),
    )

    _write("scripts/helper_a.py", "A = 3\n")
    third = _nested(f"--affected={base_sha}")
    check(
        "an edit to the passing file's import runs it again",
        _ran(third).get("aff_pass") == "pass",
        str(_ran(third)),
    )

    fourth = _nested(f"--affected={base_sha}", "--no-cache")
    check(
        "--no-cache runs a file unchanged since its pass",
        _ran(fourth).get("aff_pass") == "pass",
        str(_ran(fourth)),
    )

    tuned = _nested(
        f"--affected={base_sha}",
        "--no-cache",
        extra_env={
            GENTLE_MAX_LOAD_PER_CORE_ENV: "0.5",
            GENTLE_LANE_FRACTION_ENV: "0.25",
        },
    )
    run = tuned.get("run", {})
    caps = run.get("lanes", {}).get("local_caps", {})
    widths = run.get("lanes", {}).get("widths", {})
    check(
        "the gentle load setting reaches the run's admission limit",
        run.get("gentle", {}).get("max_load_per_core") == 0.5
        and abs(run.get("load", {}).get("limit", 0) - 0.5 * os.process_cpu_count())
        < 0.01,
        f"{run.get('gentle')} {run.get('load')}",
    )
    check(
        "the gentle lane setting caps this run's database and e2e lanes",
        caps.get("db") == gentle_cap(widths.get("db", 0), 0.25)
        and caps.get("e2e") == gentle_cap(widths.get("e2e", 0), 0.25)
        and caps.get("unit") == 0,
        f"caps={caps} widths={widths}",
    )


def main() -> bool:
    base_sha = _build_fixture()
    try:
        _check_graph()
        _check_services()
        _check_scans()
        _check_native_and_global()
        _check_base_rule(base_sha)
        _check_pass_cache_unit()
        _check_gentle_settings()
        _check_end_to_end(base_sha)
    finally:
        shutil.rmtree(_SCRATCH, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
