"""HUD server: serves the sci-fi interface and streams JARVIS's events to it over a WebSocket.

Runs on its own thread and event loop (http://127.0.0.1:PORT). Everything emitted on the event bus is
forwarded to every open HUD; a newly opened HUD first gets the latest of each panel's data replayed.
Background feeds (system, weather, schedule, deployments, news) each refresh on their own interval.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil
from aiohttp import WSMsgType, web

from jarvis.events import bus
from jarvis.hud import feeds

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
LATEST_TYPES = {"state", "meter", "stats", "brain", "weather", "voice_id", "sysinfo", "schedule", "devops", "news",
                "layout", "theme", "board", "stark_state", "hologram", "ghost", "molecule", "surface", "physics"}
REPLAY_TYPES = {"tool", "tool_end", "notice"}  # recent activity a newly opened HUD should show


class HudServer:
    def __init__(self, port: int = 8765, theme: str = "reactor", on_command: Callable[[dict], None] | None = None,
                 config: dict[str, Any] | None = None, weather_city: str = "", news_region: str = "IN",
                 feeds_enabled: bool = True) -> None:
        self.port, self.theme = port, theme
        self.weather_city, self.news_region = weather_city, news_region
        self.feeds_enabled = feeds_enabled
        self.on_command = on_command or (lambda msg: None)
        self.config = config or {}
        self._clients: set[web.WebSocketResponse] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._latest: dict[str, dict] = {}
        self._history: collections.deque[dict] = collections.deque(maxlen=60)
        self.awake = False
        self._ready = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="hud-server").start()
        self._ready.wait(10)
        bus.subscribe(self._on_event)
        if not self.feeds_enabled:
            return
        threading.Thread(target=self._stats_loop, daemon=True, name="hud-stats").start()
        self._every(30, "sysinfo", feeds.sysinfo)
        self._every(120, "schedule", feeds.schedule)
        self._every(120, "devops", feeds.devops)
        self._every(1200, "news", lambda: {"items": feeds.news(self.news_region)})
        if self.weather_city:
            place: dict[str, Any] = {}

            def weather() -> dict | None:
                if "p" not in place:
                    place["p"] = feeds.geocode(self.weather_city)
                return feeds.weather(*place["p"]) if place["p"] else None
            self._every(900, "weather", weather)

    def _every(self, seconds: float, event: str, fn: Callable[[], dict | None]) -> None:
        def loop() -> None:
            while True:
                try:
                    data = fn()
                    if data is not None:
                        bus.emit(event, **data)
                except Exception as e:
                    log.info("HUD feed %s unavailable: %s", event, e)
                    time.sleep(min(60, seconds))
                    continue
                time.sleep(seconds)
        threading.Thread(target=loop, daemon=True, name=f"hud-{event}").start()

    def refresh(self, event: str) -> None:
        """Fetch one feed now (e.g. schedule right after a meeting is created)."""
        fn = {"schedule": feeds.schedule, "devops": feeds.devops}.get(event)
        if fn:
            threading.Thread(target=lambda: (d := fn()) and bus.emit(event, **d), daemon=True).start()

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._ws)
        app.router.add_get("/wake", self._wake)  # a second "python -m jarvis" asks the running one to wake
        app.router.add_static("/static", STATIC)
        runner = web.AppRunner(app, access_log=None)
        self._loop.run_until_complete(runner.setup())
        self._loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", self.port).start())
        self._ready.set()
        self._loop.run_forever()

    # ------------------------------------------------------------ http + websocket

    async def _index(self, request: web.Request) -> web.Response:
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    async def _wake(self, request: web.Request) -> web.Response:
        self.on_command({"cmd": "activate"})
        return web.Response(text="ok")

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self._clients.add(ws)
        build = int(max(p.stat().st_mtime for p in STATIC.rglob("*") if p.is_file()))
        await ws.send_json({"type": "hello", "theme": self.theme, "config": self.config, "build": build,
                            "awake": self.awake})
        for ev in list(self._latest.values()) + list(self._history):
            await ws.send_json(ev)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        self.on_command(json.loads(msg.data))
                    except Exception:
                        log.exception("HUD command failed")
        finally:
            self._clients.discard(ws)
        return ws

    def _on_event(self, event: dict) -> None:
        # Remember whether JARVIS is awake, so a page that (re)loads while it's awake shows itself at once
        # instead of waiting in the dark for a wake signal it already missed.
        if event["type"] in ("wake", "alert", "document", "workspace_open") or (event["type"] == "ghost"
                                                                           and event.get("active")) or (event["type"] == "board"
                                                                           and event.get("op") == "open"):
            self.awake = True
        elif event["type"] in ("sleep", "shutdown"):
            self.awake = False
        if event["type"] in LATEST_TYPES:
            self._latest[event["type"]] = event
        elif event["type"] in REPLAY_TYPES:
            self._history.append(event)
        if event["type"] == "tool_end" and event.get("name") in ("schedule_meeting", "add_task", "complete_task"):
            self.refresh("schedule")
        if event["type"] == "tool_end" and event.get("name") == "vercel_rollback":
            self.refresh("devops")
        if self._loop and self._clients:
            asyncio.run_coroutine_threadsafe(self._broadcast(event), self._loop)

    async def _broadcast(self, event: dict) -> None:
        for ws in list(self._clients):
            try:
                await ws.send_json(event)
            except Exception:
                self._clients.discard(ws)

    # ------------------------------------------------------------ live system stats (every 2 s)

    def _stats_loop(self) -> None:
        sampler = feeds.ProcSampler()
        last_net, last_t = psutil.net_io_counters(), time.monotonic()
        gpu: dict[str, Any] = {}
        procs: list[dict] = []
        n = 0
        while True:
            time.sleep(2)
            try:
                now = time.monotonic()
                net = psutil.net_io_counters()
                dt = max(now - last_t, 0.1)
                down, up = (net.bytes_recv - last_net.bytes_recv) / dt, (net.bytes_sent - last_net.bytes_sent) / dt
                last_net, last_t = net, now
                if n % 2 == 0:
                    gpu = feeds.gpu_stats()
                    procs = sampler.top(5)
                n += 1
                read, write = sampler.disk_io()
                bat = psutil.sensors_battery()
                vm, sw = psutil.virtual_memory(), psutil.swap_memory()
                disks = []
                for part in psutil.disk_partitions(all=False):
                    if "cdrom" in part.opts or not part.fstype:
                        continue
                    try:
                        u = psutil.disk_usage(part.mountpoint)
                        disks.append({"name": part.device[:2], "pct": u.percent, "free_gb": round(u.free / 1e9),
                                      "total_gb": round(u.total / 1e9)})
                    except OSError:
                        pass
                bus.emit("stats",
                         cpu=psutil.cpu_percent(), per_core=psutil.cpu_percent(percpu=True),
                         ram=vm.percent, ram_used_gb=round(vm.used / 1e9, 1), ram_total_gb=round(vm.total / 1e9, 1),
                         swap=sw.percent,
                         battery=None if bat is None else {
                             "pct": round(bat.percent), "plugged": bat.power_plugged,
                             "mins_left": None if bat.secsleft in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN)
                             else int(bat.secsleft / 60)},
                         disks=disks, disk_read=read, disk_write=write, net_down=down, net_up=up,
                         net_total_down_gb=round(net.bytes_recv / 1e9, 2), net_total_up_gb=round(net.bytes_sent / 1e9, 2),
                         gpu=gpu, procs=procs, uptime=int(time.time() - psutil.boot_time()), nprocs=len(psutil.pids()))
            except Exception:
                log.exception("stats failed")


# Kept for anything importing the old names.
_geocode = feeds.geocode
_get_json = feeds.get_json
