"""Print the Zig the build uses, so a Makefile recipe runs that one.

`hyper-build` and the Zig test wrappers find their compiler through
:func:`hyperdjango._zig_toolchain.resolve_zig` (``HYPER_ZIG`` -> PATH -> the
repo-local ``.toolchain/`` that ``make bootstrap`` fills -> ``~/.zig``,
holding each to the floor in ``zig/build.zig.zon``). A recipe that wrote a bare
``zig`` ran whatever PATH held — nothing at all on a host whose 0.17 lives in
``.toolchain/``, or an older release that formats differently. The Makefile
reads this script's output instead, so every Zig command in the repo runs the
compiler the build runs.

Exit 1, naming the floor, when no candidate meets it.
"""

import sys

from hyperdjango._zig_toolchain import resolve_zig, zig_floor


def main() -> int:
    zig = resolve_zig()
    if zig is None:
        print(
            f"no Zig meeting the floor {zig_floor().text} (zig/build.zig.zon); "
            "run `make bootstrap` or set HYPER_ZIG",
            file=sys.stderr,
        )
        return 1
    print(zig)
    return 0


if __name__ == "__main__":
    sys.exit(main())
