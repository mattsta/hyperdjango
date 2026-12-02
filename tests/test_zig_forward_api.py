"""Gate: no Zig construct that 0.17 removed or deprecated is in our Zig code.

Zig 0.17 removed some language constructs and std APIs and deprecated
others, to be removed in 0.18; the compiler warns about neither the
deprecated names nor `@bitCast`'s changed meaning. The native extension was
moved off all of them (docs/internal/zig017), so the 0.18 removals are
already done. This gate keeps it that way: it scans `zig/src/**.zig`,
`zig/bench/**.zig` and
`zig/build.zig` (code only — comments and string literals are blanked first,
so a sentence about `@enumFromInt` or a template's `"**"` operator is not a
use) and refuses each construct below by name, with its replacement. The
allowlist is EMPTY. The vendored translate-c package under `zig/priv/` is
upstream code and is not scanned.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ZIG_DIR = REPO_ROOT / "zig"


@dataclass(frozen=True, slots=True)
class Refused:
    """One construct and what replaces it."""

    pattern: re.Pattern[str]
    name: str
    instead: str


REFUSED: tuple[Refused, ...] = (
    Refused(
        re.compile(r"@c(Import|Include|Define)\b"),
        "@cImport",
        "the python_c module (build.zig, vendored translate-c)",
    ),
    Refused(
        re.compile(r"\*\*"),
        "array multiplication `a ** n`",
        "@splat(v) with a known result type, or repeat() for byte strings",
    ),
    Refused(re.compile(r"@intFromEnum\b"), "@intFromEnum", "@backingInt"),
    Refused(re.compile(r"@enumFromInt\b"), "@enumFromInt", "@fromBackingInt"),
    Refused(re.compile(r"\bstd\.builtin\b"), "std.builtin", "std.lang"),
    Refused(re.compile(r"\bOptimizeMode\b"), "OptimizeMode", "std.lang.Optimize"),
    Refused(
        re.compile(r"\.(ReleaseFast|ReleaseSafe|ReleaseSmall)\b|==\s*\.Debug\b"),
        "the old optimize tags",
        ".fast/.safe/.small/.debug",
    ),
    Refused(
        re.compile(r"(\bbuiltin|@import\(\"builtin\"\))\.mode\b"),
        "builtin.mode",
        "builtin.optimize",
    ),
    Refused(
        re.compile(r"(\bbuiltin|@import\(\"builtin\"\))\.(os|cpu|abi|object_format)\b"),
        "builtin.os/cpu/abi/object_format",
        "builtin.target.os/cpu/abi/ofmt",
    ),
    Refused(
        re.compile(r"\bstd\.debug\.runtime_safety\b"),
        "std.debug.runtime_safety",
        "builtin.optimize.runtimeSafety()",
    ),
    Refused(
        re.compile(r"\bstd\.ArrayList(Unmanaged|Aligned|AlignedUnmanaged)\b"),
        "std.ArrayListUnmanaged/Aligned",
        "std.ArrayList / std.array_list.Aligned",
    ),
    Refused(
        re.compile(
            r"\bstd\.fmt\.(bufPrint|bufPrintZ|bufPrintSentinel|BufPrintError)\b"
        ),
        "std.fmt.bufPrint*",
        "std.mem.print / std.mem.printSentinel",
    ),
    Refused(
        re.compile(r"\bstd\.fmt\.allocPrint(Sentinel)?\b"),
        "std.fmt.allocPrint",
        "allocator.print / allocator.printSentinel",
    ),
    Refused(re.compile(r"\.dupeZ\("), "Allocator.dupeZ", "dupeSentinel(u8, x, 0)"),
    Refused(
        re.compile(r"\bstd\.mem\.(last)?[iI]ndexOf\w*\b"),
        "std.mem.indexOf*",
        "std.mem.find*",
    ),
    Refused(
        re.compile(r"\bstd\.fs\.(path|max_path_bytes|max_name_bytes)\b"),
        "std.fs.path / max_*_bytes",
        "std.Io.Dir.path / std.Io.Dir.max_*_bytes",
    ),
    Refused(
        re.compile(
            r"\bstd\.heap\.(DebugAllocator|Check|StackFallbackAllocator|stackFallback)\b"
        ),
        "std.heap.DebugAllocator/StackFallback",
        "std.heap.SafeAllocator / BufferFirstAllocator",
    ),
    Refused(
        re.compile(r"\bstd\.unicode\.utf8Decode\b"),
        "std.unicode.utf8Decode",
        "json_writer.decodeUtf8Prefix",
    ),
    Refused(
        re.compile(r"\bstd\.meta\.(fields|field(Info|Names|Types))\b"),
        "std.meta.fields/fieldInfo/fieldNames/fieldTypes",
        '@typeInfo(T).@"struct".field_names/field_types/field_attrs',
    ),
    Refused(
        re.compile(r"\b(StructField|EnumField|UnionField|Declaration)\b"),
        "the per-field reflection types",
        'the struct-of-arrays @typeInfo(T).@"struct" (field_names, field_types, field_attrs, decl_names)',
    ),
    Refused(re.compile(r"\bstd\.io\b"), "std.io", "std.Io"),
    Refused(re.compile(r"\.is_const\b"), "Pointer.is_const", 'Pointer.attrs.@"const"'),
    Refused(
        re.compile(
            r"\b(IntegerBitSet|ArrayBitSet|StaticBitSet|DynamicBitSetUnmanaged|DynamicBitSet)\b"
        ),
        "the old bit_set names",
        "std.bit_set.Integer/Array/Static/Dynamic",
    ),
    Refused(
        re.compile(r"\.getLast(OrNull)?\("), "ArrayList.getLast*", "last() / lastPtr()"
    ),
    Refused(re.compile(r"\bvoid\{\}"), "void{}", "{}"),
    Refused(
        re.compile(r"\berrdefer\s*\|"),
        "errdefer capture",
        "a wrapper that catches the error",
    ),
    Refused(re.compile(r"\bi0\b"), "i0", "u0"),
    Refused(re.compile(r"\.link_once\b"), "link_once linkage", "weak"),
)

_ALLOWED: frozenset[str] = frozenset()


def code_only(source: str) -> str:
    """``source`` with every comment and string/char literal blanked, line
    structure kept, so a finding's line number is the source's. The module
    name in ``@import("…")`` is kept: it is code, not text."""
    out: list[str] = []
    for line in source.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("\\\\"):
            out.append("")
            continue
        buf: list[str] = []
        i = 0
        while i < len(line):
            ch = line[i]
            if line.startswith("//", i):
                break
            if ch in "\"'":
                quote = ch
                j = i + 1
                while j < len(line) and line[j] != quote:
                    j += 2 if line[j] == "\\" else 1
                keep = "".join(buf).endswith("@import(")
                buf.append(line[i : j + 1] if keep else quote + quote)
                i = j + 1
                continue
            buf.append(ch)
            i += 1
        out.append("".join(buf))
    return "\n".join(out)


def violations_in(source: str, label: str) -> list[str]:
    found: list[str] = []
    for lineno, line in enumerate(code_only(source).split("\n"), 1):
        for rule in REFUSED:
            if rule.pattern.search(line):
                found.append(f"{label}:{lineno}: {rule.name} — use {rule.instead}")
    return found


def _sources() -> list[Path]:
    files = [
        p
        for root in ("src", "bench")
        for p in sorted(shipped((ZIG_DIR / root), "*.zig"))
    ]
    return [*files, ZIG_DIR / "build.zig"]


def test_planted_constructs_are_refused_and_prose_is_not() -> None:
    planted = (
        "const a = [_]u8{0} ** 4;\n"
        "const b = @intFromEnum(x);\n"
        "const c = std.mem.indexOfScalar(u8, s, 'x');\n"
        'const d = std.fmt.allocPrint(gpa, "{d}", .{1});\n'
        'const e = @import("builtin").mode;\n'
        "const f = std.heap.DebugAllocator(.{});\n"
    )
    found = violations_in(planted, "planted.zig")
    assert [f.split(":")[1] for f in found] == ["1", "2", "3", "4", "5", "6"], found
    prose = (
        '// @enumFromInt used to be the name; "**" is a template operator\n'
        'const op = "**";\n'
        "const s = std.mem.find(u8, a, b);\n"
        "\\\\ a multiline string with ** in it\n"
        "const t = builtin.target.os.tag;\n"
    )
    assert violations_in(prose, "prose.zig") == []


def test_no_zig_source_uses_a_removed_or_deprecated_construct() -> None:
    found: list[str] = []
    for path in _sources():
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED:
            continue
        source = read_source(path)
        if source is None:
            continue
        found += violations_in(source, rel)
    assert not found, (
        f"{len(found)} use(s) of a construct Zig 0.17 removed or deprecated "
        "(the 0.18 removals are already done; keep them done):\n" + "\n".join(found)
    )
