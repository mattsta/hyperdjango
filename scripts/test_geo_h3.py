#!/usr/bin/env python3
# hyper-test: unit
"""The H3 surface added at the 4.7.0 re-vendor (``hyperdjango.geo``).

What this proves, against H3's own expected values (the fork's
``src/apps/testapps/testVertex.c``, ``testGosperIter.c`` and
``tests/cli/edgeToVertexes.txt``, ported):

* ``edge_to_vertexes`` answers H3's CLI case exactly, gives two distinct
  vertex-mode indexes at the edge's resolution for a hexagon's and a
  pentagon's edges, and refuses by name everything that is not a directed
  edge: H3_NULL, a cell, an edge with direction 0, a pentagon's deleted K
  edge, a negative int, an int with bit 63 set, a str;
* ``gosper_boundary_edges`` returns, up to rotation, exactly the edge
  sequences H3's tests pin (hexagon and pentagon, res deltas 0, 1 and 2);
  for every res-0 cell outlined at res 0..4 and for the finer cells H3's
  tests use (res 5..15, deltas 0..5) it returns 6·3^d edges for a hexagon
  and 5·3^d for a pentagon, all distinct directed edges at the child
  resolution whose origin descends from the cell, and the outline closes
  EXACTLY: each edge's end vertex is the next edge's start vertex, around
  to the first (the vertex-exact form of the floating-point check H3's own
  test carries a TODO for);
* it refuses an invalid cell, a child resolution outside 0..15 or coarser
  than the cell, and a negative or overflowing cell;
* the edge ceiling, one over: a hexagon outlined ten resolutions down is
  exactly ``GOSPER_MAX_EDGES`` and is returned, a pentagon there is under
  it and returned, and the next counts (a pentagon or hexagon eleven
  down) are refused — a res-0 hexagon outlined at res 15 (86 million edges)
  is refused having held under a megabyte, so the refusal comes before the
  list is built;
* ``grid_disk`` / ``grid_disk_distances`` refuse a ``k`` past a C ``int``
  rather than casting it: the ``c_long -> c_int`` ``@intCast`` before
  ``maxGridDiskSize`` was unchecked, which a safety-checked build traps on
  and ReleaseFast leaves undefined (a truncated ``k`` is a different disk).
* the disk ceiling, one over: ``GRID_DISK_MAX_K`` is the largest ``k`` whose
  disk (``3k(k+1)+1`` cells, ``GRID_DISK_MAX_CELLS``) fits the largest
  request-built ``IN`` the platform allows (``REQUEST_MAX_IN_LIST``'s
  ``max_value``) and the next ``k`` does not; at it both entry points return
  the full disk, one over both are refused by name, and a ``k`` of 4096 (50
  million cells, ~400 MB of slots before the fix) is refused with the
  process's peak RSS unmoved — the slots come from ``malloc``, which
  ``tracemalloc`` cannot see, so RSS is the measure.

Every case runs under the Debug build too (``--build=debug``), where Zig's
safety checks trap what ReleaseFast accepts.

Peak RSS: 110 MB measured from outside (``/usr/bin/time -l``, ReleaseFast) —
the at-ceiling outline, 354,294 edge ints in one list. The at-ceiling disk
(99,919 cells, and the same again as ``(cell, distance)`` pairs) stays under it.
"""

import resource
import sys

from hyperdjango import geo
from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation

H3_NULL = 0
CELL_MODE = 1
DIRECTED_EDGE_MODE = 2
VERTEX_MODE = 4
MODE_SHIFT = 59
RESERVED_SHIFT = 56
MODE_MASK = 0xF << MODE_SHIFT
RESERVED_MASK = 0x7 << RESERVED_SHIFT
K_AXES_DIGIT = 1

#: The res-0 cell of base cell 0; base cell b is this plus b << 45.
RES0_BASE = 0x8001FFFFFFFFFFF
RES0_CELLS = [RES0_BASE + (b << 45) for b in range(122)]

#: ru_maxrss is bytes on Darwin and kilobytes on Linux.
_RSS_DIVISOR = 1 if sys.platform == "darwin" else 1024

