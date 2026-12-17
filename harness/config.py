"""Settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Read KEY=VALUE lines from .env into the environment. Real environment variables win."""
    if os.environ.get("HARNESS_NO_DOTENV") == "1" or not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


load_dotenv()


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


@dataclass(frozen=True)
class Settings:
    # HTTPS transport: the whsec_... secret Sim Hours shows once at registration (Standard Webhooks).
    secret: str = field(default_factory=lambda: os.environ.get("SIMHOURS_SIGNING_SECRET")
                        or os.environ.get("SIMHOURS_SECRET", ""))
    # Relay transport: the swrelay.v1... key shown once at registration, and the relay address.
    relay_key: str = field(default_factory=lambda: os.environ.get("SIMHOURS_RELAY_KEY", ""))
    relay_url: str = field(default_factory=lambda: os.environ.get(
        "SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay"))
    # Local development only: accept HTTPS calls without a signature.
    allow_unsigned: bool = field(default_factory=lambda: os.environ.get("ALLOW_UNSIGNED") == "1")
    # A webhook-timestamp further than this many seconds from now is refused (contract: 5 minutes).
    signature_tolerance_s: int = field(default_factory=lambda: int(os.environ.get("SIGNATURE_TOLERANCE_S", "300")))

    # HTTPS transport: the public https base address of this harness, for the release's webhook_url
    # (world webhooks to /webhooks/<run_id>). Over the relay webhooks arrive as relay items instead.
    public_url: str = field(default_factory=lambda: os.environ.get("HARNESS_PUBLIC_URL", "").rstrip("/"))

    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8000")))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_DATA_DIR", ROOT / "data")))
    deliveries_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_DELIVERIES_DIR", ROOT / "deliveries")))
    ledger_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_LEDGER_DIR", ROOT / "ledger")))
    conversations_dir: Path = field(default_factory=lambda: Path(os.environ.get("HARNESS_CONVERSATIONS_DIR", ROOT / "conversations")))

    # How long deliver waits on the app before giving up on this attempt. Keep it under the
    # scenario deadline (60 s default; scenarios may set up to 300 s) so we answer before Sim Hours retries.
    deliver_timeout_s: float = field(default_factory=lambda: float(os.environ.get("DELIVER_TIMEOUT_S", "50")))

    # What describe reports.
    name: str = field(default_factory=lambda: os.environ.get("HARNESS_NAME", "verified-delivery-harness"))
    version: str = field(default_factory=lambda: os.environ.get("HARNESS_VERSION", "0.1.0"))
    repo_url: str = field(default_factory=lambda: os.environ.get("HARNESS_REPO_URL", ""))
    harnesses: list[str] = field(default_factory=lambda: _list("HARNESS_CODING_HARNESSES", "claude-code"))
    models: list[str] = field(default_factory=lambda: _list("HARNESS_MODELS", "claude-sonnet (questions, mold, builder),claude-opus (examiner)"))

    # World calls are made only to https:// world addresses: during Check contract the mcp_url
    # is synthetic. Tests point at a local http:// fake world and set this to 1.
    allow_http_world: bool = field(default_factory=lambda: os.environ.get("HARNESS_ALLOW_HTTP_WORLD") == "1")
    # App used when the world is synthetic (no live services to act on): answers without acting.
    stub_app_module: str = field(default_factory=lambda: os.environ.get("HARNESS_STUB_APP_MODULE", "apps.stub.app"))

    # Which app module a new product version runs (until the stage loop builds apps).
    # apps.refund_desk.app is the hand-written Halden Trail desk; apps.stub.app takes no action.
    default_app_module: str = field(default_factory=lambda: os.environ.get("HARNESS_APP_MODULE", "apps.refund_desk.app"))

    # Optional pause between discovery and deploy of a new product (harness/hold.py): a person
    # applies the answers, commits, then creates the go file. Off unless HOLD_BEFORE_DEPLOY=1.
    hold_before_deploy: bool = field(default_factory=lambda: os.environ.get("HOLD_BEFORE_DEPLOY") == "1")
    hold_max_s: float = field(default_factory=lambda: float(os.environ.get("HOLD_MAX_S", "14400")))  # 4 h of 6
    hold_poll_s: float = field(default_factory=lambda: float(os.environ.get("HOLD_POLL_S", "2")))


settings = Settings()
