"""The `Provider` protocol and what every CLI driver shares (SP3 spec §8.1)."""

import json
import os
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from kengash_ai.adapters import stream
from kengash_ai.adapters.env import worker_env
from kengash_ai.adapters.process import ProcessResult, run_process
from kengash_ai.adapters.watchdog import Signal, Watchdog
from kengash_ai.model import (
    OUTPUT_SCHEMAS,
    ErrorKind,
    OutputKind,
    ProviderStatus,
    StepOutput,
    StepRequest,
    StepResult,
    Usage,
    parse_output,
)

MAX_PROMPT_BYTES = 120 * 1024
DETECT_TIMEOUT_S = 20
_AUTH = re.compile(
    r"(?i)not logged in|/login\b|invalid api key|unauthori[sz]ed|authenticat|sign in|\b40[13]\b"
)
_RATE = re.compile(
    r"(?i)usage limit|rate limit|limit reached|too many requests|quota|resource_exhausted|\b429\b"
)
# a model the CLI does not know (SP22 spec §3.2): the fallback chain moves past it
MODEL_ERROR = re.compile(
    r"(?i)not recognized as a known model|issue with the selected model|unknown model"
    r"|invalid model|model\b.{0,40}\b(not found|does not exist)"
)
# transient transport failures (SP12 spec §3.3): resumed once, then the fallback
_NETWORK = re.compile(
    r"(?i)connection reset|connection refused|broken pipe|econnreset|\bEOF\b|tls handshake"
    r"|no such host|temporary failure in name resolution|network is unreachable|stream error"
    r"|\b50[0234]\b|unavailable|\binternal\b|overloaded"
    # claude (Node): its API client's and the runtime's wording
    r"|connection error|request timed out|econnrefused|enotfound|etimedout|eai_again"
    r"|fetch failed|socket hang up"
    # agy (Go net/http): a stream cut mid-request (2026-11-08)
    r"|connection loss|connection lost|connection timed out"
    r"|stream idle timeout|context deadline exceeded"
)
_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?")


class Provider(Protocol):
    name: str

    def detect(self) -> ProviderStatus: ...
    def run(self, req: StepRequest) -> StepResult: ...
    def attach_command(self, session_id: str) -> list[str]: ...
    def recover_session(self, log: Path) -> str | None: ...


def positional(text: str) -> str:
    """`text` as an argv value that no CLI reads as a flag."""
    return "\n" + text if text.startswith("-") else text


def classify(text: str) -> ErrorKind:
    """An error message's kind: `model`, `auth`, `rate_limit`, `network`, else `crash`."""
    if MODEL_ERROR.search(text):
        return "model"
    if _AUTH.search(text):
        return "auth"
    if _RATE.search(text):
        return "rate_limit"
    if _NETWORK.search(text):
        return "network"
    return "crash"


def tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.rstrip("\n").splitlines()[-lines:])


def unfinished(proc: ProcessResult) -> str:
    """Why a stream ended without a result: stderr, else what the CLI said on stdout."""
    said = proc.stderr.strip() or stream.said(proc.stdout)
    return tail(said) or f"stream ended without a result (exit {proc.exit_code})"


def schema_json(kind: OutputKind) -> str:
    return json.dumps(OUTPUT_SCHEMAS[kind], separators=(",", ":"))


def checked(kind: OutputKind, data: object) -> tuple[StepOutput | None, str]:
    """The parsed output, or None and the `schema` error's detail."""
    try:
        return parse_output(kind, data), ""
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        reason = f"{where}: {first['msg']}" if where else first["msg"]
        return None, f"output does not match the {kind} schema: {reason}"


def timed_out(req: StepRequest, proc: ProcessResult) -> StepResult:
    return StepResult(
        session_id=req.session_id,
        error="timeout",
        detail=f"killed after {req.timeout_s} s",
        duration_s=proc.duration_s,
    )


