const std = @import("std");
const cadical_sources = @import("priv/cadical/sources.zig");
const Translator = @import("translate_c").Translator;

pub fn build(b: *std.Build) void {
    // The machine the extension is compiled for (`-Dtarget`, `-Dcpu`).
    //
    // CPU rule: with no `-Dcpu`, Zig compiles for the BUILD HOST's own CPU
    // (std/zig/system.zig detects it), which is what a local build wants and
    // what no shipped artifact may have — a wheel built on a runner with
    // AVX-512 would SIGILL on a machine without it. A release build
    // (zig/build_hyperdjango.py --relocatable) therefore always names the
    // CPU: `-Dcpu=x86_64_v3` on x86_64 (AVX2/FMA/BMI2), `-Dcpu=baseline` on
    // aarch64 (Zig's baseline: `generic`, ARMv8-A with NEON, on Linux;
    // `apple_m1`, the first Apple silicon, on macOS). The CPU the code was
    // compiled for is written into the artifact (src/build_target.zig) and
    // scripts/check_wheel_vendoring.py refuses a wheel above its level
    // (hyperdjango/_release_target.py holds the levels).
    //
    // macOS minimum: a native macOS target states the host's exact version
    // (14.8.2) as the extension's minimum, newer than the `macosx_14_0` wheel
    // tag. A release build passes `-Dtarget=native-macos.<major>.0` so the
    // two agree (LC_BUILD_VERSION minos <major>.0).
    const target = b.standardTargetOptions(.{});
    // Default to `fast` (ReleaseFast) — debug is far too slow for the HTTP core
    // and was never what we want to ship. Unlike standardOptimizeOption (which
    // only maps --release to a preferred mode and otherwise stays debug), this
    // makes a bare `zig build` release by default; pass -Doptimize=debug to opt
    // out.
    const optimize = b.option(
        std.lang.Optimize,
        "optimize",
        "Prioritize performance, safety, or binary size (default: fast)",
    ) orelse .fast;

    // ── Python configuration ──
    // The interpreter's own label — major.minor, `t` for a free-threaded
    // build (e.g. 3.15t) — passed through by build_hyperdjango.py, so the
    // library name follows the interpreter rather than a list of versions.
    const py_version = b.option([]const u8, "python", "Python label from the interpreter, e.g. 3.15t") orelse
        @panic("pass -Dpython=<label> or use: python zig/build_hyperdjango.py");
    const is_free_threaded = std.mem.endsWith(u8, py_version, "t");

    const include_path = b.option([]const u8, "py-include", "Python include path") orelse
        @panic("pass -Dpy-include=<path> or use: python zig/build_hyperdjango.py");
    const lib_path = b.option([]const u8, "py-libdir", "Python lib path") orelse
        @panic("pass -Dpy-libdir=<path> or use: python zig/build_hyperdjango.py");

    const py_lib_name = b.fmt("python{s}", .{py_version});

    // ── OpenSSL (the PostgreSQL driver's TLS, src/pg/tls.zig) ──
    // libssl + libcrypto 3.x, linked dynamically so the host's security
    // updates reach the driver. `-Dopenssl-prefix` names an install outside
    // the linker's default search path (Homebrew's keg-only openssl@3);
    // build_hyperdjango.py resolves it (`_zig_toolchain.resolve_openssl_prefix`).
    // A cross build must name the TARGET's OpenSSL with it (`linkOpenSSL`).
    // There is no build without TLS.
    const openssl_prefix = b.option([]const u8, "openssl-prefix", "OpenSSL 3 install prefix (holds lib/libssl.*)");
    // relocatable: the extension is bound for a release wheel, where a repair
    // tool (auditwheel on Linux, delocate on macOS) copies libssl/libcrypto
    // into the wheel and points the extension at those copies. The build host's
    // OpenSSL directory then means nothing, so it is never written as a
    // runtime path (`linkOpenSSL`); scripts/check_wheel_vendoring.py refuses a
    // wheel that carries one. Development builds keep it (default false).
    const relocatable = b.option(
        bool,
        "relocatable",
        "Release-wheel build: no runtime path into the build host's OpenSSL (default: false)",
    ) orelse false;

    // ── build options (importable as `build_options`) ──
    // heap-safety swaps the raw c_allocator for Zig's safety-checking
    // SafeAllocator on the pool/db path (double-free / UAF / OOB detection).
    // Default false: production keeps the fast, bookkeeping-free c_allocator.
    const heap_safety = b.option(
        bool,
        "heap-safety",
        "Use the safety-checking SafeAllocator on the pool/db path (default: false)",
    ) orelse false;
    // sanitize-thread compiles the Zig code with ThreadSanitizer. It requires a
    // ThreadSanitizer-instrumented CPython to actually RUN (the stock free-
    // threaded interpreter SIGSEGVs under TSan), so it is only ever set by the
    // deep-validation TSan lane, never by a production build. Default false.
    const sanitize_thread = b.option(
        bool,
        "sanitize-thread",
        "Compile with ThreadSanitizer (needs a --with-thread-sanitizer CPython; default: false)",
    ) orelse false;
    // template-coverage compiles in the branch-coverage recorder, which
    // answers "which arms of a template did these inputs reach?". It is a
    // COMPTIME switch rather than a runtime flag on purpose: the recorder sits
    // inside `renderIf`, on the hot path, and reading a `threadlocal` there
    // costs a call to `__tlv_get_addr` on macOS — the very thing the render
    // path was optimised to stop doing. Off, the whole feature folds away and
    // `renderIf` is byte-for-byte what it was.
    const template_coverage = b.option(
        bool,
        "template-coverage",
        "Compile in template branch-coverage recording (default: false)",
    ) orelse false;
    const build_options = b.addOptions();
    build_options.addOption(bool, "heap_safety", heap_safety);
    build_options.addOption(bool, "sanitize_thread", sanitize_thread);
    build_options.addOption(bool, "template_coverage", template_coverage);
    const build_options_mod = build_options.createModule();

    // ── CPython headers → Zig (module `python_c`, re-exported as `py.c`) ──
    // Zig 0.17 removed `@cImport`; the vendored translate-c package is its
    // replacement (priv/translate-c/VENDORED.md). The translator is a host
    // tool built once and cached; it is built `safe`, the mode Zig builds its
    // own package tooling in.
    //
    // The headers are translated as the HOST reads them whenever the build
    // is for the host's own architecture, OS and ABI — whatever CPU or
    // minimum OS version it names (`headerTarget`) — and the translated
    // module is then compiled for `target` like every other module. A
    // non-native query makes the translator use Zig's bundled libc headers
    // in place of the host's SDK, and on macOS the CPython headers take
    // another path through them: `-Dtarget=native-macos.14.0` stopped the
    // translator on an unreachable in aro's `TypeStore.childType`, reached
    // from the pointer coercion of a `return` in an inline function. A cross
    // build translates for its target, as it must.
    const translate_c = b.dependency("translate_c", .{ .optimize = .safe });
    const python_c: Translator = .init(translate_c, .{
        .c_source_file = b.path("src/python_api.h"),
        .target = headerTarget(b, target),
        .optimize = optimize,
    });
    python_c.mod.resolved_target = target;
    python_c.addIncludePath(.{ .cwd_relative = include_path });
    // Under ThreadSanitizer the translator stops selecting CPython's
    // GCC-builtin atomics header and falls into the C11 <stdatomic.h> path,
    // whose memory_order_* symbols aren't available in this translation unit
    // (74 compile errors). Forcing the GCC-builtin path — identical to the
    // non-TSan baseline — fixes it. Only under -Dsanitize-thread.
    if (sanitize_thread) python_c.defineCMacro("_Py_USE_GCC_BUILTIN_ATOMICS", "1");

    // ── Incorporated modules (all source lives in src/) ──

    // Comptime byte-string repetition (what `"ab" ** n` was before 0.17),
    // shared by the root, `validator` and `pg` modules — src/repeat/.
    const repeat_mod = b.createModule(.{
        .root_source_file = b.path("src/repeat/repeat.zig"),
        .target = target,
        .optimize = optimize,
        .omit_frame_pointer = false,
    });

    // dhi SIMD validation — src/dhi/
    const validator_mod = b.createModule(.{
        .root_source_file = b.path("src/dhi/validator.zig"),
        .target = target,
        .optimize = optimize,
        .omit_frame_pointer = false,
    });
    validator_mod.addImport("repeat", repeat_mod);

    // buffer.zig — src/buffer/
    const buffer_mod = b.createModule(.{
        .root_source_file = b.path("src/buffer/buffer.zig"),
        .target = target,
        .optimize = optimize,
        .omit_frame_pointer = false,
    });

    // metrics.zig — src/metrics/
    const metrics_mod = b.createModule(.{
        .root_source_file = b.path("src/metrics/metrics.zig"),
        .target = target,
        .optimize = optimize,
        .omit_frame_pointer = false,
        .link_libc = true,
        .sanitize_thread = sanitize_thread,
    });

    // pg.zig native PostgreSQL driver — src/pg/
    const pg_mod = b.createModule(.{
        .root_source_file = b.path("src/pg/pg.zig"),
        .target = target,
        .optimize = optimize,
        .omit_frame_pointer = false,
        .link_libc = true,
        .sanitize_thread = sanitize_thread,
    });
    pg_mod.addImport("buffer", buffer_mod);
    pg_mod.addImport("metrics", metrics_mod);
    pg_mod.addImport("build_options", build_options_mod);
    pg_mod.addImport("repeat", repeat_mod);

    // ── shared library (_hyperdjango_native) ──
    // The artifact NAME carries the optimize mode for everything but the
    // production build, so a Debug or ReleaseSafe extension can sit beside the
    // ReleaseFast one instead of overwriting it. The name is also the Mach-O
    // install name (`@rpath/libhyperdjango*.dylib`), and keeping that distinct
    // per mode is what stops dyld from resolving one variant's self-reference
    // to an already-loaded image of another.
    const artifact_name = switch (optimize) {
        .debug => "hyperdjango_debug",
        .safe => "hyperdjango_releasesafe",
        .fast, .small => "hyperdjango",
    };
    // Frame pointers in every module, the C sources compiled into them
    // included. CPython 3.15 builds with them (PEP 831) so system profilers,
    // debuggers and crash tools can unwind native stacks, and warns that a
    // single native component built without them breaks unwinding for the
    // whole process. Zig drops them in ReleaseFast by default; arm64 macOS
    // keeps them by ABI, x86-64 Linux did not.
    const lib = b.addLibrary(.{
        .name = artifact_name,
        .linkage = .dynamic,
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/main.zig"),
            .target = target,
            .optimize = optimize,
            .omit_frame_pointer = false,
            .link_libc = true,
            .sanitize_thread = sanitize_thread,
        }),
    });

    // LTO ONLY on the production artifact (ReleaseFast). ReleaseSafe and Debug
    // are our diagnostic builds — full LTO inlines across every module and
    // mangles the DWARF the panic handler walks, so a Zig safety panic on a
    // worker thread prints bare hex ("0x… in ??? (???)") instead of file:line,
    // which is exactly why the CI ReleaseSafe crashes were unsymbolizable.
    // Keeping LTO off there yields real, symbolized stack traces. (Still skip
    // even on ReleaseFast for the macOS free-threaded path, whose
    // `-undefined dynamic_lookup` link doesn't cooperate with LTO codegen.)
    if (optimize == .fast and !(is_free_threaded and target.result.os.tag == .macos)) {
        lib.lto = .full;
    }
    // Preserve debug info in the non-production builds so panics symbolize.
    if (optimize != .fast) {
        lib.root_module.strip = false;
    }

    lib.root_module.addImport("validator", validator_mod);
    lib.root_module.addImport("pg", pg_mod);
    lib.root_module.addImport("build_options", build_options_mod);
    lib.root_module.addImport("python_c", python_c.mod);
    lib.root_module.addImport("repeat", repeat_mod);

    lib.root_module.addIncludePath(.{ .cwd_relative = include_path });
    // @loader_path is dyld's spelling; on ELF it is a literal directory name
    // that means nothing, so a Linux object never carries it.
    if (target.result.os.tag == .macos) lib.root_module.addRPathSpecial("@loader_path");

    linkOpenSSL(b, lib.root_module, openssl_prefix, relocatable);

    // ── Compile the H3 library into the native ext (per-ISA SIMD) ──
    addH3(b, lib.root_module, target);
    addCadical(b, lib.root_module);

    // The extension never links libpython; its Python symbols are left for
    // the loader and bind to the interpreter that imports it, as setuptools
    // builds every CPython extension (-undefined dynamic_lookup on macOS,
    // undefined symbols in an ELF shared object on Linux).
    //
    // On macOS a recorded libpython (LC_LOAD_DYLIB, any path: absolute or
    // @rpath) makes dyld map a second copy of libpython distinct from the one
    // the python3.15t binary owns. The two copies have two distinct
    // &PyModuleDef_Type symbols: PyModuleDef_Init writes ob_type pointing into
    // copy A while the runtime's _PyImport_RunModInitFunc compares against
    // copy B -- "did not return an extension module" on import.
    //
    // On Linux a recorded libpython (DT_NEEDED libpython3.15t.so.1.0) is what
    // manylinux forbids: an interpreter linked statically (the manylinux
    // images' own) has no such file to load, and auditwheel cannot repair the
    // wheel -- it recognises libpython only by a name without the
    // free-threaded `t`, so it looks for the library to bundle and stops on
    // "could not be located". scripts/test_zig_linux_cross_build.py proves
    // the object asks for no libpython.
    lib.linker_allow_shlib_undefined = true;
    if (is_free_threaded) {
        // The free-threaded runtime's out-of-line _Py_atomic_* helpers come
        // from our shim, which implements _Py_atomic_* / _Py_ThreadId with
        // raw compiler builtins and pulls in no libpython symbol.
        lib.root_module.addCSourceFile(.{
            .file = b.path("src/py_atomic_shim.c"),
            .flags = &.{ "-I", include_path },
        });
    }

    b.installArtifact(lib);

    // ── unit tests ──
    const tests = b.addTest(.{
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/main.zig"),
            .target = target,
            .optimize = optimize,
            .omit_frame_pointer = false,
            .link_libc = true,
            .sanitize_thread = sanitize_thread,
        }),
    });
    tests.root_module.addImport("validator", validator_mod);
    tests.root_module.addImport("pg", pg_mod);
    tests.root_module.addImport("build_options", build_options_mod);
    tests.root_module.addImport("python_c", python_c.mod);
    tests.root_module.addImport("repeat", repeat_mod);
    tests.root_module.addIncludePath(.{ .cwd_relative = include_path });
    tests.root_module.addLibraryPath(.{ .cwd_relative = lib_path });
    tests.root_module.linkSystemLibrary(py_lib_name, .{});
    if (is_free_threaded) {
        // The free-threaded runtime's out-of-line _Py_atomic_* helpers come
        // from our shim. The test binary links libpython directly (no macOS
        // dynamic_lookup), so it must compile the shim in too — mirrors the
        // library target above, otherwise linking fails with undefined
        // _Py_atomic_* symbols.
        tests.root_module.addCSourceFile(.{
            .file = b.path("src/py_atomic_shim.c"),
            .flags = &.{ "-I", include_path },
        });
    }
    addH3(b, tests.root_module, target);
    addCadical(b, tests.root_module);
    linkOpenSSL(b, tests.root_module, openssl_prefix, false);

    const run_tests = alwaysRun(b, tests);
    const test_step = b.step("test", "Run unit tests");
    test_step.dependOn(&run_tests.step);
    // The dhi module (src/dhi) carries its own tests; the artifact above is
    // rooted at main.zig and never collects them, and its generic struct
    // validator is only compiled when something instantiates it.
    test_step.dependOn(&alwaysRun(b, b.addTest(.{ .root_module = validator_mod })).step);

    // ── pg-module unit tests ──
    // The pg driver lives in its own module (imported as `pg` above), so the
    // `test` artifact rooted at main.zig never collects its ~110 tests. Wire a
    // dedicated artifact rooted at the pg test aggregator; it needs a live
    // PostgreSQL (env: PGHOST/PGPORT/PGUSER/PGDATABASE, see src/pg/t.zig).
    const pg_tests = b.addTest(.{
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/pg/test_all.zig"),
            .target = target,
            .optimize = optimize,
            .omit_frame_pointer = false,
            .link_libc = true,
        }),
    });
    pg_tests.root_module.addImport("buffer", buffer_mod);
    pg_tests.root_module.addImport("metrics", metrics_mod);
    pg_tests.root_module.addImport("repeat", repeat_mod);
    linkOpenSSL(b, pg_tests.root_module, openssl_prefix, false);
    const run_pg_tests = alwaysRun(b, pg_tests);
    const test_pg_step = b.step("test-pg", "Run pg-driver unit tests (needs live PostgreSQL)");
    test_pg_step.dependOn(&run_pg_tests.step);
}

