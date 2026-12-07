"""Noninteractive authentication checks and credential-free expiry diagnostics."""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Iterable
from urllib.parse import urlsplit


@dataclass(frozen=True)
class AuthenticationSettings:
    check_interval_seconds: int = 300
    check_timeout_seconds: int = 20
    check_before_each_step: bool = True

    def __post_init__(self) -> None:
        for name, limit in (("check_interval_seconds", 86400), ("check_timeout_seconds", 120)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError(f"authentication.{name} must be an integer from 1 through {limit}")
        if type(self.check_before_each_step) is not bool:
            raise ValueError("authentication.check_before_each_step must be boolean")


@dataclass(frozen=True)
class AuthTarget:
    cli: str
    provider: str = ""
    model: str = ""

    @property
    def key(self) -> str:
        return f"pi:{self.provider}:{self.model}" if self.cli == "pi" else self.cli


GITHUB = AuthTarget("gh")


def target_for(identity: dict[str, str] | None) -> AuthTarget | None:
    if not identity:
        return None
    if identity.get("adapter") == "codex":
        return AuthTarget("codex")
    if identity.get("adapter") == "pi":
        return AuthTarget("pi", identity["provider"], identity["model"])
    return None


def targets_for(identities: Iterable[dict[str, str] | None]) -> tuple[AuthTarget, ...]:
    targets = [GITHUB]
    for identity in identities:
        target = target_for(identity)
        if target is not None and target not in targets:
            targets.append(target)
    return tuple(targets)


READY_CODES = frozenset({"READY", "AUTHENTICATION_REFRESH_REQUIRED", "AUTHENTICATION_PROBE_DEFERRED"})
ERROR_CODES = frozenset({
    "AUTHENTICATION_EXPIRED", "AUTHENTICATION_MISSING", "AUTHENTICATION_REJECTED",
    "AUTHENTICATION_INVALID", "AUTHENTICATION_NOT_READY", "AUTHENTICATION_CHECK_TIMEOUT",
    "AUTHENTICATION_CHECK_FAILED", "AUTHENTICATION_CHECK_UNSUPPORTED", "AUTHORIZATION_DENIED",
})


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def remaining_seconds(value: str | None) -> int | None:
    normalized = timestamp(value)
    return max(0, int((datetime.fromisoformat(normalized) - utc_now()).total_seconds())) if normalized else None


@dataclass(frozen=True)
class AuthReport:
    target: str
    code: str
    checked_at: str
    verification: str
    access_expires_at: str | None = None
    refresh_expires_at: str | None = None
    refreshable: bool | None = None

    def __post_init__(self) -> None:
        if (not isinstance(self.target, str) or not re.fullmatch(r"[A-Za-z0-9._/:-]+", self.target)
                or self.code not in READY_CODES | ERROR_CODES
                or self.verification not in {"LOCAL", "REMOTE", "RUNTIME", "PREFLIGHT", "DEFERRED"}
                or timestamp(self.checked_at) is None
                or (self.refreshable is not None and type(self.refreshable) is not bool)):
            raise ValueError("AUTHENTICATION_REPORT_INVALID")
        for value in (self.access_expires_at, self.refresh_expires_at):
            if value is not None and timestamp(value) is None:
                raise ValueError("AUTHENTICATION_REPORT_INVALID")

    @property
    def may_continue(self) -> bool:
        # Deferred evidence is only accepted for a non-refreshing observation;
        # it never satisfies a refreshing boundary probe.
        return self.code in READY_CODES


def report_for(target: AuthTarget, code: str, verification: str = "LOCAL",
               *, access_expires_at: str | None = None, refresh_expires_at: str | None = None,
               refreshable: bool | None = None) -> AuthReport:
    return AuthReport(target.key, code, utc_now().isoformat(), verification,
                      access_expires_at, refresh_expires_at, refreshable)


def format_report(report: AuthReport) -> str:
    def expiry(value: str | None) -> str:
        left = remaining_seconds(value)
        return f"{value} ({left}s remaining)" if left is not None else "UNKNOWN"

    return (f"{report.target}: {report.code} ({report.verification}); checked={report.checked_at}; "
            f"access-token expiry={expiry(report.access_expires_at)}; "
            f"refresh-token expiry={expiry(report.refresh_expires_at)}; "
            f"refreshable={report.refreshable if report.refreshable is not None else 'UNKNOWN'}")


class AuthenticationFailure(RuntimeError):
    """Recoverable operational suspension, not a source-quality verdict."""

    def __init__(self, report: AuthReport):
        self.report = report
        cli = report.target.split(":", 1)[0]
        detail = {
            "AUTHENTICATION_EXPIRED": "authentication expired",
            "AUTHENTICATION_MISSING": "authentication missing",
            "AUTHENTICATION_REJECTED": "credentials rejected by remote service",
            "AUTHENTICATION_INVALID": "authentication invalid",
            "AUTHORIZATION_DENIED": "authorization denied",
            "AUTHENTICATION_CHECK_UNSUPPORTED": "authentication check unsupported by installed CLI",
            "AUTHENTICATION_CHECK_TIMEOUT": "authentication check timed out",
            "AUTHENTICATION_NOT_READY": "authentication not ready",
        }.get(report.code, "could not verify authentication")
        remedy = {"gh": "gh auth login", "codex": "codex login",
                  "pi": "Pi /login or the selected provider's API-key configuration"}.get(cli, "credentials")
        super().__init__(f"{report.code}: {report.target} {detail}. "
                         f"Check {remedy}; resume with grind run after resolving the issue.")


def auth_code(text: object) -> str | None:
    """Recognize explicit CLI/provider diagnostics, never raw model answers."""
    if not isinstance(text, str):
        return None
    message = text.lower()
    if ("authentication token has expired" in message or "refresh token has expired" in message
            or "refresh_token_expired" in message or "token_expired" in message
            or "refresh token was revoked" in message):
        return "AUTHENTICATION_EXPIRED"
    if ("not logged in" in message or "not authenticated" in message
            or "no api key configured" in message or "no credentials found" in message):
        return "AUTHENTICATION_MISSING"
    if ("invalid_grant" in message or "refresh token has already been used" in message
            or "refresh token is invalid" in message):
        return "AUTHENTICATION_INVALID"
    if ("invalid_api_key" in message or "bad credentials" in message
            or re.search(r"\b(?:http(?: status)?|status(?: code)?)\s*[:=]?\s*401\b|\b401\s+unauthorized\b", message)):
        return "AUTHENTICATION_REJECTED"
    if "insufficient_scope" in message or "insufficient permissions" in message:
        return "AUTHORIZATION_DENIED"
    return None


def runtime_failure(target: AuthTarget, message: object) -> AuthenticationFailure | None:
    code = auth_code(message)
    return AuthenticationFailure(report_for(target, code, "RUNTIME")) if code else None


def pi_event_auth_code(text: str) -> str | None:
    """Classify only the last root assistant outcome, not earlier retries."""
    assistant = None
    for line in text.split("\n"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("parentToolCallId") is not None:
            continue
        if event.get("type") == "agent_start":
            assistant = None
        elif event.get("type") == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                assistant = msg
    if assistant is not None and assistant.get("stopReason") == "error":
        return auth_code(assistant.get("errorMessage"))
    return None


def _unsupported(text: str) -> bool:
    text = text.lower()
    return any(marker in text for marker in ("unknown flag", "unknown option", "unknown command", "unrecognized option"))


def _origin_host(repo: Path, timeout: int) -> str:
    result = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo,
                            capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise ValueError("AUTHENTICATION_ORIGIN_UNKNOWN")
    url = result.stdout.strip()
    if "://" in url:
        host = urlsplit(url).hostname
    else:
        match = re.fullmatch(r"(?:[^@/\s]+@)?([A-Za-z0-9.-]+):.+", url)
        host = match.group(1) if match else None
    if not host or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("AUTHENTICATION_ORIGIN_UNKNOWN")
    return host.lower()


class AuthenticationMonitor:
    """Owner-thread scheduling; no concurrent refresh against agent credentials."""

    def __init__(self, repo: Path, settings: AuthenticationSettings):
        self.repo = repo
        self.settings = settings
        self._host: str | None = None
        self._last: dict[tuple[AuthTarget, bool], float] = {}

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, cwd=self.repo, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=self.settings.check_timeout_seconds,
                              check=False, env={**os.environ, "GH_PROMPT_DISABLED": "1"})

    def check(self, targets: Iterable[AuthTarget], *, refresh: bool, force: bool = False) -> list[AuthReport]:
        results = []
        for target in dict.fromkeys(targets):
            key = (target, refresh)
            last = self._last.get(key)
            if not force and last is not None and time.monotonic() - last < self.settings.check_interval_seconds:
                continue
            result = self.probe(target, refresh=refresh)
            results.append(result)
            if result.may_continue:
                self._last[key] = time.monotonic()
            if result.code != "READY":
                self._last.pop((target, True), None)
        return results

    def probe(self, target: AuthTarget, *, refresh: bool) -> AuthReport:
        try:
            if target.cli == "gh":
                return self._github(target, refresh)
            if target.cli == "codex":
                result = self._run(["codex", "login", "status"])
                if result.returncode == 0:
                    return report_for(target, "READY")
                code = auth_code(result.stdout + "\n" + result.stderr)
                return report_for(target, code or "AUTHENTICATION_CHECK_FAILED")
            if target.cli == "pi":
                return self._pi(target, refresh)
            return report_for(target, "AUTHENTICATION_CHECK_UNSUPPORTED")
        except subprocess.TimeoutExpired:
            return report_for(target, "AUTHENTICATION_CHECK_TIMEOUT")
        except FileNotFoundError:
            return report_for(target, "AUTHENTICATION_CHECK_UNSUPPORTED")
        except (OSError, ValueError, TypeError):
            return report_for(target, "AUTHENTICATION_CHECK_FAILED")

    def _github(self, target: AuthTarget, refresh: bool) -> AuthReport:
        if self._host is None:
            self._host = _origin_host(self.repo, self.settings.check_timeout_seconds)
        args = ["gh", "auth", "status", "--active", "--hostname", self._host]
        result = self._run(args + ["--json", "hosts"] + ([] if refresh else ["--no-refresh"]))
        if result.returncode:
            if _unsupported(result.stderr):
                if not refresh:
                    return report_for(target, "AUTHENTICATION_PROBE_DEFERRED", "DEFERRED")
                # Older gh builds have text status but no JSON/expiry metadata.
                fallback = self._run(args)
                if fallback.returncode == 0:
                    return report_for(target, "READY", "REMOTE")
                code = auth_code(fallback.stderr)
                return report_for(target, code or ("AUTHENTICATION_CHECK_UNSUPPORTED"
                                  if _unsupported(fallback.stderr) else "AUTHENTICATION_CHECK_FAILED"))
            return report_for(target, auth_code(result.stderr) or "AUTHENTICATION_CHECK_FAILED")
        data = json.loads(result.stdout)
        hosts = data.get("hosts") if isinstance(data, dict) else None
        if not isinstance(hosts, dict):
            return report_for(target, "AUTHENTICATION_CHECK_FAILED")
        entries = hosts.get(self._host, [])
        if not isinstance(entries, list):
            return report_for(target, "AUTHENTICATION_CHECK_FAILED")
        active = [entry for entry in entries if isinstance(entry, dict) and entry.get("active") is True]
        if not entries:
            return report_for(target, "AUTHENTICATION_MISSING")
        if len(active) != 1:
            return report_for(target, "AUTHENTICATION_CHECK_FAILED")
        entry = active[0]
        access = timestamp(entry.get("tokenExpiresAt"))
        renewal = timestamp(entry.get("refreshTokenExpiresAt"))
        refreshable = entry.get("refreshable")
        if type(refreshable) is not bool:
            refreshable = None
        state = entry.get("state")
        code = {
            "success": "READY", "refresh_expired": "AUTHENTICATION_EXPIRED",
            "timeout": "AUTHENTICATION_CHECK_TIMEOUT",
        }.get(state, "AUTHENTICATION_CHECK_FAILED") if isinstance(state, str) else "AUTHENTICATION_CHECK_FAILED"
        if state == "error":
            code = auth_code(entry.get("error")) or code
            if (not refresh and refreshable is True and remaining_seconds(access) == 0
                    and code in {"AUTHENTICATION_EXPIRED", "AUTHENTICATION_REJECTED"}
                    and (renewal is None or remaining_seconds(renewal) != 0)):
                code = "AUTHENTICATION_REFRESH_REQUIRED"
            elif (refreshable is True and remaining_seconds(access) == 0
                  and remaining_seconds(renewal) == 0):
                code = "AUTHENTICATION_EXPIRED"
        return report_for(target, code, "REMOTE" if code != "AUTHENTICATION_REFRESH_REQUIRED" else "DEFERRED",
                          access_expires_at=access, refresh_expires_at=renewal, refreshable=refreshable)

    def _pi(self, target: AuthTarget, refresh: bool) -> AuthReport:
        args = ["pi", "auth", "check", "--provider", target.provider, "--model", target.model, "--json"]
        result = self._run(args + ([] if refresh else ["--no-refresh"]))
        if result.returncode and _unsupported(result.stderr):
            return report_for(target, "AUTHENTICATION_CHECK_UNSUPPORTED" if refresh
                              else "AUTHENTICATION_PROBE_DEFERRED", "LOCAL" if refresh else "DEFERRED")
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or data.get("provider", target.provider) != target.provider:
            return report_for(target, "AUTHENTICATION_CHECK_FAILED")
        status = data.get("status")
        reason = data.get("reason")
        if result.returncode == 0 and status == "ready":
            return report_for(target, "READY")
        if result.returncode == 1 and status == "not_ready":
            if reason == "oauth_token_expired" and not refresh:
                return report_for(target, "AUTHENTICATION_REFRESH_REQUIRED", "DEFERRED")
            return report_for(target, auth_code(reason) or auth_code(result.stderr) or "AUTHENTICATION_NOT_READY")
        if result.returncode == 2 and status == "invalid":
            return report_for(target, auth_code(reason) or auth_code(result.stderr) or "AUTHENTICATION_INVALID")
        return report_for(target, "AUTHENTICATION_CHECK_FAILED")


def communicate_with_health(process: subprocess.Popen[str], *, prompt: str | None, timeout: int,
                            callback: Callable[[], None] | None, interval: int) -> tuple[str, str]:
    if callback is None:
        return process.communicate(input=prompt, timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return process.communicate(input=prompt, timeout=max(0, min(interval, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise
            # communicate() is retryable, but stdin must not be sent twice.
            prompt = None
            callback()


async def wait_with_health(work: Awaitable[object], callback: Callable[[], None] | None,
                           interval: int) -> None:
    if callback is None:
        await work
        return
    worker = asyncio.ensure_future(work)
    try:
        while not worker.done():
            done, _ = await asyncio.wait({worker}, timeout=interval)
            if not done:
                callback()
        await worker
    finally:
        if not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


def terminate_monitored_process(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
