"""Only for WSL-side Python processes launched by paired_monotonic.py.
Provide a shared epoch using CLOCK_MONOTONIC. Does not set system time.
Kernel capture and QEMU guest clocks remain independent.
"""
import os
import time

if os.environ.get("MVQ_PAIR_TIME_ORIGIN"):
    _origin = float(os.environ["MVQ_PAIR_TIME_ORIGIN"])
    time.time = lambda: _origin + time.monotonic()
