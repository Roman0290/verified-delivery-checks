"""Model calls, routed per stage, with a budget and a kill switch.

Every model call goes through the Claude Code CLI (`claude -p`), the one coding harness registered:
  - as a plain model (no tools) for questions, the mold and the examiner's checks;
  - as a coding agent (file tools only, inside one product repo) for the builder.

Routing: each stage has a model (ROUTES, overridable per stage with HARNESS_MODEL_<STAGE>). The
examiner runs on a different model from the builder, so its checks are a second opinion.

Where models come from:
  - In the Sim Hours sandbox: SIMHOURS_MODEL_ANTHROPIC_BASE_URL and SIMHOURS_MODEL_API_KEY are
    passed to the CLI as ANTHROPIC_BASE_URL / ANTHROPIC_API_KEY.
  - Locally: the CLI's own login.
Budget: SIMHOURS_BUDGET_USD (or HARNESS_BUDGET_USD) for the whole run. A call that would start past it
raises BudgetExceeded; each call is also capped with --max-budget-usd. `touch data/kill` stops new calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("harness.factory.models")

HARNESS = "claude-code"

# stage -> model alias. Builder and examiner differ on purpose.
ROUTES: dict[str, str] = {
    "questions": "sonnet",      # discovery questions: reading a brief, cheap enough
    "analyse": "sonnet",        # the mold
    "implement": "sonnet",      # the builder (coding agent)
    "repair": "sonnet",         # the builder again, on the gate's failure report
    "examine": "opus",          # the examiner: a different model from the builder
    "change": "sonnet",         # reading a change order into the mold
}


def route(stage: str) -> str:
    return os.environ.get(f"HARNESS_MODEL_{stage.upper()}", ROUTES.get(stage, "sonnet"))


class BudgetExceeded(RuntimeError):
    pass


class ModelError(RuntimeError):
    pass


@dataclass
class ModelResult:
    text: str
    model: str
    harness: str = HARNESS
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_s: float = 0.0
    raw: dict = field(default_factory=dict)
    stream_path: Path | None = None       # an agent's full tool transcript


class Budget:
    """Spend so far against the run's limit. One per harness process."""

    def __init__(self, limit_usd: float | None, kill_file: Path | None = None):
        self.limit_usd = limit_usd
        self.spent_usd = 0.0
        self.kill_file = kill_file

    def check(self, want_usd: float = 0.0) -> None:
        if self.kill_file and self.kill_file.exists():
            raise BudgetExceeded(f"kill switch {self.kill_file} is set")
        if self.limit_usd is not None and self.spent_usd + want_usd > self.limit_usd:
            raise BudgetExceeded(f"budget {self.limit_usd:.2f} USD: spent {self.spent_usd:.2f}")

    def per_call_cap(self, default: float) -> float:
        if self.limit_usd is None:
            return default
        return max(0.05, min(default, self.limit_usd - self.spent_usd))

    def add(self, usd: float) -> None:
        self.spent_usd += usd


def _limit_from_env() -> float | None:
    v = os.environ.get("SIMHOURS_BUDGET_USD") or os.environ.get("HARNESS_BUDGET_USD")
    try:
        return float(v) if v else None
    except ValueError:
        return None


_budget: Budget | None = None


def budget() -> Budget:
    global _budget
    if _budget is None:
        from ..config import settings
        _budget = Budget(_limit_from_env(), settings.data_dir / "kill")
    return _budget


def claude_bin() -> str | None:
    return os.environ.get("HARNESS_CLAUDE_BIN") or shutil.which("claude")


def available() -> bool:
    return claude_bin() is not None


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The CLI's environment: model service from Sim Hours when given; world tokens never."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SIMHOURS_RELAY", "SIMHOURS_SIGNING", "WORLD_", "GITHUB_TOKEN", "OPENROUTER_"))}
    base = os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL")
    key = os.environ.get("SIMHOURS_MODEL_API_KEY")
    if base and key:
        env["ANTHROPIC_BASE_URL"] = base
        env["ANTHROPIC_API_KEY"] = key
    env.setdefault("DISABLE_AUTOUPDATER", "1")
    env.setdefault("DISABLE_TELEMETRY", "1")
    env.update(extra or {})
    return env


# When the CLI's own login reaches its usage limit, calls go through OpenRouter instead, up to a small total:
# the products' readers spend from the same credit.
BACKUP_MODELS = {"sonnet": "anthropic/claude-sonnet-5.5", "opus": "anthropic/claude-opus-5.5"}
_login_limited_until = 0.0
_backup_spent_usd = 0.0


def _backup_env() -> dict[str, str] | None:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key or _backup_spent_usd >= float(os.environ.get("HARNESS_BACKUP_USD", "1.8")):
        return None
    return {"ANTHROPIC_BASE_URL": "https://openrouter.ai/api", "ANTHROPIC_AUTH_TOKEN": key, "ANTHROPIC_API_KEY": ""}


def _usage_limited(error: str) -> bool:
    return bool(re.search(r"(hit|reached) your .{0,30}limit|usage limit", error, re.I))


