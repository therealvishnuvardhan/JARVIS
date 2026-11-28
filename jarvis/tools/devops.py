"""DevOps guardian tools: Vercel deployments and build logs, rollback, CI runs, site checks, overall status.

Vercel needs VERCEL_TOKEN in .env (vercel.com/account/tokens). GitHub uses the `gh` CLI's login.
"""

from __future__ import annotations

import webbrowser

from jarvis.devops import clients as C
from jarvis.devops import sentinel as S
from jarvis.tools.registry import Tier, tool

NO_VERCEL = ("Vercel isn't connected. Create a token at https://vercel.com/account/tokens and add "
             "VERCEL_TOKEN=... to E:\\JARVIS\\.env, then restart me.")


def _vercel() -> C.Vercel:
    v = (S.SENTINEL.vercel if S.SENTINEL else None) or C.vercel_from_env()
    if not v:
        raise C.ServiceError(NO_VERCEL)
    return v


@tool()
def devops_status() -> str:
    """Overall health of the user's production: recent Vercel deployments, watched sites and CI runs."""
    parts = []
    s = S.SENTINEL
    try:
        deps = _vercel().deployments(limit=8)
        live = {}
        for d in deps:
            if d.target == "production" and d.state == "READY" and d.project not in live:
                live[d.project] = d
        parts.append("Vercel, latest deployments:\n" + "\n".join("  " + d.describe() for d in deps[:8]))
        if live:
            parts.append("Live in production: " + ", ".join(f"{p} ({d.url})" for p, d in live.items()))
    except C.ServiceError as e:
        parts.append(str(e))
    if s and s.cfg.sites:
        parts.append("Sites:\n" + "\n".join("  " + C.check_site(u).describe() for u in s.cfg.sites))
    if s and s.cfg.github_repos:
        for repo in s.cfg.github_repos:
            try:
                runs = C.ci_runs(repo, 3)
                parts.append(f"CI {repo}:\n" + "\n".join("  " + r.describe() for r in runs))
            except C.ServiceError as e:
                parts.append(f"CI {repo}: {e}")
    if not s or not s.active:
        parts.append("(The guardian isn't watching anything yet: add sites and github_repos under devops: in config.yaml.)")
    return "\n\n".join(parts)


@tool()
def vercel_deployments(project: str = "", limit: int = 8) -> str:
    """List recent Vercel deployments (newest first) with their state, target, branch and commit.

    Args:
        project: Vercel project name. Empty means all projects.
        limit: How many to show.
    """
    try:
        deps = _vercel().deployments(project, max(1, min(limit, 30)))
    except C.ServiceError as e:
        return str(e)
    return "\n".join(f"[{d.id}] {d.describe()}" for d in deps) or "No deployments found."


@tool()
def vercel_build_log(deployment_id: str) -> str:
    """Show why a Vercel deployment failed: the error lines and the end of its build log.

    Args:
        deployment_id: The deployment id (from vercel_deployments, like dpl_...).
    """
    try:
        return _vercel().build_errors(deployment_id)
    except C.ServiceError as e:
        return str(e)


@tool(tier=Tier.CONFIRM, confirm="Roll back {project}'s production site to the previous working deployment")
def vercel_rollback(project: str) -> str:
    """Roll a project's production back to the previous working deployment (instant, no rebuild).
    Use when the live site is broken; fix the code afterwards.

    Args:
        project: Vercel project name.
    """
    try:
        d = _vercel().rollback(project)
    except C.ServiceError as e:
        return f"Rollback failed: {e}"
    return f"Rolled back {project}: production now serves the deployment from {C._ago(d.created)} (https://{d.url})."


@tool()
def open_vercel(project: str = "") -> str:
    """Open the Vercel dashboard (for a project, if given) in the browser.

    Args:
        project: Vercel project name, or empty for the dashboard.
    """
    url = "https://vercel.com/dashboard"
    if project:
        try:
            for d in _vercel().deployments(project, 1):
                if d.inspector:
                    url = d.inspector
        except C.ServiceError:
            pass
    webbrowser.open(url)
    return f"Opened {url}"


@tool()
def check_site(url: str) -> str:
    """Check whether a website is up, and how fast it responds.

    Args:
        url: The site, e.g. "myapp.vercel.app" or "https://example.com/health".
    """
    return C.check_site(url).describe()


@tool()
def ci_status(repo: str, limit: int = 5) -> str:
    """Recent GitHub Actions runs for a repository (uses the gh CLI login).

    Args:
        repo: "owner/name".
        limit: How many runs.
    """
    try:
        runs = C.ci_runs(repo, max(1, min(limit, 20)))
    except C.ServiceError as e:
        return str(e)
    return "\n".join(f"[{r.id}] {r.describe()}" for r in runs) or "No runs found."


@tool()
def ci_failure_log(repo: str, run_id: int) -> str:
    """The log output of the failed steps of a GitHub Actions run, to find out why it failed.

    Args:
        repo: "owner/name".
        run_id: The run id (from ci_status).
    """
    try:
        return C.ci_failure_log(repo, run_id)
    except C.ServiceError as e:
        return str(e)