#: How far this process's peak RSS may rise across a refused over-ceiling call.
#: The refusal allocates nothing; the slack is for the interpreter's own noise.
REFUSAL_RSS_SLACK = 32 << 20


def peak_rss_bytes() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * _RSS_DIVISOR


SF_RES9 = geo.lat_lng_to_cell(37.779265, -122.419277, 9)  # testVertex.c sfGeo
PENTAGON_RES2 = 0x823007FFFFFFFFF


def mode(index: int) -> int:
    return (index & MODE_MASK) >> MODE_SHIFT


def with_mode(index: int, new_mode: int, reserved: int) -> int:
    cleared = index & ~MODE_MASK & ~RESERVED_MASK
    return cleared | (new_mode << MODE_SHIFT) | (reserved << RESERVED_SHIFT)


def edge_origin(edge: int) -> int:
    """H3's getDirectedEdgeOrigin: the edge in cell mode, direction cleared."""
    return with_mode(edge, CELL_MODE, 0)


def refused(call, kind: type[Exception]) -> bool:
    try:
        call()
    except kind:
        return True
    return False


def is_rotation(got: list[int], expected: list[int]) -> bool:
    if len(got) != len(expected) or not got:
        return False
    if got[0] not in expected:
        return False
    offset = expected.index(got[0])
    return all(
        got[i] == expected[(offset + i) % len(expected)] for i in range(len(got))
    )


# ── edge_to_vertexes ─────────────────────────────────────────────────────────


def test_edge_to_vertexes() -> None:
    print("\n── edge_to_vertexes ──")
    check(
        "H3's CLI case: 115283473fffffff -> 255283463fffffff, 22528340ffffffff",
        geo.edge_to_vertexes(0x115283473FFFFFFF)
        == (0x255283463FFFFFFF, 0x22528340FFFFFFFF),
        repr([hex(v) for v in geo.edge_to_vertexes(0x115283473FFFFFFF)]),
    )

    for label, cell, sides in (
        ("hexagon", SF_RES9, 6),
        ("pentagon", PENTAGON_RES2, 5),
    ):
        edges = geo.gosper_boundary_edges(cell, geo.get_resolution(cell))
        check(f"a {label} has {sides} edges", len(edges) == sides, repr(edges))
        pairs = [geo.edge_to_vertexes(e) for e in edges]
        check(
            f"every {label} edge has two distinct vertex-mode indexes at its res",
            all(
                v1 != v2
                and mode(v1) == VERTEX_MODE
                and mode(v2) == VERTEX_MODE
                and geo.get_resolution(v1) == geo.get_resolution(cell)
                and geo.get_resolution(v2) == geo.get_resolution(cell)
                for v1, v2 in pairs
            ),
            repr(pairs),
        )
        check(
            f"the {label}'s {sides} start vertexes are its {sides} distinct vertexes",
            len({v1 for v1, _ in pairs}) == sides,
        )

    cases = {
        "H3_NULL": (lambda: geo.edge_to_vertexes(H3_NULL), ValueError),
        "a cell": (lambda: geo.edge_to_vertexes(SF_RES9), ValueError),
        "H3's CLI non-edge 85283473fffffff": (
            lambda: geo.edge_to_vertexes(0x85283473FFFFFFF),
            ValueError,
        ),
        "an edge with direction 0": (
            lambda: geo.edge_to_vertexes(with_mode(SF_RES9, DIRECTED_EDGE_MODE, 0)),
            ValueError,
        ),
        "a pentagon's deleted K edge": (
            lambda: geo.edge_to_vertexes(
                with_mode(PENTAGON_RES2, DIRECTED_EDGE_MODE, K_AXES_DIGIT)
            ),
            ValueError,
        ),
        "a vertex": (
            lambda: geo.edge_to_vertexes(0x255283463FFFFFFF),
            ValueError,
        ),
        "a negative int": (lambda: geo.edge_to_vertexes(-1), ValueError),
        "an int with bit 63 set": (
            lambda: geo.edge_to_vertexes(1 << 63),
            OverflowError,
        ),
        "a str": (lambda: geo.edge_to_vertexes("0x115283473fffffff"), TypeError),
    }
    found = {name: refused(call, kind) for name, (call, kind) in cases.items()}
    check(
        "refused: " + ", ".join(cases),
        all(found.values()),
        repr({k: v for k, v in found.items() if not v}),
    )


