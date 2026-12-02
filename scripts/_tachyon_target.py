"""A process for scripts/test_tachyon_attach.py to sample: four threads in a
uniquely named function until stdin closes or 30 seconds pass."""

import sys
import threading
import time


def tachyon_target_spin(deadline: float) -> None:
    total = 0
    while time.monotonic() < deadline:
        total += sum(range(200))


deadline = time.monotonic() + 30
threads = [
    threading.Thread(target=tachyon_target_spin, args=(deadline,)) for _ in range(4)
]
for thread in threads:
    thread.start()
print("ready", flush=True)
sys.stdin.read()
deadline = 0.0
for thread in threads:
    thread.join()
