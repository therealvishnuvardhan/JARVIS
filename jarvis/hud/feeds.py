"""Data feeds for the HUD panels. Each function returns a plain dict (or list) for one event type and never
raises: a failing feed just leaves its panel showing the last good data."""

from __future__ import annotations

import json
import logging
import math
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import psutil

log = logging.getLogger(__name__)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def get_json(url: str, timeout: float = 12) -> Any:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "jarvis-hud"}), timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------------------------------------------------------------- weather (Open-Meteo, free, no key)

WMO = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Rime fog", 51: "Light drizzle",
       53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain",
       65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
       77: "Snow grains", 80: "Light showers", 81: "Showers", 82: "Heavy showers", 85: "Snow showers", 86: "Snow showers",
       95: "Thunderstorm", 96: "Thunderstorm, hail", 99: "Thunderstorm, hail"}
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def geocode(city: str) -> tuple[float, float, str] | None:
    """'Mangaluru, IN' -> that country only; otherwise the most populous match."""
    name, _, country = city.partition(",")
    url = f"https://geocoding-api.open-meteo.com/v1/search?count=10&name={quote(name.strip())}"
    if country.strip():
        url += f"&countryCode={quote(country.strip().upper())}"
    results = get_json(url).get("results") or []
    if not results:
        return None
    r = max(results, key=lambda r: r.get("population") or 0)
    return r["latitude"], r["longitude"], r["name"]


def moon_phase(day: datetime | None = None) -> tuple[str, int]:
    """Name and illumination % (simple synodic-month calculation, good to about a day)."""
    day = day or datetime.now()
    age = ((day - datetime(2000, 1, 6, 18, 14)).total_seconds() / 86400) % 29.530588853
    names = ["New moon", "Waxing crescent", "First quarter", "Waxing gibbous", "Full moon", "Waning gibbous",
             "Last quarter", "Waning crescent"]
    idx = int((age / 29.530588853) * 8 + 0.5) % 8
    illum = round((1 - math.cos(2 * math.pi * age / 29.530588853)) / 2 * 100)
    return names[idx], illum


def weather(lat: float, lon: float, name: str) -> dict[str, Any]:
    d = get_json(
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&timezone=auto&forecast_days=4"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,wind_direction_10m,"
        "wind_gusts_10m,weather_code,pressure_msl,cloud_cover,precipitation,visibility,uv_index,is_day"
        "&hourly=temperature_2m,precipitation_probability&forecast_hours=24"
        "&daily=temperature_2m_max,temperature_2m_min,sunrise,sunset,weather_code,precipitation_probability_max,uv_index_max")
    c, day, hr = d["current"], d["daily"], d["hourly"]
    try:
        aq = get_json(f"https://air-quality-api.open-meteo.com/v1/air-quality?latitude={lat}&longitude={lon}"
                      "&current=us_aqi,pm2_5,pm10")["current"]
    except Exception:
        aq = {}
    phase, illum = moon_phase()
    days = []
    for i in range(min(4, len(day["time"]))):
        dt = datetime.fromisoformat(day["time"][i])
        days.append({"day": "Today" if i == 0 else "Tomorrow" if i == 1 else dt.strftime("%A"),
                     "hi": day["temperature_2m_max"][i], "lo": day["temperature_2m_min"][i],
                     "cond": WMO.get(day["weather_code"][i], "—"), "rain": day["precipitation_probability_max"][i]})
    return {
        "city": name, "updated": datetime.now().strftime("%I:%M %p").lstrip("0"),
        "temp": c["temperature_2m"], "feels": c["apparent_temperature"], "humidity": c["relative_humidity_2m"],
        "condition": WMO.get(c["weather_code"], "—"), "is_day": c.get("is_day", 1),
        "wind": c["wind_speed_10m"], "wind_dir": COMPASS[int((c["wind_direction_10m"] % 360) / 22.5 + .5) % 16],
        "gusts": c.get("wind_gusts_10m"), "pressure": c.get("pressure_msl"), "clouds": c.get("cloud_cover"),
        "precip": c.get("precipitation"), "visibility_km": round((c.get("visibility") or 0) / 1000, 1),
        "uv": c.get("uv_index"), "aqi": aq.get("us_aqi"), "pm25": aq.get("pm2_5"),
        "sunrise": day["sunrise"][0][-5:], "sunset": day["sunset"][0][-5:], "moon": phase, "moon_illum": illum,
        "hourly": [round(t, 1) for t in hr["temperature_2m"][:24]], "hourly_rain": hr["precipitation_probability"][:24],
        "days": days,
    }


# ---------------------------------------------------------------- machine info (slow-changing)

def _ssid() -> str:
    try:
        out = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=5,
                             creationflags=NO_WINDOW, errors="replace").stdout
        m = re.search(r"^\s*SSID\s*:\s*(.+)$", out, re.M)
        sig = re.search(r"^\s*Signal\s*:\s*(\d+)%", out, re.M)
        return (m.group(1).strip() + (f" · {sig.group(1)}%" if sig else "")) if m else "Wired / offline"
    except Exception:
        return "—"


def _local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "—"


def ping_ms(host: str = "1.1.1.1", port: int = 443) -> int | None:
    t = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=2):
            return int((time.monotonic() - t) * 1000)
    except OSError:
        return None