# ── gosper_boundary_edges: H3's expected sequences ───────────────────────────

EXPECTED: dict[str, tuple[int, int, list[int]]] = {
    "just_hex_2": (
        0x820887FFFFFFFFF,
        2,
        [
            0x1320887FFFFFFFFF,
            0x1120887FFFFFFFFF,
            0x1520887FFFFFFFFF,
            0x1420887FFFFFFFFF,
            0x1620887FFFFFFFFF,
            0x1220887FFFFFFFFF,
        ],
    ),
    "just_pent_2": (
        0x820807FFFFFFFFF,
        2,
        [
            0x1320807FFFFFFFFF,
            0x1520807FFFFFFFFF,
            0x1420807FFFFFFFFF,
            0x1620807FFFFFFFFF,
            0x1220807FFFFFFFFF,
        ],
    ),
    "pent_edges_2_to_4": (
        0x820807FFFFFFFFF,
        4,
        [
            0x11408053FFFFFFFF,
            0x15408053FFFFFFFF,
            0x1140805BFFFFFFFF,
            0x1540805BFFFFFFFF,
            0x1440805BFFFFFFFF,
            0x15408059FFFFFFFF,
            0x14408059FFFFFFFF,
            0x16408059FFFFFFFF,
            0x1440805DFFFFFFFF,
            0x1540804BFFFFFFFF,
            0x1440804BFFFFFFFF,
            0x15408049FFFFFFFF,
            0x14408049FFFFFFFF,
            0x16408049FFFFFFFF,
            0x1440804DFFFFFFFF,
            0x1640804DFFFFFFFF,
            0x1240804DFFFFFFFF,
            0x16408045FFFFFFFF,
            0x14408069FFFFFFFF,
            0x16408069FFFFFFFF,
            0x1440806DFFFFFFFF,
            0x1640806DFFFFFFFF,
            0x1240806DFFFFFFFF,
            0x16408065FFFFFFFF,
            0x12408065FFFFFFFF,
            0x13408065FFFFFFFF,
            0x12408067FFFFFFFF,
            0x1640802DFFFFFFFF,
            0x1240802DFFFFFFFF,
            0x16408025FFFFFFFF,
            0x12408025FFFFFFFF,
            0x13408025FFFFFFFF,
            0x12408027FFFFFFFF,
            0x13408027FFFFFFFF,
            0x11408027FFFFFFFF,
            0x13408023FFFFFFFF,
            0x12408035FFFFFFFF,
            0x13408035FFFFFFFF,
            0x12408037FFFFFFFF,
            0x13408037FFFFFFFF,
            0x11408037FFFFFFFF,
            0x13408033FFFFFFFF,
            0x11408033FFFFFFFF,
            0x15408033FFFFFFFF,
            0x1140803BFFFFFFFF,
        ],
    ),
    "pent_edges_1_to_3": (
        0x81083FFFFFFFFFF,
        3,
        [
            0x113082BFFFFFFFFF,
            0x1330829FFFFFFFFF,
            0x1130829FFFFFFFFF,
            0x1530829FFFFFFFFF,
            0x113082DFFFFFFFFF,
            0x153082DFFFFFFFFF,
            0x143082DFFFFFFFFF,
            0x153082CFFFFFFFFF,
            0x143082CFFFFFFFFF,
            0x1530821FFFFFFFFF,
            0x1130825FFFFFFFFF,
            0x1530825FFFFFFFFF,
            0x1430825FFFFFFFFF,
            0x1530824FFFFFFFFF,
            0x1430824FFFFFFFFF,
            0x1630824FFFFFFFFF,
            0x1430826FFFFFFFFF,
            0x1630826FFFFFFFFF,
            0x1430835FFFFFFFFF,
            0x1530834FFFFFFFFF,
            0x1430834FFFFFFFFF,
            0x1630834FFFFFFFFF,
            0x1430836FFFFFFFFF,
            0x1630836FFFFFFFFF,
            0x1230836FFFFFFFFF,
            0x1630832FFFFFFFFF,
            0x1230832FFFFFFFFF,
            0x1630814FFFFFFFFF,
            0x1430816FFFFFFFFF,
            0x1630816FFFFFFFFF,
            0x1230816FFFFFFFFF,
            0x1630812FFFFFFFFF,
            0x1230812FFFFFFFFF,
            0x1330812FFFFFFFFF,
            0x1230813FFFFFFFFF,
            0x1330813FFFFFFFFF,
            0x123081EFFFFFFFFF,
            0x163081AFFFFFFFFF,
            0x123081AFFFFFFFFF,
            0x133081AFFFFFFFFF,
            0x123081BFFFFFFFFF,
            0x133081BFFFFFFFFF,
            0x113081BFFFFFFFFF,
            0x1330819FFFFFFFFF,
            0x1130819FFFFFFFFF,
        ],
    ),
    "hex_edges_1_to_3": (
        0x81C67FFFFFFFFFF,
        3,
        [
            0x133C64AFFFFFFFFF,
            0x123C64BFFFFFFFFF,
            0x133C64BFFFFFFFFF,
            0x113C64BFFFFFFFFF,
            0x133C649FFFFFFFFF,
            0x113C649FFFFFFFFF,
            0x153C649FFFFFFFFF,
            0x113C64DFFFFFFFFF,
            0x153C64DFFFFFFFFF,
            0x113C66BFFFFFFFFF,
            0x133C669FFFFFFFFF,
            0x113C669FFFFFFFFF,
            0x153C669FFFFFFFFF,
            0x113C66DFFFFFFFFF,
            0x153C66DFFFFFFFFF,
            0x143C66DFFFFFFFFF,
            0x153C66CFFFFFFFFF,
            0x143C66CFFFFFFFFF,
            0x153C661FFFFFFFFF,
            0x113C665FFFFFFFFF,
            0x153C665FFFFFFFFF,
            0x143C665FFFFFFFFF,
            0x153C664FFFFFFFFF,
            0x143C664FFFFFFFFF,
            0x163C664FFFFFFFFF,
            0x143C666FFFFFFFFF,
            0x163C666FFFFFFFFF,
            0x143C675FFFFFFFFF,
            0x153C674FFFFFFFFF,
            0x143C674FFFFFFFFF,
            0x163C674FFFFFFFFF,
            0x143C676FFFFFFFFF,
            0x163C676FFFFFFFFF,
            0x123C676FFFFFFFFF,
            0x163C672FFFFFFFFF,
            0x123C672FFFFFFFFF,
            0x163C654FFFFFFFFF,
            0x143C656FFFFFFFFF,
            0x163C656FFFFFFFFF,
            0x123C656FFFFFFFFF,
            0x163C652FFFFFFFFF,
            0x123C652FFFFFFFFF,
            0x133C652FFFFFFFFF,
            0x123C653FFFFFFFFF,
            0x133C653FFFFFFFFF,
            0x123C65EFFFFFFFFF,
            0x163C65AFFFFFFFFF,
            0x123C65AFFFFFFFFF,
            0x133C65AFFFFFFFFF,
            0x123C65BFFFFFFFFF,
            0x133C65BFFFFFFFFF,
            0x113C65BFFFFFFFFF,
            0x133C659FFFFFFFFF,
            0x113C659FFFFFFFFF,
        ],
    ),
    "hex_edges_2_to_4": (
        0x82C64FFFFFFFFFF,
        4,
        [
            0x134C6497FFFFFFFF,
            0x114C6497FFFFFFFF,
            0x134C6493FFFFFFFF,
            0x114C6493FFFFFFFF,
            0x154C6493FFFFFFFF,
            0x114C649BFFFFFFFF,
            0x154C649BFFFFFFFF,
            0x144C649BFFFFFFFF,
            0x154C6499FFFFFFFF,
            0x114C64D3FFFFFFFF,
            0x154C64D3FFFFFFFF,
            0x114C64DBFFFFFFFF,
            0x154C64DBFFFFFFFF,
            0x144C64DBFFFFFFFF,
            0x154C64D9FFFFFFFF,
            0x144C64D9FFFFFFFF,
            0x164C64D9FFFFFFFF,
            0x144C64DDFFFFFFFF,
            0x154C64CBFFFFFFFF,
            0x144C64CBFFFFFFFF,
            0x154C64C9FFFFFFFF,
            0x144C64C9FFFFFFFF,
            0x164C64C9FFFFFFFF,
            0x144C64CDFFFFFFFF,
            0x164C64CDFFFFFFFF,
            0x124C64CDFFFFFFFF,
            0x164C64C5FFFFFFFF,
            0x144C64E9FFFFFFFF,
            0x164C64E9FFFFFFFF,
            0x144C64EDFFFFFFFF,
            0x164C64EDFFFFFFFF,
            0x124C64EDFFFFFFFF,
            0x164C64E5FFFFFFFF,
            0x124C64E5FFFFFFFF,
            0x134C64E5FFFFFFFF,
            0x124C64E7FFFFFFFF,
            0x164C64ADFFFFFFFF,
            0x124C64ADFFFFFFFF,
            0x164C64A5FFFFFFFF,
            0x124C64A5FFFFFFFF,
            0x134C64A5FFFFFFFF,
            0x124C64A7FFFFFFFF,
            0x134C64A7FFFFFFFF,
            0x114C64A7FFFFFFFF,
            0x134C64A3FFFFFFFF,
            0x124C64B5FFFFFFFF,
            0x134C64B5FFFFFFFF,
            0x124C64B7FFFFFFFF,
            0x134C64B7FFFFFFFF,
            0x114C64B7FFFFFFFF,
            0x134C64B3FFFFFFFF,
            0x114C64B3FFFFFFFF,
            0x154C64B3FFFFFFFF,
            0x114C64BBFFFFFFFF,
        ],
    ),
}


