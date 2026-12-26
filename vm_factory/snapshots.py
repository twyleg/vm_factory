"""Offline, VM-owned disk and firmware snapshots with a persistent rollback journal."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vm_factory.settings import Identity, OwnershipError, atomic_json
from vm_factory.system import CommandError, SudoSession, file_lock

if TYPE_CHECKING:
    from vm_factory.vm import VirtualMachine

SCHEMA_VERSION = 1
IMAGE_NAMES = ("disk.qcow2", "nvram.img")


class SnapshotError(RuntimeError):
    """An offline snapshot operation could not safely complete."""


@dataclass(frozen=True)
class Snapshot:
    """A recovery point and the allocated size of its image files."""

    name: str
    created_at: datetime
    description: str | None
    size_bytes: int | None


@dataclass(frozen=True)
class Storage:
    firmware: str
    firmware_format: str
    firmware_device: int
    firmware_inode: int
    firmware_size: int
    disk_size: int
    os_xml: str

    def compatibility(self) -> dict[str, object]:
        return {
            "firmware": self.firmware,
            "firmware_format": self.firmware_format,
            "firmware_device": self.firmware_device,
            "firmware_inode": self.firmware_inode,
            "firmware_size": self.firmware_size,
            "disk_size": self.disk_size,
            "os_xml": self.os_xml,
        }


def validate_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", name):
        raise ValueError("Snapshot name must contain 1–63 letters, digits, dots, underscores or hyphens, starting with a letter or digit")


def regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OwnershipError(f"Invalid snapshot file: {path}")
    return info


def directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise OwnershipError(f"Invalid snapshot directory: {path}")
    if path.exists():
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OwnershipError(f"Snapshot directory must be private and user-owned: {path}")
    return path


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_record(path: Path, data: object) -> None:
    atomic_json(path, data)
    sync_directory(path.parent)


def read_record(path: Path) -> dict[str, Any]:
    try:
        regular_file(path)
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        return data
    except (OSError, ValueError) as exc:
        raise SnapshotError(f"Missing or invalid snapshot metadata: {path}") from exc


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class Snapshots:
    def __init__(self, vm: VirtualMachine) -> None:
        self.vm = vm
        self.settings = vm.settings

    def _root(self, identity: Identity, *, create: bool = False) -> Path:
        # The UUID scopes staging, recovery and deletion to this VM incarnation.
        base = directory(self.settings.snapshot_dir, create=create)
        root = directory(base / identity.uuid, create=create)
        if create:
            sync_directory(root)
            sync_directory(base)
            sync_directory(base.parent)
        return root

    def ensure_no_operation(self, identity: Identity | None) -> None:
        if identity is not None:
            journal = self._root(identity) / ".operation.json"
            if journal.exists() or journal.is_symlink():
                raise SnapshotError(f"Incomplete snapshot operation. Run 'vmf snapshot recover {self.settings.name}' before continuing.")

    def _identity(self) -> Identity:
        identity = self.vm.identity()
        if identity is None:
            raise OwnershipError("No persisted VM identity. Create the VM first.")
        return identity

    def _image_info(self, path: Path, fmt: str) -> int:
        # Never use --force-share: QEMU must refuse conflicting image access.
        try:
            result = self.vm.runner.run("sudo", "qemu-img", "info", "--output=json", path, capture=True)
        except CommandError as exc:
            raise SnapshotError(f"Cannot inspect image {path}. Check that it exists and is not in use by QEMU.") from exc
        try:
            info = json.loads(result.stdout)
            details = info.get("format-specific", {}).get("data", {})
            size = info["virtual-size"]
            if (
                info["format"] != fmt
                or type(size) is not int
                or size <= 0
                or info.get("backing-filename")
                or info.get("full-backing-filename")
                or info.get("snapshots")
                or info.get("encrypted")
                or details.get("data-file")
                or details.get("data-file-raw")
                or details.get("bitmaps")
                or details.get("corrupt")
            ):
                raise ValueError("Unsupported image")
            return size
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SnapshotError(
                f"Unsupported or invalid {fmt} image: {path}. Expected a standalone image without snapshots, backing files, encryption or bitmaps."
            ) from exc

    def _firmware_identity(self, path: Path) -> tuple[int, int]:
        # Libvirt's system NVRAM directory can be inaccessible to the normal user.
        resolved = self.vm.runner.run("sudo", "realpath", "-e", "--", path, capture=True).stdout.strip()
        result = self.vm.runner.run("sudo", "stat", "--format=%d %i %h %f", "--", path, capture=True).stdout.split()
        try:
            device, inode, links = map(int, result[:3])
            mode = int(result[3], 16)
        except (ValueError, IndexError) as exc:
            raise SnapshotError("Could not identify writable UEFI firmware") from exc
        if resolved != str(path) or links != 1 or not stat.S_ISREG(mode):
            raise OwnershipError(f"Invalid writable UEFI firmware file: {path}")
        return device, inode

    def _storage(self, xml: str, identity: Identity) -> Storage:
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise SnapshotError("Invalid libvirt domain definition") from exc
        if root.findtext("uuid") != identity.uuid or root.findtext("name") != self.settings.name:
            raise OwnershipError("Snapshot domain definition belongs to another VM")
        self.vm.check_disk(identity, required=True)
        devices = root.find("devices")
        os_element = root.find("os")
        if devices is None or os_element is None:
            raise SnapshotError("Missing domain storage or firmware configuration")
        disks = devices.findall("disk")
        writable = [disk for disk in disks if disk.get("device") == "disk"]
        # virt-install can leave an empty CD-ROM and SPICE USB redirection
        # devices in the persistent definition after the installer exits.
        if len(writable) != 1:
            raise SnapshotError("Snapshots require exactly one guest disk")
        for disk_device in disks:
            if disk_device.get("device") == "disk":
                continue
            media = disk_device.find("source")
            has_media = media is not None and (len(media) > 0 or bool(set(media.attrib) - {"startupPolicy", "index"}))
            if disk_device.get("device") != "cdrom" or has_media:
                raise SnapshotError("Snapshots require no attached installation media or additional disks")
        disk = writable[0]
        source = disk.find("source")
        driver = disk.find("driver")
        if (
            disk.get("type") != "file"
            or source is None
            or source.get("file") != str(self.settings.disk_path)
            or driver is None
            or driver.get("type") != "qcow2"
            or disk.find("shareable") is not None
            or disk.find("readonly") is not None
            or disk.find("encryption") is not None
            or disk.find("backingStore/source") is not None
            or disk.find("dataStore") is not None
        ):
            raise SnapshotError("Snapshots require a standalone writable QCOW2 file owned by this VM")
        if any(devices.find(tag) is not None for tag in ("tpm", "hostdev", "memory", "shmem", "smartcard")) or root.find("launchSecurity") is not None:
            raise SnapshotError("Domain has unsupported additional device or security state")
        loader = os_element.find("loader")
        nvram = os_element.find("nvram")
        if loader is None or loader.get("readonly") != "yes" or loader.get("type") != "pflash" or nvram is None or os_element.find("varstore") is not None:
            raise SnapshotError("Snapshots require read-only UEFI pflash and a separate writable NVRAM file")
        nvram_source = nvram.find("source")
        firmware = Path((nvram_source.get("file") if nvram_source is not None else (nvram.text or "").strip()) or "")
        fmt = nvram.get("format", "raw")
        if (
            nvram.get("type", "file") != "file"
            or fmt not in ("raw", "qcow2")
            or firmware.parent != Path("/var/lib/libvirt/qemu/nvram")
            or firmware.name not in (f"{self.settings.name}_VARS.fd", f"{self.settings.name}_VARS.qcow2")
        ):
            raise SnapshotError("Unsupported NVRAM configuration. Use the default local libvirt UEFI variable store.")
        device, inode = self._firmware_identity(firmware)
        return Storage(
            str(firmware),
            fmt,
            device,
            inode,
            self._image_info(firmware, fmt),
            self._image_info(self.settings.disk_path, "qcow2"),
            ET.canonicalize(ET.tostring(os_element, encoding="unicode"), strip_text=True),
        )

    def _check_other_domains(self, identity: Identity, paths: set[Path]) -> None:
        for domain in self.vm.virsh("list", "--all", "--uuid", readonly=False, capture=True).stdout.splitlines():
            if not domain or domain == identity.uuid:
                continue
            for options in ((), ("--inactive",)):
                root = ET.fromstring(self.vm.virsh("dumpxml", domain, *options, readonly=False, capture=True).stdout)
                sources = [element.get("file") for element in root.findall(".//disk//source") + root.findall("./os/nvram/source")]
                sources.extend(element.text for element in root.findall("./os/nvram"))
                if any(value and Path(value.strip()).resolve() in paths for value in sources):
                    raise OwnershipError("Another libvirt domain references VM-owned snapshot storage")

    def _offline(self, identity: Identity) -> tuple[str, Storage]:
        if self.settings.libvirt_uri != "qemu:///system":
            raise SnapshotError("Offline snapshots currently require local qemu:///system storage")
        domain = self.vm.require_domain(readonly=False)
        state = self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip()
        if state != "shut off":
            raise SnapshotError(f"VM must be fully shut off (current state: {state}). Use shutdown --wait.")
        info = dict(line.split(":", 1) for line in self.vm.virsh("dominfo", domain, capture=True).stdout.splitlines() if ":" in line)
        if info.get("Persistent", "").strip() != "yes" or info.get("Managed save", "").strip() != "no" or info.get("Autostart", "").strip() != "disable":
            raise SnapshotError("Snapshots require an inactive persistent domain without managed-save state or autostart")
        for command in ("snapshot-list", "checkpoint-list"):
            if self.vm.virsh(command, domain, "--name", capture=True).stdout.strip():
                raise SnapshotError("Remove external libvirt snapshot/checkpoint metadata before using VM Factory snapshots")
        xml = self.vm.virsh("dumpxml", domain, "--inactive", "--security-info", capture=True).stdout
        storage = self._storage(xml, identity)
        self._check_other_domains(identity, {self.settings.disk_path, Path(storage.firmware)})
        return xml, storage

    def _record(self, path: Path, identity: Identity, name: str, *, verify: bool = False) -> tuple[Snapshot, dict[str, Any]]:
        directory(path)
        data = read_record(path / "metadata.json")
        try:
            if (
                type(data["schema"]) is not int
                or data["schema"] != SCHEMA_VERSION
                or data["format"] != "qemu-copy"
                or data["uuid"] != identity.uuid
                or data["uri"] != identity.libvirt_uri
                or data["name"] != name
            ):
                raise ValueError("Snapshot identity or format mismatch")
            created = datetime.fromisoformat(data["created_at"])
            description = data["description"]
            storage = data["storage"]
            if (
                created.tzinfo is None
                or (description is not None and not isinstance(description, str))
                or not isinstance(storage, dict)
                or storage.get("firmware_format") not in ("raw", "qcow2")
                or not all(isinstance(storage.get(key), str) and storage[key] for key in ("firmware", "os_xml"))
                or not all(type(storage.get(key)) is int and storage[key] > 0 for key in ("firmware_inode", "firmware_size", "disk_size"))
                or type(storage.get("firmware_device")) is not int
                or storage["firmware_device"] < 0
            ):
                raise ValueError("Invalid snapshot metadata")
            size = 0
            for filename in IMAGE_NAMES:
                image = path / filename
                info = regular_file(image)
                entry = data["images"][filename]
                if type(entry["size"]) is not int or info.st_size != entry["size"] or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
                    raise ValueError("Image metadata mismatch")
                if verify and digest(image) != entry["sha256"]:
                    raise ValueError("Image checksum mismatch")
                size += info.st_blocks * 512
            return Snapshot(name, created.astimezone(timezone.utc), description, size), data
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SnapshotError(f"Invalid or incomplete snapshot '{name}'") from exc

    def list_snapshots(self) -> list[Snapshot]:
        with file_lock(self.settings.lock_path):
            identity = self.vm.identity()
            self.vm.owned_domain(allow_snapshot_recovery=True)
            if identity is None:
                return []
            return self._list(identity)

    def count(self, identity: Identity) -> int:
        """Observe published directories without blocking a lifecycle operation."""
        root = self._root(identity)
        try:
            # Publication and deletion rename complete directories atomically.
            # Explicit listing validates their metadata under the VM lock.
            return sum(1 for path in root.iterdir() if not path.name.startswith(".") and path.is_dir() and not path.is_symlink())
        except FileNotFoundError:
            return 0

    def _list(self, identity: Identity) -> list[Snapshot]:
        root = self._root(identity)
        if not root.exists():
            return []
        snapshots = []
        for path in root.iterdir():
            if path.name.startswith("."):
                continue
            validate_name(path.name)
            snapshot, _ = self._record(path, identity, path.name)
            snapshots.append(snapshot)
        return sorted(snapshots, key=lambda snapshot: (snapshot.created_at, snapshot.name))

    def _validate_images(self, path: Path, metadata: dict[str, Any]) -> None:
        storage = metadata["storage"]
        if (
            self._image_info(path / IMAGE_NAMES[0], "qcow2") != storage["disk_size"]
            or self._image_info(path / IMAGE_NAMES[1], storage["firmware_format"]) != storage["firmware_size"]
        ):
            raise SnapshotError("Snapshot image capacity does not match its metadata")

    def _convert(self, source: Path, target: Path, fmt: str, *, existing: bool = False) -> None:
        if not existing:
            # Keep copies private and user-owned even when QEMU needs root to read NVRAM.
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        try:
            self.vm.runner.run("sudo", "qemu-img", "convert", *(["-n"] if existing else []), "-f", fmt, "-O", fmt, source, target, capture=True)
            self.vm.runner.run("sudo", "qemu-img", "compare", "-f", fmt, "-F", fmt, source, target, capture=True)
            self.vm.runner.run("sudo", "sync", "-f", target, capture=True)
        except CommandError as exc:
            raise SnapshotError(f"Could not copy or verify {target}. Check available disk space and QEMU image locks.") from exc

    def _copy_pair(self, storage: Storage, destination: Path) -> None:
        self._convert(self.settings.disk_path, destination / IMAGE_NAMES[0], "qcow2")
        self._convert(Path(storage.firmware), destination / IMAGE_NAMES[1], storage.firmware_format)
        sync_directory(destination)

    def _apply_pair(self, identity: Identity, xml: str, storage: Storage, source: Path) -> None:
        # Writing existing images retains the disk and firmware inodes, ACLs and labels.
        self._check_quiescent(identity, xml, storage)
        self._convert(source / IMAGE_NAMES[0], self.settings.disk_path, "qcow2", existing=True)
        self._check_quiescent(identity, xml, storage)
        self._convert(source / IMAGE_NAMES[1], Path(storage.firmware), storage.firmware_format, existing=True)

    def _begin(self, root: Path, identity: Identity, xml: str, storage: Storage) -> dict[str, Any]:
        current_xml, current_storage = self._offline(identity)
        if current_xml != xml or current_storage != storage:
            raise OwnershipError("Domain configuration changed while preparing the snapshot")
        journal: dict[str, Any] = {"schema": SCHEMA_VERSION, "uuid": identity.uuid, "xml": xml, "storage": asdict(storage), "phase": "prepared"}
        write_record(root / ".operation.json", journal)
        # An inactive undefine preserves NVRAM and prevents normal external starts.
        # If an external start raced with undefine, the transient domain still exists.
        self.vm.virsh("undefine", identity.uuid, "--keep-nvram", capture=True)
        self._check_quiescent(identity, xml, storage)
        return journal

    def _check_quiescent(self, identity: Identity, xml: str, storage: Storage) -> None:
        if self.vm.owned_domain(readonly=False, allow_snapshot_recovery=True) is not None:
            raise SnapshotError("Domain is still defined or active. Shut it off before recovering the snapshot operation.")
        if self._storage(xml, identity) != storage:
            raise OwnershipError("VM storage or firmware changed during snapshot operation")
        self._check_other_domains(identity, {self.settings.disk_path, Path(storage.firmware)})

    def _finish(self, root: Path, identity: Identity, journal: dict[str, Any]) -> None:
        # A visible phase must be durable before its rollback files can be removed.
        sync_directory(root)
        storage = Storage(**journal["storage"])
        xml = journal["xml"]
        phase = journal["phase"]
        if phase == "applying":
            self._check_quiescent(identity, xml, storage)
            backup = directory(root / ".rollback")
            _, metadata = self._record(backup, identity, "rollback", verify=True)
            if metadata["storage"] != storage.compatibility():
                raise SnapshotError("Rollback storage is incompatible with the recovery journal")
            self._validate_images(backup, metadata)
            self._apply_pair(identity, xml, storage, backup)
            self._check_quiescent(identity, xml, storage)
            journal["phase"] = "prepared"
            write_record(root / ".operation.json", journal)
        domain = self.vm.owned_domain(readonly=False, allow_snapshot_recovery=True)
        if domain is None:
            self._check_quiescent(identity, xml, storage)
            with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".definition-", suffix=".xml") as definition:
                definition.write(xml)
                definition.flush()
                self.vm.virsh("define", Path(definition.name), capture=True)
        else:
            info = self.vm.virsh("dominfo", domain, capture=True).stdout
            if not re.search(r"^Persistent:\s+yes\s*$", info, re.MULTILINE):
                raise SnapshotError("Domain is transient. Shut it down before recovering the snapshot operation.")
            current = self.vm.virsh("dumpxml", domain, "--inactive", "--security-info", capture=True).stdout
            if ET.canonicalize(current, strip_text=True) != ET.canonicalize(xml, strip_text=True):
                raise OwnershipError("Domain definition changed during snapshot operation")
        if self.vm.owned_domain(readonly=False, allow_snapshot_recovery=True) != identity.uuid:
            raise SnapshotError("Could not restore the persistent VM definition")
        for path in root.iterdir():
            if path.name == ".rollback" or path.name.startswith(".create-"):
                shutil.rmtree(directory(path))
            elif path.name.startswith((".tmp-", ".definition-")):
                regular_file(path)
                path.unlink()
        (root / ".operation.json").unlink()
        sync_directory(root)

    def recover(self) -> None:
        """Roll back an interrupted restore or finish restoring the domain definition."""
        with file_lock(self.settings.lock_path), SudoSession(self.vm.runner):
            identity = self._identity()
            root = self._root(identity)
            path = root / ".operation.json"
            if not path.exists() and not path.is_symlink():
                return
            journal = read_record(path)
            try:
                if journal["schema"] != SCHEMA_VERSION or journal["uuid"] != identity.uuid or journal["phase"] not in ("prepared", "applying", "committed"):
                    raise ValueError("Invalid recovery journal")
                Storage(**journal["storage"])
                if not isinstance(journal["xml"], str):
                    raise ValueError("Invalid recovery definition")
            except (ValueError, KeyError, TypeError) as exc:
                raise SnapshotError("Invalid snapshot recovery journal. Preserve the journal and rollback files for manual recovery.") from exc
            self._finish(root, identity, journal)

    def _save_copy(self, path: Path, identity: Identity, storage: Storage, name: str, description: str | None) -> Snapshot:
        path.mkdir(mode=0o700)
        self._copy_pair(storage, path)
        images = {filename: {"size": regular_file(path / filename).st_size, "sha256": digest(path / filename)} for filename in IMAGE_NAMES}
        metadata = {
            "schema": SCHEMA_VERSION,
            "format": "qemu-copy",
            "uuid": identity.uuid,
            "uri": identity.libvirt_uri,
            "name": name,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "description": description,
            "storage": storage.compatibility(),
            "images": images,
        }
        write_record(path / "metadata.json", metadata)
        snapshot, _ = self._record(path, identity, name)
        return snapshot

    def _recover_after_failure(self, root: Path, identity: Identity) -> None:
        path = root / ".operation.json"
        if path.exists():
            try:
                self._finish(root, identity, read_record(path))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                raise SnapshotError(
                    f"Snapshot operation interrupted. Preserve the rollback files and run 'vmf snapshot recover {self.settings.name}'."
                ) from exc

    def create(self, name: str, *, description: str | None = None) -> Snapshot:
        validate_name(name)
        if description is not None and not isinstance(description, str):
            raise ValueError("Snapshot description must be a string")
        with file_lock(self.settings.lock_path), SudoSession(self.vm.runner):
            identity = self._identity()
            self.ensure_no_operation(identity)
            xml, storage = self._offline(identity)
            root = self._root(identity, create=True)
            target = root / name
            pending = root / f".delete-{name}"
            if target.exists() or target.is_symlink() or pending.exists() or pending.is_symlink():
                raise SnapshotError(f"Snapshot '{name}' already exists or has pending deletion")
            staging = root / f".create-{name}"
            try:
                journal = self._begin(root, identity, xml, storage)
                snapshot = self._save_copy(staging, identity, storage, name, description)
                self._check_quiescent(identity, xml, storage)
                staging.rename(target)
                sync_directory(root)
                self._finish(root, identity, journal)
                return snapshot
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._recover_after_failure(root, identity)
                raise

    def restore(self, name: str) -> None:
        validate_name(name)
        with file_lock(self.settings.lock_path), SudoSession(self.vm.runner):
            identity = self._identity()
            self.ensure_no_operation(identity)
            xml, storage = self._offline(identity)
            root = self._root(identity)
            source = root / name
            _, metadata = self._record(source, identity, name, verify=True)
            if metadata["storage"] != storage.compatibility():
                raise SnapshotError("Snapshot is incompatible with the current disk or firmware configuration")
            self._validate_images(source, metadata)
            from vm_factory.ports import Ports

            Ports(self.vm).deactivate_all()
            try:
                journal = self._begin(root, identity, xml, storage)
                self._save_copy(root / ".rollback", identity, storage, "rollback", None)
                self._check_quiescent(identity, xml, storage)
                journal["phase"] = "applying"
                write_record(root / ".operation.json", journal)
                self._apply_pair(identity, xml, storage, source)
                self._check_quiescent(identity, xml, storage)
                journal["phase"] = "committed"
                write_record(root / ".operation.json", journal)
                self._finish(root, identity, journal)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._recover_after_failure(root, identity)
                raise

    def delete(self, name: str) -> None:
        validate_name(name)
        with file_lock(self.settings.lock_path), SudoSession(self.vm.runner):
            identity = self._identity()
            self.ensure_no_operation(identity)
            self._offline(identity)
            root = self._root(identity)
            path = root / name
            trash = root / f".delete-{name}"
            if not trash.exists() and not trash.is_symlink():
                _, metadata = self._record(path, identity, name)
                self._check_other_domains(identity, {path / filename for filename in IMAGE_NAMES})
                self._validate_images(path, metadata)
                # The metadata checks can take time; verify power-off again before committing deletion.
                self._offline(identity)
                path.rename(trash)
                sync_directory(root)
            shutil.rmtree(directory(trash))
            sync_directory(root)

    def cleanup(self, identity: Identity) -> None:
        """Remove only this incarnation's snapshots after its domain is removed."""
        self.ensure_no_operation(identity)
        root = self._root(identity)
        if root.exists():
            # Validate visible ownership before converting it to retryable cleanup.
            snapshots = self._list(identity)
            images = {root / snapshot.name / filename for snapshot in snapshots for filename in IMAGE_NAMES}
            if images:
                self._check_other_domains(identity, images)
            for snapshot in snapshots:
                path = root / snapshot.name
                _, metadata = self._record(path, identity, snapshot.name)
                self._validate_images(path, metadata)
            for snapshot in snapshots:
                path = root / snapshot.name
                path.rename(root / f".delete-{snapshot.name}")
            sync_directory(root)
            for path in root.iterdir():
                if path.name.startswith((".tmp-", ".definition-")):
                    regular_file(path)
                    path.unlink()
                    continue
                if not path.name.startswith(".delete-"):
                    raise SnapshotError(f"Unexpected snapshot recovery data: {path}")
                shutil.rmtree(directory(path))
            root.rmdir()
            sync_directory(root.parent)
