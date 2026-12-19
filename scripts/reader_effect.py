"""What the model reader adds: products built in rehearsals, run on their own holdout checks with and without it.

    .venv/bin/python scripts/reader_effect.py REHEARSAL_DIR [REHEARSAL_DIR ...]     # needs OPENROUTER_API_KEY

With it, a product gets today's appkit/reader.py. Without it, the key is taken away and the product's own keyword
readers do the work. Only checks of policy version 1 are run.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import harness.config  # noqa: E402,F401 - reads .env
from harness.factory import examiner  # noqa: E402


async def one(reh: Path, with_reader: bool, key: str) -> None:
    built = next(reh.glob("work/products/*-v/1.0.0"))
    with tempfile.TemporaryDirectory() as tmp:
        app = Path(tmp) / "p"
        shutil.copytree(built, app, ignore=shutil.ignore_patterns(".git"))
        os.environ.pop("OPENROUTER_API_KEY", None)
        if with_reader:
            os.environ["OPENROUTER_API_KEY"] = key
            shutil.copy(ROOT / "harness/factory/template/appkit/reader.py", app / "appkit/reader.py")
        suite = json.loads(next(reh.glob("data/holdout/*/checks.json")).read_text())
        suite["checks"] = [c for c in suite["checks"] if (c.get("policy_version") or 1) == 1]
        found = json.loads(next(reh.glob("data/factory/*/found.json")).read_text())
        r = await examiner.Runner(found, f"reader-{Path(tmp).name}").run(app, suite)
        print(f"{reh.name} ({built.parent.name.removesuffix('-v')}): {'with the reader' if with_reader else 'keywords only'}: "
              f"{r['total'] - len(r['failed'])} of {r['total']}; failed: {', '.join(x['id'] for x in r['failed']) or 'none'}", flush=True)


async def main() -> None:
    key = os.environ["OPENROUTER_API_KEY"]
    for d in sys.argv[1:]:
        for with_reader in (True, False):
            await one(Path(d), with_reader, key)


if __name__ == "__main__":
    asyncio.run(main())
