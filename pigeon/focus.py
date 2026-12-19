"""One window in front at a time, and never while the person at this Mac is using it.

Pigeon Browser gives pages real focus: a page has it only while its window is the frontmost app, as for a person. Several
agents run at once (autostart.MAX_OPEN) on the Mac someone is working on, so the front is shared:

- An agent takes the front only for its real input (a click, a scroll, typing), holds it through that burst, then gives it
  back to the app that had it. Reading, waiting and thinking happen in the background.
- One agent at a time: a lock file every agent process takes (FOCUS_LOCK).
- The person always wins. It waits until mouse and keyboard have been still for IDLE seconds, and it lets go the moment
  either is touched (checked before every piece of input), then waits again.

The agent's own input never counts as the person's: Playwright puts it into the page, not through macOS's input system, so
macOS's idle time sees only the real mouse and keyboard.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

IDLE = 3.0  # seconds of untouched mouse and keyboard before an agent may take the front
FOCUS_LOCK = Path(os.environ.get("PIGEON_FOCUS_LOCK") or Path.home() / ".loft" / "focus.lock")

_cg = None


def user_idle() -> float:
    """Seconds since the person last touched the mouse, trackpad or keyboard (macOS). Elsewhere: always idle."""
    global _cg
    if sys.platform != "darwin":
        return 1e9
    if _cg is None:
        _cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
        _cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        _cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
    return float(_cg.CGEventSourceSecondsSinceLastEventType(1, 0xFFFFFFFF))  # HID system state, any input event


def _jxa(js: str) -> str:
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", "-e", js], capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def frontmost() -> Optional[int]:
    out = _jxa("ObjC.import('AppKit'); $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier")
    return int(out) if out.isdigit() else None


def activate(pid: int) -> bool:
    return _jxa(f"ObjC.import('AppKit'); var a = $.NSRunningApplication.runningApplicationWithProcessIdentifier({pid});"
                " a ? a.activateWithOptions(2) : false") == "true"


class Focus:
    """The front, for one agent's window (`pid`, its browser process). take() before input, release() after the burst."""

    def __init__(self, pid: int, page=None, log: Callable[[str], None] = lambda m: None, stop: Callable[[], bool] = lambda: False,
                 idle: float = IDLE, lock_path: Path = FOCUS_LOCK):
        self.pid, self.page, self.log, self.stop, self.idle = pid, page, log, stop, idle
        self.lock_path = lock_path
        self._fd: Optional[int] = None
        self._prev: Optional[int] = None
        self.waited = 0.0  # seconds spent waiting for the person or another agent: the caller adds it to its timeouts

    @property
    def held(self) -> bool:
        return self._fd is not None

    def take(self) -> None:
        """Hold the front, waiting for the other agents and for the person to be still. Returns at once if already held and
        the person is still away; lets go and waits again if they came back."""
        if self.held:
            if user_idle() >= 0.5:
                return
            self.log("person is using the Mac: giving the front back")
            self.release()
        t0 = time.monotonic()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                if self.stop():
                    raise _Stopped()
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.25)
                    continue
                if user_idle() >= self.idle:
                    break
                fcntl.flock(fd, fcntl.LOCK_UN)  # don't sit on the baton while waiting for the person
                time.sleep(0.5)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        self.waited += time.monotonic() - t0
        front = frontmost()
        self._prev = front if front != self.pid else None
        activate(self.pid)
        if self.page is not None:
            for _ in range(10):  # the page's focus follows the window's within a moment
                try:
                    if self.page.evaluate("document.hasFocus()"):
                        break
                except Exception:
                    break
                time.sleep(0.1)

    def release(self) -> None:
        """Give the front back to the app that had it (if this window still has it) and let the next agent take it."""
        if self._fd is None:
            return
        try:
            if self._prev and frontmost() == self.pid:
                activate(self._prev)
        finally:
            self._prev = None
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


class _Stopped(Exception):
    """Stop was asked while waiting for the front; the Bridge turns it into its own Stop."""


def for_page(page, log: Callable[[str], None] = lambda m: None) -> Optional[Focus]:
    """A Focus for a page opened by Pigeon Browser (it records the browser's pid), else None (nothing to share)."""
    pid = getattr(getattr(page, "context", None), "pigeon_browser_pid", None)
    if not pid or os.environ.get("PIGEON_FOCUS", "1") == "0":
        return None
    return Focus(pid, page, log)
