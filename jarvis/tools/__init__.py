"""JARVIS tools. Importing a module registers its @tool functions."""

from __future__ import annotations

from jarvis.config import Config
from jarvis.tools.registry import Tool, all_tools


def load_tools(cfg: Config) -> list[Tool]:
    from jarvis.tools import apps, files, system  # noqa: F401  (registers tools)

    apps.APP_ALIASES.clear()
    apps.APP_ALIASES.update(cfg.apps)
    files.SEARCH_ROOTS[:] = cfg.search_roots or ["~/Desktop", "~/Documents", "~/Downloads"]
    return all_tools()
