# Vendored: translate-c + arocc

The official Zig C-to-Zig translator, used by `zig/build.zig` to translate the
CPython headers (`zig/src/python_api.h`) into the `python_c` module that
`zig/src/py.zig` re-exports. Zig 0.17 removed `@cImport`; this package is its
replacement. Vendored so a build never touches the network — the same
discipline as `priv/h3/`.

| package | upstream | branch | commit |
|---|---|---|---|
| translate-c 2.0.1 | https://codeberg.org/ziglang/translate-c | `zig-0.17.x` | `f978dca0f2b2a782d06591989e80aae7c74d0183` |
| arocc 0.0.0 (`deps/arocc/`) | https://codeberg.org/ziglang/arocc | `zig-0.17.x` | `ffddc972f7a208bd6e254c27465407270fd8b60c` |

Local changes: `build.zig.zon` points `aro` at `deps/arocc` (a path
dependency) instead of the upstream git URL, and lists `deps` and this file in
`.paths`. Only each package's own `.paths` are copied (no test corpora).

Re-vendoring: take the `zig-<version>.x` branch head of both repositories
(translate-c's `build.zig.zon` names the arocc commit it was built against —
use that one), copy each package's `.paths` entries, re-apply the two
`build.zig.zon` edits above, update this table, and rebuild all three native
variants.
