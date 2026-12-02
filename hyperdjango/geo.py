"""H3 geospatial primitives — hexagonal hierarchical spatial indexing.

HyperDjango compiles the `mattsta/h3 fork <https://github.com/mattsta/h3>`_ of
the H3 hexagonal-indexing library directly into its native extension (no external
dependency, no ``pip install h3``).
This module is the public Python surface over that native code — a thin, clean
namespace around the low-level ``_h3_*`` functions in ``_hyperdjango_native``.

Import it explicitly (it is not pulled in at package init):

    from hyperdjango import geo

    cell = geo.lat_lng_to_cell(37.7749, -122.4194, 9)   # a res-9 cell over SF
    neighbours = geo.grid_disk(cell, 1)                 # the cell + its 6 neighbours

Design notes / guarantees:

* **Coordinates are DEGREES.** ``lat_lng_to_cell`` takes latitude/longitude in
  degrees (the everyday form) and converts to radians internally.
* **Cells are plain Python ``int``s**, safe to store in a Postgres ``BIGINT``
  column. A valid H3 index reserves the high bit, so it always fits a positive
  signed 64-bit integer; a malformed value raises ``ValueError`` rather than
  wrapping negative.
* **Never fabricates an answer.** Every function raises ``ValueError`` on an H3
  error (bad resolution, NaN coordinate, a parent finer than the cell, …).
  :func:`grid_distance` is the one exception: it returns ``None`` when no honest
  integer distance exists (cells at different resolutions, or a path crossing a
  pentagon) — an explicit "no answer", never a made-up number.
* **Resolutions run 0 (coarsest, ~1000 km hexes) to 15 (finest, ~0.5 m).**

* **Edges and vertexes are ``int``s too.** :func:`gosper_boundary_edges` returns
  H3 *directed edge* indexes and :func:`edge_to_vertexes` H3 *vertex* indexes —
  the same 64-bit, high-bit-clear shape as a cell, in a different H3 mode.

Requires the native extension, which bundles H3, and binds its entry points at
import time like every other native consumer in the framework. An extension
that does not carry them fails the import with the missing name, at the line
that names it — not on some later call, in a branch whose other half never
existed.
"""

from __future__ import annotations

from typing import Final

from hyperdjango._hyperdjango_native import H3_GOSPER_MAX_EDGES as _GOSPER_MAX_EDGES
from hyperdjango._hyperdjango_native import (
    H3_GRID_DISK_MAX_CELLS as _GRID_DISK_MAX_CELLS,
)
from hyperdjango._hyperdjango_native import H3_GRID_DISK_MAX_K as _GRID_DISK_MAX_K
from hyperdjango._hyperdjango_native import _h3_cell_to_parent as _cell_to_parent
from hyperdjango._hyperdjango_native import _h3_edge_to_vertexes as _edge_to_vertexes
from hyperdjango._hyperdjango_native import _h3_get_resolution as _get_resolution
from hyperdjango._hyperdjango_native import (
    _h3_gosper_boundary_edges as _gosper_boundary_edges,
)
from hyperdjango._hyperdjango_native import _h3_grid_disk as _grid_disk
from hyperdjango._hyperdjango_native import (
    _h3_grid_disk_distances as _grid_disk_distances,
)
from hyperdjango._hyperdjango_native import _h3_grid_distance as _grid_distance
from hyperdjango._hyperdjango_native import _h3_lat_lng_to_cell as _lat_lng_to_cell

__all__ = [
    "lat_lng_to_cell",
    "grid_disk",
    "grid_disk_distances",
    "grid_distance",
    "cell_to_parent",
    "get_resolution",
    "edge_to_vertexes",
    "gosper_boundary_edges",
    "GOSPER_MAX_EDGES",
    "GRID_DISK_MAX_K",
    "GRID_DISK_MAX_CELLS",
]

#: The most directed edges one :func:`gosper_boundary_edges` call returns —
#: exactly a hexagon's outline ten resolutions below it (6 · 3^10 = 354,294).
#: Published by the native extension from the constant its refusal is written
#: against, so this is that number, not a copy of it.
GOSPER_MAX_EDGES: Final[int] = _GOSPER_MAX_EDGES

#: The largest ``k`` :func:`grid_disk` and :func:`grid_disk_distances` answer.
#: A disk is the right-hand side of one indexed ``cell IN (...)`` lookup, and a
#: request-built IN is capped at ``REQUEST_MAX_IN_LIST`` (at most 100,000): 182
#: is the largest ``k`` whose disk fits that. Both functions allocate a disk's
#: slots before H3 fills them, so a larger ``k`` is refused before anything is
#: allocated. Published by the native extension from the constant its refusal
#: is written against.
GRID_DISK_MAX_K: Final[int] = _GRID_DISK_MAX_K

#: The cells a disk at :data:`GRID_DISK_MAX_K` holds, ``3k(k+1) + 1`` = 99,919 —
#: the most one :func:`grid_disk` call returns.
GRID_DISK_MAX_CELLS: Final[int] = _GRID_DISK_MAX_CELLS


