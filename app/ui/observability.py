"""Read-only projections for the workstation. No model or credential access."""
import ctypes
import os
import shutil


UNKNOWN = "Unavailable"


class Memory(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("other", ctypes.c_uint64 * 5)]


class HostSampler:
    def __init__(self, root):
        self.root = root
        self.last = None

    def sample(self):
        cpu = ram = disk = UNKNOWN
        if os.name == "nt":
            kernel = ctypes.windll.kernel32
            idle, system, user = (ctypes.c_uint64() for _ in range(3))
            if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
                total = system.value + user.value
                if self.last and total > self.last[0]:
                    busy = 1 - (idle.value - self.last[1]) / (total - self.last[0])
                    if 0 <= busy <= 1:
                        cpu = f"{busy:.0%}"
                self.last = total, idle.value
            memory = Memory()
            memory.length = ctypes.sizeof(memory)
            if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
                ram = f"{(memory.total - memory.available) / 2**30:.1f} / {memory.total / 2**30:.1f} GiB"
        try:
            space = shutil.disk_usage(self.root)
            disk = f"{space.free / 2**30:.1f} GiB free"
        except OSError:
            pass
        return cpu, ram, disk


def health(views):
    for view in views:
        if view.runtime.revoked:
            return "Stopping"
        if view.startup_error or getattr(view.service, "agent_error", None):
            return "Degraded"
        agent = view.service.agent_runtime
        if agent:
            executor = agent.executor
            state = executor.executor.snapshot
            if state.poisoned or state.shutdown or executor.restart_required:
                return "Restart needed"
            if executor.review_required:
                return "Review needed"
    return "Ready"


def abbreviated(count):
    """Whole thousands, millions or billions: 950, 32k, 108k, 999m."""
    if count < 1000:
        return str(count)
    for size, suffix in ((10**3, "k"), (10**6, "m"), (10**9, "b")):
        value = round(count / size)
        if value < 1000:
            break
    return f"{value}{suffix}"


def usage(store):
    stats = store.status_snapshot()
    coverage = stats["usage_requests"]
    tokens = (f"{stats['total_tokens']:,} · {coverage}/{stats['model_requests']} requests"
              if coverage and stats["total_tokens"] is not None else UNKNOWN)
    hit = stats["cache_hit_rate"]
    cache = f"{hit:.1f}% · {abbreviated(stats['cache_cached_tokens'])} tokens" if hit is not None else UNKNOWN
    return tokens, cache
