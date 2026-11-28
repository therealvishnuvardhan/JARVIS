"""The DevOps guardian: polls Vercel, GitHub Actions and your sites, and speaks up when something breaks.

It only alerts on changes: the first poll is a baseline (old failures don't trigger alerts), a deployment
or CI run alerts once when it fails, and a site alerts after two failed checks in a row (and again when
it recovers).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from jarvis.devops import clients as C
from jarvis.events import bus

log = logging.getLogger(__name__)
AlertSink = Callable[[dict], None]


@dataclass
class SentinelConfig:
    sites: list[str] = field(default_factory=list)
    github_repos: list[str] = field(default_factory=list)
    vercel: bool = True
    poll_seconds: int = 60


class Sentinel:
    def __init__(self, cfg: SentinelConfig, alert: AlertSink, vercel: C.Vercel | None = None) -> None:
        self.cfg, self.alert = cfg, alert
        self.vercel = vercel if vercel is not None else (C.vercel_from_env() if cfg.vercel else None)
        self._stop = threading.Event()
        self._seen_deploys: dict[str, str] = {}      # deployment id -> last state we saw
        self._seen_runs: dict[int, str] = {}
        self._site_fails: dict[str, int] = {}
        self._site_down: set[str] = set()
        self._baseline = True
        self.last_error: dict[str, str] = {}
        self.status: dict[str, str] = {}             # a one-line summary per source, for devops_status

    @property
    def active(self) -> bool:
        return bool(self.vercel or self.cfg.sites or self.cfg.github_repos)

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="sentinel").start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._baseline = False
            self._stop.wait(max(20, self.cfg.poll_seconds))

    def poll_once(self) -> None:
        for name, fn in (("vercel", self._poll_vercel), ("sites", self._poll_sites), ("ci", self._poll_ci)):
            try:
                fn()
                self.last_error.pop(name, None)
            except Exception as e:
                if self.last_error.get(name) != str(e):
                    log.warning("sentinel %s: %s", name, e)
                self.last_error[name] = str(e)

    # ------------------------------------------------------------ Vercel

    def _poll_vercel(self) -> None:
        if not self.vercel:
            return
        deps = self.vercel.deployments(limit=20)
        building = [d for d in deps if d.state in ("BUILDING", "QUEUED", "INITIALIZING")]
        failed_recent = [d for d in deps if d.failed and time.time() - d.created < 86400]
        self.status["vercel"] = (f"{len(deps)} recent deployments, {len(building)} building, "
                                 f"{len(failed_recent)} failed in the last day")
        for d in deps:
            before = self._seen_deploys.get(d.id)
            self._seen_deploys[d.id] = d.state
            if self._baseline or before == d.state:
                continue
            if d.failed:
                try:
                    errors = self.vercel.build_errors(d.id, 12)
                except Exception:
                    errors = ""
                where = "production" if d.target == "production" else f"preview ({d.branch or 'branch'})"
                self.alert({
                    "title": f"Vercel build failed: {d.project}",
                    "text": f"{d.describe()}\n{errors[-900:]}",
                    "speak": (f"Sorry to interrupt. The Vercel {where} build for {d.project} just failed"
                              f"{' after ' + repr(d.commit[:50]) if d.commit else ''}. Shall I look into it?"),
                    "source": "vercel", "project": d.project, "deployment": d.id,
                })
            elif d.state == "READY" and before in ("BUILDING", "QUEUED", "INITIALIZING") and d.target == "production":
                bus.emit("notice", text=f"{d.project}: production deploy is live ✓")

    # ------------------------------------------------------------ sites

    def _poll_sites(self) -> None:
        if not self.cfg.sites:
            return
        ups = 0
        for url in self.cfg.sites:
            r = C.check_site(url)
            if r.up:
                ups += 1
                self._site_fails[url] = 0
                if url in self._site_down:
                    self._site_down.discard(url)
                    self.alert({"title": f"Back online: {url}", "text": r.describe(),
                                "speak": f"Good news. {_host(url)} is back online.", "source": "uptime", "quiet": True})
                continue
            self._site_fails[url] = self._site_fails.get(url, 0) + 1
            if self._site_fails[url] == 2 and url not in self._site_down:
                self._site_down.add(url)
                self.alert({"title": f"Site down: {_host(url)}", "text": r.describe(),
                            "speak": f"Sorry to interrupt. {_host(url)} appears to be down: {r.error or r.status}. "
                                     "Shall I check the latest deployment?",
                            "source": "uptime", "url": url})
        self.status["sites"] = f"{ups}/{len(self.cfg.sites)} sites up" + (
            f" (down: {', '.join(_host(u) for u in self._site_down)})" if self._site_down else "")

    # ------------------------------------------------------------ GitHub Actions

    def _poll_ci(self) -> None:
        if not self.cfg.github_repos:
            return
        fails = 0
        for repo in self.cfg.github_repos:
            for run in C.ci_runs(repo, 5):
                before = self._seen_runs.get(run.id)
                state = run.conclusion or run.status
                self._seen_runs[run.id] = state
                if run.failed:
                    fails += 1
                if self._baseline or before == state or not run.failed:
                    continue
                self.alert({"title": f"CI failed: {repo}", "text": run.describe(),
                            "speak": (f"Sorry to interrupt. The {run.workflow} workflow failed on {run.branch} in "
                                      f"{repo.split('/')[-1]}. Shall I look at the logs?"),
                            "source": "ci", "repo": repo, "run": run.id})
        self.status["ci"] = f"{len(self.cfg.github_repos)} repos watched, {fails} failed runs in the latest five each"


def _host(url: str) -> str:
    return url.split("://")[-1].split("/")[0]


SENTINEL: Sentinel | None = None
