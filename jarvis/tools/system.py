"""System tools: time, status, volume, brightness, lock, power."""

from __future__ import annotations

import subprocess
import time
from datetime import datetime
from typing import Literal

import psutil

from jarvis.tools.registry import Tier, tool


@tool()
def get_datetime() -> str:
    """Get the current local date, time and day of the week."""
    now = datetime.now()
    tz = time.strftime("%Z")
    return now.strftime(f"%A, %d %B %Y, %I:%M %p {tz}").strip()


@tool()
def system_status() -> str:
    """Get laptop status: battery, CPU, memory, disk space, uptime, screen brightness and volume."""
    lines = []
    battery = psutil.sensors_battery()
    if battery:
        plug = "charging" if battery.power_plugged else "on battery"
        left = ""
        if not battery.power_plugged and battery.secsleft not in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN):
            left = f", about {battery.secsleft // 3600}h {(battery.secsleft % 3600) // 60}m left"
        lines.append(f"Battery: {battery.percent:.0f}% ({plug}{left})")
    lines.append(f"CPU: {psutil.cpu_percent(interval=0.5):.0f}%")
    mem = psutil.virtual_memory()
    lines.append(f"Memory: {mem.percent:.0f}% used ({mem.used / 2**30:.1f} of {mem.total / 2**30:.1f} GB)")
    for part in psutil.disk_partitions():
        if "fixed" in part.opts or part.fstype:
            try:
                du = psutil.disk_usage(part.mountpoint)
                lines.append(f"Disk {part.mountpoint} {du.free / 2**30:.0f} GB free of {du.total / 2**30:.0f} GB")
            except (PermissionError, OSError):
                pass
    up = time.time() - psutil.boot_time()
    lines.append(f"Uptime: {int(up // 3600)}h {int(up % 3600 // 60)}m")
    try:
        lines.append(f"Brightness: {_get_brightness()}%")
    except Exception:
        pass
    try:
        lines.append(f"Volume: {get_volume_level()}%{' (muted)' if _endpoint().GetMute() else ''}")
    except Exception:
        pass
    return "\n".join(lines)


# ---------------------------------------------------------------- volume

def _endpoint():
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities.GetSpeakers().EndpointVolume


def get_volume_level() -> int:
    return round(_endpoint().GetMasterVolumeLevelScalar() * 100)


@tool()
def set_volume(level: int) -> str:
    """Set the master speaker volume.

    Args:
        level: Volume from 0 to 100.
    """
    level = max(0, min(100, level))
    ep = _endpoint()
    ep.SetMasterVolumeLevelScalar(level / 100, None)
    if level > 0:
        ep.SetMute(0, None)
    return f"Volume set to {level}%."


@tool()
def change_volume(delta: int) -> str:
    """Raise or lower the volume relative to the current level.

    Args:
        delta: Percentage points to change, e.g. 10 for louder or -10 for quieter.
    """
    return set_volume(get_volume_level() + delta)


@tool()
def mute(muted: bool = True) -> str:
    """Mute or unmute the speakers.

    Args:
        muted: True to mute, False to unmute.
    """
    _endpoint().SetMute(1 if muted else 0, None)
    return "Muted." if muted else "Unmuted."


# ---------------------------------------------------------------- brightness

def _get_brightness() -> int:
    import screen_brightness_control as sbc

    return int(sbc.get_brightness(display=0)[0])


@tool()
def set_brightness(level: int) -> str:
    """Set the laptop screen brightness.

    Args:
        level: Brightness from 0 to 100.
    """
    import screen_brightness_control as sbc

    level = max(0, min(100, level))
    sbc.set_brightness(level, display=0)
    return f"Brightness set to {level}%."


# ---------------------------------------------------------------- lock / power

@tool()
def lock_pc() -> str:
    """Lock the Windows session (the user will need to sign back in)."""
    subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
    return "Workstation locked."


@tool(tier=Tier.CONFIRM, confirm="{action} the computer")
def power_action(action: Literal["shutdown", "restart", "sleep", "cancel"], delay_seconds: int = 15) -> str:
    """Shut down, restart or sleep the computer, or cancel a pending shutdown/restart.

    Args:
        action: One of shutdown, restart, sleep, cancel.
        delay_seconds: Seconds to wait before shutdown/restart, so the user can still cancel.
    """
    delay = str(max(0, delay_seconds))
    if action == "shutdown":
        subprocess.run(["shutdown", "/s", "/t", delay], check=True)
        return f"Shutting down in {delay} seconds. Say 'cancel shutdown' to stop it."
    if action == "restart":
        subprocess.run(["shutdown", "/r", "/t", delay], check=True)
        return f"Restarting in {delay} seconds. Say 'cancel shutdown' to stop it."
    if action == "sleep":
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        return "Going to sleep."
    result = subprocess.run(["shutdown", "/a"], capture_output=True, text=True)
    return "Pending shutdown cancelled." if result.returncode == 0 else "There was no pending shutdown to cancel."