def test_gosper_expected() -> None:
    print("\n── gosper_boundary_edges: H3's pinned sequences ──")
    for name, (cell, child_res, expected) in EXPECTED.items():
        got = geo.gosper_boundary_edges(cell, child_res)
        check(
            f"{name}: a rotation of H3's {len(expected)} edges",
            is_rotation(got, expected),
            repr([hex(e) for e in got[:6]]),
        )


# ── gosper_boundary_edges: structure ─────────────────────────────────────────


def outline_problems(cell: int, child_res: int) -> list[str]:
    """Every way the outline of ``cell`` at ``child_res`` is not H3's island."""
    res = geo.get_resolution(cell)
    edges = geo.gosper_boundary_edges(cell, child_res)
    own_sides = len(geo.gosper_boundary_edges(cell, res))
    problems: list[str] = []
    if own_sides not in (5, 6):
        problems.append(f"{own_sides} sides")
    if len(edges) != own_sides * 3 ** (child_res - res):
        problems.append(f"{len(edges)} edges")
    if len(set(edges)) != len(edges):
        problems.append("a repeated edge")
    for edge in edges:
        if mode(edge) != DIRECTED_EDGE_MODE or geo.get_resolution(edge) != child_res:
            problems.append(f"{hex(edge)} is not an edge at res {child_res}")
            break
        if geo.cell_to_parent(edge_origin(edge), res) != cell:
            problems.append(f"{hex(edge)}'s origin is not under the cell")
            break
    pairs = [geo.edge_to_vertexes(e) for e in edges]
    for i, (_, end) in enumerate(pairs):
        if end != pairs[(i + 1) % len(pairs)][0]:
            problems.append(f"edge {i} does not meet edge {(i + 1) % len(pairs)}")
            break
    return [f"{hex(cell)}@{child_res}: {p}" for p in problems]


