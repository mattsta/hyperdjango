"""Import one module by name in this interpreter and exit.

Run as a subprocess by ``test_import_graph_acyclic.py``: the question that
test asks is what happens when a module is the FIRST thing a process imports,
which cannot be asked inside a process that has already imported the package.

Usage: ``python scripts/_import_one.py hyperdjango.lookups``

With ``--report a,b,c`` it also prints one JSON line naming which of the
listed modules the import pulled in (``loaded``) and every table the model
registry holds afterwards (``tables``) — what ``test_import_cycles_broken.py``
asks of a module imported first.
"""

import importlib
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

importlib.import_module(sys.argv[1])

if len(sys.argv) == 4 and sys.argv[2] == "--report":
    watched = sys.argv[3].split(",")
    query_module = sys.modules.get("hyperdjango.query")
    tables = [] if query_module is None else sorted(query_module._model_registry)
    print(
        json.dumps(
            {
                "loaded": sorted(m for m in watched if m in sys.modules),
                "tables": tables,
            }
        )
    )
