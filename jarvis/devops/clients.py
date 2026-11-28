"""Small clients for the services the DevOps guardian watches: Vercel, GitHub Actions (through the `gh`
command, so your existing GitHub login is used) and plain HTTP uptime checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ServiceError(Exception):
    pass


# ---------------------------------------------------------------- Vercel

@dataclass
class Deployment:
    id: str
    project: str
    url: str
    state: str          # QUEUED | BUILDING | READY | ERROR | CANCELED | INITIALIZING
    target: str         # production | preview
    created: float      # unix seconds
    branch: str = ""
    commit: str = ""
    inspector: str = ""

    @property
    def failed(self) -> bool:
        return self.state == "ERROR"

    def describe(self) -> str:
        age = _ago(self.created)
        what = f" '{self.commit[:60]}'" if self.commit else ""
        return f"{self.project} {self.target} {self.state.lower()} {age}{what} ({self.branch or 'no branch'}) https://{self.url}"


class Vercel:
    API = "https://api.vercel.com"

    def __init__(self, token: str, team_id: str = "") -> None:
        self.token, self.team_id = token, team_id

    def _get(self, path: str, **params: Any) -> Any:
        return self._call("GET", path, params)

    def _call(self, method: str, path: str, params: dict[str, Any] | None = None, body: Any = None) -> Any:
        params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        if self.team_id:
            params["teamId"] = self.team_id
        url = f"{self.API}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": "jarvis"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode() or "null"
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise ServiceError(f"Vercel API {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise ServiceError(f"Can't reach Vercel: {e.reason}") from e
        try:
            return json.loads(raw)
        except ValueError:
            return raw  # the events endpoint can return newline-delimited JSON

    def deployments(self, project: str = "", limit: int = 20) -> list[Deployment]:
        params: dict[str, Any] = {"limit": limit}
        if project:
            params["projectId"] = self.project_id(project)
        out = []
        for d in self._get("/v6/deployments", **params).get("deployments", []):
            meta = d.get("meta") or {}
            message = meta.get("githubCommitMessage") or meta.get("gitlabCommitMessage") or ""
            out.append(Deployment(
                id=d.get("uid", ""), project=d.get("name", ""), url=d.get("url", ""),
                state=(d.get("state") or d.get("readyState") or "").upper(), target=d.get("target") or "preview",
                created=(d.get("created") or d.get("createdAt") or 0) / 1000,
                branch=meta.get("githubCommitRef") or meta.get("gitlabCommitRef") or "",
                commit=message.splitlines()[0] if message else "",
                inspector=d.get("inspectorUrl") or ""))
        return out

    def projects(self) -> list[dict[str, str]]:
        return [{"id": p["id"], "name": p["name"]} for p in self._get("/v9/projects", limit=100).get("projects", [])]

    def project_id(self, name_or_id: str) -> str:
        for p in self.projects():
            if name_or_id in (p["id"], p["name"]) or p["name"].lower() == name_or_id.lower():
                return p["id"]
        raise ServiceError(f"No Vercel project called '{name_or_id}'.")

    def build_errors(self, deployment_id: str, max_lines: int = 40) -> str:
        """The interesting end of a deployment's build log: error lines plus the last few lines."""
        events = self._get(f"/v3/deployments/{deployment_id}/events", builds=1, limit=-1)
        if isinstance(events, str):
            events = [json.loads(l) for l in events.splitlines() if l.strip().startswith("{")]
        lines = []
        for ev in events or []:
            text = ev.get("text") or (ev.get("payload") or {}).get("text") or ""
            if text:
                lines.append(text.rstrip())
        errors = [l for l in lines if any(w in l.lower() for w in ("error", "failed", "cannot", "not found", "exit code"))]
        tail = lines[-12:]
        picked = list(dict.fromkeys(errors[-(max_lines - len(tail)):] + tail))
        return "\n".join(picked) or "(the build log is empty)"

    def rollback(self, project: str) -> Deployment:
        """Point production back at the newest earlier production deployment that was READY."""
        pid = self.project_id(project)
        ready = [d for d in self.deployments(project, 30) if d.target == "production" and d.state == "READY"]
        # ready[0] is what's live now (a failed build never goes live); roll back to the one before it.
        if len(ready) < 2:
            raise ServiceError("There's no earlier working production deployment to roll back to.")
        self._call("POST", f"/v9/projects/{pid}/rollback/{ready[1].id}")
        return ready[1]


# ---------------------------------------------------------------- GitHub Actions (via gh)

@dataclass
class Run:
    id: int
    repo: str
    workflow: str
    title: str
    branch: str
    status: str         # queued | in_progress | completed
    conclusion: str     # success | failure | cancelled | ...
    url: str
    created: str

    @property
    def failed(self) -> bool:
        return self.status == "completed" and self.conclusion in ("failure", "timed_out", "startup_failure")

    def describe(self) -> str:
        state = self.conclusion or self.status
        return f"{self.repo} · {self.workflow} on {self.branch}: {state} ('{self.title[:60]}') {self.url}"


def gh_available() -> bool:
    return shutil.which("gh") is not None


def _gh(*args: str, timeout: int = 30) -> str:
    if not gh_available():
        raise ServiceError("The GitHub CLI (gh) isn't installed.")
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout, encoding="utf-8",
                       errors="replace", creationflags=NO_WINDOW)
    if p.returncode != 0:
        raise ServiceError((p.stderr or p.stdout).strip()[:300] or f"gh {' '.join(args)} failed")
    return p.stdout


def ci_runs(repo: str, limit: int = 5) -> list[Run]:
    out = _gh("run", "list", "-R", repo, "--limit", str(limit), "--json",
              "databaseId,workflowName,displayTitle,headBranch,status,conclusion,url,createdAt")
    return [Run(r["databaseId"], repo, r.get("workflowName", ""), r.get("displayTitle", ""), r.get("headBranch", ""),
                r.get("status", ""), r.get("conclusion") or "", r.get("url", ""), r.get("createdAt", ""))
            for r in json.loads(out or "[]")]


def ci_failure_log(repo: str, run_id: int, max_chars: int = 6000) -> str:
    """The log lines of the failed steps of a run."""
    log = _gh("run", "view", str(run_id), "-R", repo, "--log-failed", timeout=60)
    return log[-max_chars:] if log else "(no failed-step log)"


# ---------------------------------------------------------------- uptime

@dataclass
class SiteCheck:
    url: str
    up: bool
    status: int
    ms: int
    error: str = ""

    def describe(self) -> str:
        if self.up:
            return f"{self.url} is up ({self.status}, {self.ms} ms)"
        return f"{self.url} is DOWN ({self.error or self.status})"


def check_site(url: str, timeout: float = 10) -> SiteCheck:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    t = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "jarvis-uptime"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return SiteCheck(url, r.status < 500, r.status, int((time.monotonic() - t) * 1000))
    except urllib.error.HTTPError as e:
        return SiteCheck(url, e.code < 500, e.code, int((time.monotonic() - t) * 1000), f"HTTP {e.code}")
    except Exception as e:
        return SiteCheck(url, False, 0, int((time.monotonic() - t) * 1000), str(getattr(e, "reason", e))[:120])


def _ago(ts: float) -> str:
    if not ts:
        return ""
    s = max(0, time.time() - ts)
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} d ago"


def vercel_from_env() -> Vercel | None:
    token = os.environ.get("VERCEL_TOKEN", "").strip()
    return Vercel(token, os.environ.get("VERCEL_TEAM_ID", "").strip()) if token else None