def test_gosper_structure() -> None:
    print("\n── gosper_boundary_edges: every res-0 cell at res 0..4 ──")
    problems: list[str] = []
    pentagons = 0
    for cell in RES0_CELLS:
        if len(geo.gosper_boundary_edges(cell, 0)) == 5:
            pentagons += 1
        for child_res in range(5):
            problems.extend(outline_problems(cell, child_res))
    check("H3's twelve res-0 pentagons are the 5-sided cells", pentagons == 12)
    check(
        "122 res-0 cells x res 0..4: counts, edges, origins, exact closure",
        not problems,
        repr(problems[:5]),
    )

    print("\n── gosper_boundary_edges: H3's finer cells, deltas 0..5 ──")
    finer = [
        0x8508000FFFFFFFF,  # res 5 hexagon
        0x85080003FFFFFFF,  # res 5 pentagon
        0x8808000009FFFFF,  # res 8 hexagon
        0x8808000001FFFFF,  # res 8 pentagon
        0x8A0800000017FFF,  # res 10 hexagon
        0x8A0800000007FFF,  # res 10 pentagon
        0x8E754E64992D6C7,  # res 14 hexagon
        0x8E0800000000007,  # res 14 pentagon
        0x8F754E64992D6D8,  # res 15 hexagon
        0x8F0800000000000,  # res 15 pentagon
    ]
    problems = []
    for cell in finer:
        res = geo.get_resolution(cell)
        for gap in range(6):
            if res + gap <= 15:
                problems.extend(outline_problems(cell, res + gap))
    check(
        "res 5/8/10/14/15 hexagons and pentagons, deltas 0..5",
        not problems,
        repr(problems[:5]),
    )


