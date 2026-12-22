#!/usr/bin/env python3
"""Compare the interpreter's installed distributions with an exact constraints file.

    python check_dependency_lock.py <constraints-file>

Exit 0 when the installed set equals the lock exactly (same names, same versions). Exit 1 and print the
difference otherwise. pip, setuptools and wheel belong to the base image and are ignored on both sides.
Used by the dependency-lock CI job; the Docker builds apply the same rule with a shell diff.
"""
from __future__ import annotations

import re
import sys
from importlib import metadata
from pathlib import Path

BASE_TOOLING = {"pip", "setuptools", "wheel"}


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_lock(path: Path) -> dict[str, str]:
    lock: dict[str, str] = {}
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9._+!-]+)", line)
        if match is None:
            raise SystemExit(f"{path}:{number}: not an exact name==version pin: {line!r}")
        name = normalise(match.group(1))
        if name in lock:
            raise SystemExit(f"{path}:{number}: duplicate pin for {name}")
        lock[name] = match.group(2)
    return lock


def installed() -> dict[str, str]:
    found = {normalise(d.metadata["Name"]): d.version for d in metadata.distributions()}
    return {name: version for name, version in found.items() if name not in BASE_TOOLING}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    lock, have = read_lock(Path(argv[1])), installed()
    problems = [f"missing from the environment: {n}=={v}" for n, v in sorted(lock.items()) if n not in have]
    problems += [f"not in the lock: {n}=={v}" for n, v in sorted(have.items()) if n not in lock]
    problems += [f"version differs: {n} locked {lock[n]}, installed {have[n]}" for n in sorted(lock) if n in have and have[n] != lock[n]]
    for line in problems:
        print(line)
    print(f"{len(lock)} locked, {len(have)} installed, {len(problems)} difference(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
