"""Per-VM TCP publishing, ownership checks and transient forwarding resources."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from vm_factory.port_config import PortConfiguration, PortMapping, PortStatus, exposed_ports, validate_mappings
from vm_factory.settings import Identity, OwnershipError, atomic_json
from vm_factory.system import CommandError, file_lock

if TYPE_CHECKING:
    from vm_factory.vm import VirtualMachine


class PortError(RuntimeError):
    """A port cannot be published, inspected or cleaned up safely."""


@dataclass(frozen=True)
class GuestTarget:
    ip: str
    mac: str
    bridge_index: int
    tap_index: int
    tap: str
    bridge: str

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:20]


def read_configuration(path: Path, identity: Identity | None) -> PortConfiguration:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OwnershipError(f"Invalid port configuration path: {path}")
    if not path.exists():
        return PortConfiguration()
    try:
        record = json.loads(path.read_text())
        if not isinstance(record, dict) or set(record) - {"uuid", "exposed_ports", "published_ports", "pending_removals"}:
            raise ValueError("Unexpected port configuration properties")
        if identity is None or record["uuid"] != identity.uuid:
            raise ValueError("Port configuration does not match the VM identity")
        published = record["published_ports"]
        pending = record.get("pending_removals", [])
        if not isinstance(published, list) or not isinstance(pending, list):
            raise ValueError("Port mappings must be arrays")
        mappings = tuple(PortMapping(**entry) for entry in published)
        removals = tuple(PortMapping(**entry) for entry in pending)
        if validate_mappings([*mappings, *removals]) != (*mappings, *removals):
            raise ValueError("Duplicate persisted port mappings")
        return PortConfiguration(exposed_ports(record["exposed_ports"]), mappings, removals)
    except (ValueError, TypeError, KeyError) as exc:
        raise OwnershipError(f"Invalid port configuration {path}: {exc}") from exc


@dataclass(frozen=True)
class ForwardingResource:
    identity: Identity
    mapping: PortMapping

    @property
    def digest(self) -> str:
        return hashlib.sha256(str(self.mapping).encode()).hexdigest()[:20]

    @property
    def name(self) -> str:
        return f"vmf_port_{self.identity.uuid.replace('-', '')}_{self.digest}"

    @property
    def unit(self) -> str:
        return self.name + ".service"

    @property
    def owner(self) -> str:
        return f"VM Factory port {self.identity.uuid} {self.digest}"

    @property
    def mark(self) -> int:
        return int(hashlib.sha256(self.name.encode()).hexdigest()[:8], 16) & 0x7FFFFFFF or 1

    def description(self, target: GuestTarget) -> str:
        return f"{self.owner} {target.fingerprint}"

    def guard(self, family: Literal["inet", "bridge"], target: GuestTarget) -> list[dict[str, Any]]:
        # Marked proxy sockets may only route through the verified virtual bridge.
        # The bridge hook checks the actual outgoing tap (ifindex, not a reusable
        # device name) and Ethernet destination, including unknown-unicast floods.
        metadata = {"family": family, "table": self.name}
        chain = {"chain": {**metadata, "name": "output", "type": "filter", "hook": "output", "prio": 300 if family == "inet" else -300, "policy": "accept"}}
        packet_mark = {"meta": {"key": "mark"}}
        marked = {"match": {"op": "==", "left": packet_mark, "right": self.mark}}
        interface = target.bridge_index if family == "inet" else target.tap_index
        wrong_interface = {"match": {"op": "!=", "left": {"meta": {"key": "oif"}}, "right": interface}}
        if family == "inet":
            socket_mark = {"match": {"op": "==", "left": {"socket": {"key": "mark"}}, "right": self.mark}}
            expressions = [[socket_mark, {"mangle": {"key": packet_mark, "value": self.mark}}], [marked, wrong_interface, {"drop": None}]]
        else:
            wrong_mac = {"match": {"op": "!=", "left": {"payload": {"protocol": "ether", "field": "daddr"}}, "right": target.mac}}
            expressions = [[marked, wrong_interface, {"drop": None}], [marked, wrong_mac, {"drop": None}]]
        return [chain, *({"rule": {**metadata, "chain": "output", "expr": expr}} for expr in expressions)]

    def rules(self, target: GuestTarget) -> str:
        commands = []
        for family in ("inet", "bridge"):
            commands.append({"create": {"table": {"family": family, "name": self.name, "comment": self.description(target)}}})
            commands.extend({"add": record} for record in self.guard(family, target))
        return json.dumps({"nftables": commands})

    def guard_matches(self, family: Literal["inet", "bridge"], target: GuestTarget, records: list[dict[str, Any]]) -> bool:
        interface_name = target.bridge if family == "inet" else target.tap
        interface_index = target.bridge_index if family == "inet" else target.tap_index
        actual = []
        for record in records:
            for kind in ("chain", "rule"):
                if kind not in record:
                    continue
                entry = record[kind]
                entry.pop("handle", None)
                for expression in entry.get("expr", []):
                    match = expression.get("match", {})
                    if match.get("left") == {"meta": {"key": "oif"}} and match.get("right") in (interface_name, str(interface_index)):
                        # nft renders numeric interface indices as names when the
                        # device is present and strings when it is absent.
                        match["right"] = interface_index
                actual.append({kind: entry})
        return actual == self.guard(family, target)


def command_timeout(maximum: float, deadline: float | None) -> float:
    if deadline is None:
        return maximum
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("port cleanup", maximum)
    return min(maximum, remaining)


class Ports:
    def __init__(self, vm: VirtualMachine) -> None:
        self.vm = vm
        self.settings = vm.settings
        self.runner = vm.runner
        self.path = self.settings.state_dir / "ports.json"

    def configuration(self) -> PortConfiguration:
        return read_configuration(self.path, self.vm.identity())

    def save(self, configuration: PortConfiguration, identity: Identity) -> None:
        atomic_json(self.path, {"uuid": identity.uuid, **asdict(configuration)})

    def identity(self) -> Identity:
        identity = self.vm.identity()
        if identity is None:
            raise OwnershipError("VM has no persisted identity")
        return identity

    def _local(self) -> None:
        if self.settings.libvirt_uri != "qemu:///system":
            raise PortError("Port publishing requires the local qemu:///system libvirt connection")

    def _link(self, name: str) -> dict[str, Any]:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", name):
            raise PortError("Invalid libvirt network interface name")
        links = json.loads(self.runner.run("ip", "-j", "link", "show", "dev", name, capture=True, timeout=10).stdout)
        if len(links) != 1 or links[0]["ifname"] != name or type(links[0]["ifindex"]) is not int:
            raise PortError(f"Cannot verify network interface {name}")
        return links[0]

    def target(self, domain: str) -> GuestTarget:
        self._local()
        if self.vm.owned_domain() != domain or self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() != "running":
            raise PortError("Cannot establish a running owned guest for port publishing")
        root = ET.fromstring(self.vm.virsh("dumpxml", domain, readonly=True, capture=True).stdout)
        interfaces = [
            interface
            for interface in root.findall("./devices/interface[@type='network']")
            if (source := interface.find("source")) is not None and source.get("network") == "default"
        ]
        if len(interfaces) != 1:
            raise PortError("Port publishing requires exactly one interface on the default NAT network")
        interface = interfaces[0]
        mac = interface.find("mac")
        tap = interface.find("target")
        if mac is None or tap is None or not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac.get("address", "").lower()):
            raise PortError("Cannot verify guest MAC address or tap device")
        mac_address = mac.attrib["address"].lower()
        tap_name = tap.get("dev", "")

        network = ET.fromstring(self.vm.virsh("net-dumpxml", "default", readonly=True, capture=True).stdout)
        forward = network.find("forward")
        bridge = network.find("bridge")
        if forward is None or forward.get("mode") != "nat" or bridge is None:
            raise PortError("The default libvirt network must be a NAT network with a bridge")
        bridge_name = bridge.get("name", "")
        bridge_link = self._link(bridge_name)
        tap_link = self._link(tap_name)
        if tap_link.get("master") != bridge_name:
            raise PortError("Guest tap is not attached to the expected NAT bridge")

        leases = self.vm.virsh("net-dhcp-leases", "default", readonly=True, capture=True).stdout
        lease_addresses: dict[str, set[str]] = {}
        for line in leases.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == "ipv4":
                address = self.vm._usable_ip(parts[4])
                if address:
                    lease_addresses.setdefault(address, set()).add(parts[2].lower())
        leased = {address for address, owners in lease_addresses.items() if owners == {mac_address}}
        agent = self.vm.virsh("domifaddr", domain, "--source", "agent", readonly=True, capture=True, check=False)
        reported: set[str] = set()
        if agent.returncode == 0:
            current_mac = ""
            for line in agent.stdout.splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                if parts[1] != "-":
                    current_mac = parts[1].lower()
                if current_mac == mac_address and parts[2] == "ipv4":
                    if address := self.vm._usable_ip(parts[3]):
                        reported.add(address)
            if leased and not leased.intersection(reported):
                raise PortError("Guest agent address does not match the DHCP lease")

        subnets = []
        for element in network.findall("ip"):
            address = element.get("address", "")
            if ":" not in address:
                prefix = element.get("netmask") or element.get("prefix")
                if prefix:
                    subnets.append(ipaddress.IPv4Network(f"{address}/{prefix}", strict=False))
        candidates = leased if agent.returncode != 0 else (reported & leased if leased else reported)
        candidates = {
            address
            for address in candidates
            if any(ipaddress.IPv4Address(address) in subnet for subnet in subnets) and lease_addresses.get(address, {mac_address}) == {mac_address}
        }
        if len(candidates) != 1:
            raise PortError("Cannot establish a unique IPv4 address on the guest's NAT interface")
        ip = candidates.pop()
        return GuestTarget(ip, mac_address, bridge_link["ifindex"], tap_link["ifindex"], tap_name, bridge_name)

    def _unit(self, resource: ForwardingResource, *, deadline: float | None = None) -> dict[str, str]:
        result = self.runner.run(
            "systemctl",
            "show",
            resource.unit,
            "--property=LoadState,ActiveState,Description,MainPID",
            capture=True,
            check=False,
            timeout=command_timeout(15, deadline),
        )
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if properties.get("LoadState") == "not-found":
            return {}
        if result.returncode or not properties.get("ActiveState"):
            raise PortError(f"Cannot inspect systemd unit {resource.unit}")
        if not properties.get("Description", "").startswith(resource.owner + " "):
            raise OwnershipError(f"Refusing to modify unrelated systemd unit {resource.unit}")
        return properties

    def _tables(self, resource: ForwardingResource, *, deadline: float | None = None) -> dict[str, str]:
        listing = self.runner.run("sudo", "nft", "-j", "list", "tables", capture=True, timeout=command_timeout(15, deadline))
        result = {}
        for item in json.loads(listing.stdout)["nftables"]:
            table = item.get("table", {})
            family = table.get("family")
            if table.get("name") != resource.name or family not in ("inet", "bridge"):
                continue
            # Table comments are omitted by the JSON output of some nft versions.
            details = self.runner.run("sudo", "nft", "list", "table", family, resource.name, capture=True, timeout=command_timeout(15, deadline)).stdout
            comment = re.search(r'^\s*comment "([^"]+)"', details, re.MULTILINE)
            if comment is None or not comment.group(1).startswith(resource.owner + " "):
                raise OwnershipError(f"Refusing to modify unrelated nftables table {resource.name}")
            result[family] = comment.group(1)
        return result

    def _active(self, resource: ForwardingResource, target: GuestTarget) -> bool:
        description = resource.description(target)
        unit = self._unit(resource)
        pid = unit.get("MainPID", "0")
        if unit.get("ActiveState") != "active" or unit.get("Description") != description or not pid.isdecimal() or int(pid) <= 0:
            return False
        if self._tables(resource) != {"inet": description, "bridge": description}:
            return False
        for family in ("inet", "bridge"):
            details = self.runner.run("sudo", "nft", "-j", "list", "table", family, resource.name, capture=True, timeout=15)
            records = json.loads(details.stdout)["nftables"]
            if not resource.guard_matches(family, target, records):
                return False
        return True

    def deactivate(self, resource: ForwardingResource, *, deadline: float | None = None) -> None:
        unit = self._unit(resource, deadline=deadline)
        if unit:
            try:
                self.runner.run("sudo", "systemctl", "stop", resource.unit, capture=True, timeout=command_timeout(30, deadline))
            except CommandError:
                # A guest-initiated power-off may collect the unit during stop.
                if self._unit(resource, deadline=deadline):
                    raise
            if self._unit(resource, deadline=deadline).get("ActiveState") not in (None, "inactive", "failed"):
                raise PortError(f"Forwarding service did not stop: {resource.mapping}")
        tables = self._tables(resource, deadline=deadline)
        if tables:
            commands = "".join(f"delete table {family} {resource.name}\n" for family in sorted(tables))
            self.runner.run("sudo", "nft", "-f", "-", input=commands, capture=True, timeout=command_timeout(15, deadline))

    def _activate(self, resource: ForwardingResource, target: GuestTarget) -> bool:
        if self._active(resource, target):
            return False
        self.deactivate(resource)
        self._check_addresses((resource.mapping,))
        device = self.runner.run(
            "systemd-escape", "--path", "--suffix=device", f"/sys/subsystem/net/devices/{target.tap}", capture=True, timeout=10
        ).stdout.strip()
        if not device.endswith(".device"):
            raise PortError("Cannot establish the systemd lifetime of the guest tap")
        script = Path(__file__).with_name("port_proxy.py").read_text()
        try:
            self.runner.run("sudo", "nft", "-j", "-f", "-", input=resource.rules(target), capture=True, timeout=15)
            self.runner.run(
                "sudo",
                "systemd-run",
                "--quiet",
                "--collect",
                "--expand-environment=no",
                f"--unit={resource.unit}",
                f"--description={resource.description(target)}",
                "--property=Type=notify",
                "--property=TimeoutStartSec=15",
                "--property=TimeoutStopSec=10",
                "--property=DynamicUser=yes",
                "--property=NoNewPrivileges=yes",
                "--property=ProtectSystem=strict",
                "--property=ProtectHome=yes",
                "--property=PrivateTmp=yes",
                "--property=AmbientCapabilities=CAP_NET_RAW CAP_NET_BIND_SERVICE",
                "--property=CapabilityBoundingSet=CAP_NET_RAW CAP_NET_BIND_SERVICE",
                "--property=RestrictAddressFamilies=AF_INET AF_UNIX",
                f"--property=BindsTo={device}",
                f"--property=After={device}",
                "/usr/bin/python3",
                "-I",
                "-c",
                script,
                resource.mapping.host_address,
                resource.mapping.host_port,
                target.ip,
                resource.mapping.guest_port,
                resource.mark,
                capture=True,
                timeout=30,
            )
            if not self._active(resource, target):
                raise PortError("Forwarding service did not become active")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            diagnostic = f"Cannot activate {resource.mapping}: {exc}. Check host port availability, permissions and journalctl -u {resource.unit}."
            try:
                self.deactivate(resource)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as cleanup_error:
                raise PortError(f"{diagnostic} Forwarding cleanup incomplete: {cleanup_error}") from cleanup_error
            raise PortError(diagnostic) from exc
        return True

    def reconcile(self, domain: str) -> None:
        configuration = self.configuration()
        if configuration.pending_removals:
            configuration = self.finish_removals(configuration, self.identity())
        if not configuration.published_ports:
            return
        identity = self.identity()
        try:
            target = self.target(domain)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self.deactivate_all()
            raise
        activated = []
        try:
            for mapping in configuration.published_ports:
                resource = ForwardingResource(identity, mapping)
                if self._activate(resource, target):
                    activated.append(resource)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self._deactivate_resources(activated)
            raise
        self._verify_target(domain, target)

    def _verify_target(self, domain: str, target: GuestTarget) -> None:
        try:
            if self.target(domain) != target:
                raise PortError("Guest network identity changed during activation; retry vmf start")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self.deactivate_all()
            raise

    def _deactivate_resources(self, resources: list[ForwardingResource], *, deadline: float | None = None) -> None:
        errors = []
        for resource in resources:
            try:
                self.deactivate(resource, deadline=deadline)
            except subprocess.TimeoutExpired:
                if deadline is not None:
                    raise
                errors.append(f"{resource.mapping}: forwarding cleanup timed out")
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                errors.append(f"{resource.mapping}: {exc}")
        if errors:
            raise PortError("Forwarding cleanup incomplete: " + "; ".join(errors))

    def deactivate_all(self, *, deadline: float | None = None) -> None:
        configuration = self.configuration()
        mappings = (*configuration.published_ports, *configuration.pending_removals)
        if mappings:
            identity = self.identity()
            self._deactivate_resources([ForwardingResource(identity, mapping) for mapping in mappings], deadline=deadline)
            if configuration.pending_removals:
                self.save(replace(configuration, pending_removals=()), identity)

    def finish_removals(self, configuration: PortConfiguration, identity: Identity, *, selected: PortMapping | None = None) -> PortConfiguration:
        for mapping in configuration.pending_removals:
            if selected is not None and selected != mapping:
                continue
            self.deactivate(ForwardingResource(identity, mapping))
            configuration = replace(configuration, pending_removals=tuple(item for item in configuration.pending_removals if item != mapping))
            self.save(configuration, identity)
        return configuration

    def remove_configuration(self) -> None:
        self.path.unlink(missing_ok=True)

    def _check_bind(self, mapping: PortMapping, *, address_only: bool = False) -> None:
        # This is an early diagnostic. The supervised proxy's real bind is authoritative.
        script = (
            "import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind((sys.argv[1],int(sys.argv[2]))); s.listen()"
        )
        try:
            self.runner.run(
                "sudo",
                "/usr/bin/python3",
                "-I",
                "-c",
                script,
                mapping.host_address,
                0 if address_only else mapping.host_port,
                capture=True,
                timeout=15,
            )
        except (CommandError, OSError) as exc:
            raise PortError(f"Cannot bind host address or port for {mapping}: check availability and permissions") from exc

    def _check_replacement_listeners(self, mapping: PortMapping, owned_pids: set[str]) -> None:
        # A previous owned listener can occupy the endpoint until replacement.
        # Inspect other listeners as well, especially for specific-to-wildcard
        # replacements where skipping the bind could hide an unrelated socket.
        listing = self.runner.run("sudo", "ss", "-H", "-ltnpe", capture=True, timeout=15).stdout
        for line in listing.splitlines():
            columns = line.split()
            if len(columns) < 5:
                continue
            address, _, port = columns[3].rpartition(":")
            if port != str(mapping.host_port):
                continue
            address = address.strip("[]").split("%", 1)[0]
            if address in ("*", "::"):
                if "v6only:1" in line:
                    continue
                address = "0.0.0.0"
            elif address.startswith("::ffff:"):
                address = address.removeprefix("::ffff:")
            try:
                listener = PortMapping(address, mapping.host_port, mapping.guest_port)
            except ValueError:
                continue
            if not mapping.conflicts(listener):
                continue
            pids = set(re.findall(r"pid=(\d+)", line))
            if not pids or not pids <= owned_pids:
                raise PortError(f"Host port conflict with an unrelated listener: {mapping}")

    def _check_addresses(self, mappings: tuple[PortMapping, ...]) -> None:
        addresses = json.loads(self.runner.run("ip", "-j", "-4", "address", "show", capture=True, timeout=15).stdout)
        local_addresses = {info["local"] for interface in addresses for info in interface.get("addr_info", [])}
        for mapping in mappings:
            loopback_available = ipaddress.IPv4Address(mapping.host_address).is_loopback and any(
                ipaddress.IPv4Address(address).is_loopback for address in local_addresses
            )
            if mapping.host_address != "0.0.0.0" and mapping.host_address not in local_addresses and not loopback_available:
                raise PortError(f"Host listening address is unavailable: {mapping.host_address}")

    def check_conflicts(self, mappings: tuple[PortMapping, ...], identity: Identity | None) -> None:
        if not mappings:
            return
        self._local()
        # Check dependencies before any destructive replacement, including an
        # unavailable or inaccessible service manager or nftables installation.
        try:
            self.runner.run("systemctl", "list-units", "--type=service", "--no-pager", capture=True, timeout=15)
            self.runner.run("sudo", "nft", "-j", "list", "tables", capture=True, timeout=15)
            self.runner.run("systemd-run", "--version", capture=True, timeout=15)
            self.runner.run("systemd-escape", "--version", capture=True, timeout=15)
        except (CommandError, OSError, subprocess.SubprocessError) as exc:
            raise PortError(f"Cannot access port publishing dependencies. Check systemd, nftables and sudo authorization: {exc}") from exc
        self._check_addresses(mappings)
        for directory in self.settings.vm_dir.parent.iterdir():
            if directory == self.settings.vm_dir or directory.is_symlink() or not directory.is_dir():
                continue
            state = directory / "state"
            if state.is_symlink():
                raise OwnershipError(f"Invalid VM state directory: {state}")
            other = read_configuration(state / "ports.json", Identity.read(state / "vm.json"))
            for mapping in mappings:
                for existing in (*other.published_ports, *other.pending_removals):
                    if mapping.conflicts(existing):
                        raise PortError(f"Host port conflict with VM '{directory.name}': {mapping} and {existing}")
        current = self.configuration() if identity else PortConfiguration()
        for mapping in mappings:
            owned_pids = set()
            if identity is not None:
                for existing in (*current.published_ports, *current.pending_removals):
                    if existing.conflicts(mapping):
                        unit = self._unit(ForwardingResource(identity, existing))
                        if unit.get("ActiveState") == "active" and unit.get("MainPID", "0") != "0":
                            owned_pids.add(unit["MainPID"])
            if owned_pids:
                self._check_replacement_listeners(mapping, owned_pids)
            self._check_bind(mapping, address_only=bool(owned_pids))

    def add(self, mapping: PortMapping) -> None:
        validate_mappings((mapping,))
        with file_lock(self.settings.lock_path):
            domain = self.vm.require_domain(readonly=False)
            identity = self.identity()
            state = self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip()
            if state not in ("running", "shut off"):
                raise PortError(f"Cannot publish ports for VM in state '{state}'")
            with file_lock(self.settings.data_dir / "ports.lock"):
                configuration = self.finish_removals(self.configuration(), identity, selected=mapping)
                mappings = validate_mappings([*configuration.published_ports, mapping])
                validate_mappings([*mappings, *configuration.pending_removals])
                if mapping not in configuration.published_ports:
                    self.check_conflicts((mapping,), identity)
                    self.save(replace(configuration, published_ports=mappings), identity)
            if state == "running":
                resource = ForwardingResource(identity, mapping)
                try:
                    target = self.target(domain)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    self.deactivate(resource)
                    raise
                self._activate(resource, target)
                self._verify_target(domain, target)

    def remove(self, mapping: PortMapping) -> None:
        validate_mappings((mapping,))
        with file_lock(self.settings.lock_path), file_lock(self.settings.data_dir / "ports.lock"):
            self.vm.owned_domain(readonly=False)
            identity = self.identity()
            self.vm.check_disk(identity)
            configuration = self.configuration()
            if mapping in configuration.published_ports:
                configuration = replace(
                    configuration,
                    published_ports=tuple(item for item in configuration.published_ports if item != mapping),
                    pending_removals=(*configuration.pending_removals, mapping),
                )
                self.save(configuration, identity)
            if mapping in configuration.pending_removals:
                self.finish_removals(configuration, identity, selected=mapping)

    def statuses(self, configuration: PortConfiguration, domain: str | None, state: str, ip: str | None) -> list[PortStatus]:
        descriptions = {(port.port, port.protocol): port.description for port in configuration.exposed_ports}
        mappings = (*configuration.published_ports, *configuration.pending_removals)
        published = {(mapping.guest_port, mapping.protocol) for mapping in mappings}
        target = None
        diagnostic = ""
        if mappings and domain and state == "running":
            try:
                target = self.target(domain)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                diagnostic = str(exc)
        result = [
            PortStatus(port.port, port.protocol, port.description, "unpublished", guest_ip=target.ip if target else ip)
            for port in configuration.exposed_ports
            if (port.port, port.protocol) not in published
        ]
        if not mappings:
            return result
        identity = self.identity()
        for mapping in mappings:
            resource = ForwardingResource(identity, mapping)
            runtime_state: Literal["inactive", "active", "failed"] = "inactive"
            reason = diagnostic
            try:
                unit = self._unit(resource)
                if target and self._active(resource, target):
                    runtime_state = "active"
                elif state == "running" or unit.get("ActiveState") in ("active", "failed"):
                    runtime_state = "failed"
                    reason = reason or f"Forwarding is missing, failed or stale. Run vmf start to reconcile; inspect journalctl -u {resource.unit}."
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                runtime_state = "failed"
                reason = str(exc)
            if mapping in configuration.pending_removals:
                reason = "Removal pending. Retry vmf port remove or vmf start. " + reason
                if runtime_state != "active":
                    runtime_state = "failed"
            result.append(
                PortStatus(
                    mapping.guest_port,
                    mapping.protocol,
                    descriptions.get((mapping.guest_port, mapping.protocol), ""),
                    runtime_state,
                    mapping.host_address,
                    mapping.host_port,
                    target.ip if target else None,
                    reason,
                )
            )
        return result

    def list(self) -> list[PortStatus]:
        with file_lock(self.settings.lock_path):
            domain = self.vm.owned_domain()
            self.identity()
            state = self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() if domain else "undefined"
            ip = None
            if state == "running" and domain:
                from vm_factory.vm import GuestUnavailableError

                try:
                    ip = self.vm._ip(domain)
                except GuestUnavailableError:
                    pass
            return self.statuses(self.configuration(), domain, state, ip)
