"""The constants that bounds PROOFS name, extracted so they can be exercised.

A `// bounded: <why>` or `# bounded: <why>` comment is a CLAIM, and both gates
accept it on sight. That is the honest design — a person can see a bound a
matcher cannot — and it is also the weak joint: a proof that was true when it
was written, or was never true, reads exactly like one that holds. Nothing in
the platform re-checks them.

Most proofs cannot be re-checked by a machine at all. "the branch condition IS
the bound", "@mod by 7 is 0..6", "a u64's low half is 32 bits" are arguments
about the code in front of them, and a test that could evaluate those would be
a compiler. But a proof that names a CONSTANT — `REQUEST_MAX_IN_LIST`,
`MAX_HEADER_SIZE`, a literal like 1664 — makes a claim with a number in it, and
a number is something a test can exceed by one and watch what happens.

This module is the extraction half: it reads both trees, finds every
justification comment a scanner accepts, and pulls out the constants each one
names. `scripts/test_bounds_proofs.py` is the driving half, and it holds the
drivers — because which entry point reaches a given site is knowledge about the
platform, not about comments.

A proof whose constant no driver reaches is `unverified`. That is a count in
the report, not a failure: an unexercised proof is not a wrong proof, and
turning "I could not check this" into a red gate would only teach people to
write proofs that name no constants at all.
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass

_ROOT = pathlib.Path(__file__).resolve().parent.parent

#: A justification comment, in either language's spelling.
_RE_PROOF = re.compile(r"(?://|#)\s*(bounded|checked|unreachable):\s*(.+)$")

#: A named constant inside a proof: SCREAMING_SNAKE, at least three characters
#: so `N` and `UTF` do not count as claims about a number.
_RE_CONST_NAME = re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b")

#: A numeric literal inside a proof, `_` separators included.
_RE_CONST_LITERAL = re.compile(r"\b(\d[\d_]*)\b")

#: The smallest literal read as a ceiling. Below this a number in a proof is
#: almost always a field width or a small range, not a limit to exceed.
MIN_LITERAL_CEILING = 8

#: A literal only claims a CEILING when the prose around it says so. Without
#: this every bit width (64, 32), every field length and every RFC number
#: (7231, 6455) counts as a number to exceed, and the inventory stops meaning
#: anything. A named constant needs no such hint - naming one IS the claim.
_RE_LIMIT_WORD = re.compile(
    r"\b(?:at most|no more than|cap(?:s|ped|ping)?|ceiling|limit(?:s|ed)?|"
    r"max(?:imum)?|refus\w+ above|bounded (?:by|at)|below)\b",
    re.IGNORECASE,
)

#: Words that look like constants and name no number.
_NOT_CONSTANTS: frozenset[str] = frozenset(
    {
        "IS",
        "NOT",
        "AND",
        "OR",
        "THE",
        "SET_ITEM",
        "PY_SSIZE_T",
        "HTTP_1",
    }
)


@dataclass(frozen=True, slots=True)
class Proof:
    """One justification comment, and the numbers it claims bound the site."""

    path: str
    lineno: int
    kind: str
    text: str
    constants: tuple[str, ...]

    @property
    def names_a_constant(self) -> bool:
        return bool(self.constants)

    def render(self) -> str:
        named = ", ".join(self.constants) if self.constants else "-"
        return f"{self.path}:{self.lineno}: [{self.kind}] {named} :: {self.text[:90]}"


def constants_in(text: str) -> tuple[str, ...]:
    """Every constant a proof's prose names, named ones before literals."""
    names = [n for n in _RE_CONST_NAME.findall(text) if n not in _NOT_CONSTANTS]
    literals = (
        [
            lit
            for lit in _RE_CONST_LITERAL.findall(text)
            if int(lit.replace("_", "")) >= MIN_LITERAL_CEILING
        ]
        if _RE_LIMIT_WORD.search(text)
        else []
    )
    seen: list[str] = []
    for item in [*names, *literals]:
        if item not in seen:
            seen.append(item)
    return tuple(seen)


def proofs_in_file(path: pathlib.Path) -> list[Proof]:
    """Every justification comment in one file, with its constants."""
    rel = str(path.relative_to(_ROOT)) if path.is_relative_to(_ROOT) else path.name
    out: list[Proof] = []
    for idx, line in enumerate(
        path.read_text(encoding="utf-8", errors="replace").splitlines()
    ):
        match = _RE_PROOF.search(line)
        if match is None:
            continue
        text = match.group(2).strip()
        out.append(
            Proof(
                path=rel,
                lineno=idx + 1,
                kind=match.group(1),
                text=text,
                constants=constants_in(text),
            )
        )
    return out


def collect(roots: tuple[pathlib.Path, ...], suffix: str) -> list[Proof]:
    """Every proof under these roots, in file then line order."""
    out: list[Proof] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob(f"*{suffix}")):
            out.extend(proofs_in_file(path))
    return out


def native_proofs() -> list[Proof]:
    return collect((_ROOT / "zig" / "src",), ".zig")


def python_proofs() -> list[Proof]:
    return collect((_ROOT / "hyperdjango",), ".py")


