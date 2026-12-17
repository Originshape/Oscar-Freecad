# SPDX-License-Identifier: Apache-2.0
"""#59: peak-memory measurement and the analysis memory budget, pure stdlib.

``peak_rss_mb()`` reads the process's peak resident set: on Windows through
``GetProcessMemoryInfo`` (ctypes, psapi — no external dependency), elsewhere through
``resource.getrusage``; ``None`` when neither exists (the caller records the absence
honestly instead of guessing).

``tracker()`` wraps a reconstruction's analysis: CPU + wall time, the peak RSS at the
start and the end (the OS peak is process-wide and monotonic, so the end reading is
the run's peak), and the deltas — the record ``meta['resources']`` carries.

``check_budget()`` is the memory budget (``OSCAR_RECON_MEMORY_BUDGET_MB``; unset or
non-positive = no budget): called at the ANALYSIS stage boundaries (``reconstruct``
wraps its ``stage``), it raises ``MemoryBudgetExceeded`` when the peak RSS crosses the
budget — the caller converts that into an honest refusal (``blocked:
memory_budget``) instead of letting the process crawl into swap. It never terminates
anything by itself.
"""

import os
import time

_BUDGET_ENV = "OSCAR_RECON_MEMORY_BUDGET_MB"


def budget_mb():
    """The memory budget in MB, or ``None`` when no budget is set."""
    raw = os.environ.get(_BUDGET_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _peak_rss_windows():
    import ctypes
    import ctypes.wintypes

    class _PMC(ctypes.Structure):
        _fields_ = [("cb", ctypes.wintypes.DWORD),
                    ("PageFaultCount", ctypes.wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE   # else the -1 pseudo-handle
    handle = kernel32.GetCurrentProcess()                         # truncates to 32 bits
    for dll, fn in ((ctypes.windll.psapi, "GetProcessMemoryInfo"),
                    (kernel32, "K32GetProcessMemoryInfo")):
        try:
            call = getattr(dll, fn)
            call.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_PMC),
                             ctypes.wintypes.DWORD]
            call.restype = ctypes.wintypes.BOOL
        except (OSError, AttributeError):   # the older dll name may not exist
            continue
        if call(handle, ctypes.byref(pmc), pmc.cb):
            return float(pmc.PeakWorkingSetSize) / (1024.0 * 1024.0)
    return None


def _peak_rss_posix():
    import resource

    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0  # KiB -> MB


def peak_rss_mb():
    """The process's peak RSS in MB, or ``None`` when the platform offers no reading."""
    for reader in (_peak_rss_windows, _peak_rss_posix):
        try:
            value = reader()
        except Exception:  # noqa: BLE001 - a missing API is an honest None
            continue
        if value is not None and value > 0:
            return round(value, 1)
    return None


class MemoryBudgetExceeded(Exception):
    """Raised at a stage boundary when the peak RSS crossed the configured budget."""


def check_budget(stage_label=""):
    """Raise ``MemoryBudgetExceeded`` when the peak RSS is over the budget; a no-op
    without one. The message names the stage and both numbers."""
    limit = budget_mb()
    if limit is None:
        return
    peak = peak_rss_mb()
    if peak is not None and peak > limit:
        raise MemoryBudgetExceeded(
            f"peak RSS {peak:.0f} MB exceeds the {limit:.0f} MB reconstruction memory "
            f"budget at stage '{stage_label}'")


class _Tracker:
    """CPU/wall time + peak RSS around a reconstruction's analysis half."""

    def __init__(self):
        self._cpu0 = time.process_time()
        self._wall0 = time.monotonic()
        self._rss0 = peak_rss_mb()

    def finish(self):
        cpu = time.process_time() - self._cpu0
        wall = time.monotonic() - self._wall0
        rss_end = peak_rss_mb()
        rec = {"cpu_s": round(cpu, 2), "wall_s": round(wall, 2),
               "peak_rss_mb": rss_end,
               "rss_mb_at_start": self._rss0}
        if rss_end is not None and self._rss0 is not None:
            rec["rss_growth_mb"] = round(rss_end - self._rss0, 1)
        return rec


def tracker():
    return _Tracker()