/// The target the CPython headers are translated for: the host, when `target`
/// is the host's architecture, OS and ABI (it may still name another CPU or a
/// lower minimum OS version — those change the code generated, not what the
/// headers declare); `target` itself for a cross build.
fn headerTarget(b: *std.Build, target: std.Build.ResolvedTarget) std.Build.ResolvedTarget {
    const host = b.graph.host;
    const same_machine = target.result.cpu.arch == host.result.cpu.arch and
        target.result.os.tag == host.result.os.tag and
        target.result.abi == host.result.abi;
    return if (same_machine) host else target;
}

/// Link libssl and libcrypto into `mod`, from `prefix`/lib when one is named.
///
/// A NATIVE build with a prefix links that install by path and puts its
/// directory on the runtime path (Homebrew's keg-only openssl@3 is outside the
/// loader's defaults); with none it links by name from the default search
/// path (a Linux host's libssl-dev).
///
/// A CROSS build never links the host's libraries: a name is resolved on the
/// HOST (pkg-config, the host's library directories), which on a macOS host
/// answers with Mach-O archives of whatever keg is the default — a linker for
/// another target either refuses them or skips them and leaves every OpenSSL
/// symbol unbound with no library recorded to bind it. So a cross build needs
/// `-Dopenssl-prefix` naming the TARGET's OpenSSL (its `lib/libssl.so` and
/// `lib/libcrypto.so`, a target install or link stubs carrying the target's
/// sonames), is linked against it by path so the object records the sonames
/// (`libssl.so.3`, `libcrypto.so.3`) for the target's loader to resolve, and
/// gets no runtime path: a build-host directory means nothing on the machine
/// the object runs on.
///
/// A RELOCATABLE build (`-Drelocatable=true`, the release wheel) is a native
/// build that gets no runtime path either, for the same reason: the repair
/// step copies libssl/libcrypto into the wheel and records where the copies
/// are, and the build host's directory must not ride along into an install.
fn linkOpenSSL(b: *std.Build, mod: *std.Build.Module, prefix: ?[]const u8, relocatable: bool) void {
    const target = mod.resolved_target.?.result;
    const host = b.graph.host.result;
    const cross = target.os.tag != host.os.tag or target.cpu.arch != host.cpu.arch;
    if (prefix) |p| {
        // By path, not by name: a name is resolved along every search path
        // the toolchain knows, and on a Homebrew host /opt/homebrew/lib (the
        // DEFAULT openssl keg, possibly another major version) is searched
        // before a keg's own lib directory. The prefix asked for is the one
        // linked.
        const libdir = b.fmt("{s}/lib", .{p});
        const ext = if (target.os.tag == .macos) "dylib" else "so";
        mod.addObjectFile(.{ .cwd_relative = b.fmt("{s}/libssl.{s}", .{ libdir, ext }) });
        mod.addObjectFile(.{ .cwd_relative = b.fmt("{s}/libcrypto.{s}", .{ libdir, ext }) });
        if (!cross and !relocatable) mod.addRPath(.{ .cwd_relative = libdir });
        return;
    }
    if (cross) {
        std.debug.panic(
            "a cross build for {s}-{s} needs -Dopenssl-prefix=<dir> naming the target's OpenSSL 3 " ++
                "(dir/lib/libssl.so and dir/lib/libcrypto.so, a target install or link stubs with the " ++
                "target's sonames); the host's OpenSSL is never linked into another target",
            .{ @tagName(target.cpu.arch), @tagName(target.os.tag) },
        );
    }
    mod.linkSystemLibrary("ssl", .{});
    mod.linkSystemLibrary("crypto", .{});
}

