"""JARVIS tools. Importing a module registers its @tool functions."""

from __future__ import annotations

from jarvis.config import Config
from jarvis.tools.registry import Tool, all_tools


def load_tools(cfg: Config) -> list[Tool]:
    from pathlib import Path

    from jarvis.dev import projects
    from jarvis.tools import apps, comms, dev, devops, files, system  # noqa: F401  (registers tools)

    apps.APP_ALIASES.clear()
    apps.APP_ALIASES.update(cfg.apps)
    files.SEARCH_ROOTS[:] = cfg.search_roots or ["~/Desktop", "~/Documents", "~/Downloads"]
    projects.PROJECTS_ROOT = Path(cfg.dev["projects_root"]).expanduser().resolve()
    projects.EDITOR = cfg.dev["editor"]
    dev.WATCH_INTERVAL = float(cfg.dev["watch_interval"])
    comms.configure(cfg)
    return all_tools()
