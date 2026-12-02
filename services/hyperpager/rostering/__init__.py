"""Rostering: generating on-call rotations that keep rules (plan rows E3, E4).

``catalog`` — the constraints (each a reference checker, a CNF encoding, a
presolve); ``cnf`` — the formula builder; ``generate`` — a roster, or the
minimal set of rules that cannot all hold. Solved by ``hyperdjango.sat``.
"""
