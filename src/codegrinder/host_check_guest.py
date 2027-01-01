"""Installed inside the trusted guest only. No controller or host state is mounted."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import tempfile

DEVICES = Path("/dev/disk/by-id")


def materialize(root, entries):
    root.mkdir(mode=0o755)
    for name, executable, encoded in entries:
        if any(part in ("", ".", "..", ".git") for part in name.split("/")):
            raise ValueError("invalid source")
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(base64.b64decode(encoded, validate=True))
        path.chmod(0o555 if executable else 0o444)


def read_artifact(directory, name, limit, uid):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid
                or info.st_size > limit or (name == "result.json" and info.st_mode & 0o077)):
            raise ValueError("invalid artifact")
        data = f.read(limit + 1)
        if len(data) != info.st_size or not data:
            raise ValueError("invalid size")
        return base64.b64encode(data).decode()


def run(command, root, user):
    uid, gid = user.pw_uid, user.pw_gid
    runtime = f"/run/user/{uid}"
    subprocess.run(["/usr/bin/systemctl", "start", f"user@{uid}.service"], check=True)
    output = Path(tempfile.mkdtemp(prefix="grind-check-"))
    os.chown(output, uid, gid)
    directory = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        env = {"HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name,
               "XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
               "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
               "CODEGRINDER_CHECK_ARTIFACT_DIR": str(output)}
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            status = subprocess.run(
                ["/bin/bash", "-lc", command], user=uid, group=gid, extra_groups=[],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, umask=0o077,
            )
            files = {}
            for name, stream in (("stdout", out), ("stderr", err)):
                stream.seek(max(0, stream.tell() - 32768))
                files[name] = base64.b64encode(stream.read(32768)).decode()
            # A startup failure may precede result creation. Return the available
            # tails for diagnosis. The controller still requires a valid result.
            for name, limit in (("result.json", 16384), ("cases.json", 262144)):
                try:
                    files[name] = read_artifact(directory, name, limit, uid)
                except FileNotFoundError:
                    continue
        return {"exit_code": status.returncode, "files": files}
    finally:
        os.close(directory)


def require_no_system_socket(path: Path) -> None:
    # Check before dropping guest privileges. The non-root user may be unable
    # to traverse /run/podman even when no socket exists. Reject links too.
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError("unexpected system Podman socket")


def main():
    os.umask(0o022)
    require_no_system_socket(Path("/run/podman/podman.sock"))
    with (DEVICES / "virtio-grind-input").open("rb") as stream:
        length = int.from_bytes(stream.read(8), "big")
        if not 0 < length < 256 * 1024**2:
            raise ValueError("invalid request")
        request = json.loads(stream.read(length))
    root = Path("/opt/candidate")
    materialize(root, request["files"])
    result = run(request["command"], root, pwd.getpwnam("grind"))
    data = json.dumps(result, separators=(",", ":")).encode()
    if len(data) > 512 * 1024 - 8:
        raise ValueError("oversize reply")
    with (DEVICES / "virtio-grind-output").open("r+b") as stream:
        stream.write(len(data).to_bytes(8) + data)
        stream.flush()
        os.fsync(stream.fileno())


if __name__ == "__main__":
    main()