def test_gosper_refusals() -> None:
    print("\n── gosper_boundary_edges: refusals ──")
    edge = geo.gosper_boundary_edges(SF_RES9, 9)[0]
    cases = {
        "H3_NULL": (lambda: geo.gosper_boundary_edges(H3_NULL, 0), ValueError),
        "a directed edge": (lambda: geo.gosper_boundary_edges(edge, 9), ValueError),
        "a vertex": (
            lambda: geo.gosper_boundary_edges(0x255283463FFFFFFF, 5),
            ValueError,
        ),
        "a cell with a garbage digit": (
            lambda: geo.gosper_boundary_edges(0x7FFFFFFFFFFFFFFF, 15),
            ValueError,
        ),
        "child_res coarser than the cell": (
            lambda: geo.gosper_boundary_edges(SF_RES9, 8),
            ValueError,
        ),
        "child_res 16": (lambda: geo.gosper_boundary_edges(SF_RES9, 16), ValueError),
        "child_res -1": (lambda: geo.gosper_boundary_edges(RES0_BASE, -1), ValueError),
        "child_res past a C long": (
            lambda: geo.gosper_boundary_edges(RES0_BASE, 2**70),
            OverflowError,
        ),
        "a negative cell": (lambda: geo.gosper_boundary_edges(-5, 3), ValueError),
        "a cell with bit 63 set": (
            lambda: geo.gosper_boundary_edges(1 << 63, 3),
            OverflowError,
        ),
        "a str cell": (lambda: geo.gosper_boundary_edges("8f", 3), TypeError),
    }
    found = {name: refused(call, kind) for name, (call, kind) in cases.items()}
    check(
        "refused: " + ", ".join(cases),
        all(found.values()),
        repr({k: v for k, v in found.items() if not v}),
    )


def test_gosper_ceiling() -> None:
    print("\n── gosper_boundary_edges: the edge ceiling, one over ──")
    hexagon = next(c for c in RES0_CELLS if len(geo.gosper_boundary_edges(c, 0)) == 6)
    pentagon = next(c for c in RES0_CELLS if len(geo.gosper_boundary_edges(c, 0)) == 5)
    check(
        "GOSPER_MAX_EDGES is a hexagon ten resolutions down",
        geo.GOSPER_MAX_EDGES == 6 * 3**10,
        repr(geo.GOSPER_MAX_EDGES),
    )
    at_ceiling = geo.gosper_boundary_edges(hexagon, 10)
    check(
        "a hexagon outlined at res 10 is exactly the ceiling and is returned",
        len(at_ceiling) == geo.GOSPER_MAX_EDGES
        and len(set(at_ceiling)) == geo.GOSPER_MAX_EDGES,
        repr(len(at_ceiling)),
    )
    del at_ceiling
    check(
        "a pentagon outlined at res 10 is under it and is returned",
        len(geo.gosper_boundary_edges(pentagon, 10)) == 5 * 3**10,
    )
    for label, cell in (("pentagon", pentagon), ("hexagon", hexagon)):
        check(
            f"a {label} outlined at res 11 (the next count past it) is refused",
            refused(lambda c=cell: geo.gosper_boundary_edges(c, 11), ValueError),
        )
    measured = measure_allocation(lambda: geo.gosper_boundary_edges(hexagon, 15))
    check(
        "res 0 -> 15 (86 million edges) is refused before the list is built",
        isinstance(measured.raised, ValueError) and measured.peak_bytes < (1 << 20),
        f"{measured.raised!r}, held {measured.peak_bytes} bytes",
    )