/// Compile the vendored CaDiCaL SAT solver into `mod` (`priv/cadical/`,
/// VENDORED.md): upstream's library sources, unmodified, as C++11 with
/// `-DNBUILD` (no configure-generated `build.hpp`), `-DNDEBUG` (no internal
/// assertions on the hot path), `-DNCLOSEFROM` and a stated `DATE` (see the
/// flags), and the C++ runtime linked. The
/// extension reaches it through the C API (`src/ccadical.h`, src/sat.zig).
fn addCadical(b: *std.Build, mod: *std.Build.Module) void {
    mod.addIncludePath(b.path("priv/cadical/src"));
    mod.link_libcpp = true;
    mod.addCSourceFiles(.{
        .root = b.path("priv/cadical/src"),
        .files = &cadical_sources.cpp,
        // What upstream's configure would otherwise decide: -DNCLOSEFROM takes
        // its portable fallback for the compressor-pipe path (macOS has no
        // closefrom; the extension never opens compressed files), and DATE
        // is stated so the build is reproducible (version.cpp defaults it to
        // __DATE__ " " __TIME__, which a reproducible build refuses).
        .flags = &.{ "-std=c++11", "-DNBUILD", "-DNDEBUG", "-DNCLOSEFROM", "-DDATE=\"vendored-rel-3.0.1\"" },
    });
    mod.addCSourceFiles(.{
        .root = b.path("priv/cadical/src"),
        .files = &cadical_sources.c,
        .flags = &.{ "-std=gnu11", "-DNDEBUG" },
    });
}