async def run(prompt: str, *, stage: str, env: dict[str, str] | None = None, **kw) -> ModelResult:
    """One model call, by the CLI's login; by the backup service while that login is at its usage limit."""
    global _login_limited_until, _backup_spent_usd
    if time.monotonic() >= _login_limited_until:
        try:
            return await _call(prompt, stage=stage, model=route(stage), env=env, **kw)
        except ModelError as e:
            if not _usage_limited(str(e)) or _backup_env() is None:
                raise
            log.warning("%s: %s; using the backup service for 10 minutes", stage, e)
            _login_limited_until = time.monotonic() + 600
    extra = _backup_env()
    if extra is None:
        raise ModelError(f"{stage}: the login is at its usage limit and the backup service's share is spent")
    model = route(stage)
    before = budget().spent_usd
    try:
        return await _call(prompt, stage=stage, model=BACKUP_MODELS.get(model, model), env={**(env or {}), **extra}, **kw)
    finally:
        _backup_spent_usd += budget().spent_usd - before


async def _call(prompt: str, *, stage: str, model: str, cwd: Path, system: str | None = None,
                agent: bool = False, allowed_tools: list[str] | None = None,
                denied_tools: list[str] | None = None, timeout_s: float = 600.0,
                max_usd: float = 2.0, transcript: Path | None = None,
                env: dict[str, str] | None = None) -> ModelResult:
    """One `claude -p` call. agent=False: no tools, a plain answer. agent=True: file tools in cwd."""
    exe = claude_bin()
    if not exe:
        raise ModelError("claude CLI not found (set HARNESS_CLAUDE_BIN)")
    b = budget()
    b.check()
    # An agent's every tool call is kept (stream-json) so the run can be audited afterwards.
    fmt = ["--output-format", "stream-json", "--verbose"] if agent else ["--output-format", "json"]
    cmd = [exe, "-p", "--model", model, *fmt, "--no-session-persistence",
           "--strict-mcp-config", "--setting-sources", "project",
           "--max-budget-usd", f"{b.per_call_cap(max_usd):.2f}"]
    if system:
        cmd += ["--system-prompt", system]
    if agent:
        cmd += ["--tools", "Read,Edit,Write,Glob,Grep,Bash", "--permission-mode", "acceptEdits"]
        if allowed_tools:
            cmd += ["--allowedTools", *allowed_tools]
        if denied_tools:
            cmd += ["--disallowedTools", *denied_tools]
    else:
        cmd += ["--tools", ""]
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), env=_cli_env(env), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout=timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ModelError(f"{stage}: model call timed out after {timeout_s:.0f}s") from None
    dt = time.monotonic() - t0
    stream_path = None
    try:
        if agent:
            lines = [ln for ln in out.decode().splitlines() if ln.strip()]
            if transcript is not None:
                stream_path = transcript.with_name(f"{transcript.stem}-{stage}-{int(time.time())}.stream.jsonl")
                stream_path.parent.mkdir(parents=True, exist_ok=True)
                stream_path.write_text("\n".join(lines) + "\n")
            data = next((json.loads(ln) for ln in reversed(lines) if '"type":"result"' in ln.replace(" ", "")), {})
        else:
            data = json.loads(out.decode() or "{}")
    except json.JSONDecodeError:
        raise ModelError(f"{stage}: unreadable CLI output: {out[:300]!r} {err[:300]!r}") from None
    usage = data.get("usage") or {}
    res = ModelResult(
        text=str(data.get("result") or ""), model=_model_name(data, model),
        tokens_in=int(usage.get("input_tokens", 0)) + int(usage.get("cache_creation_input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0)),
        tokens_out=int(usage.get("output_tokens", 0)),
        cost_usd=float(data.get("total_cost_usd") or 0.0), duration_s=round(dt, 3), raw=data,
        stream_path=stream_path)
    b.add(res.cost_usd)
    if transcript is not None:
        transcript.parent.mkdir(parents=True, exist_ok=True)
        with transcript.open("a") as f:
            f.write(json.dumps({"stage": stage, "model": res.model, "cmd": cmd[1:], "cost_usd": res.cost_usd,
                                "tokens_in": res.tokens_in, "tokens_out": res.tokens_out,
                                "duration_s": res.duration_s, "is_error": data.get("is_error"),
                                "result": res.text[:4000], "permission_denials": data.get("permission_denials")})
                    + "\n")
    if data.get("is_error") or proc.returncode not in (0, None):
        raise ModelError(f"{stage}: CLI error (rc {proc.returncode}): {res.text[:300] or err[:300]!r}")
    return res


def _model_name(data: dict, alias: str) -> str:
    mu = data.get("modelUsage") or {}
    return next(iter(mu), alias) if len(mu) == 1 else (",".join(mu) or alias)


def parse_json(text: str):
    """The first JSON value in a model's answer (a ```json fence or the bare text)."""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    body = m.group(1) if m else text
    body = body.strip()
    start = min([i for i in (body.find("{"), body.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise ModelError(f"no JSON in answer: {text[:200]!r}")
    dec = json.JSONDecoder()
    value, _ = dec.raw_decode(body[start:])
    return value