# ── grid_disk k past a C int ─────────────────────────────────────────────────


def test_grid_disk_k_past_c_int() -> None:
    print("\n── grid_disk / grid_disk_distances: k past a C int ──")
    for name, call in (
        ("grid_disk", geo.grid_disk),
        ("grid_disk_distances", geo.grid_disk_distances),
    ):
        for k in (2**31, 2**32, 2**32 + 1):
            check(
                f"{name} refuses k = {k}, never answering for a wrapped k",
                refused(lambda c=call, k=k: c(SF_RES9, k), ValueError),
            )
    check("grid_disk k = 1 still answers", len(geo.grid_disk(SF_RES9, 1)) == 7)


# ── grid_disk: the disk ceiling, one over ────────────────────────────────────


def disk_cells(k: int) -> int:
    """H3's maxGridDiskSize: the cells a disk of radius ``k`` can hold."""
    return 3 * k * (k + 1) + 1


def test_grid_disk_ceiling() -> None:
    print("\n── grid_disk / grid_disk_distances: the disk ceiling, one over ──")
    k_max = geo.GRID_DISK_MAX_K
    in_list_max = SETTING_DEFINITIONS["REQUEST_MAX_IN_LIST"].max_value
    check(
        "GRID_DISK_MAX_CELLS is the disk at GRID_DISK_MAX_K",
        disk_cells(k_max) == geo.GRID_DISK_MAX_CELLS,
        f"k {k_max}, cells {geo.GRID_DISK_MAX_CELLS}",
    )
    check(
        "GRID_DISK_MAX_K is the largest k whose disk fits the largest request IN",
        disk_cells(k_max) <= in_list_max < disk_cells(k_max + 1),
        f"{disk_cells(k_max)} <= {in_list_max} < {disk_cells(k_max + 1)}",
    )
    at_ceiling = geo.grid_disk(SF_RES9, k_max)
    check(
        f"grid_disk at k = {k_max} returns the whole disk",
        len(at_ceiling) == geo.GRID_DISK_MAX_CELLS
        and len(set(at_ceiling)) == geo.GRID_DISK_MAX_CELLS
        and SF_RES9 in at_ceiling,
        repr(len(at_ceiling)),
    )
    del at_ceiling
    pairs = geo.grid_disk_distances(SF_RES9, k_max)
    check(
        f"grid_disk_distances at k = {k_max} returns the whole disk, rings 0..k",
        len(pairs) == geo.GRID_DISK_MAX_CELLS
        and {d for _, d in pairs} == set(range(k_max + 1))
        and sum(1 for _, d in pairs if d == k_max) == 6 * k_max,
        repr(len(pairs)),
    )
    del pairs
    for name, call in (
        ("grid_disk", geo.grid_disk),
        ("grid_disk_distances", geo.grid_disk_distances),
    ):
        for k in (k_max + 1, -1):
            try:
                call(SF_RES9, k)
            except ValueError as exc:
                said = str(exc)
            else:
                said = ""
            check(
                f"{name} refuses k = {k} by name",
                said.startswith(f"{name} k must be 0..{k_max}"),
                said or "returned a disk",
            )
        before = peak_rss_bytes()
        measured = measure_allocation(lambda c=call: c(SF_RES9, 4096))
        grew = peak_rss_bytes() - before
        check(
            f"{name} refuses k = 4096 (50 million cells) before allocating",
            isinstance(measured.raised, ValueError)
            and measured.peak_bytes < (1 << 20)
            and grew < REFUSAL_RSS_SLACK,
            f"{measured.raised!r}, peak RSS rose {grew} bytes",
        )


def main() -> bool:
    print(f"native build: {build_mode}")
    test_edge_to_vertexes()
    test_gosper_expected()
    test_gosper_structure()
    test_gosper_refusals()
    test_gosper_ceiling()
    test_grid_disk_k_past_c_int()
    test_grid_disk_ceiling()
    return finish()


if __name__ == "__main__":
    run_main(main)