/// Compile the vendored H3 library into `mod`, with per-ISA SIMD acceleration.
///
/// The H3 sources live in-tree under `priv/h3/` (a vendored copy of the
/// mattsta/h3 v4 fork — see `priv/h3/README.md` for provenance and the
/// re-vendoring recipe). Nothing outside the repo is referenced.
///
/// SIMD selection is COMPILE-TIME (H3's `simd/dispatch.c` has no runtime CPU
/// probe): the kernels we compile must match the `H3_HAS_*` macros we define,
/// and both must match what the resolved *target* CPU can actually execute. We
/// key off Zig's target CPU features rather than the fork's CMake `check_c_*`
/// probes — this is exact for the resolved `-Dtarget` (default = the host) and
/// cannot SIGILL, because we never enable an ISA the target lacks.
///
///   * aarch64: NEON is baseline (always present), no `-m` flag. Per the fork's
///     A/B audit only the pointInPoly kernel ships hand-NEON; bbox/vec3/latLng
///     route to the compiler's autovec of the scalar TUs. → `-DH3_HAS_NEON=1`.
///   * x86_64: AVX2 (`-mavx2 -mfma`) and, where the target has it, AVX-512
///     (`-mavx512f -mavx512dq -mfma`) — gated on the target's feature set.
///   * anything else: the scalar TUs (which always compile) — dispatch.c becomes
///     a no-op forwarder to them.
///
/// Discipline: dispatch.c gates on `#if defined(H3_HAS_AVX2|AVX512|NEON)` —
/// DEFINEDNESS, not value. The macro is defined on EVERY H3 TU (so dispatch.c,
/// itself compiled WITHOUT the `-m` flags, statically routes to the kernel),
/// while the ISA `-m` flags apply ONLY to that ISA's kernel TU. Each kernel TU
/// is additionally `#if`-guarded on its own macro, so it is a harmless empty TU
/// if the macro is absent.
///
/// `priv/h3/include/` is a single flattened include dir holding the hand-written
/// headers AND `h3api.h`, generated from upstream's `h3api.h.in` by filling its
/// version placeholders as CMake's `configure_file` would — without it `@cImport`/`#include "h3api.h"` would see only the `.in`
/// template). H3 is pure C99 with no external deps; `H3_EXPORT` resolves to
/// UNPREFIXED symbols so they link directly against the Zig externs in src/h3.zig.
fn addH3(b: *std.Build, mod: *std.Build.Module, target: std.Build.ResolvedTarget) void {
    // Module include path applies to every C source compiled into `mod`.
    mod.addIncludePath(b.path("priv/h3/include"));

    const arch = target.result.cpu.arch;
    const feats = target.result.cpu.features;
    const has_avx2 = arch == .x86_64 and
        std.Target.x86.featureSetHas(feats, .avx2) and
        std.Target.x86.featureSetHas(feats, .fma);
    const has_avx512 = has_avx2 and
        std.Target.x86.featureSetHas(feats, .avx512f) and
        std.Target.x86.featureSetHas(feats, .avx512dq);

    // Base TUs: the 19 LIB_SOURCE_FILES (CMakeLists.txt:241-259) + dispatch.c +
    // the scalar kernels (always compiled). Their flags carry the ISA macro so
    // dispatch.c routes to the right kernel; they carry NO `-m` ISA flag.
    const base_sources = [_][]const u8{
        // LIB_SOURCE_FILES (.c)
        "h3Assert.c",                "algos.c",
        "bbox.c",                    "polygon.c",
        "polyfill.c",                "h3Index.c",
        "vec2d.c",                   "vertex.c",
        "linkedGeo.c",               "localij.c",
        "latLng.c",                  "directedEdge.c",
        "iterGosper.c",              "mathExtensions.c",
        "iterators.c",               "faceijk.c",
        "baseCells.c",               "area.c",
        "cellsToMultiPoly.c",
        // Scalar SIMD (H3_SIMD_SCALAR_SOURCES) — always present; dispatch.c
        // forwards here for any kernel/arch without a hand-vectorized TU.
               "simd/dispatch.c",
        "simd/scalar/bbox_scalar.c", "simd/scalar/pointInPoly_scalar.c",
        "simd/scalar/vec3_scalar.c",
    };
    const base_flags: []const []const u8 = if (arch == .aarch64)
        &.{ "-std=gnu11", "-DH3_HAS_NEON=1" }
    else if (has_avx512)
        &.{ "-std=gnu11", "-DH3_HAS_AVX2=1", "-DH3_HAS_AVX512=1" }
    else if (has_avx2)
        &.{ "-std=gnu11", "-DH3_HAS_AVX2=1" }
    else
        &.{"-std=gnu11"};
    mod.addCSourceFiles(.{
        .root = b.path("priv/h3/lib"),
        .files = &base_sources,
        .flags = base_flags,
    });

    // Per-ISA kernel TUs — compiled with their `-m` flag, only for the ISAs the
    // resolved target supports.
    if (arch == .aarch64) {
        mod.addCSourceFiles(.{
            .root = b.path("priv/h3/lib"),
            .files = &.{"simd/neon/pointInPoly_neon.c"},
            .flags = &.{ "-std=gnu11", "-DH3_HAS_NEON=1" }, // NEON is baseline: no -m flag
        });
    }
    if (has_avx2) {
        mod.addCSourceFiles(.{
            .root = b.path("priv/h3/lib"),
            .files = &.{
                "simd/avx2/bbox_avx2.c",
                "simd/avx2/pointInPoly_avx2.c",
                "simd/avx2/vec3_avx2.c",
            },
            .flags = &.{ "-std=gnu11", "-mavx2", "-mfma", "-DH3_HAS_AVX2=1" },
        });
    }
    if (has_avx512) {
        mod.addCSourceFiles(.{
            .root = b.path("priv/h3/lib"),
            .files = &.{"simd/avx512/vec3_avx512.c"},
            .flags = &.{ "-std=gnu11", "-mavx512f", "-mavx512dq", "-mfma", "-DH3_HAS_AVX2=1", "-DH3_HAS_AVX512=1" },
        });
    }
}

/// A test run that runs every time it is asked for. Zig 0.17 caches a run
/// step whose inputs did not change, so a second `zig build test` would report
/// no tests at all — and the pg driver's tests run against a live database,
/// whose state is no input of the build. A run that executed nothing is not a
/// run that passed (scripts/_zig_build_test.py refuses one).
fn alwaysRun(b: *std.Build, artifact: *std.Build.Step.Compile) *std.Build.Step.Run {
    const run = b.addRunArtifact(artifact);
    run.has_side_effects = true;
    return run;
}
