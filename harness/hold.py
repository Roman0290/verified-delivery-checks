"""An optional pause between discovery and deploy, for a person to apply what discovery found.

Off unless HOLD_BEFORE_DEPLOY=1. Phase 1's clock is frozen, so the pause costs no virtual time:
  1. discovery's answers are written to data/discovery/<order_id>.md, grouped by person;
  2. the operator edits the app (docs/discovery-cheatsheet.md says where), runs the tests, commits;
  3. `touch data/release-go` lets deploy go on.
Deploy waits while apps/ or harness/ has uncommitted changes, so the release record names the code
that runs. After HOLD_MAX_S it goes on anyway: a forgotten pause must not lose the run.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .config import ROOT

log = logging.getLogger("harness.hold")

CODE_PATHS = ("apps", "harness")   # what a release runs; records the harness writes live elsewhere


def code_is_committed(root: Path = ROOT) -> bool:
    """True when apps/ and harness/ have no uncommitted or untracked changes."""
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--", *CODE_PATHS], cwd=root,
                             capture_output=True, text=True, timeout=10, check=True).stdout
    except Exception as e:  # noqa: BLE001 - no git: cannot tell, do not block the run on it
        log.warning("git status failed, not checking for uncommitted code: %s", e)
        return True
    return not out.strip()


def clear_go(go_file: Path) -> None:
    """Remove a go file left from an earlier run, so it cannot skip this run's pause."""
    go_file.unlink(missing_ok=True)


async def wait_for_go(go_file: Path, *, max_s: float, poll_s: float = 2.0,
                      is_committed: Callable[[], bool] = code_is_committed) -> dict:
    """Wait until go_file exists and the code is committed, or max_s passes.
    Returns {"outcome": "go" | "timeout", "waited_s", "committed"}."""
    t0 = time.monotonic()
    log.warning("HOLD: read the discovery answers, update the app, run the tests, commit, then: touch %s",
                go_file)
    told_dirty = False
    while True:
        waited = time.monotonic() - t0
        if go_file.exists():
            if is_committed():
                go_file.unlink(missing_ok=True)
                return {"outcome": "go", "waited_s": round(waited, 1), "committed": True}
            if not told_dirty:
                log.warning("HOLD: go received, but apps/ or harness/ has uncommitted changes: commit first")
                told_dirty = True
        else:
            told_dirty = False
        if waited >= max_s:
            go_file.unlink(missing_ok=True)
            committed = is_committed()
            log.warning("HOLD: no go after %.0f s, deploying anyway (code committed: %s)", waited, committed)
            return {"outcome": "timeout", "waited_s": round(waited, 1), "committed": committed}
        await asyncio.sleep(poll_s)


def answers_markdown(found: dict, order: dict, *, go_file: Path) -> str:
    """Discovery's answers, by person, as a page to read during the pause."""
    lines = [f"# Discovery answers: order {order.get('order_id')}", "",
             f"Asked {found.get('asked', 0)}, answered {found.get('answered', 0)}, "
             f"no person for {found.get('skipped', 0)}.", "",
             "Next: compare each answer with docs/discovery-cheatsheet.md, change the app, then",
             "", "```", ".venv/bin/python -m pytest -q", "git commit -am \"Apply discovery: ...\"",
             f"touch {go_file}", "```", ""]
    by_person: dict[str, list[dict]] = {}
    for a in found.get("answers", []):
        by_person.setdefault(str(a.get("persona_id")), []).append(a)
    for pid, items in by_person.items():
        lines += [f"## {pid}", ""]
        for a in items:
            lines.append(f"**[{a.get('purpose', '')}]** {a.get('question', '')}")
            lines.append("")
            if "answer" in a:
                lines.append("> " + str(a["answer"]).replace("\n", "\n> "))
            else:
                lines.append(f"> (no answer: {a.get('error', 'error')})")
            lines.append("")
    return "\n".join(lines)
