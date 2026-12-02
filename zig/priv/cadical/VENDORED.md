# CaDiCaL — vendored

The SAT solver behind `hyperdjango.sat` (HyperPager plan decision D3: an
in-process, deterministic, incremental solver with assumptions, whose failed
assumptions name the constraints in conflict).

| | |
| --- | --- |
| Upstream | https://github.com/arminbiere/cadical |
| Release | `rel-3.0.1` (published 2026-07-20) |
| Archive | `https://github.com/arminbiere/cadical/archive/refs/tags/rel-3.0.1.tar.gz` |
| SHA-256 | `0a8ea563b5a25f5aa064634814edab45cc0e45111ea0f5d412a565f806fd7e11` |
| License | MIT (`LICENSE`, unchanged) |

## What is here

`src/` is upstream's `src/` minus the two programs (`cadical.cpp`, the
command-line solver, and `mobical.cpp`, the model-based tester) — exactly
the library `makefile.in` builds (`SRC_SOLVER` filtered by `SRC_APP`), plus
its one C file (`kitten.c`). No file is modified.

`build.zig` (`addCadical`) compiles it into the native extension with
`-DNBUILD` (upstream's documented switch for building without the
`configure`-generated `build.hpp`; `version.cpp` then takes `VERSION` from
its own `#define`), `-DNDEBUG`, `-DNCLOSEFROM` (upstream's portable
fallback where `closefrom` is missing — macOS; only the compressed-file pipe
path uses it, which the extension never takes) and `-DDATE="vendored-rel-3.0.1"`
(stated, so the build is reproducible: the default is `__DATE__`), linking
the C++ runtime. The extension
calls it through the C API in `src/ccadical.h` (`zig/src/sat.zig`).

## Re-vendoring

1. Download the release archive; check its SHA-256 against the release.
2. Replace `src/` with upstream `src/` minus `cadical.cpp` and `mobical.cpp`;
   replace `LICENSE` and `VERSION`.
3. Update this file's table; rebuild all three variants (`uv run hyper-build`,
   `--debug`, `--safe`) and run `uv run hyper-test sat`.
4. Regenerate `sources.zig` — every `src/*.cpp`, sorted — which `build.zig`
   imports for the list of files it compiles.
