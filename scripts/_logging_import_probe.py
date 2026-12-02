"""Import `hyperdjango.logging` in a fresh interpreter and report whether that
pulled `hyperdjango.telemetry` in with it.

Run as a subprocess by `test_logging_telemetry_decoupling.py`: the question is
about a clean module table, and the test process has already imported both.
Prints `present` or `absent` on stdout.
"""

import sys

import hyperdjango.logging  # noqa: F401

print("present" if "hyperdjango.telemetry" in sys.modules else "absent")
