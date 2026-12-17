"""The builder: a coding agent (Claude Code) that works one issue inside one product repository.

What it can do: read and write files in the product repository, and run `python -m pytest` there.
What it cannot do: read, search or edit anything in the harness repository (where the holdout checks, gate
records and world tokens are), use the web, or run any other command. Its full tool transcript is kept and
searched for the holdout path afterwards (audit_transcript), and the result goes in the gate record.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ..config import ROOT
from . import models
from .repo import Issue, ProductRepo

BUILDER_SYSTEM = ("You are the builder in a software delivery harness. You implement one issue in this repository, "
                  "following CONTRACT.md and the mold exactly. You do not edit server.py or appkit/. You keep every "
                  "number in policy/*.json. You write focused tests and run them. When done, reply with a short summary "
                  "of what you changed and which rules it covers.")


def _deny(paths: list[Path]) -> list[str]:
    rules = []
    for p in paths:
        ap = str(p.resolve())
        for tool in ("Read", "Edit", "Write", "Glob", "Grep"):
            rules.append(f"{tool}(/{ap}/**)")   # "//abs/path" is an absolute path in Claude Code rules
    return rules


def denied_paths(holdout: Path) -> list[Path]:
    return [ROOT, holdout.parent]


async def build(repo: ProductRepo, issue: Issue, task: str, *, stage: str, holdout: Path, transcript: Path,
                timeout_s: float = 1500, max_usd: float = 6.0) -> models.ModelResult:
    prompt = f"""Issue #{issue.number}: {issue.title}

{task}

Start by reading CONTRACT.md, mold.md and the files in context/ (tool schemas, real sample answers).
Then write logic.py (and policy/ and tests/ as needed). Run `python -m pytest -q` until it passes.
Work only inside this repository."""
    venv_bin = str(Path(sys.executable).parent)
    env = {"PATH": venv_bin + os.pathsep + os.environ.get("PATH", ""), "PYTHONPATH": str(repo.path)}
    return await models.run(
        prompt, stage=stage, cwd=repo.path, system=BUILDER_SYSTEM, agent=True,
        allowed_tools=["Read", "Edit", "Write", "Glob", "Grep", "Bash(python -m pytest:*)",
                       "Bash(python -m py_compile:*)", "Bash(ls:*)"],
        denied_tools=_deny(denied_paths(holdout)) + ["WebFetch", "WebSearch"],
        timeout_s=timeout_s, max_usd=max_usd, transcript=transcript, env=env)


def audit_transcript(res: models.ModelResult, holdout: Path) -> dict:
    """Did the builder's run touch the holdout folder or the harness repo? Searched in its full transcript."""
    if res.stream_path is None or not res.stream_path.exists():
        return {"audited": False, "note": "no transcript"}
    text = res.stream_path.read_text(errors="replace")
    # The work folder sits beside the harness repo and shares its name as a prefix, so search for paths
    # with their trailing slash: the holdout folder, the gate records, the harness's data.
    watched = {holdout.parent.resolve(), ROOT / "gates", ROOT / "data", ROOT / "harness"}
    hits = [str(p) for p in watched if f"{p}/" in text or f'{p}"' in text]
    denials = res.raw.get("permission_denials") or []
    return {"audited": True, "transcript": str(res.stream_path.name), "mentions": hits,
            "permission_denials": len(denials)}
