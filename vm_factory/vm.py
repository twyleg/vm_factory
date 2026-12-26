"""Public VM lifecycle and dedicated SSH connections."""

from __future__ import annotations

import ipaddress
import math
import shlex
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Unpack

from vm_factory.port_config import PortMapping, PortStatus
from vm_factory.ports import Ports
from vm_factory.settings import Identity, OwnershipError, Settings, VirtualMachineConfig, configuration_values
from vm_factory.shares import ShareStatus
from vm_factory.snapshots import Snapshot, Snapshots
from vm_factory.system import CommandArg, Runner, TextRunOptions, file_lock

GUEST_DIR = Path(__file__).parent / "guest"


class GuestUnavailableError(RuntimeError):
    """The guest is currently unreachable."""


@dataclass(frozen=True)
class VMStatus:
    name: str
    state: str
    ip: str | None
    guest_user: str
    data_dir: Path
    snapshot_count: int = 0
    exposed_port_count: int = 0
    configured_port_count: int = 0
    active_port_count: int = 0


@dataclass(frozen=True)
class ExecutionResult:
    stdout: str
    stderr: str
    returncode: int


def list_machines(
    *,
    data_dir: Path | str | None = None,
    libvirt_uri: str | None = None,
    resource_dir: Path | str | None = None,
    config_path: Path | None = None,
    runner: Runner | None = None,
) -> list[VMStatus]:
    """List persisted VM identities and their current status, sorted by name.

    A configured libvirt URI restricts the inventory to that connection.
    Otherwise each VM is queried using its recorded connection.
    """
    values = configuration_values({"data_dir": data_dir, "libvirt_uri": libvirt_uri, "resource_dir": resource_dir}, config_path=config_path)
    root = Path(values["data_dir"]) / "vms"
    selected_uri = values.get("libvirt_uri")
    if selected_uri is not None and (not isinstance(selected_uri, str) or not selected_uri):
        raise ValueError("Invalid libvirt_uri")
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise OwnershipError(f"Invalid VM storage directory: {root}")
    if not root.exists():
        return []

    machines = []
    for directory in sorted(root.iterdir()):
        if directory.is_symlink() or not directory.is_dir():
            continue
        state_dir = directory / "state"
        if state_dir.is_symlink():
            raise OwnershipError(f"Invalid VM storage directory: {state_dir}")
        identity = Identity.read(state_dir / "vm.json")
        if identity is None or (selected_uri is not None and identity.libvirt_uri != selected_uri):
            continue
        config = VirtualMachineConfig(
            directory.name, data_dir=root.parent, libvirt_uri=identity.libvirt_uri, guest_user=identity.guest_user, resource_dir=resource_dir
        )
        machines.append(VirtualMachine(config, runner, config_path=config_path).status())
    return machines


