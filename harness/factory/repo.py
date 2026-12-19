"""A home per product: a git repository with issues, made by the harness under its own identity.

Layout under HARNESS_WORKDIR (SIMHOURS_WORKDIR in the sandbox, else <harness repo>-work beside the harness
repo, so the builder can be denied the whole harness repo, holdout checks included):
  products/<product_id>/            the product repository (the builder works only here)
  products/<product_id>-v/<ver>/    a git worktree per released version (what deploy runs)

Issues: always kept in the repo as issues/<n>-<slug>.md. When GITHUB_TOKEN and GITHUB_OWNER are set the
repo is also created on GitHub and each issue is opened there; the issue's number is the GitHub number.
Every commit names its issue and the run: "<title> (#<n>)" with "Issue: #<n>" and "Run: <run_id>" lines.

Push: to GitHub when configured, and to SIMHOURS_GIT_REMOTE (sandbox) or PRODUCT_GIT_REMOTE
(a template with {product_id}) when set. A failed push is logged, never fatal: the commit is local and
named in the ledger either way.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger("harness.factory.repo")

IDENTITY_NAME = os.environ.get("HARNESS_GIT_NAME", "verified-delivery-harness[bot]")
IDENTITY_EMAIL = os.environ.get("HARNESS_GIT_EMAIL", "harness@verified-delivery.invalid")


def workdir() -> Path:
    from ..config import ROOT
    return Path(os.environ.get("SIMHOURS_WORKDIR") or os.environ.get("HARNESS_WORKDIR")
                or ROOT.parent / f"{ROOT.name}-work")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "issue"


@dataclass
class Issue:
    number: int
    title: str
    url: str | None = None


class ProductRepo:
    def __init__(self, product_id: str, run_id: str, root: Path | None = None):
        self.product_id = product_id
        self.run_id = run_id
        self.path = (root or workdir()) / "products" / product_id
        self.versions_dir = (root or workdir()) / "products" / f"{product_id}-v"
        self.gh = _GitHub.from_env()
        # Known without asking once the repo exists: a change order makes a new ProductRepo and never calls init()
        self.html_url: str | None = (f"https://github.com/{self.gh.owner}/{product_id}"
                                     if self.gh and (self.path / ".git").exists() else None)

    # ---- git ------------------------------------------------------------------------------
    def git(self, *args: str, check: bool = True, cwd: Path | None = None) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": IDENTITY_NAME, "GIT_AUTHOR_EMAIL": IDENTITY_EMAIL,
               "GIT_COMMITTER_NAME": IDENTITY_NAME, "GIT_COMMITTER_EMAIL": IDENTITY_EMAIL}
        r = subprocess.run(["git", *args], cwd=str(cwd or self.path), env=env, capture_output=True,
                           text=True, timeout=120)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:400]}")
        return r.stdout.strip()

    def init(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            self.git("init", "-q", "-b", "main")
            self.git("config", "user.name", IDENTITY_NAME)
            self.git("config", "user.email", IDENTITY_EMAIL)
        (self.path / "issues").mkdir(exist_ok=True)
        if self.gh:
            try:
                self.html_url = self.gh.ensure_repo(self.product_id)
            except Exception as e:  # noqa: BLE001 - GitHub is a mirror; the local repo is the record
                log.warning("GitHub repo for %s not made: %s", self.product_id, e)
                self.gh = None

    def head(self) -> str:
        return self.git("rev-parse", "HEAD", check=False)

    def commit(self, title: str, issue: Issue | None, stage: str, body: str = "") -> str:
        """Commit everything in the work tree. Returns the new commit sha ('' if nothing changed)."""
        self.git("add", "-A")
        if not self.git("status", "--porcelain"):
            return ""
        ref = f" (#{issue.number})" if issue else ""
        msg = f"{title}{ref}\n\n{body}\n\n" if body else f"{title}{ref}\n\n"
        msg += (f"Issue: #{issue.number}\n" if issue else "") + f"Run: {self.run_id}\nStage: {stage}\n"
        self.git("commit", "-q", "-m", msg)
        return self.head()

    # ---- issues ---------------------------------------------------------------------------
    def open_issue(self, title: str, body: str) -> Issue:
        number, url = None, None
        if self.gh:
            try:
                number, url = self.gh.open_issue(self.product_id, title, body)
            except Exception as e:  # noqa: BLE001
                log.warning("GitHub issue not opened: %s", e)
        if number is None:
            existing = [int(m.group(1)) for p in (self.path / "issues").glob("*.md")
                        if (m := re.match(r"(\d+)-", p.name))]
            number = max(existing, default=0) + 1
        issue = Issue(number, title, url)
        (self.path / "issues" / f"{number:04d}-{_slug(title)}.md").write_text(
            f"# #{number} {title}\n\nRun: {self.run_id}\n" + (f"GitHub: {url}\n" if url else "") + f"\n{body}\n")
        return issue

    def close_issue(self, issue: Issue, comment: str) -> None:
        for p in (self.path / "issues").glob(f"{issue.number:04d}-*.md"):
            p.write_text(p.read_text() + f"\n---\nClosed: {comment}\n")
        if self.gh:
            try:
                self.gh.close_issue(self.product_id, issue.number, comment)
            except Exception as e:  # noqa: BLE001
                log.warning("GitHub issue %s not closed: %s", issue.number, e)

    # ---- versions and push ----------------------------------------------------------------
    def worktree(self, version: str, commit: str) -> Path:
        """A clean checkout of `commit` for one released version. Blue and green run side by side."""
        dest = self.versions_dir / version
        if dest.exists():
            return dest
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "--detach", str(dest), commit)
        return dest

    def tag(self, version: str) -> None:
        self.git("tag", "-f", f"v{version}", check=False)

    def push(self) -> list[str]:
        """Push main and tags to every configured remote. Returns the remotes pushed to."""
        done = []
        for name, url, extra in self._remotes():
            r = subprocess.run(["git", *extra, "push", "-q", url, "HEAD:refs/heads/main",
                                "--tags"], cwd=self.path, capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                done.append(name)
            else:
                log.warning("push to %s failed: %s", name, r.stderr.strip()[:300])
        return done

    def _remotes(self) -> list[tuple[str, str, list[str]]]:
        out = []
        if self.gh and self.html_url:
            out.append(("github", f"{self.html_url}.git", self.gh.git_auth_args()))
        sim = os.environ.get("SIMHOURS_GIT_REMOTE")
        if sim:
            out.append(("simhours", sim.replace("{product_id}", self.product_id), []))
        tmpl = os.environ.get("PRODUCT_GIT_REMOTE")
        if tmpl:
            out.append(("product", tmpl.replace("{product_id}", self.product_id), []))
        return out

    def public_url(self) -> str | None:
        if self.html_url:
            return self.html_url
        sim = os.environ.get("SIMHOURS_GIT_REMOTE") or os.environ.get("PRODUCT_GIT_REMOTE")
        if sim:
            return re.sub(r"//[^/@]+@", "//", sim.replace("{product_id}", self.product_id))  # no credentials
        return None


class _GitHub:
    """Repos and issues on GitHub under the harness's token (a GitHub App installation token or a bot's)."""

    def __init__(self, token: str, owner: str, org: bool):
        self.token, self.owner, self.org = token, owner, org
        self.http = httpx.Client(base_url="https://api.github.com", timeout=30, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})

    def _req(self, method: str, url: str, **kw) -> httpx.Response:
        """One GitHub API call, retried on a dropped connection or a 5xx (seen from this network)."""
        import time
        for attempt in range(4):
            try:
                r = self.http.request(method, url, **kw)
                if r.status_code < 500:
                    return r
            except httpx.TransportError:
                if attempt == 3:
                    raise
            time.sleep(2 * (attempt + 1))
        return r

    @classmethod
    def from_env(cls) -> "_GitHub | None":
        token, owner = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_OWNER")
        if not (token and owner):
            return None
        return cls(token, owner, os.environ.get("GITHUB_OWNER_IS_ORG") == "1")

    def ensure_repo(self, name: str) -> str:
        r = self._req("GET", f"/repos/{self.owner}/{name}")
        if r.status_code == 404:
            url = f"/orgs/{self.owner}/repos" if self.org else "/user/repos"
            private = os.environ.get("HARNESS_GITHUB_PRIVATE") == "1"   # dry runs; real runs are public for grading
            r = self._req("POST", url, json={"name": name, "private": private, "has_issues": True,
                                          "description": "Built by the verified delivery harness"})
        r.raise_for_status()
        return r.json()["html_url"]

    def open_issue(self, repo: str, title: str, body: str) -> tuple[int, str]:
        r = self._req("POST", f"/repos/{self.owner}/{repo}/issues", json={"title": title, "body": body[:60000]})
        r.raise_for_status()
        j = r.json()
        return j["number"], j["html_url"]

    def close_issue(self, repo: str, number: int, comment: str) -> None:
        self._req("POST", f"/repos/{self.owner}/{repo}/issues/{number}/comments", json={"body": comment[:60000]})
        self._req("PATCH", f"/repos/{self.owner}/{repo}/issues/{number}", json={"state": "closed"})

    def git_auth_args(self) -> list[str]:
        basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        return ["-c", f"http.extraheader=Authorization: Basic {basic}"]


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")
