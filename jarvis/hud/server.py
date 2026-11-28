"""HUD server: serves the sci-fi interface and streams JARVIS's events to it over a WebSocket.

Runs on its own thread and event loop (http://127.0.0.1:PORT). Everything emitted on the event bus is
forwarded to every open HUD; a newly opened HUD first gets the current state replayed.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil
from aiohttp import WSMsgType, web

from jarvis.events import bus

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
REPLAY_TYPES = {"tool", "tool_end", "notice"}  # recent activity a newly opened HUD should show


class HudServer:
    def __init__(self, port: int = 8765, theme: str = "reactor", on_command: Callable[[dict], None] | None = None,
                 config: dict[str, Any] | None = None, weather_city: str = "") -> None:
        self.port, self.theme = port, theme
        self.weather_city = weather_city
        self.on_command = on_command or (lambda msg: None)
        self.config = config or {}
        self._clients: set[web.WebSocketResponse] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._latest: dict[str, dict] = {}            # last "state", "meter", "stats", "brain" events
        self._history: collections.deque[dict] = collections.deque(maxlen=60)
        self._ready = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="hud-server").start()
        self._ready.wait(10)
        bus.subscribe(self._on_event)
        threading.Thread(target=self._stats_loop, daemon=True, name="hud-stats").start()
        if self.weather_city:
            threading.Thread(target=self._weather_loop, daemon=True, name="hud-weather").start()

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
        await ws.send_json({"type": "hello", "theme": self.theme, "config": self.config})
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
        if event["type"] in ("state", "meter", "stats", "brain", "weather", "voice_id"):
            self._latest[event["type"]] = event
        elif event["type"] in REPLAY_TYPES:
            self._history.append(event)
        if self._loop and self._clients:
            asyncio.run_coroutine_threadsafe(self._broadcast(event), self._loop)

    async def _broadcast(self, event: dict) -> None:
        for ws in list(self._clients):
            try:
                await ws.send_json(event)
            except Exception:
                self._clients.discard(ws)

    # ------------------------------------------------------------ system stats

    def _stats_loop(self) -> None:
        last_net = psutil.net_io_counters()
        last_t = time.monotonic()
        gpu: dict[str, Any] = {}
        n = 0
        while True:
            time.sleep(2)
            try:
                now = time.monotonic()
                net = psutil.net_io_counters()
                dt = max(now - last_t, 0.1)
                down = (net.bytes_recv - last_net.bytes_recv) / dt
                up = (net.bytes_sent - last_net.bytes_sent) / dt
                last_net, last_t = net, now
                if n % 3 == 0:
                    gpu = _gpu_stats()
                n += 1
                bat = psutil.sensors_battery()
                disks = []
                for part in psutil.disk_partitions(all=False):
                    if "cdrom" in part.opts or not part.fstype:
                        continue
                    try:
                        u = psutil.disk_usage(part.mountpoint)
                        disks.append({"name": part.device[:2], "pct": u.percent, "free_gb": round(u.free / 1e9)})
                    except OSError:
                        pass
                bus.emit("stats",
                         cpu=psutil.cpu_percent(), ram=psutil.virtual_memory().percent,
                         ram_used_gb=round(psutil.virtual_memory().used / 1e9, 1),
                         battery=None if bat is None else {"pct": round(bat.percent), "plugged": bat.power_plugged},
                         disks=disks, net_down=down, net_up=up, gpu=gpu,
                         uptime=int(time.time() - psutil.boot_time()), procs=len(psutil.pids()))
            except Exception:
                log.exception("stats failed")


    # ------------------------------------------------------------ weather (Open-Meteo: free, no key)

    def _weather_loop(self) -> None:
        place = None
        while True:
            try:
                if place is None:
                    place = _geocode(self.weather_city)
                if place:
                    bus.emit("weather", **_forecast(*place))
            except Exception as e:
                log.info("weather unavailable: %s", e)
            time.sleep(900)


def _get_json(url: str) -> Any:
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "jarvis-hud"}), timeout=10) as r:
        return json.loads(r.read().decode())


def _geocode(city: str) -> tuple[float, float, str] | None:
    from urllib.parse import quote
    res = (_get_json(f"https://geocoding-api.open-meteo.com/v1/search?count=1&name={quote(city)}").get("results") or [None])[0]
    return (res["latitude"], res["longitude"], res["name"]) if res else None


WMO = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Fog", 51: "Light drizzle",
       53: "Drizzle", 55: "Heavy drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain", 71: "Light snow", 73: "Snow",
       75: "Heavy snow", 80: "Showers", 81: "Showers", 82: "Heavy showers", 95: "Thunderstorm", 96: "Thunderstorm", 99: "Thunderstorm"}


def _forecast(lat: float, lon: float, name: str) -> dict[str, Any]:
    d = _get_json(f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&timezone=auto&forecast_days=2"
                  "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code"
                  "&daily=temperature_2m_max,temperature_2m_min,sunrise,sunset,weather_code")
    c, day = d["current"], d["daily"]
    return {"city": name, "temp": c["temperature_2m"], "feels": c["apparent_temperature"],
            "humidity": c["relative_humidity_2m"], "wind": c["wind_speed_10m"], "condition": WMO.get(c["weather_code"], "—"),
            "hi": day["temperature_2m_max"][0], "lo": day["temperature_2m_min"][0],
            "sunrise": day["sunrise"][0][-5:], "sunset": day["sunset"][0][-5:],
            "t_hi": day["temperature_2m_max"][1], "t_lo": day["temperature_2m_min"][1],
            "t_condition": WMO.get(day["weather_code"][1], "—")}


def _gpu_stats() -> dict[str, Any]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip().splitlines()[0]
        name, util, used, total, temp = [x.strip() for x in out.split(",")]
        return {"name": name.replace("NVIDIA GeForce ", ""), "util": float(util),
                "mem_pct": round(100 * float(used) / float(total)), "temp": float(temp)}
    except Exception:
        return {}
