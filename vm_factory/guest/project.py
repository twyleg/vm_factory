"""Mount one virtiofs device inside the guest."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def mounted(path: str | Path) -> tuple[str, str] | None:
    result = subprocess.run(["findmnt", "-rn", "-M", str(path), "-o", "SOURCE,FSTYPE"], capture_output=True, text=True)
    if result.returncode == 1:
        return None
    result.check_returncode()
    source, kind = result.stdout.strip().rsplit(maxsplit=1)
    return source, kind


def mount(path: str, tag: str) -> None:
    target = Path(path)
    if target.resolve() != target:
        raise RuntimeError(f"Share mount path contains a symlink: {target}")
    current = mounted(path)
    if current is not None:
        if current != (tag, "virtiofs"):
            raise RuntimeError(f"Another filesystem is mounted at {path}")
        return
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise RuntimeError(f"Share mount directory is not empty: {target}")
    subprocess.run(["mount", "-t", "virtiofs", tag, path], check=True)


def unmount(path: str, tag: str) -> None:
    if Path(path).resolve() != Path(path):
        raise RuntimeError(f"Share mount path contains a symlink: {path}")
    current = mounted(path)
    if current is not None:
        if current != (tag, "virtiofs"):
            raise RuntimeError(f"Another filesystem is mounted at {path}")
        subprocess.run(["umount", "--", path], check=True)


if __name__ == "__main__":
    action, path, tag = sys.argv[1:]
    if action == "mount":
        mount(path, tag)
    elif action == "unmount":
        unmount(path, tag)
    else:
        raise ValueError(f"Unknown action: {action}")