class VirtualMachine:
    def __init__(self, config: VirtualMachineConfig, runner: Runner | None = None, *, config_path: Path | None = None) -> None:
        self.settings = Settings.load(config, config_path=config_path)
        self.runner = runner or Runner()

    def virsh(self, *args: CommandArg, readonly: bool = False, **kwargs: Unpack[TextRunOptions]) -> subprocess.CompletedProcess[str]:
        prefix = ["virsh", "--readonly"] if readonly else ["sudo", "virsh"]
        kwargs.setdefault("timeout", 30)
        return self.runner.run(*prefix, "-c", self.settings.libvirt_uri, *args, **kwargs)

    def identity(self) -> Identity | None:
        identity = Identity.read(self.settings.identity_path)
        if identity and (identity.libvirt_uri != self.settings.libvirt_uri or identity.guest_user != self.settings.guest_user):
            raise OwnershipError("VM configuration conflicts with the persisted identity")
        return identity

    def owned_domain(self, *, timeout: float = 30, readonly: bool = True, allow_snapshot_recovery: bool = False) -> str | None:
        """Distinguish a missing domain from a libvirt failure or ownership conflict."""
        settings = self.settings
        deadline = time.monotonic() + timeout
        identity = self.identity()
        if not allow_snapshot_recovery:
            Snapshots(self).ensure_no_operation(identity)
        names = self.virsh("list", "--all", "--name", readonly=readonly, capture=True, timeout=timeout).stdout.splitlines()
        if settings.name not in names:
            if identity:
                uuids = self.virsh(
                    "list", "--all", "--uuid", readonly=readonly, capture=True, timeout=max(0.001, deadline - time.monotonic())
                ).stdout.splitlines()
                if identity.uuid in uuids:
                    raise OwnershipError(f"Owned domain '{settings.name}' has been renamed")
            return None
        if identity is None:
            raise OwnershipError(f"Domain '{settings.name}' already exists without a VM Factory identity")
        root = ET.fromstring(self.virsh("dumpxml", settings.name, readonly=readonly, capture=True, timeout=max(0.001, deadline - time.monotonic())).stdout)
        if root.findtext("uuid") != identity.uuid:
            raise OwnershipError(f"Domain '{settings.name}' belongs to another VM")
        disks = root.findall("./devices/disk[@device='disk']/source")
        if not any(source.get("file") == str(settings.disk_path) for source in disks):
            raise OwnershipError(f"Domain '{settings.name}' has unexpected storage")
        self.check_disk(identity, required=True)
        return identity.uuid

    def check_disk(self, identity: Identity | None, *, required: bool = False) -> bool:
        path = self.settings.disk_path
        try:
            info = path.lstat()
        except FileNotFoundError:
            if required:
                raise OwnershipError(f"Owned disk is missing: {path}")
            return False
        if (
            identity is None
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_dev, info.st_ino) != (identity.disk_device, identity.disk_inode)
        ):
            raise OwnershipError(f"Cannot establish ownership of disk: {path}")
        return True

    def require_domain(self, *, timeout: float = 30, readonly: bool = True) -> str:
        domain = self.owned_domain(timeout=timeout, readonly=readonly)
        if domain is None:
            raise GuestUnavailableError(f"VM '{self.settings.name}' is not defined. Create it first.")
        return domain

    def _ip(self, domain: str, timeout: float = 30) -> str:
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            return max(0.001, deadline - time.monotonic())

        addresses = self.virsh("domifaddr", domain, "--source", "agent", readonly=True, capture=True, check=False, timeout=remaining())
        reported: list[tuple[str, str]] = []
        if addresses.returncode == 0:
            mac = ""
            for line in addresses.stdout.splitlines():
                columns = line.split()
                if len(columns) < 4:
                    continue
                if columns[1] != "-":
                    mac = columns[1].lower()
                if columns[2] == "ipv4" and (address := self._usable_ip(columns[3])):
                    reported.append((mac, address))
        if len(reported) == 1:
            return reported[0][1]
        interfaces = self.virsh("domiflist", domain, readonly=True, capture=True, timeout=remaining())
        if reported:
            # A guest may report container bridges or other interfaces ahead
            # of its NAT NIC. Prefer the managed network for SSH readiness.
            default_macs = set()
            for line in interfaces.stdout.splitlines():
                columns = line.split()
                if len(columns) >= 5 and columns[1:3] == ["network", "default"]:
                    default_macs.add(columns[4].lower())
            for mac, address in reported:
                if mac in default_macs:
                    return address
            return reported[0][1]
        for line in interfaces.stdout.splitlines():
            columns = line.split()
            if len(columns) < 5 or columns[1] != "network":
                continue
            network, mac = columns[2], columns[4]
            leases = self.virsh("net-dhcp-leases", network, readonly=True, capture=True, timeout=remaining())
            for lease in leases.stdout.splitlines():
                parts = lease.split()
                if len(parts) >= 5 and parts[2].lower() == mac.lower() and parts[3] == "ipv4":
                    if address := self._usable_ip(parts[4]):
                        return address
        raise GuestUnavailableError(f"No guest IP found for '{self.settings.name}'. Check vmf status.")

    def ip(self) -> str:
        return self._ip(self.require_domain())

    @staticmethod
    def _usable_ip(value: str) -> str | None:
        try:
            address = ipaddress.IPv4Address(value.split("/")[0])
        except ipaddress.AddressValueError:
            return None
        return str(address) if not (address.is_loopback or address.is_link_local or address.is_multicast or int(address) >> 24 == 0) else None

    def _ssh(self, command: str | None, ip: str, *, tty: bool = False, **kwargs: Unpack[TextRunOptions]) -> subprocess.CompletedProcess[str]:
        settings = self.settings
        if not settings.ssh_key.is_file():
            raise RuntimeError(f"Dedicated SSH key not found: {settings.ssh_key}. Create the VM first.")
        for path in (settings.ssh_key, settings.known_hosts):
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                raise OwnershipError(f"Invalid SSH credential path: {path}")
        known_hosts = str(settings.known_hosts).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return self.runner.run(
            "ssh",
            "-F",
            "/dev/null",
            *(["-t"] if tty else []),
            "-i",
            settings.ssh_key,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f'UserKnownHostsFile="{known_hosts}"',
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            f"{settings.guest_user}@{ip}",
            *([command] if command is not None else []),
            **kwargs,
        )

    def execute(self, args: Sequence[str], *, timeout: float | None = None, input: str | None = None) -> ExecutionResult:
        """Run an argument vector in the guest and return the remote exit status."""
        if isinstance(args, str) or not args:
            raise ValueError("Pass a nonempty argument sequence")
        result = self._ssh(shlex.join(args), self.ip(), capture=True, check=False, timeout=timeout, input=input)
        return ExecutionResult(result.stdout, result.stderr, result.returncode)

    def ssh(self, args: Sequence[str] = ()) -> int:
        """Run an interactive shell or stream a remote command to the caller's terminal."""
        if isinstance(args, str):
            raise ValueError("Pass an argument sequence")
        return self._ssh(shlex.join(args) if args else None, self.ip(), tty=not args, check=False).returncode

    def create(self, *, replace: bool = False, install_host_packages: bool = False) -> VMStatus:
        """Install and boot a guest. Replacing an existing VM requires explicit opt-in."""
        from vm_factory.provision import Provisioner

        return Provisioner(self).create(replace=replace, install_host_packages=install_host_packages)

    def wait_ready(self, timeout: float | None = None) -> str:
        """Wait for SSH and successful guest provisioning within the given seconds."""
        from vm_factory.provision import Provisioner

        return Provisioner(self).wait(timeout)

    def start(self) -> VMStatus:
        from vm_factory.shares import Shares

        with file_lock(self.settings.lock_path):
            domain = self.require_domain(readonly=False)
            state = self.virsh("domstate", domain, readonly=True, capture=True).stdout.strip()
            if state == "shut off":
                Ports(self).deactivate_all()
                self.virsh("start", domain, capture=True)
            elif state != "running":
                raise RuntimeError(f"Cannot start VM in state '{state}'")
            ip = self.wait_ready()
            Shares(self).restore(domain)
            Ports(self).reconcile(domain)
            return self._status("running", ip)

    def shutdown(self, *, wait: bool = False, timeout: float = 120) -> None:
        """Request a graceful shutdown, optionally waiting for confirmed power-off."""
        if wait and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Shutdown timeout must be positive")
        with file_lock(self.settings.lock_path):
            deadline = time.monotonic() + timeout

            def remaining() -> float:
                return max(0.001, deadline - time.monotonic()) if wait else 30

            try:
                domain = self.require_domain(readonly=False, timeout=remaining())
                state = self.virsh("domstate", domain, readonly=True, capture=True, timeout=remaining()).stdout.strip()
                Ports(self).deactivate_all(deadline=deadline if wait else None)
                if state == "shut off":
                    return
                self.virsh("shutdown", domain, capture=True, timeout=remaining())
                if not wait:
                    return
                while time.monotonic() < deadline:
                    state = self.virsh("domstate", domain, readonly=True, capture=True, timeout=remaining()).stdout.strip()
                    if state == "shut off":
                        return
                    time.sleep(min(1, remaining()))
            except subprocess.TimeoutExpired as exc:
                if not wait:
                    raise
                raise GuestUnavailableError(f"VM '{self.settings.name}' did not shut down within {timeout} seconds") from exc
            raise GuestUnavailableError(f"VM '{self.settings.name}' did not shut down within {timeout} seconds")

    def _status(self, state: str, ip: str | None) -> VMStatus:
        identity = self.identity()
        count = Snapshots(self).count(identity) if identity else 0
        ports = Ports(self)
        configuration = ports.configuration()
        statuses = ports.statuses(configuration, identity.uuid if identity and state != "undefined" else None, state, ip)
        return VMStatus(
            self.settings.name,
            state,
            ip,
            self.settings.guest_user,
            self.settings.vm_dir,
            count,
            len(configuration.exposed_ports),
            len(configuration.published_ports),
            sum(port.state == "active" for port in statuses),
        )

    def status(self) -> VMStatus:
        domain = self.owned_domain()
        state = "undefined"
        ip = None
        if domain:
            state = self.virsh("domstate", domain, readonly=True, capture=True).stdout.strip()
            if state == "running":
                try:
                    ip = self._ip(domain)
                except GuestUnavailableError:
                    pass
        return self._status(state, ip)

    def create_snapshot(self, name: str, *, description: str | None = None) -> Snapshot:
        """Save the disk and writable firmware of a fully shut-off VM."""
        return Snapshots(self).create(name, description=description)

    def list_snapshots(self) -> list[Snapshot]:
        """List available recovery points in chronological order."""
        return Snapshots(self).list_snapshots()

    def restore_snapshot(self, name: str) -> None:
        """Restore an offline recovery point, preserving the snapshot itself."""
        Snapshots(self).restore(name)

    def delete_snapshot(self, name: str) -> None:
        """Delete an offline recovery point, preserving the VM and other snapshots."""
        Snapshots(self).delete(name)

    def recover_snapshots(self) -> None:
        """Recover an interrupted snapshot operation before using the VM again."""
        Snapshots(self).recover()

    def _destroy_locked(self) -> None:
        from vm_factory.shares import Shares

        identity = self.identity()
        domain = self.owned_domain(readonly=False)
        disk_exists = self.check_disk(identity)
        if identity is None:
            Ports(self).configuration()
            return
        Ports(self).deactivate_all()
        if domain:
            if self.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() != "shut off":
                self.virsh("destroy", domain, capture=True)
            if self.virsh("undefine", domain, "--nvram", capture=True, check=False).returncode:
                self.virsh("undefine", domain, capture=True)
        if self.owned_domain(readonly=False) is not None:
            raise OwnershipError("Domain still exists after removal")
        Shares(self).cleanup()
        if disk_exists:
            # Check all remaining domains before removing our disk.
            for other in self.virsh("list", "--all", "--uuid", readonly=False, capture=True).stdout.splitlines():
                if not other:
                    continue
                root = ET.fromstring(self.virsh("dumpxml", other, readonly=False, capture=True).stdout)
                for source in root.findall(".//disk//source"):
                    if source.get("file") and Path(source.attrib["file"]).resolve() == self.settings.disk_path:
                        raise OwnershipError("Another domain references the VM disk")
            if self.check_disk(identity):
                self.runner.run("sudo", "rm", "--", self.settings.disk_path, capture=True)
        Snapshots(self).cleanup(identity)
        Ports(self).remove_configuration()
        self.settings.known_hosts.unlink(missing_ok=True)
        self.settings.identity_path.unlink()

    def destroy(self) -> None:
        """Remove the owned domain, disk, snapshots and share records, preserving host directories."""
        with file_lock(self.settings.lock_path), file_lock(self.settings.data_dir / "ports.lock"):
            self._destroy_locked()

    def add_port(self, mapping: PortMapping) -> None:
        """Persist a TCP mapping and activate it if the owned VM is running."""
        Ports(self).add(mapping)

    def list_ports(self) -> list[PortStatus]:
        """Report declared and published ports with observed forwarding states."""
        return Ports(self).list()

    def remove_port(self, mapping: PortMapping) -> None:
        """Stop and remove a TCP mapping, preserving exposed port metadata."""
        Ports(self).remove(mapping)

    def attach_share(self, path: str | Path, alias: str | None = None) -> ShareStatus:
        from vm_factory.shares import Shares

        return Shares(self).attach(path, alias)

    def detach_share(self, selector: str) -> None:
        from vm_factory.shares import Shares

        Shares(self).detach(selector)

    def share_status(self) -> list[ShareStatus]:
        from vm_factory.shares import Shares

        return Shares(self).status()
