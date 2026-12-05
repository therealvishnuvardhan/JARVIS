"""JARVIS tools. Importing a module registers its @tool functions."""

from __future__ import annotations

from jarvis.config import Config
from jarvis.tools.registry import Tool, all_tools


def load_tools(cfg: Config) -> list[Tool]:
    from pathlib import Path

    from jarvis.dev import projects
    from jarvis.tools import apps, comms, dev, devops, docs, files, life, selfdev, settings, system  # noqa: F401  (registers tools)
    from jarvis.tools import agentic, board, calling, desktop, fileops, ironman, reminders, science, web  # noqa: F401
    from jarvis import phonecall
    calling.CFG = phonecall.CFG = cfg
    reminders.ensure_running()
    web.CFG = cfg
    agentic.CFG = cfg
    from jarvis import camera
    camera.CFG = cfg
    settings.CFG = cfg
    life.CFG = cfg

    apps.APP_ALIASES.clear()
    apps.APP_ALIASES.update(cfg.apps)
    files.SEARCH_ROOTS[:] = cfg.search_roots or ["~/Desktop", "~/Documents", "~/Downloads"]
    projects.PROJECTS_ROOT = Path(cfg.dev["projects_root"]).expanduser().resolve()
    projects.EDITOR = cfg.dev["editor"]
    dev.WATCH_INTERVAL = float(cfg.dev["watch_interval"])
    comms.configure(cfg)
    return all_tools()