def probe(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a status command; None when it cannot start or hangs."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=DETECT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


class CliProvider(ABC):
    """A provider CLI: subclasses build argv, parse output and check the sign-in."""

    name: str
    binary: str
    install_hint: str
    signin_hint: str
    MODELS: tuple[str, ...] = ()  # the model names the CLI takes, when they are fixed

    @abstractmethod
    def command(self, req: StepRequest) -> list[str]: ...

    @abstractmethod
    def parse(self, req: StepRequest, proc: ProcessResult) -> StepResult: ...

    @abstractmethod
    def signed_in(self) -> tuple[bool, str | None]:
        """(signed in, auth method when the CLI reports one)."""

    @abstractmethod
    def attach_command(self, session_id: str) -> list[str]: ...

    def recover_session(self, log: Path) -> str | None:
        return None

    def models(self) -> list[str]:
        """Model names for `--model`, offered in the UI's pickers; read after `signed_in`."""
        return list(self.MODELS)

    def run(self, req: StepRequest) -> StepResult:
        size = len(req.prompt.encode()) + len((req.skill or "").encode())
        if size > MAX_PROMPT_BYTES:
            detail = f"prompt is {size // 1024} KiB; the limit is {MAX_PROMPT_BYTES // 1024} KiB"
            return StepResult(session_id=req.session_id, error="crash", detail=detail)
        if shutil.which(self.binary) is None:
            detail = f"{self.binary} not found on PATH"
            return StepResult(session_id=req.session_id, error="crash", detail=detail)
        env = worker_env(os.environ, self.name, req.role, allow_api_key=req.allow_api_key)
        try:
            proc = run_process(
                self.command(req),
                cwd=req.cwd,
                env=env,
                timeout_s=req.timeout_s,
                log=req.log,
                observe=self._watchdog(req),
            )
        except OSError as exc:
            return StepResult(session_id=req.session_id, error="crash", detail=str(exc))
        if proc.timed_out or proc.stopped:
            return self._interrupted(req, proc)
        return self.parse(req, proc).model_copy(update={"duration_s": proc.duration_s})

    LIVE_MODELS = False  # `models()` is the CLI's own list, not a set of aliases (SP17)

    def signal(self, event: dict[str, Any]) -> Signal | None:
        """What this stream event says the agent did, for the watchdog (SP17 spec §3.1)."""
        return None

    def usage_so_far(self, stdout: str) -> Usage:
        """Tokens a call that never finished has used, from its stream events."""
        return Usage()

    def _watchdog(self, req: StepRequest) -> Watchdog | None:
        if req.soft_s is None:
            return None
        return Watchdog(
            self.signal,
            soft_s=req.soft_s,
            poll_max=req.poll_max,
            full_runs_max=req.full_runs_max,
            test_cmd=req.test_cmd,
        )

    def _interrupted(self, req: StepRequest, proc: ProcessResult) -> StepResult:
        """A call ended by the timeout or the watchdog: a valid output still wins, and it
        reports the session and tokens the stream shows, so a resume and the token cap work
        (SP17 spec §3.3)."""
        parsed = self.parse(req, proc)
        if parsed.error is None and parsed.output is not None:
            return parsed.model_copy(update={"duration_s": proc.duration_s})
        interrupted = timed_out(req, proc)
        if proc.stopped:
            interrupted = interrupted.model_copy(update={"error": "stuck", "detail": proc.stopped})
        usage = parsed.usage if parsed.usage.tokens else self.usage_so_far(proc.stdout)
        return interrupted.model_copy(
            update={
                "session_id": parsed.session_id or req.session_id,
                "usage": usage,
                "total_usage": parsed.total_usage or (req.prior_usage or Usage()).plus(usage),
            }
        )

    def detect(self) -> ProviderStatus:
        if shutil.which(self.binary) is None:
            return ProviderStatus(name=self.name, installed=False, hint=self.install_hint)
        result = probe([self.binary, "--version"])
        found = _VERSION.search(result.stdout) if result else None
        signed_in, method = self.signed_in()
        return ProviderStatus(
            name=self.name,
            installed=True,
            version=found.group(0) if found else None,
            signed_in=signed_in,
            auth_method=method,
            hint="" if signed_in else self.signin_hint,
            models=self.models() if signed_in else [],
            live_models=self.LIVE_MODELS,
        )
