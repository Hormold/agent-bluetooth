"""Wiring: config -> adapters -> router -> HTTP API. Nothing else lives here."""

from __future__ import annotations

import asyncio
import logging
import signal
from typing import TYPE_CHECKING, Any

from . import log_setup, registry
from .adapters.audio.kit import WavKit
from .api.http import HttpApi
from .config import load_config
from .core.actions import build_actions
from .core.automations import AutomationEngine
from .core.bus import EventBus
from .core.context import Context
from .core.router import CallRouter
from .core.settings import SettingsStore
from .core.settings import apply as settings_apply
from .core.watchdog import hard_exit, heartbeat, sd_notify, write_pidfile

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from .core.ports import Component, Directory, Messages

log = logging.getLogger("agent_bluetooth")
SHUTDOWN_TIMEOUT_S = 6  # under systemd's stop timeout, so we exit before a SIGKILL
STEP_TIMEOUT_S = 2  # keep each pre-radio stop bounded so radio.close() gets its budget


class App:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.name: str = config["instance"]["name"]
        self.ctx = Context(bus=EventBus(self.name), config=config)
        self.phone = registry.build("phone", config["phone"], self.ctx)
        msg_cfg = config.get("messages", {"adapter": "none"})
        self.messages: Messages | None = (
            None
            if msg_cfg.get("adapter") == "none"
            else registry.build("messages", msg_cfg, self.ctx)
        )
        dir_cfg = config.get("directory", {"adapter": "none"})
        self.directory: Directory | None = (
            None
            if dir_cfg.get("adapter", "none") == "none"
            else registry.build("directory", dir_cfg, self.ctx)
        )
        self.bridge = registry.build("bridge", config["bridge"], self.ctx)
        self.sinks = [registry.build("sink", s, self.ctx) for s in config.get("sinks", [])]
        for sink in self.sinks:
            self.ctx.bus.subscribe(sink.handle)
        self.router = CallRouter(
            self.ctx,
            self.phone,
            self.bridge,
            config.get("routing", {}),
            audio=WavKit(self.ctx.bus),
            directory=self.directory,
        )
        # Before saved settings: they carry runtime automations for this engine.
        self.automations = AutomationEngine(self.ctx, build_actions(self))
        self.settings = SettingsStore(config["settings_file"])
        saved = self.settings.load()
        if saved:
            settings_apply(self, saved)
        self.api = HttpApi(self, config.get("http", {}))

    def components(self) -> list[Component]:
        return [
            c for c in (self.bridge, self.phone, self.messages, self.directory) if c is not None
        ]

    async def run(self) -> None:
        # Liveness is decoupled from the radio: the API + watchdog come up first
        # and we tell systemd we're READY immediately, THEN bring the radio up in
        # the background (retrying through a wedged dongle). A flaky radio can
        # never make the daemon fail to start or wedge — it just shows "phone
        # offline" until it recovers on its own.
        await self.api.start()
        pidfile = write_pidfile(self.config)
        tasks = self.ctx.tasks
        hb = tasks.spawn(heartbeat(), name="heartbeat")
        starts = [tasks.spawn(self._supervise(c), name="start") for c in self.components()]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        log.info("shutting down")
        sd_notify("STOPPING=1")
        hb.cancel()
        for t in starts:
            t.cancel()
        # Time-box shutdown: a stuck USB close must not turn into a SIGKILL that
        # leaves the dongle wedged for the next start. If anything timed out,
        # exit via os._exit(0) so atexit doesn't call libusb_exit() while
        # Bumble's background libusb_handle_events() thread is still running.
        dirty = False
        try:
            dirty = await asyncio.wait_for(self._shutdown(), timeout=SHUTDOWN_TIMEOUT_S)
        except TimeoutError:
            dirty = True
            log.warning("shutdown timed out; exiting anyway")
        pidfile.unlink(missing_ok=True)
        if dirty:
            hard_exit(0, "shutdown left background resources active")

    async def _supervise(self, component: Component) -> None:
        try:
            await component.start()
        except Exception:
            log.exception("component %s failed to start", type(component).__name__)

    async def _shutdown(self) -> bool:
        dirty = False
        await _bounded(self.api.stop(), "http api stop")
        for c in reversed(self.components()):
            await _bounded(c.stop(), f"stop of {type(c).__name__}")
        # What the router holds per call (players, tapes, rooms), then every
        # task still running, and only then the transports those tasks use.
        await _bounded(self.router.aclose(), "router close")
        await _bounded(self.automations.aclose(), "automations close")
        await self.ctx.tasks.aclose(timeout=STEP_TIMEOUT_S)
        await self.ctx.bus.tasks.aclose(timeout=STEP_TIMEOUT_S)
        for resource in self.ctx.resources():
            if close := getattr(resource, "close", None):
                try:
                    await close()
                except TimeoutError:
                    dirty = True
                    log.warning("resource %s close timed out", type(resource).__name__)
                except Exception:
                    log.debug("resource close failed", exc_info=True)
        return dirty


async def _bounded(coro: Awaitable[object], label: str) -> None:
    try:
        await asyncio.wait_for(coro, timeout=STEP_TIMEOUT_S)
    except TimeoutError:
        log.warning("%s timed out after %.0fs", label, STEP_TIMEOUT_S)
    except Exception:
        log.debug("%s failed", label, exc_info=True)


def run_config(config_path: str, instance: str | None = None, *, verbose: bool = False) -> None:
    config = load_config(config_path, instance)  # before logging: the prefix is its name
    log_setup.configure(config["instance"]["name"], verbose=verbose)
    log.info(
        "instance %s, state in %s", config["instance"]["name"], config["instance"]["state_dir"]
    )
    asyncio.run(App(config).run())
