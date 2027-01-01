"""One local grant per checkout, independent of roadmap journals and VM caches."""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from . import host_check_deps as deps, host_check_vm as vm, managed_guest
from .atomic_store import atomic_json, _json_bytes
from .host_check_launch import profile

SETUP = "grind setup --coding-host-checks"
WARNING = ("This repository requires the coding agent to run host-level checks securely in a sandboxed VM. "
           "Probe infrastructure is missing, unauthorized or unhealthy.")
BYPASS = "For this invocation only, --skip-coding-host-checks disables probes. Mandatory VERIFY still runs."
VERSION = 1


def location(repo: Path) -> Path:
    home = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))).expanduser()
    identity = hashlib.sha256(os.fsencode(repo.resolve())).hexdigest()
    path = home / "codegrinder" / "authorizations" / identity / "coding-host-checks.json"
    if not path.is_absolute() or path.parent.resolve() != path.parent or path.is_relative_to(repo.resolve()):
        raise vm.CheckRefused("HOST_CHECK_AUTHORIZATION_LOCATION_UNSAFE: Use a private state directory outside the checkout.")
    return path


def _private(folder: Path) -> None:
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise vm.CheckRefused("HOST_CHECK_AUTHORIZATION_UNSAFE: The authorization directory must be private (0700).")


def _grant(path: Path) -> dict:
    return {"version": 1, "security_policy_version": VERSION, "repository_id": path.parent.name,
            "authorized": True, "authorization_scope": "repository"}


def status(repo: Path) -> str:
    """Read only a private, bounded regular file. Treat stale and malformed grants as absent."""
    path = location(repo)
    try:
        _private(path.parent)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 4096):
                return "INVALID"
            value = json.loads(stream.read(4097))
        stamp = value.pop("authorized_at")
        if (not isinstance(stamp, str) or datetime.fromisoformat(stamp).tzinfo is None
                or json.dumps(value, sort_keys=True) != json.dumps(_grant(path), sort_keys=True)):
            return "INVALID"
    except FileNotFoundError:
        return "MISSING"
    except (ValueError, TypeError, AttributeError, KeyError, OSError, RecursionError):
        return "INVALID"
    return "AUTHORIZED"


def profile_path(repo: Path) -> Path:
    return location(repo).with_name("coding-host-profile.json")


def profile_status(repo: Path) -> str:
    path = profile_path(repo)
    try:
        _private(path.parent)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 4096):
                return "INVALID"
            expected = _json_bytes({"repository_id": path.parent.name, "profile": profile()})
            return "READY" if stream.read(4097) == expected else "STALE"
    except FileNotFoundError:
        return "MISSING"
    except (OSError, ValueError):
        return "INVALID"


def require(repo: Path) -> None:
    state = status(repo)
    if state != "AUTHORIZED":
        raise vm.CheckRefused(f"HOST_CHECK_AUTHORIZATION_{state}: {WARNING} Run {SETUP}. {BYPASS}")
    readiness = profile_status(repo)
    if readiness != "READY":
        raise vm.CheckRefused(f"HOST_CHECK_PROFILE_{readiness}: The saved QEMU resource profile is "
                              f"{readiness.lower()}. Run {SETUP} to refresh it. {BYPASS}")


def setup(repo: Path, *, yes: bool, no_install: bool, revoke: bool) -> None:
    if os.geteuid() == 0:
        raise vm.CheckRefused("HOST_CHECK_ROOT_UNSUPPORTED: Run grind setup as the normal operator without sudo.")
    path = location(repo)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(path.parent)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise vm.CheckRefused("HOST_CHECK_SETUP_BUSY: Wait for the other setup to finish and retry.") from exc
        if revoke:
            path.unlink(missing_ok=True)
            profile_path(repo).unlink(missing_ok=True)
            os.fsync(fd)
            print("Repository coding host check authorization revoked. Installed tools and workflow state retained.")
            return
        granted = status(repo) == "AUTHORIZED"
        terminal = not yes and sys.stdin.isatty() and sys.stderr.isatty()
        if not granted and not yes and not terminal:
            raise vm.CheckRefused("HOST_CHECK_AUTHORIZATION_REQUIRED: Use a terminal or explicitly authorize with "
                                  + SETUP + " --yes" + (" --no-install" if no_install else ""))
        actions = deps.plan(no_install=no_install)
        if not granted and not yes:
            changes = "\n".join("  sudo -- " + " ".join(a) for a in actions) or "  No host changes required."
            if not deps.confirm(
                f"Repository {str(repo)!r}\n{changes}\n"
                "Authorize host preparation during setup and eligible current and future roadmap probes "
                "in disposable offline VMs? Guest preparation can download signed Ubuntu images and "
                "digest-pinned public containers. The grant persists for this checkout. "
                "Setup may install host tools and configure KVM access for your account."
            ):
                raise vm.CheckRefused("HOST_CHECK_AUTHORIZATION_DECLINED")
        if not no_install:
            deps.setup(actions, interactive=terminal)
        managed_guest.check_resources(repo)
        if profile_status(repo) != "READY":
            atomic_json(profile_path(repo), {"repository_id": path.parent.name, "profile": profile()})
        if not granted:
            atomic_json(path, {**_grant(path), "authorized_at": datetime.now(timezone.utc).isoformat()})
        require(repo)
        print("KVM prerequisites ready. Coding host checks authorized for this repository.")
        print("QEMU resource profile ready for this checkout.")
    finally:
        os.close(fd)
