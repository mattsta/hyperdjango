#!/usr/bin/env python3
"""The organizations package does not drag the admin site and REST in behind it.

Importing any submodule of a package runs that package's ``__init__``, so
``from hyperdjango.orgs.models import Membership`` — which is all a doctor check
needs to introspect a deployment — used to import ``hyperdjango.orgs.admin`` and
``hyperdjango.orgs.routes`` too, and with them the core admin site, the REST
framework and the serializer machinery. Measured on a `hyper doctor` process:
313 ms of import, against 252 ms with the organization checks removed. A quarter
of the doctor's import cost was two modules it never calls.

Both are now resolved on first access, the way the framework's own top-level
package resolves its exports: one data-driven mapping, one ``__getattr__``. The
same measurement afterwards: 293 ms against 254 ms, and ``hyperdjango.admin``
and ``hyperdjango.rest`` no longer enter the process at all.

Laziness that changes what a caller can reach is not an optimization, so this
asserts both halves in a fresh interpreter each time — module state is
process-wide, and a test that ran after something else imported the package
would prove nothing:

- importing the doctor leaves the two leaves, and the admin and REST stacks
  behind them, out of ``sys.modules``;
- ``from hyperdjango.orgs import orgs_router, register_org_admin`` still hands
  back the real callables, and importing them is what loads their modules;
- both names are still in ``__all__`` and in ``dir()``;
- and an unknown name still raises AttributeError rather than resolving.

# hyper-test: unit
"""

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRATCH = REPO_ROOT / "logs" / "w15_lazy_probe.py"

#: What a process that only reads organization MODELS must not have loaded.
HEAVY = (
    "hyperdjango.orgs.admin",
    "hyperdjango.orgs.routes",
    "hyperdjango.orgs.serializers",
    "hyperdjango.admin",
    "hyperdjango.rest",
)


@dataclass(slots=True, frozen=True)
class Probe:
    """What one fresh interpreter reported."""

    loaded: frozenset[str]
    extra: dict[str, str]


def run_probe(body: str) -> Probe:
    """Run ``body`` in a fresh interpreter and report what it loaded.

    ``body`` may fill an ``answers`` dict; it is reported alongside the module
    set so a check can assert on both what was imported and what was reachable.
    """
    SCRATCH.parent.mkdir(exist_ok=True)
    SCRATCH.write_text(
        "import json, sys\n"
        "answers = {}\n"
        f"{body}\n"
        "loaded = sorted(n for n in sys.modules if n.startswith('hyperdjango'))\n"
        "print('@@' + json.dumps({'loaded': loaded, 'answers': answers}))\n"
    )
    proc = subprocess.run(
        [sys.executable, str(SCRATCH)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=300,
    )
    line = next(
        (ln for ln in proc.stdout.splitlines() if ln.startswith("@@")),
        None,
    )
    if line is None:
        raise AssertionError(
            f"probe produced no result: {proc.stdout[-500:]} {proc.stderr[-2000:]}"
        )
    payload = json.loads(line[2:])
    return Probe(frozenset(payload["loaded"]), payload["answers"])


def main() -> bool:
    print("\n── Importing the doctor ──")
    doctor = run_probe("import hyperdjango.doctor")
    check(
        "the doctor does load the organization models it checks",
        "hyperdjango.orgs.models" in doctor.loaded,
        "the probe imported no organization model — it proves nothing",
    )
    for name in HEAVY:
        check(
            f"and does NOT load {name}",
            name not in doctor.loaded,
            f"{name} was imported",
        )

    print("\n── Importing a model directly ──")
    model = run_probe("from hyperdjango.orgs.models import Membership")
    for name in HEAVY:
        check(
            f"reading one model does not load {name}",
            name not in model.loaded,
            f"{name} was imported",
        )

    print("\n── The public surface is unchanged ──")
    surface = run_probe(
        "from hyperdjango.orgs import orgs_router, register_org_admin\n"
        "answers['router'] = getattr(orgs_router, '__name__', '')\n"
        "answers['admin'] = getattr(register_org_admin, '__name__', '')\n"
        "answers['in_all'] = str(\n"
        "    {'orgs_router', 'register_org_admin'}\n"
        "    <= set(__import__('hyperdjango.orgs', fromlist=['__all__']).__all__)\n"
        ")\n"
        "answers['in_dir'] = str(\n"
        "    {'orgs_router', 'register_org_admin'}\n"
        "    <= set(dir(__import__('hyperdjango.orgs', fromlist=['x'])))\n"
        ")\n"
    )
    check(
        "orgs_router resolves to the real router factory",
        surface.extra["router"] == "orgs_router",
        surface.extra["router"],
    )
    check(
        "register_org_admin resolves to the real registrar",
        surface.extra["admin"] == "register_org_admin",
        surface.extra["admin"],
    )
    check("both are still in __all__", surface.extra["in_all"] == "True")
    check("and in dir()", surface.extra["in_dir"] == "True")
    check(
        "and importing them is what loads their modules",
        "hyperdjango.orgs.routes" in surface.loaded
        and "hyperdjango.orgs.admin" in surface.loaded,
        str(sorted(n for n in surface.loaded if n.startswith("hyperdjango.orgs."))),
    )

    print("\n── An unknown name is still an error ──")
    unknown = run_probe(
        "import hyperdjango.orgs as pkg\n"
        "try:\n"
        "    pkg.no_such_export\n"
        "    answers['raised'] = 'no'\n"
        "except AttributeError as exc:\n"
        "    answers['raised'] = str(exc)\n"
    )
    check(
        "an unknown attribute raises AttributeError naming it",
        "no_such_export" in unknown.extra["raised"],
        unknown.extra["raised"],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