def lat_lng_to_cell(lat_deg: float, lng_deg: float, resolution: int) -> int:
    """Index a latitude/longitude (in **degrees**) to the H3 cell at ``resolution``.

    ``resolution`` must be in ``0..15``. Returns the cell as a ``BIGINT``-safe
    ``int``. Raises ``ValueError`` on a bad resolution or non-finite coordinate.

        >>> geo.lat_lng_to_cell(37.7749, -122.4194, 9)
        617700169957507071
    """
    return _lat_lng_to_cell(lat_deg, lng_deg, resolution)


def grid_disk(origin_cell: int, k: int) -> list[int]:
    """All cells within grid distance ``k`` of ``origin_cell`` (a filled hex disk).

    ``k=0`` returns ``[origin_cell]``; ``k=1`` returns the origin plus its (up to)
    six neighbours; and so on. Order is not significant. Raises ``ValueError`` on
    a ``k`` outside ``0..GRID_DISK_MAX_K`` (before anything is allocated) or a
    malformed cell.

        >>> len(geo.grid_disk(cell, 1))
        7
    """
    return _grid_disk(origin_cell, k)


def grid_disk_distances(origin_cell: int, k: int) -> list[tuple[int, int]]:
    """Like :func:`grid_disk`, but pair each cell with its ring distance from origin.

    Returns a list of ``(cell, distance)`` tuples where ``0 <= distance <= k`` —
    the substrate for adaptive ring-expansion (widen the search ring until enough
    candidates are found). Raises ``ValueError`` on a ``k`` outside
    ``0..GRID_DISK_MAX_K``, like :func:`grid_disk`.

        >>> geo.grid_disk_distances(cell, 1)
        [(617700169957507071, 0), (617700169959079935, 1), ...]
    """
    return _grid_disk_distances(origin_cell, k)


def grid_distance(cell_a: int, cell_b: int) -> int | None:
    """Grid distance (number of steps) between two cells, or ``None``.

    Returns ``None`` — not a raised error — when no integer distance is defined:
    the cells are at different resolutions, or the path would cross a pentagon.
    Intended for diagnostics.

        >>> geo.grid_distance(cell, cell)
        0
    """
    return _grid_distance(cell_a, cell_b)


def cell_to_parent(cell: int, parent_resolution: int) -> int:
    """The coarser ancestor of ``cell`` at ``parent_resolution``.

    ``parent_resolution`` must be ``0..15`` and no finer than the cell's own
    resolution (raises ``ValueError`` otherwise). Handy as a coarse shard/bucket
    key: every cell under one parent shares the same parent index.

        >>> geo.cell_to_parent(geo.lat_lng_to_cell(37.77, -122.41, 9), 5)
        599685771850416127
    """
    return _cell_to_parent(cell, parent_resolution)


def get_resolution(cell: int) -> int:
    """The resolution (``0..15``) of ``cell``. Raises ``ValueError`` if malformed.

    Useful for validating a cell read back from storage before trusting it.

        >>> geo.get_resolution(geo.lat_lng_to_cell(37.77, -122.41, 9))
        9
    """
    return _get_resolution(cell)


def edge_to_vertexes(edge: int) -> tuple[int, int]:
    """The ``(start, end)`` vertexes of a directed edge, as H3 vertex indexes.

    Ordered by the right-hand rule: ``start`` is the origin cell's vertex in the
    edge's direction and ``end`` the next one counter-clockwise, so walking a
    :func:`gosper_boundary_edges` outline, each edge's ``end`` is the next edge's
    ``start``. Raises ``ValueError`` if ``edge`` is not a valid directed edge (a
    cell, a vertex, an invalid direction, a pentagon's missing side).

        >>> [hex(v) for v in geo.edge_to_vertexes(0x115283473FFFFFFF)]
        ['0x255283463fffffff', '0x22528340ffffffff']
    """
    return _edge_to_vertexes(edge)


def gosper_boundary_edges(cell: int, child_resolution: int) -> list[int]:
    """The directed edges outlining ``cell``'s children at ``child_resolution``.

    The outline of all of a cell's descendants at a finer resolution is a
    fractal "Gosper island". Each returned edge starts in a descendant of
    ``cell`` and points out of it; together they form one closed loop in
    counter-clockwise order. The starting edge is unspecified — any rotation of
    the list is the same outline. ``child_resolution == get_resolution(cell)``
    gives the cell's own 6 (or 5, for a pentagon) edges; each step finer
    triples the count.

    Raises ``ValueError`` on an invalid cell, a ``child_resolution`` outside
    ``0..15`` or coarser than the cell, and on an outline of more than
    :data:`GOSPER_MAX_EDGES` edges (a hexagon more than ten resolutions down).

        >>> len(geo.gosper_boundary_edges(0x81C67FFFFFFFFFF, 3))
        54
    """
    return _gosper_boundary_edges(cell, child_resolution)
