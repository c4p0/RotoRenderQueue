"""Whether this computer can render now: its GPU and disks work, nobody is using it, and it is the time for it."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

if __package__:
    from .messages import tr
else:
    from messages import tr

WAIT_SECONDS = 5  # Between two looks while the queue waits
PROBLEM_SECONDS = 60  # Between two looks at a problem of the computer, which may take a while
IDLE_TIMEOUT = 10.0
MAX_MACHINE_FAILURES = 3  # A clip that is there each time that the computer fails is not tried again
HOURS_PATTERN = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)")

# In another process, because the X11 library ends the program that uses it if the session closes
IDLE_SCRIPT = """
import ctypes
class Info(ctypes.Structure):
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                ("since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("mask", ctypes.c_ulong)]
x11, xss = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXss.so.1")
x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ctypes.c_void_p
x11.XDefaultRootWindow.argtypes, x11.XDefaultRootWindow.restype = [ctypes.c_void_p], ctypes.c_ulong
xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Info)]
display, info = x11.XOpenDisplay(None), Info()
if not display:
    raise SystemExit("the X11 session cannot be opened")
if not xss.XScreenSaverQueryInfo(display, x11.XDefaultRootWindow(display), ctypes.byref(info)):
    raise SystemExit("the X11 session does not tell it")
print(info.idle)
"""


def parse_hours(text: str) -> tuple[int, int] | None:
    """Minutes of the day of "20:00-07:00", or None if it is not valid."""
    found = HOURS_PATTERN.fullmatch(text.strip())
    if found is None:
        return None
    first, first_minute, last, last_minute = map(int, found.groups())
    start, end = first * 60 + first_minute, last * 60 + last_minute
    return None if start == end else (start, end)


def within_hours(hours: tuple[int, int], now: datetime) -> bool:
    start, end = hours
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else minute >= start or minute < end


def idle_seconds() -> tuple[float | None, str]:
    """Seconds without keyboard or mouse, or None and why it is not known."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    # Under Wayland, X11 only knows about its own windows
    if os.environ.get("WAYLAND_DISPLAY") or any(runtime.glob("wayland-*")):
        return None, "Wayland"
    try:
        done = subprocess.run(
            [sys.executable, "-c", IDLE_SCRIPT], env={"DISPLAY": ":0", **os.environ}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=IDLE_TIMEOUT,
        )
        return int(done.stdout) / 1000, ""
    except ValueError:
        lines = done.stderr.strip().splitlines()
        return None, lines[-1] if lines else f"exit code {done.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)


class Availability:
    """
    What stops this computer from taking another clip. The one that is being rendered always ends.

    check_gpu and check_sammie return a text with the problem, or None.
    """

    def __init__(
        self, only_when_idle: float, render_hours: str | None, min_free_gb: float, folders: tuple[Path, ...],
        check_gpu: Callable[[], str | None], check_sammie: Callable[[dict[str, object]], str | None],
        logger: logging.Logger,
    ):
        self.only_when_idle = only_when_idle
        self.render_hours = render_hours
        self.hours = parse_hours(render_hours) if render_hours else None
        self.min_free_gb = min_free_gb
        self.folders = folders
        self.check_gpu = check_gpu
        self.check_sammie = check_sammie
        self.logger = logger
        self.problem: str | None = None  # Of the computer, while it is not solved
        self._looked = 0.0
        self._failed_job: dict[str, object] | None = None
        self._warned = False

    def _disk_problem(self) -> str | None:
        for folder in self.folders:
            try:
                free = shutil.disk_usage(folder).free / 1e9
            except OSError:
                continue  # A network folder that is not there, which is looked at in another place
            if free < self.min_free_gb:
                return tr(
                    "There is little space in {path}: {free:.1f} GB free, and min_free_gb is {needed:g}",
                    path=folder, free=free, needed=self.min_free_gb,
                )
        return None

    def look(self, failed_job: dict[str, object] | None = None) -> str | None:
        """Look now for a problem of the computer. After a failure, also check that Sammie runs with that job."""
        failed_job = failed_job or self._failed_job
        problem = self._disk_problem() or self.check_gpu()
        if problem is None and failed_job is not None:
            problem = self.check_sammie(failed_job)
        if self.problem is not None and problem is None:
            self.logger.info(tr("This computer can render again"))
        self.problem = problem
        self._failed_job = failed_job if problem is not None else None
        self._looked = time.monotonic()
        return problem

    def _is_in_use(self) -> bool:
        idle, reason = idle_seconds()
        if idle is None:
            if not self._warned:
                self._warned = True
                self.logger.warning(
                    tr("It is not known whether somebody uses this computer, so only_when_idle does nothing: %s"), reason)
            return False
        return idle < self.only_when_idle * 60

    def waiting(self, about_to_render: bool) -> dict[str, object] | None:
        """Why no clip can be taken now, or None. The GPU is only looked at when there is one to render."""
        if self.problem is not None and time.monotonic() - self._looked >= PROBLEM_SECONDS:
            self.look()
        if self.problem is not None:
            return {"reason": "machine", "message": self.problem}
        if self.hours is not None and not within_hours(self.hours, datetime.now()):
            return {"reason": "hours", "message": tr("It only renders from {hours}", hours=self.render_hours)}
        if self.only_when_idle and self._is_in_use():
            return {"reason": "in_use", "message": tr(
                "Somebody is using this computer. It goes on after {minutes:g} minutes without keyboard or mouse",
                minutes=self.only_when_idle,
            )}
        if about_to_render and self.look() is not None:
            return {"reason": "machine", "message": self.problem}
        return None

    def wait(
        self, stop_event: threading.Event, on_change: Callable[[dict[str, object] | None], None],
        wait_for_repair: bool,
    ) -> str | None:
        """
        Wait until a clip can be rendered, or until it is stopped. Returns the problem of the computer
        if there is one and wait_for_repair is False.
        """
        last = None
        while not stop_event.is_set():
            now = self.waiting(True)
            if now is not None and now["reason"] == "machine" and not wait_for_repair:
                if last is not None:
                    on_change(None)
                return str(now["message"])
            if now != last:
                last = now
                on_change(now)
                if now is not None:
                    self.logger.warning(tr("Waiting: %s"), now["message"])
            if now is None:
                return None
            stop_event.wait(WAIT_SECONDS)
        if last is not None:
            on_change(None)
        return None
