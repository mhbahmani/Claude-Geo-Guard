"""Keep the host's original operation pending; never save or replay its input."""

import os
import select
import sys
import time
from contextlib import ExitStack

from . import config, verdict_cache
from .hook_wake import hint

WAIT_SECONDS = 1


def _watch(files, stack):
    """Register before rereading the verdict so an atomic replacement cannot be lost."""
    if sys.platform == "linux":
        import ctypes

        libc = ctypes.CDLL(None)
        fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if fd < 0:
            raise OSError("inotify unavailable")
        stack.callback(os.close, fd)
        # IN_MODIFY, IN_ATTRIB, IN_DELETE_SELF, IN_MOVE_SELF
        for path in files:
            if libc.inotify_add_watch(fd, os.fsencode(path), 0x002 | 0x004 | 0x400 | 0x800) < 0:
                raise OSError("cannot watch hook state")
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        return lambda timeout: poll.poll(int(timeout * 1000) + 1)

    queue = select.kqueue()
    stack.callback(queue.close)
    flags = (
        select.KQ_NOTE_DELETE | select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_ATTRIB
    )
    changes = []
    for path in files:
        stream = stack.enter_context(path.open("rb"))
        changes.append(
            select.kevent(
                stream.fileno(), filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD, fflags=flags
            )
        )
    queue.control(changes, 0, 0)
    return lambda timeout: queue.control(None, 1, timeout)


def _wait_for_change(paths):
    # Only cached, shared denials have an expiry and a file to watch.
    if paths.verdict_hold.exists() and not any(os.environ.get(k) for k in verdict_cache.PROXIES):
        try:
            with ExitStack() as stack:
                files = (paths.verdict, paths.verdict_hold, paths.guard_config, verdict_cache.HOSTS)
                block = _watch(files, stack)
                entry = verdict_cache.read(paths)
                if entry is None or entry.state != "deny":
                    return
                remaining = min(entry.expires - time.time(), verdict_cache.HOOK_SECONDS)
                if remaining > 0:
                    block(remaining)
                return
        except (OSError, AttributeError, ValueError):
            pass
    time.sleep(WAIT_SECONDS)


def wait(paths, checker, sleep=None):
    waiting = False
    while True:
        try:
            enabled = config.load(paths)["enabled"]
        except (OSError, ValueError):
            verdict_cache.hold_invalid_policy(paths)
            decision = "deny"  # Never consult a cached pass for an unreadable policy.
        else:
            if not enabled:
                if verdict_cache.disabled(paths):
                    return
                continue  # Re-enabled while we waited for the lock.
            decision = verdict_cache.current(paths, checker)
        if decision == "allow" or (decision == "unverified" and not waiting):
            return
        if decision == "retry":
            (sleep or time.sleep)(WAIT_SECONDS)
            continue
        if not waiting:
            waiting = True
            hint(paths)
        # current() has released the shared lock before this sleep. Only active
        # waiters do recurring work; the healthy shell path still starts no Python.
        if sleep is None:
            _wait_for_change(paths)
        else:
            sleep(WAIT_SECONDS)
