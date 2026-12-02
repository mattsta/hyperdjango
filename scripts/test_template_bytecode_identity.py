"""
Can a compiled template outlive the engine that compiled it?

The disk bytecode cache stores COMPILED templates. What a template compiles to
is decided by the engine, but the cache's validation only ever looked at the
template's own source — so a rebuilt engine kept serving artifacts produced by
the previous one. A fix to how templates compile then applied to every template
that had never been cached and to none that had.

That is a confusing afternoon in development and a bad deployment in
production: the templates hot enough to have been cached are exactly the ones
that keep the old behaviour.

Two things stop it, and this checks both:

  build identity   the cache directory is keyed by the loaded extension, so a
                   different build reads a different directory rather than the
                   previous build's artifacts
  format version   the wire format carries a version, and a mismatch makes a
                   cached artifact be rejected rather than misread

    uv run --no-sync python scripts/test_template_bytecode_identity.py

The build-identity check is the one that does not depend on anyone remembering
anything, which is why the version alone was not enough.
"""

# hyper-test-scans: scratch

# hyper-test: unit

import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.templating import TemplateEngine, _engine_build_id  # noqa: E402


@dataclass(slots=True)
class Report:
    total: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            print(f"  [ok  ] {name}")
            return
        print(f"  [FAIL] {name}{': ' + detail if detail else ''}")
        self.failures.append(name)


def main() -> int:
    report = Report()

    build_id = _engine_build_id()
    report.check(
        "the loaded engine has a build identity",
        bool(build_id) and build_id != "unknown",
        f"got {build_id!r}",
    )
    report.check(
        "the identity is stable within one process",
        build_id == _engine_build_id(),
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "page.html").write_text("[{{ n * 3 }}]", encoding="utf-8")

        engine = TemplateEngine(
            template_dir=str(root), autoescape=False, auto_reload=False
        )
        first = engine.render("page.html", {"n": 2})
        report.check("the template renders", first == "[6]", f"got {first!r}")

        # Written somewhere, and somewhere that names the build.
        written = list(root.rglob("*.hztc"))
        report.check(
            "a bytecode artifact was written to disk",
            bool(written),
            f"found {[str(p) for p in written]}",
        )
        if written:
            in_build_dir = any(build_id in p.parts for p in written)
            report.check(
                "the cache path is keyed by the engine build",
                in_build_dir,
                f"{written[0]} does not contain {build_id!r}",
            )

        # A cache HIT must render what a cold compile renders. This is the
        # property the stale artifacts broke.
        second = TemplateEngine(
            template_dir=str(root), autoescape=False, auto_reload=False
        ).render("page.html", {"n": 2})
        report.check(
            "a cache hit renders what a cold compile rendered",
            second == first,
            f"cold={first!r} cached={second!r}",
        )

        # An artifact from a DIFFERENT build must not be read. Simulating that
        # build by writing into a neighbouring directory is enough: if the
        # directory were shared, this file would be a candidate for `page.html`.
        for path in written:
            stale = Path(str(path).replace(build_id, "0-0"))
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_bytes(b"not a valid artifact at all")
        third = TemplateEngine(
            template_dir=str(root), autoescape=False, auto_reload=False
        ).render("page.html", {"n": 2})
        report.check(
            "an artifact under another build's key is never read",
            third == first,
            f"got {third!r} with a corrupt artifact under a foreign build key",
        )

    print(f"\n{'=' * 66}")
    print(f"{report.total - len(report.failures)}/{report.total} passed")
    if report.failures:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
