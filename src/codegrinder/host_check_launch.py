"""Private exec trampoline. Linux parent-death guard and hard per-VM host limits."""
import ctypes
import os
import resource
import signal
import sys


ADDRESS_SPACE_BYTES = 8 * 1024**3
MALLOC_ARENAS = 4
IO_WORKERS = 8
STACK_BYTES = 8 * 1024**2
PROFILE_VERSION = 1
VCPUS = 2
GUEST_MIB = 4096


def profile() -> dict[str, int]:
    """Exact checkout policy. Never turn local state into arbitrary QEMU options."""
    return {"version": PROFILE_VERSION, "address_space_kib": ADDRESS_SPACE_BYTES // 1024,
            "stack_kib": STACK_BYTES // 1024, "malloc_arenas": MALLOC_ARENAS,
            "io_workers": IO_WORKERS, "vcpus": VCPUS, "guest_mib": GUEST_MIB}


def limits(provisioning: bool) -> tuple[tuple[int, int], ...]:
    return ((resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_FSIZE, (10 if provisioning else 2) * 1024**3),
            (resource.RLIMIT_AS, ADDRESS_SPACE_BYTES),
            (resource.RLIMIT_STACK, STACK_BYTES),
            (resource.RLIMIT_CPU, 1200))


def main() -> None:
    # No preexec_fn in the threaded workflow process. Inherit only the three block FDs.
    parent = int(sys.argv[1])
    if sys.argv[2] not in ("/usr/bin/qemu-system-x86_64", "/usr/libexec/qemu-kvm", "/usr/bin/qemu-kvm") or os.geteuid() == 0:
        sys.exit(1)
    libc = ctypes.CDLL(None)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:  # PR_SET_PDEATHSIG
        sys.exit(1)
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        sys.exit(1)
    # Provisioning writes an operator-owned raw disk. Development still uses
    # the smaller disposable overlay limit and receives only sealed inputs.
    provisioning = "file=guest.raw,format=raw,if=none,id=base" in sys.argv[3:]
    for kind, limit in limits(provisioning):
        resource.setrlimit(kind, (limit, limit))
    # Enforce the same policy for provisioning, smoke and offline probes, even
    # with an existing cached image. CPU count must not size the host allocator.
    pool = f"main-loop,id=grind-main,thread-pool-max={IO_WORKERS}"
    os.execve(sys.argv[2], [sys.argv[2], "-object", pool, *sys.argv[3:]],
              {**os.environ, "MALLOC_ARENA_MAX": str(MALLOC_ARENAS)})


if __name__ == "__main__":
    main()
