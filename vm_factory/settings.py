"""Typed configuration, per-VM paths and persisted ownership."""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import jsonschema

from vm_factory.port_config import PortConfiguration, PortMapping
from vm_factory.recipe import Recipe

RESOURCE_DIR = Path(__file__).parent / "resources"
POSITIVE_INTEGER_FIELDS = ("memory_mb", "vcpus", "disk_size_gb", "ready_timeout", "install_timeout")


class OwnershipError(RuntimeError):
    """The selected domain or storage cannot be proven to belong to this VM."""


@dataclass(frozen=True)
class VirtualMachineConfig:
    name: str
    memory_mb: int | None = None
    vcpus: int | None = None
    disk_size_gb: int | None = None
    data_dir: Path | str | None = None
    libvirt_uri: str | None = None
    resource_dir: Path | str | None = None
    guest_user: str | None = None
    xubuntu_series: str | None = None
    timezone: str | None = None
    locale: str | None = None
    keyboard_layout: str | None = None
    keyboard_variant: str | None = None
    ready_timeout: int | None = None
    install_timeout: int | None = None
    guest_packages: Sequence[str] | None = None
    post_install_script: Path | str | None = None
    recipe: Path | str | None = None
    publish_exposed: bool = False
    publish_address: str | None = None
    published_ports: Sequence[PortMapping] = ()


def default_data_dir(environ: Mapping[str, str]) -> Path:
    local = Path.cwd() / ".data"
    if local.is_dir():
        return local
    if local.exists() or local.is_symlink():
        raise ValueError(f"Local data path is not a directory: {local}")
    return Path(environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "vm-factory"


def read_config(path: Path | None = None) -> dict[str, Any]:
    if path is None:
        candidates = [directory / name for directory in (Path.cwd(), Path.home()) for name in ("vm_factory_config.json", ".vm_factory_config.json")]
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        return {}
    try:
        values = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"Invalid configuration in {path}: {exc}") from exc
    validate_config(values, path)
    return values


def validate_config(values: Any, path: Path, *, properties: frozenset[str] | None = None) -> None:
    schema = json.loads((RESOURCE_DIR / "application_config_schema.json").read_text())
    if properties is not None:
        schema["properties"] = {key: value for key, value in schema["properties"].items() if key in properties}
    else:
        del schema["properties"]["exposed_ports"]
    try:
        jsonschema.validate(values, schema)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"Invalid configuration in {path}: {exc.message}") from exc


