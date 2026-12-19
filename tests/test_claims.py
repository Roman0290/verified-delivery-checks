"""Every file CLAIMS.md and the two trace documents name must be in this repository."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDERS = ("conversations", "deliveries", "ledger", "gates", "mutation", "molds", "checks", "evidence", "transcripts", "docs",
           "harness", "scripts", "tests", "apps")


def test_every_cited_file_is_in_git():
    tracked = set(subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines())
    for doc in ("CLAIMS.md", "docs/trace.md", "docs/discovery.md"):
        cited = [c for c in re.findall(r"`([^`\s]+)`", (ROOT / doc).read_text(encoding="utf-8")) if c.split("/")[0] in FOLDERS]
        assert cited
        missing = [c for c in cited if not (c in tracked or any(t.startswith(c.rstrip("/") + "/") for t in tracked))]
        assert not missing, f"{doc} names files that are not here: {missing}"
