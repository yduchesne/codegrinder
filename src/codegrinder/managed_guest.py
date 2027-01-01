"""On-demand, per-user development guest provisioning. No repository code enters a build."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import Iterator

from . import host_check_builder as builder, host_check_deps as deps, host_check_vm as vm

BASE_RECIPE = "noble-amd64-v1"
BASE_NAME = "ubuntu-24.04-server-cloudimg-amd64.img"
RELEASE = "/releases/noble/release/"
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
# Published Noble release 20261213. Other releases require a verified Ubuntu signature.
KNOWN_BASE = "ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2"
SETUP_TIMEOUT = 2700


class SetupError(vm.CheckRefused):
    """Provisioning stopped before a candidate could be executed."""


def _private(folder: Path) -> None:
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    info = folder.lstat()
    if (folder != folder.resolve() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise vm.CheckRefused("HOST_CHECK_CACHE_UNSAFE")


@contextmanager
def _locked(folder: Path, deadline: float) -> Iterator[None]:
    _private(folder)
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(deps.seconds_left(deadline, 0.25))
        yield
    finally:
        os.close(fd)


def _download(host: str, path: str, dest: Path, limit: int, deadline: float) -> None:
    # Fixed HTTPS origins, no redirects, user cookies, netrc or repository-controlled URLs.
    conn = http.client.HTTPSConnection(host, timeout=deps.seconds_left(deadline, 45))
    try:
        conn.request("GET", path)
        with conn.getresponse() as response, dest.open("xb") as out:
            if response.status != 200:
                raise vm.CheckRefused("HOST_CHECK_DOWNLOAD_FAILED")
            while chunk := response.read(min(limit + 1, 1024 * 1024)):
                deps.seconds_left(deadline, 45)
                limit -= len(chunk)
                if limit < 0:
                    raise vm.CheckRefused("HOST_CHECK_DOWNLOAD_OVERSIZE")
                out.write(chunk)
    finally:
        conn.close()


def _signed_digest(folder: Path, deadline: float) -> str:
    gpg = deps.tool("verify")
    if not gpg:
        raise vm.CheckRefused("HOST_CHECK_GPG_MISSING")
    host = "cloud-images.ubuntu.com"
    for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
        _download(host, RELEASE + name, folder / name, 1024 * 1024, deadline)
    _download("keyserver.ubuntu.com", "/pks/lookup?op=get&search=0x" + SIGNER, folder / "key.asc",
              1024 * 1024, deadline)
    gpg_home = folder / "gnupg"
    gpg_home.mkdir(mode=0o700)
    args = [gpg, "--no-options", "--homedir", str(gpg_home), "--batch", "--no-auto-key-retrieve"]
    try:
        subprocess.run([*args, "--import", "key.asc"], cwd=folder, check=True, capture_output=True,
                       timeout=deps.seconds_left(deadline, 60))
        signed = subprocess.run([*args, "--status-fd=1", "--verify", "SHA256SUMS.gpg", "SHA256SUMS"],
                                check=True, capture_output=True, cwd=folder, timeout=deps.seconds_left(deadline, 60))
    except subprocess.CalledProcessError as exc:
        raise vm.CheckRefused("HOST_CHECK_SIGNATURE_INVALID") from exc
    if not any(line.startswith(b"[GNUPG:] VALIDSIG " + SIGNER.encode() + b" ")
               for line in signed.stdout.splitlines()):
        raise vm.CheckRefused("HOST_CHECK_SIGNER_MISMATCH")
    hashes = re.findall(r"^([0-9a-f]{64}) [ *]" + re.escape(BASE_NAME) + "$",
                        (folder / "SHA256SUMS").read_text(), re.MULTILINE)
    if len(hashes) != 1:
        raise vm.CheckRefused("HOST_CHECK_MANIFEST_INVALID")
    return hashes[0]


def _regular(path: Path, limit: int) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or path.resolve() != path or info.st_size > limit):
        raise vm.CheckRefused("HOST_CHECK_CACHE_UNSAFE")
    return True


def _receipt(directory: Path, key: str) -> tuple[Path, str] | None:
    if not directory.exists() and not directory.is_symlink():
        return None
    _private(directory)
    receipt = directory / "receipt.json"
    disk = directory / "image"
    if not (_regular(receipt, 16384) and _regular(disk, 16 * vm.GIB)):
        raise vm.CheckRefused("HOST_CHECK_CACHE_INCOMPLETE")
    info = json.loads(receipt.read_bytes())
    if (not isinstance(info, dict) or info.get("key") != key or info.get("version") != 1
            or not isinstance(info.get("sha256"), str) or not re.fullmatch("[a-f0-9]{64}", info["sha256"])):
        raise vm.CheckRefused("HOST_CHECK_CACHE_RECEIPT_INVALID")
    with vm.image_fd(disk, info["sha256"]):
        pass
    return disk, info["sha256"]


def _publish(stage: Path, target: Path, key: str, digest: str, **facts) -> tuple[Path, str]:
    # A reader can only see a complete directory, never a partial image or smoke failure.
    with vm.image_fd(stage / "image", digest):
        pass
    data = {"version": 1, "key": key, "sha256": digest, **facts}
    (stage / "receipt.json").write_text(json.dumps(data, sort_keys=True))
    stage.rename(target)
    return target / "image", digest


def _base(cache: Path, deadline: float) -> tuple[Path, str]:
    target = cache / BASE_RECIPE
    found = _receipt(target, BASE_RECIPE)
    if found:
        return found
    local = cache.parent / "noble" / BASE_NAME
    available = _regular(local, 2 * vm.GIB)
    known = available and builder.sha256(local) == KNOWN_BASE
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        stage = Path(temp) / "base"
        stage.mkdir(mode=0o700)
        dest = stage / "image"
        digest = KNOWN_BASE if known else _signed_digest(Path(temp), deadline)
        if available and (known or builder.sha256(local) == digest):
            import shutil
            shutil.copyfile(local, dest)
        else:
            print("Downloading authenticated Ubuntu 24.04 base image", file=sys.stderr, flush=True)
            _download("cloud-images.ubuntu.com", RELEASE + BASE_NAME, dest, 2 * vm.GIB, deadline)
        dest.chmod(0o400)
        return _publish(stage, target, BASE_RECIPE, digest, release=BASE_NAME)


def recipe(images: tuple[str, ...]) -> str:
    # A tool or guest contract change invalidates the cache across installed versions.
    inputs = {"schema": 1, "base": BASE_RECIPE, "images": builder.preloads(images),
              "builder": builder.sha256(Path(builder.__file__)),
              "guest": builder.sha256(Path(builder.__file__).with_name("host_check_guest.py"))}
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _cache(repo: Path, state_dir: Path) -> Path:
    cache = Path.home() / ".cache/codegrinder/managed-guests"
    if cache.resolve().is_relative_to(repo) or cache.resolve().is_relative_to(state_dir):
        raise SetupError("HOST_CHECK_CACHE_LOCATION_INVALID")
    return cache


def startup(images: tuple[str, ...], allow_install: bool, *, repo: Path, state_dir: Path) -> None:
    """The only opportunity to install dependencies. No downloads or VM builds here."""
    cache = _cache(repo, state_dir)
    deadline = time.monotonic() + 1800
    key = recipe(images)
    with _locked(cache, deadline):
        roles: tuple[str, ...] = ("runtime",)
        if not _receipt(cache / key, key):
            roles = deps.BUILD_TOOLS
            local = cache.parent / "noble" / BASE_NAME
            if (not _receipt(cache / BASE_RECIPE, BASE_RECIPE)
                    and not (_regular(local, 2 * vm.GIB) and builder.sha256(local) == KNOWN_BASE)):
                roles += ("verify",)
        deps.startup(roles, deadline, allow_install=allow_install)


def ensure(images: tuple[str, ...], deadline: float, *, repo: Path, state_dir: Path) -> tuple[Path, str]:
    """Run unprivileged after startup. Never install or authenticate on a coding turn."""
    cache = _cache(repo, state_dir)
    deadline = min(deadline, time.monotonic() + SETUP_TIMEOUT)
    try:
        deps.seconds_left(deadline, 1)
        key = recipe(images)
        target = cache / key
        with _locked(cache, deadline):
            vm.preflight()
            found = _receipt(target, key)
            if found:
                return found
            if any(deps.tool(role) is None for role in deps.BUILD_TOOLS):
                raise SetupError("HOST_CHECK_PREREQUISITE_CHANGED")
            base, expected = _base(cache, deadline)
            print("Preparing disposable guest and testing offline image access", file=sys.stderr, flush=True)
            with tempfile.TemporaryDirectory(dir=cache) as temp:
                stage = Path(temp) / "guest"
                stage.mkdir(mode=0o700)
                digest = builder.build(base, expected, stage / "image", images, deadline=deadline, managed=True)
                deps.seconds_left(deadline, 1)
                return _publish(stage, target, key, digest, base_sha256=expected, preloads=images)
    except vm.CheckRefused as exc:
        raise SetupError(str(exc)) from exc
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        raise SetupError("HOST_CHECK_SETUP_TIMEOUT") from exc
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        raise SetupError("HOST_CHECK_PROVISIONING_FAILED") from exc