def positive_integer(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{key} must be a positive integer")
    try:
        result = int(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be a positive integer") from exc
    if result <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return result


def validate_guest_user(value: str) -> None:
    if not isinstance(value, str) or value == "root" or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value):
        raise ValueError("Invalid guest_user")


def validate_xubuntu_series(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+", value):
        raise ValueError("Invalid xubuntu_series")


def validate_package(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(:[a-z0-9][a-z0-9-]*)?", value):
        raise ValueError(f"Invalid package name: {value}")
    return value


def package_names(packages: Any) -> tuple[str, ...]:
    if not isinstance(packages, (list, tuple)) or not all(isinstance(package, str) for package in packages):
        raise ValueError("guest_packages must be a sequence of package names")
    return tuple(packages)


def configuration_values(
    overrides: Mapping[str, Any], *, config_path: Path | None = None, environ: Mapping[str, str] | None = None, recipe: Recipe | None = None
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    layers = [read_config(config_path)]
    if recipe is not None:
        layers.append({key: value for key, value in recipe.values.items() if key != "exposed_ports"})
    environment: dict[str, Any] = {}
    for field in fields(VirtualMachineConfig):
        key = "VM_FACTORY_" + field.name.upper()
        if key in env and field.name not in ("name", "recipe", "publish_exposed", "publish_address", "published_ports"):
            environment[field.name] = shlex.split(env[key]) if field.name == "guest_packages" else env[key]
    layers.append(environment)
    layers.append({key: value for key, value in overrides.items() if value is not None})
    values: dict[str, Any] = {}
    for layer in layers:
        values.update(layer)
    if recipe is not None:
        packages: list[str] = []
        for layer in layers:
            packages.extend(map(validate_package, package_names(layer.get("guest_packages", ()))))
        values["guest_packages"] = tuple(dict.fromkeys(packages))
    if "data_dir" not in values:
        values["data_dir"] = default_data_dir(env)
    for key in ("data_dir", "resource_dir", "post_install_script"):
        if key in values and values[key] is not None:
            values[key] = Path(values[key]).expanduser().resolve()
    return values


def atomic_json(path: Path, data: object) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".tmp-", delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(data, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Identity:
    uuid: str
    libvirt_uri: str
    guest_user: str
    disk_device: int | None = None
    disk_inode: int | None = None

    @classmethod
    def read(cls, path: Path) -> Identity | None:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OwnershipError(f"Identity must be a regular file: {path}")
        if not path.exists():
            return None
        try:
            result = cls(**json.loads(path.read_text()))
            if str(uuid.UUID(result.uuid)) != result.uuid or not isinstance(result.libvirt_uri, str) or not isinstance(result.guest_user, str):
                raise ValueError("Invalid identity")
            if (result.disk_device is None) != (result.disk_inode is None):
                raise ValueError("Incomplete disk identity")
            if result.disk_device is not None and (type(result.disk_device) is not int or type(result.disk_inode) is not int):
                raise ValueError("Invalid disk identity")
            return result
        except (ValueError, TypeError, AttributeError) as exc:
            raise OwnershipError(f"Invalid VM identity: {path}") from exc

    def save(self, path: Path) -> None:
        atomic_json(path, asdict(self))


@dataclass(frozen=True)
class Settings:
    name: str
    data_dir: Path
    memory_mb: int = 8192
    vcpus: int = 4
    disk_size_gb: int = 50
    libvirt_uri: str = "qemu:///system"
    resource_dir: Path = RESOURCE_DIR
    guest_user: str = "vmuser"
    xubuntu_series: str = "26.04"
    timezone: str = "Etc/UTC"
    locale: str = "en_US.UTF-8"
    keyboard_layout: str = "us"
    keyboard_variant: str = ""
    ready_timeout: int = 900
    install_timeout: int = 7200
    guest_packages: tuple[str, ...] = ()
    post_install_script: Path | None = None
    recipe: Recipe | None = field(default=None, repr=False)
    ports: PortConfiguration = field(default_factory=PortConfiguration)

    @classmethod
    def load(cls, config: VirtualMachineConfig, *, config_path: Path | None = None, environ: Mapping[str, str] | None = None) -> Settings:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", config.name):
            raise ValueError("VM name must contain 1–63 letters, digits, dots, underscores or hyphens, starting with a letter or digit")
        recipe = Recipe.load(config.recipe) if config.recipe is not None else None
        overrides = asdict(config)
        for key in ("recipe", "publish_exposed", "publish_address", "published_ports"):
            del overrides[key]
        ports = PortConfiguration.resolve(recipe.exposed_ports if recipe else (), config.published_ports, config.publish_exposed, config.publish_address)
        values = configuration_values(overrides, config_path=config_path, environ=environ, recipe=recipe)
        if recipe is not None and recipe.has_setup and values.get("post_install_script") is not None:
            raise ValueError(f"Recipe {recipe.path} contains setup.sh and conflicts with post_install_script")
        for key in POSITIVE_INTEGER_FIELDS:
            if key in values:
                values[key] = positive_integer(key, values[key])
        if "guest_packages" in values:
            values["guest_packages"] = package_names(values["guest_packages"])
        # Reopening an existing VM must use its recorded connection and account.
        directory = values["data_dir"] / "vms" / config.name
        for path in (directory.parent, directory, directory / "state", directory / "images", directory / "snapshots"):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise OwnershipError(f"Invalid VM storage directory: {path}")
        identity = Identity.read(directory / "state" / "vm.json")
        if identity:
            for key in ("libvirt_uri", "guest_user"):
                value = getattr(identity, key)
                if key in values and values[key] != value:
                    raise OwnershipError(f"{key} conflicts with the persisted identity of '{config.name}'")
                values[key] = value
        result = cls(**values, recipe=recipe, ports=ports)
        validate_guest_user(result.guest_user)
        validate_xubuntu_series(result.xubuntu_series)
        if not result.libvirt_uri or not isinstance(result.libvirt_uri, str):
            raise ValueError("Invalid libvirt_uri")
        return result

    @property
    def vm_dir(self) -> Path:
        return self.data_dir / "vms" / self.name

    @property
    def state_dir(self) -> Path:
        return self.vm_dir / "state"

    @property
    def image_dir(self) -> Path:
        return self.vm_dir / "images"

    @property
    def snapshot_dir(self) -> Path:
        return self.vm_dir / "snapshots"

    @property
    def identity_path(self) -> Path:
        return self.state_dir / "vm.json"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "vm.lock"

    @property
    def ssh_key(self) -> Path:
        return self.state_dir / "id_ed25519"

    @property
    def known_hosts(self) -> Path:
        return self.state_dir / "known_hosts"

    @property
    def disk_path(self) -> Path:
        return self.image_dir / f"{self.name}.qcow2"

    @property
    def password_file(self) -> Path:
        return self.state_dir / "guest.password"

    @property
    def seed_dir(self) -> Path:
        return self.state_dir / "autoinstall"

    @property
    def iso_dir(self) -> Path:
        return self.data_dir / "iso"
