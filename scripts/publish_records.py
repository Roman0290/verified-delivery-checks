"""After a run is closed, copy its mold, policies and holdout checks into this repository, and scan every record.

While a product is being built its checks stay in data/holdout/ (git-ignored) and its mold in the product's own
repository. Once the run is over nothing can be tuned to them, so they are published for readers:
    molds/<product_id>/{mold.md,mold.json,policy/*.json}    checks/<product_id>/checks.json
Then every record folder is searched for the values in .env and for the world tokens in data/harness.db.

    .venv/bin/python scripts/publish_records.py [--scan-only]
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRODUCTS = ROOT.parent / f"{ROOT.name}-work" / "products"
FOLDERS = ("conversations", "deliveries", "gates", "ledger", "mutation", "transcripts", "molds", "checks")
PUBLIC = ("GITHUB_OWNER",)   # in .env, but not a secret


def publish() -> None:
    for src in sorted((ROOT / "data" / "holdout").glob("*/checks.json")):
        pid = src.parent.name
        (ROOT / "checks" / pid).mkdir(parents=True, exist_ok=True)
        shutil.copy(src, ROOT / "checks" / pid / "checks.json")
        repo = PRODUCTS / pid
        if (repo / "mold.json").exists():
            (ROOT / "molds" / pid / "policy").mkdir(parents=True, exist_ok=True)
            for f in ("mold.md", "mold.json"):
                shutil.copy(repo / f, ROOT / "molds" / pid / f)
            for f in (repo / "policy").glob("v*.json"):
                shutil.copy(f, ROOT / "molds" / pid / "policy" / f.name)
        print("published", pid)


def scan() -> int:
    secret = []
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.startswith(("#", *PUBLIC)):
            secret.append(line.split("=", 1)[1].strip().strip("'\""))
    with sqlite3.connect(f"file:{ROOT / 'data' / 'harness.db'}?mode=ro", uri=True) as db:
        for (w,) in db.execute("SELECT world_json FROM orders"):
            secret += [str(v) for k, v in json.loads(w or "{}").items() if "token" in k or "secret" in k]
    secret = [s for s in secret if len(s) > 15]
    bad = [f for d in FOLDERS for f in (ROOT / d).rglob("*") if f.is_file()
           and any(s in f.read_text(errors="ignore") for s in secret)]
    for f in bad:
        print("SECRET in", f.relative_to(ROOT))
    print(f"scanned for {len(secret)} secret values: {len(bad)} files hold one")
    return len(bad)


if __name__ == "__main__":
    if "--scan-only" not in sys.argv:
        publish()
    sys.exit(1 if scan() else 0)
