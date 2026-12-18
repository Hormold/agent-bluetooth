"""Liveness watchdog. Radio stacks wedge (stuck USB poll, hung controller,
GIL starvation); when that happens the event loop stops making progress and no
in-process code can fix it. So we lean on systemd: ping it while healthy, and
if the pings stop it kills and restarts us.

Two layers:
  - sd_notify(): talk to systemd's WatchdogSec (Type=notify). If our heartbeat
    task can't run (loop blocked/GIL-starved), systemd restarts the process.
  - a progress deadline: the heartbeat only fires while the loop is actually
    cycling, so a silent deadlock is caught too.

With no systemd (plain `serve`), this is a no-op beyond a log line.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from pathlib import Path
from typing import Any, NoReturn

log = logging.getLogger(__name__)


def sd_notify(state: str) -> bool:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr[0] == "@":  # abstract namespace
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(state.encode(), addr)
    except OSError:
        log.debug("sd_notify failed", exc_info=True)
        return False
    else:
        return True


def watchdog_interval() -> float:
    """Ping at a third of systemd's WatchdogSec (µs), default 10 s."""
    usec = os.environ.get("WATCHDOG_USEC")
    return max(1.0, int(usec) / 1_000_000 / 3) if usec else 10.0


async def heartbeat() -> None:
    sd_notify("READY=1")
    interval = watchdog_interval()
    if os.environ.get("WATCHDOG_USEC"):
        log.info("systemd watchdog active; heartbeat every %.0fs", interval)
    while True:
        await asyncio.sleep(interval)
        sd_notify("WATCHDOG=1")


def write_pidfile(config: dict[str, Any]) -> Path:
    """<state_dir>/daemon.pid: lets recovery tooling stop THIS instance's leftover
    process without touching its siblings on the same machine."""
    path = Path(config["instance"]["state_dir"]).expanduser() / "daemon.pid"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}\n")
    return path


def fatal(code: int, reason: str) -> NoReturn:
    """Exit hard so the supervisor (systemd, `farm`) restarts us with fresh USB
    handles. os._exit skips cleanup on purpose: a wedged libusb close would hang."""
    log.critical("%s; exiting (%d) for a clean restart", reason, code)
    sd_notify(f"STATUS={reason}")
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(code)


def hard_exit(code: int, reason: str) -> NoReturn:
    """Exit without running Python/atexit finalizers (e.g. after a shutdown
    timeout when a libusb event thread may still be alive, where libusb_exit()
    would abort the process with SIGABRT)."""
    log.warning("%s; forcing exit (%d)", reason, code)
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(code)
