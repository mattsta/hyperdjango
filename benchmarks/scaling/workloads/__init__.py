"""One module per area; each registers the workloads for its subsystem.

Import order does not matter and nothing here imports another area module —
the registry imports them all (``registry.load_all``), and a workload is only
ever reached through the registry, never by name from a sibling.

A new area is a new module plus its name in ``registry._AREA_MODULES``.
"""
