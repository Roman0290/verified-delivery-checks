"""Settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


@dataclass(frozen=True)
class Settings:
    # The registration secret Sim Hours shows once. Used for the Bearer check and the HMAC.
    secret: str = field(default_factory=lambda: os.environ.get("SIMHOURS_SECRET", ""))
    # Local development only: accept calls without Bearer/HMAC.
    allow_unsigned: bool = field(default_factory=lambda: os.environ.get("ALLOW_UNSIGNED") == "1")
    # A signature older or newer than this many seconds is refused (replay guard).
    signature_tolerance_s: int = field(default_factory=lambda: int(os.environ.get("SIGNATURE_TOLERANCE_S", "300")))

    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8000")))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_DATA_DIR", ROOT / "data")))
    deliveries_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_DELIVERIES_DIR", ROOT / "deliveries")))
    ledger_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_LEDGER_DIR", ROOT / "ledger")))
    conversations_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_CONVERSATIONS_DIR", ROOT / "conversations")))

    # How long deliver waits on the app before giving up on this attempt. Keep it under the
    # scenario deadline (60 s default, 120 s for Halden Trail) so we answer before Sim Hours retries.
    deliver_timeout_s: float = field(default_factory=lambda: float(os.environ.get("DELIVER_TIMEOUT_S", "50")))

    # What describe reports.
    name: str = field(default_factory=lambda: os.environ.get("HARNESS_NAME", "verified-delivery-harness"))
    version: str = field(default_factory=lambda: os.environ.get("HARNESS_VERSION", "0.1.0"))
    repo_url: str = field(default_factory=lambda: os.environ.get("HARNESS_REPO_URL", ""))
    harnesses: list[str] = field(default_factory=lambda: _list("HARNESS_CODING_HARNESSES", "none"))
    models: list[str] = field(default_factory=lambda: _list("HARNESS_MODELS", "none"))

    # Which app module a new product version runs (until the stage loop builds apps).
    # apps.refund_desk.app is the hand-written Halden Trail desk; apps.stub.app takes no action.
    default_app_module: str = field(default_factory=lambda: os.environ.get("HARNESS_APP_MODULE", "apps.refund_desk.app"))


settings = Settings()
