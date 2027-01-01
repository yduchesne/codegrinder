"""Build a custom development guest from an operator-supplied trusted image."""
from codegrinder.host_check_builder import BOOTSTRAP, SERVICE, SMOKE, build, main, seed, sha256

__all__ = ["BOOTSTRAP", "SERVICE", "SMOKE", "build", "main", "seed", "sha256"]

if __name__ == "__main__":
    main()
