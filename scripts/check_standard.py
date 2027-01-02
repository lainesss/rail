"""Fail when a file managed by the template differs from anvil.lock."""

# isort: skip_file

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Compare every locked file with the hash recorded for it.

    :return: 0 when all files match, otherwise 1.
    """
    lock = ROOT / "anvil.lock"
    if not lock.is_file():
        print("anvil.lock is missing: run `anvil sync`.")
        return 1
    problems = []
    for line in lock.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        expected, name = line.split("  ", 1)
        path = ROOT / name
        if not path.is_file():
            problems.append(f"  missing  {name}")
        elif (
            hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            != expected
        ):
            problems.append(f"  changed  {name}")
    if not problems:
        return 0
    print("Files managed by the template differ from anvil.lock:")
    print("\n".join(problems))
    print("Change them in the template and run `anvil sync`.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