def sysinfo() -> dict[str, Any]:
    ver = platform.version()
    build = int(ver.split(".")[-1]) if ver.split(".")[-1].isdigit() else 0
    os_name = f"Windows {'11' if build >= 22000 else platform.release()}"
    freq = psutil.cpu_freq()
    return {"host": socket.gethostname(), "os": os_name, "build": ver, "ip": _local_ip(), "wifi": _ssid(),
            "ping": ping_ms(), "cores": psutil.cpu_count(logical=False), "threads": psutil.cpu_count(),
            "cpu_ghz": round((freq.max or freq.current) / 1000, 2) if freq else None,
            "ram_total_gb": round(psutil.virtual_memory().total / 1e9, 1)}


# ---------------------------------------------------------------- processes / IO (fast-changing)

class ProcSampler:
    """Top processes by CPU. psutil needs two samples per process, so it keeps them between calls."""

    def __init__(self) -> None:
        self._procs: dict[int, psutil.Process] = {}
        self._io = psutil.disk_io_counters()
        self._t = time.monotonic()

    def top(self, n: int = 5) -> list[dict[str, Any]]:
        ncpu = psutil.cpu_count() or 1
        rows: dict[str, list[float]] = {}
        alive = set()
        for p in psutil.process_iter(["name", "memory_info"]):
            alive.add(p.pid)
            proc = self._procs.setdefault(p.pid, p)
            try:
                cpu = proc.cpu_percent(None) / ncpu
                info = getattr(p, "info", None) or {}   # psutil shares these objects between threads
                name = (info.get("name") or p.name() or "?").removesuffix(".exe")
                if name in ("System Idle Process", "Idle", "System"):
                    continue
                mi = info.get("memory_info")
                mem = (mi.rss if mi else p.memory_info().rss) / 1e6
                agg = rows.setdefault(name, [0.0, 0.0])
                agg[0] += cpu
                agg[1] += mem
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        for pid in list(self._procs):
            if pid not in alive:
                del self._procs[pid]
        top = sorted(rows.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:n]
        return [{"name": k[:18], "cpu": round(v[0], 1), "mem_mb": int(v[1])} for k, v in top]

    def disk_io(self) -> tuple[float, float]:
        io, now = psutil.disk_io_counters(), time.monotonic()
        dt = max(now - self._t, .1)
        r = (io.read_bytes - self._io.read_bytes) / dt
        w = (io.write_bytes - self._io.write_bytes) / dt
        self._io, self._t = io, now
        return r, w


def gpu_stats() -> dict[str, Any]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,"
                              "clocks.gr", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3,
                             creationflags=NO_WINDOW).stdout.strip().splitlines()[0]
        name, util, used, total, temp, power, clock = [x.strip() for x in out.split(",")]
        num = lambda s: float(s) if s.replace(".", "", 1).isdigit() else None  # noqa: E731
        return {"name": name.replace("NVIDIA GeForce ", "").replace(" Laptop GPU", ""), "util": num(util),
                "mem_used_gb": round((num(used) or 0) / 1024, 1), "mem_total_gb": round((num(total) or 0) / 1024, 1),
                "mem_pct": round(100 * (num(used) or 0) / max(num(total) or 1, 1)), "temp": num(temp),
                "power_w": num(power), "clock_mhz": num(clock)}
    except Exception:
        return {}


# ---------------------------------------------------------------- schedule (Google), devops (Vercel), news

def schedule() -> dict[str, Any] | None:
    from jarvis.comms import google as G
    if not G.connected():
        return {"connected": False}
    out: dict[str, Any] = {"connected": True, "events": [], "tasks": [], "unread": None}
    try:
        now = datetime.now()
        for e in G.list_events(2):
            start = e["start"]
            when = datetime.fromisoformat(start) if "T" in start else datetime.fromisoformat(start + "T00:00:00")
            when = when.replace(tzinfo=None)
            if "T" in start and when < now - timedelta(hours=1):
                continue
            day = "TODAY" if when.date() == now.date() else "TOMORROW"
            out["events"].append({"day": day, "time": when.strftime("%I:%M %p").lstrip("0") if "T" in start else "ALL DAY",
                                  "title": e["title"], "meet": bool(e["meet"])})
    except Exception as e:
        out["error"] = str(e)[:120]
    try:
        out["tasks"] = [{"title": t["title"], "due": t["due"]} for t in G.list_tasks(8)]
    except Exception:
        pass
    try:
        out["unread"] = G.unread_count()
    except Exception:
        pass
    return out


def devops() -> dict[str, Any] | None:
    from jarvis.devops import clients as C
    from jarvis.devops import sentinel as S
    v = (S.SENTINEL.vercel if S.SENTINEL else None) or C.vercel_from_env()
    if not v:
        return {"connected": False}
    deps = v.deployments(limit=8)
    out = {"connected": True,
           "deploys": [{"project": d.project, "state": d.state, "target": d.target, "age": C._ago(d.created),
                        "branch": d.branch} for d in deps[:6]],
           "projects": len({d.project for d in deps}),
           "failed_24h": sum(1 for d in deps if d.failed and time.time() - d.created < 86400),
           "building": sum(1 for d in deps if d.state in ("BUILDING", "QUEUED", "INITIALIZING"))}
    if S.SENTINEL and S.SENTINEL.status.get("sites"):
        out["sites"] = S.SENTINEL.status["sites"]
    return out


def news(region: str = "IN", limit: int = 12) -> list[dict[str, str]]:
    url = f"https://news.google.com/rss?hl=en-{region}&gl={region}&ceid={region}:en"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 jarvis-hud"}),
                                timeout=12) as r:
        root = ET.fromstring(r.read())
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        source = (item.findtext("source") or "").strip()
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3]
        if title:
            out.append({"title": title, "source": source})
        if len(out) >= limit:
            break
    return out
