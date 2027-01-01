"""Compatibility imports. The self-contained guest source ships in the wheel."""
from codegrinder.host_check_guest import main, materialize, read_artifact, run, tempfile

__all__ = ["main", "materialize", "read_artifact", "run", "tempfile"]

if __name__ == "__main__":
    main()