def all_proofs() -> list[Proof]:
    return [*native_proofs(), *python_proofs()]


#: A `usize` ceiling declared in the native tree. A driver has to exceed the
#: number the SOURCE holds, not a copy of it, or the day the constant moves is
#: the day the driver quietly stops driving anything one over.
_RE_USIZE_CONST = re.compile(
    r"^\s*(?:pub )?const ([A-Z][A-Z0-9_]*): usize = (\d[\d_]*);", re.MULTILINE
)


def native_usize_constants() -> dict[str, int]:
    """Every `const NAME: usize = N;` under `zig/src`, by name.

    A later declaration of the same name wins, which is only reachable if two
    files declare one — in which case the drivers that use it are already
    asking an ambiguous question and the report should say so loudly rather
    than silently pick the first.
    """
    found: dict[str, int] = {}
    for path in sorted((_ROOT / "zig" / "src").rglob("*.zig")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _RE_USIZE_CONST.finditer(text):
            found[match.group(1)] = int(match.group(2).replace("_", ""))
    return found


#: Constants `scripts/test_bounds_proofs.py` drives one over. Declared HERE so
#: the scanners can say how much of their proof inventory anything exercises
#: without importing a test; that file asserts its driver table is exactly this
#: set, so the two cannot drift into a report claiming coverage that is gone.
DRIVEN_CONSTANTS: frozenset[str] = frozenset(
    {
        "REQUEST_MAX_LIMIT",
        "REQUEST_MAX_OFFSET",
        "REQUEST_MAX_IN_LIST",
        "REQUEST_MAX_BULK_ROWS",
        "REQUEST_MAX_HEADERS",
        "REQUEST_MAX_COOKIES",
        "REQUEST_MAX_SEARCH_LEN",
        "REQUEST_MAX_SEARCH_TERMS",
        "REQUEST_MAX_NESTING",
        "REQUEST_MAX_RENDER_DIGITS",
        "DATA_UPLOAD_MAX_NUMBER_FIELDS",
        "MAX_RESULT_FORMAT_OIDS",
        "row_id_ceiling",
        "MAX_ROUTE_PARAMS",
        "MAX_ROUTERS",
        "MAX_BASE_ALPHABET_BYTES",
        "MAX_BASE_DIGITS",
        "MAX_BASE_VALUE_BYTES",
        "MAX_RANDOM_BYTES",
        "MAX_NODE_NAME_LEN",
        "MAX_NODES",
        "MD5_KETAMA_REPLICAS",
        "MAX_VNODES",
        "MAX_WEIGHT",
        "MAX_REALTIME_OFFSET_NS",
        "MAX_BUCKETS",
        "MAX_WATERMARKS",
        "MARKUP_METHOD_ARGS_MAX",
        "MAX_SRVNAME_LEN",
        "MAX_GOSPER_EDGES",
        "MAX_GRID_DISK_K",
    }
)


def driven_constants() -> frozenset[str]:
    """The constants a driver exceeds by one."""
    return DRIVEN_CONSTANTS


@dataclass(frozen=True, slots=True)
class ProofInventory:
    """How many proofs there are, and how many make a checkable claim."""

    total: int
    naming_a_constant: int

    @property
    def unverifiable(self) -> int:
        """Proofs that are an argument about the code, not a number to exceed."""
        return self.total - self.naming_a_constant


def inventory(proofs: list[Proof]) -> ProofInventory:
    return ProofInventory(
        total=len(proofs),
        naming_a_constant=sum(1 for p in proofs if p.names_a_constant),
    )


def record(proofs: list[Proof], driven: frozenset[str] = frozenset()) -> dict[str, int]:
    """The proof counts, as an allowlist holds them for the doctor to read."""
    inv = inventory(proofs)
    exercised = sum(1 for p in proofs if set(p.constants) & driven)
    return {
        "total": inv.total,
        "naming_a_constant": inv.naming_a_constant,
        "exercised": exercised,
        "unverified": inv.naming_a_constant - exercised,
    }


def render(proofs: list[Proof], driven: frozenset[str] = frozenset()) -> str:
    """The proof inventory, and how much of it anything actually exercises."""
    inv = inventory(proofs)
    exercised = [p for p in proofs if set(p.constants) & driven]
    lines = [
        "bounds proofs — claims the gates accept on sight",
        "",
        f"  total                {inv.total:>5}",
        f"  naming a constant    {inv.naming_a_constant:>5}   a number a test can exceed by one",
        f"  argument only        {inv.unverifiable:>5}   a claim about the code, not a number",
        f"  exercised            {len(exercised):>5}   driven one over the constant",
        f"  unverified           {inv.naming_a_constant - len(exercised):>5}   names a constant no driver reaches",
    ]
    counted: dict[str, int] = {}
    for proof in proofs:
        for const in proof.constants:
            counted[const] = counted.get(const, 0) + 1
    if counted:
        lines.append("")
        lines.append("constants named, most cited first")
        for const, n in sorted(counted.items(), key=lambda kv: (-kv[1], kv[0]))[:25]:
            mark = "driven" if const in driven else ""
            lines.append(f"  {const:<44}{n:>5}  {mark}")
    return "\n".join(lines)
