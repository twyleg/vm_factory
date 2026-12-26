"""Direct, independently tracked virtiofs exports."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from vm_factory.settings import OwnershipError, atomic_json
from vm_factory.system import CommandError, file_lock

if TYPE_CHECKING:
    from vm_factory.vm import VirtualMachine


@dataclass(frozen=True)
class ShareStatus:
    alias: str
    host_path: Path
    guest_path: str
    host_available: bool
    guest_state: str
    pending_detach: bool


@dataclass(frozen=True)
class Share:
    path: str
    alias: str
    tag: str
    pending_detach: bool = False

    @property
    def key(self) -> str:
        return hashlib.sha256(self.path.encode()).hexdigest()

    @classmethod
    def create(cls, path: Path, alias: str) -> Share:
        key = hashlib.sha256(str(path).encode()).hexdigest()
        return cls(str(path), alias, f"share-{key[:28]}")

    def validate(self, record: Path) -> None:
        if (
            not Path(self.path).is_absolute()
            or not self.alias
            or self.alias in (".", "..")
            or "/" in self.alias
            or any(character in self.path + self.alias for character in ("\n", "\r", "\x00"))
            or self.tag != f"share-{self.key[:28]}"
            or self.key != record.stem
            or type(self.pending_detach) is not bool
        ):
            raise OwnershipError(f"Invalid share record: {record}")


class Shares:
    def __init__(self, vm: VirtualMachine) -> None:
        self.vm = vm
        self.settings = vm.settings
        self.directory = self.settings.state_dir / "shares"

    def record(self, share: Share) -> Path:
        return self.directory / f"{share.key}.json"

    def records(self) -> list[Share]:
        if self.directory.is_symlink():
            raise OwnershipError(f"Invalid shares directory: {self.directory}")
        records = []
        for record in sorted(self.directory.glob("*.json")):
            try:
                if record.is_symlink():
                    raise ValueError("Symlink")
                share = Share(**json.loads(record.read_text()))
                share.validate(record)
            except (TypeError, ValueError, AttributeError) as exc:
                raise OwnershipError(f"Invalid share record: {record}") from exc
            records.append(share)
        return records

    def save(self, share: Share) -> None:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        record = self.record(share)
        share.validate(record)
        atomic_json(record, asdict(share))

    def xml(self, share: Share) -> Path:
        path = self.directory / f"{share.key}.xml"
        if path.is_symlink():
            raise OwnershipError(f"Invalid share XML path: {path}")
        fs = ET.Element("filesystem", type="mount", accessmode="passthrough")
        ET.SubElement(fs, "driver", type="virtiofs", queue="1024")
        ET.SubElement(fs, "source", dir=share.path)
        ET.SubElement(fs, "target", dir=share.tag)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, delete=False) as output:
            temporary = Path(output.name)
            try:
                ET.ElementTree(fs).write(output, encoding="unicode")
                output.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    def live_export(self, domain: str, share: Share) -> bool:
        result = self.vm.virsh("dumpxml", domain, readonly=True, capture=True)
        root = ET.fromstring(result.stdout)
        matches = [fs for fs in root.findall("./devices/filesystem") if (target := fs.find("target")) is not None and target.get("dir") == share.tag]
        if len(matches) > 1:
            raise OwnershipError("Multiple live devices use the tracked share tag")
        if not matches:
            return False
        fs = matches[0]
        source = fs.find("source")
        driver = fs.find("driver")
        if driver is None or driver.get("type") != "virtiofs" or source is None or source.get("dir") != share.path:
            raise OwnershipError(f"Tag '{share.tag}' is used by a different filesystem export")
        return True

    def guest_path(self, share: Share) -> str:
        return f"/home/{self.settings.guest_user}/workspace/{share.alias}"

    def guest(self, share: Share, action: str) -> None:
        result = self.vm.execute(
            ["sudo", "-n", "python3", "/usr/local/lib/vm-factory/project.py", action, self.guest_path(share), share.tag],
            timeout=60,
        )
        if result.returncode:
            raise RuntimeError(f"Guest share {action} failed for '{share.alias}' (exit {result.returncode}). Retry the operation.")

    def _attach(self, domain: str, share: Share) -> ShareStatus:
        if share.pending_detach:
            raise RuntimeError(f"Detach is incomplete for '{share.alias}'. Finish detaching before attaching again.")
        if not Path(share.path).is_dir() or Path(share.path).resolve() != Path(share.path):
            raise RuntimeError(f"Host share directory is unavailable: {share.path}")
        if not self.live_export(domain, share):
            self.vm.virsh("attach-device", domain, self.xml(share), "--live", capture=True)
        self.guest(share, "mount")
        return ShareStatus(share.alias, Path(share.path), self.guest_path(share), True, "mounted", False)

    def attach(self, path: str | Path, alias: str | None = None) -> ShareStatus:
        with file_lock(self.settings.lock_path):
            domain = self.vm.require_domain(readonly=False)
            if self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() != "running":
                raise RuntimeError("VM must be running to attach a share")
            project = Path(path).expanduser().resolve(strict=True)
            share = Share.create(project, project.name if alias is None else alias)
            share.validate(self.record(share))
            if not project.is_dir():
                raise ValueError(f"Not a directory: {project}")
            for existing in self.records():
                if existing.path == share.path:
                    if existing.alias != share.alias:
                        raise ValueError(f"Directory is already attached as '{existing.alias}'")
                    return self._attach(domain, existing)
                if existing.alias == share.alias:
                    raise ValueError(f"Share alias '{share.alias}' is already used")
            # Save before requesting hotplug. A failed response may still mean the device was attached.
            self.save(share)
            return self._attach(domain, share)

    def restore(self, domain: str) -> None:
        for share in self.records():
            if not share.pending_detach:
                self._attach(domain, share)

    def remove(self, share: Share) -> None:
        (self.directory / f"{share.key}.xml").unlink(missing_ok=True)
        self.record(share).unlink()

    def detach(self, selector: str) -> None:
        with file_lock(self.settings.lock_path):
            domain = self.vm.owned_domain(readonly=False)
            state = self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() if domain else "shut off"
            if state not in ("running", "shut off"):
                raise RuntimeError("VM must be running or fully shut off before detaching")
            if self.vm.identity() is None:
                raise OwnershipError("No VM identity for share cleanup")
            canonical = Path(selector).expanduser().resolve()
            records = [share for share in self.records() if share.alias == selector or Path(share.path) == canonical]
            if len(records) != 1:
                raise ValueError(f"Expected one share matching '{selector}', found {len(records)}")
            share = replace(records[0], pending_detach=True)
            self.save(share)
            if domain and state == "running":
                live = self.live_export(domain, share)
                self.guest(share, "unmount")
                if live:
                    self.vm.virsh("detach-device", domain, self.xml(share), "--live", capture=True)
                    deadline = time.monotonic() + 30
                    while self.live_export(domain, share):
                        if time.monotonic() >= deadline:
                            raise RuntimeError(f"Device detach is still pending for '{share.alias}'. Retry detach.")
                        time.sleep(0.5)
            self.remove(share)

    def status(self) -> list[ShareStatus]:
        from vm_factory.vm import GuestUnavailableError

        with file_lock(self.settings.lock_path):
            domain = self.vm.owned_domain()
            records = self.records()
            result = []
            running = domain and self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() == "running"
            for share in records:
                guest_state = "unavailable"
                if domain and running:
                    if not self.live_export(domain, share):
                        guest_state = "not mounted"
                    else:
                        try:
                            probe = self.vm.execute(["findmnt", "-rn", "-M", self.guest_path(share), "-o", "SOURCE,FSTYPE"], timeout=10)
                            if probe.returncode == 0:
                                guest_state = "mounted" if probe.stdout.strip() == f"{share.tag} virtiofs" else "conflict"
                            elif probe.returncode == 1:
                                guest_state = "not mounted"
                        except (GuestUnavailableError, CommandError, OSError, subprocess.TimeoutExpired):
                            pass
                result.append(ShareStatus(share.alias, Path(share.path), self.guest_path(share), Path(share.path).is_dir(), guest_state, share.pending_detach))
            return result

    def cleanup(self) -> None:
        """Remove only tracking files after domain removal. Direct exports need no host mounts."""
        for share in self.records():
            self.remove(share)
