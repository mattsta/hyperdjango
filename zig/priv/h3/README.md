# Vendored H3 (mattsta/h3 fork)

This directory is a vendored copy of the H3 geospatial library from the
[mattsta/h3 fork](https://github.com/mattsta/h3), compiled directly into the
`_hyperdjango_native` extension (see
`zig/build.zig` → `addH3`). It backs the `_h3_*` Python surface used by MESH's
indexed candidate recall (ADR-0026).

## Provenance

- Source: the [mattsta/h3 fork](https://github.com/mattsta/h3), branch `matt`.
- Version: `4.7.0` (`git describe --tags`: `v4.4.1-57-gc69b8c16`, commit
  `c69b8c16`, "Release 4.7.0").
- License: Apache-2.0 — see `LICENSE`, `NOTICE`, `LICENSE-mattsta`.

## What's here

- `include/` — the hand-written H3 headers, upstream's `h3api.h.in` template
  (kept for reference) **plus** `h3api.h` generated from it (see below).
  Flattened into one directory so the build needs a single include path.
- `lib/*.c` — the 19 `.c` `LIB_SOURCE_FILES` (`CMakeLists.txt`), including
  `iterGosper.c` (the Gosper island boundary edge iterator, new in 4.7.0).
- `lib/simd/dispatch.c` + `lib/simd/scalar/*.c` — the compile-time dispatcher and
  the always-available scalar kernels.
- `lib/simd/{avx2,avx512,neon}/*.c` — the per-ISA SIMD kernels. `build.zig` →
  `addH3` compiles the ones the resolved target CPU supports (NEON on aarch64,
  AVX2/AVX-512 on x86_64), gated on the target's feature set so a build never
  enables an ISA the target can't run.

## SIMD selection

H3's `dispatch.c` picks a kernel at COMPILE TIME via the `H3_HAS_AVX2` /
`H3_HAS_AVX512` / `H3_HAS_NEON` macros — there is no runtime CPU probe. `addH3`
defines the right macro for the target arch and attaches the matching `-m` flags
to just that ISA's kernel TU (NEON needs none — it is baseline on aarch64). See
the `addH3` doc comment in `zig/build.zig` for the full discipline.

## Re-vendoring / updating

Re-copy from an H3 fork checkout at the wanted commit:

1. Every header in `src/h3lib/include` (`*.h` and `h3api.h.in`).
2. The `.c` entries of `LIB_SOURCE_FILES` in `CMakeLists.txt` (check the list
   exactly — a new TU must also be added to `addH3`'s `base_sources`), and any
   header the list gained.
3. All of `src/h3lib/lib/simd/` (dispatch + scalar + the per-ISA kernel dirs).
   If upstream changed the SIMD layout (`H3_SIMD_*_SOURCES`, the `H3_HAS_*`
   macros), follow it in `addH3`.
4. Remove vendored files upstream removed; update `VERSION`, this file's
   provenance, and `LICENSE`/`NOTICE`/`LICENSE-mattsta` if they changed.
5. Generate `include/h3api.h` from `include/h3api.h.in` — never copy one out of
   a CMake build directory, which may be stale. The template's only
   placeholders are `@H3_VERSION_MAJOR@`, `@H3_VERSION_MINOR@` and
   `@H3_VERSION_PATCH@` (no `${VAR}`, no `#cmakedefine`); CMake fills them from
   `VERSION` split on `.` (any `-qualifier` dropped), so for `4.7.0`:

   ```
   sed -e 's/@H3_VERSION_MAJOR@/4/' -e 's/@H3_VERSION_MINOR@/7/' \
       -e 's/@H3_VERSION_PATCH@/0/' include/h3api.h.in > include/h3api.h
   ```

   Re-check the template for new placeholders first
   (`grep -nE '@[A-Za-z_0-9]+@|\$\{|cmakedefine' include/h3api.h.in`).

No CMake/config step is needed to build — `addH3` compiles the C directly.
