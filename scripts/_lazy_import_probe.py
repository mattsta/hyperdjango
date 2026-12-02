"""Import one module in a fresh interpreter and report which of the named modules it loaded.

    _lazy_import_probe.py <module> <watched> [<watched> ...]

Prints one JSON object: {"loaded": [watched names now in sys.modules]}.
Driven by scripts/test_lazy_imports_stay_lazy.py.
"""

import importlib
import json
import sys

importlib.import_module(sys.argv[1])
print(json.dumps({"loaded": [name for name in sys.argv[2:] if name in sys.modules]}))
