"""Read explicitly selected local recipes before provisioning changes the host."""

from __future__ import annotations

import gzip
import io
import json
import os
import stat
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vm_factory.port_config import ExposedPort, exposed_ports

RECIPE_PROPERTIES = frozenset(
    {
        "memory_mb",
        "vcpus",
        "disk_size_gb",
        "guest_user",
        "xubuntu_series",
        "timezone",
        "locale",
        "keyboard_layout",
        "keyboard_variant",
        "ready_timeout",
        "install_timeout",
        "guest_packages",
        "exposed_ports",
    }
)


@contextmanager
def open_entry(path: Path, *, parent: int | None = None, directory: bool = False) -> Iterator[int]:
    """Open a recipe entry without following links, including during traversal."""
    entry = path if parent is None else Path(path.name)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    try:
        if not expected_type(os.stat(entry, dir_fd=parent, follow_symlinks=False).st_mode):
            raise ValueError(f"Expected a {'directory' if directory else 'regular file'} (no symbolic links or special files): {path}")
        fd = os.open(entry, flags, dir_fd=parent)
        try:
            if not expected_type(os.fstat(fd).st_mode):
                raise ValueError(f"Recipe entry changed type while reading: {path}")
            yield fd
        finally:
            os.close(fd)
    except OSError as exc:
        raise ValueError(f"Cannot read recipe entry {path}: {exc.strerror}") from exc


def read_file(path: Path, parent: int) -> bytes:
    with open_entry(path, parent=parent) as fd, os.fdopen(fd, "rb", closefd=False) as source:
        return source.read()


def add_file(archive: tarfile.TarFile, name: str, data: bytes, mode: int = 0o600) -> None:
    entry = tarfile.TarInfo(name)
    entry.size = len(data)
    entry.mode = mode
    archive.addfile(entry, io.BytesIO(data))


def add_resources(archive: tarfile.TarFile, path: Path, name: str, parent: int) -> None:
    with open_entry(path, parent=parent, directory=True) as directory:
        entry = tarfile.TarInfo(name)
        entry.type = tarfile.DIRTYPE
        entry.mode = 0o700
        archive.addfile(entry)
        for child in sorted(os.listdir(directory)):
            child_path = path / child
            child_name = f"{name}/{child}"
            info = os.stat(child, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                add_resources(archive, child_path, child_name, directory)
            else:
                # Preserve the owner's executable bit while keeping guest resources private.
                add_file(archive, child_name, read_file(child_path, directory), 0o600 | (info.st_mode & 0o100))


@dataclass(frozen=True)
class Recipe:
    path: Path
    values: dict[str, Any] = field(repr=False)
    has_setup: bool
    archive: bytes | None = field(repr=False)

    @property
    def exposed_ports(self) -> tuple[ExposedPort, ...]:
        return exposed_ports(self.values.get("exposed_ports", []))

    @classmethod
    def load(cls, path: Path | str) -> Recipe:
        from vm_factory.settings import (
            POSITIVE_INTEGER_FIELDS,
            positive_integer,
            validate_config,
            validate_guest_user,
            validate_package,
            validate_xubuntu_series,
        )

        # Open the selected directory before resolving it, so a recipe symlink is rejected.
        directory = Path(path).expanduser().absolute()
        with open_entry(directory, directory=True) as root:
            config_path = directory / "recipe.json"
            try:
                values = json.loads(read_file(config_path, root))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f"Invalid JSON in {config_path}: {exc}") from exc
            validate_config(values, config_path, properties=RECIPE_PROPERTIES)
            try:
                for key in POSITIVE_INTEGER_FIELDS:
                    if key in values:
                        positive_integer(key, values[key])
                if "guest_user" in values:
                    validate_guest_user(values["guest_user"])
                if "xubuntu_series" in values:
                    validate_xubuntu_series(values["xubuntu_series"])
                exposed_ports(values.get("exposed_ports", []))
                for package in values.get("guest_packages", []):
                    validate_package(package)
            except ValueError as exc:
                raise ValueError(f"Invalid recipe configuration in {config_path}: {exc}") from exc

            entries = os.listdir(root)
            has_setup = "setup.sh" in entries
            if not has_setup and "files" not in entries:
                return cls(directory, values, False, None)
            payload = io.BytesIO()
            # Keep equivalent recipe inputs deterministic across invocations.
            with gzip.GzipFile(fileobj=payload, mode="wb", mtime=0) as compressed, tarfile.open(fileobj=compressed, mode="w") as archive:
                if has_setup:
                    add_file(archive, "setup.sh", read_file(directory / "setup.sh", root), 0o700)
                if "files" in entries:
                    add_resources(archive, directory / "files", "files", root)
            return cls(directory, values, has_setup, payload.getvalue())
