"""Private exec trampoline. Linux parent-death guard and hard per-VM host limits."""
import ctypes
import os
import resource
import signal
import sys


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
    for kind, limit in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, (10 if provisioning else 2) * 1024**3),
                        (resource.RLIMIT_AS, 8 * 1024**3), (resource.RLIMIT_CPU, 1200)):
        resource.setrlimit(kind, (limit, limit))
    os.execv(sys.argv[2], sys.argv[2:])


if __name__ == "__main__":
    main()
