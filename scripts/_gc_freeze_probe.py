"""Run freeze_boot_heap() once in a fresh interpreter and print what it did.

Driven by scripts/test_gc_boot_freeze.py, which sets HYPER_GC_FREEZE_AFTER_BOOT
in the child's environment: a freeze is permanent for a process, so the
disabled case needs a process of its own.
"""

import json

from hyperdjango.gcpolicy import freeze_boot_heap

done = freeze_boot_heap()
print(
    json.dumps(
        {
            "frozen_objects": done.frozen_objects,
            "already_frozen": done.already_frozen,
            "disabled": done.disabled,
        }
    )
)
