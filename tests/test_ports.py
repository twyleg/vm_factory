"""Public port workflows using disposable state and simulated systemd/nftables."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import socket
import subprocess
import threading
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from test_vm import FakeHost

from vm_factory import CommandError, ExposedPort, GuestUnavailableError, OwnershipError, PortError, PortMapping, VirtualMachine, VirtualMachineConfig, VMStatus
from vm_factory.main import Application
from vm_factory.port_config import PortConfiguration
from vm_factory.port_proxy import proxy
from vm_factory.ports import ForwardingResource, Ports
from vm_factory.provision import Provisioner
from vm_factory.settings import Identity


class PortHost(FakeHost):
    def __init__(self, base: Path, name: str = "development") -> None:
        super().__init__(base, name)
        devices = self.domain.find("devices")
        assert devices is not None
        interface = ET.SubElement(devices, "interface", type="network")
        ET.SubElement(interface, "mac", address="52:54:00:00:00:01")
        ET.SubElement(interface, "source", network="default")
        ET.SubElement(interface, "target", dev="vnet0")
        self.units: dict[str, str] = {}
        self.tables: dict[tuple[str, str], str] = {}
        self.guards: dict[tuple[str, str], list[dict[str, object]]] = {}
        self.ip_address = "192.168.122.10"
        self.agent_address = self.ip_address
        self.fail_agent = False
        self.tap_index = 12
        self.fail_bind = False
        self.listeners = ""
        self.fail_start_port = 0
        self.fail_stop = False
        self.stop_timeout = False
        self.activations = 0
        self.other_lease = ""
        self.other_agent = "docker0 52:54:00:00:00:02 ipv4 172.17.0.1/16\n"

    def run(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        check = bool(kwargs.get("check", True))
        if "virsh" in args:
            action = args[args.index("-c") + 2]
            if action == "domifaddr":
                return self.result(args, self.other_agent + f"eth0 52:54:00:00:00:01 ipv4 {self.agent_address}/24", int(self.fail_agent), check)
            if action == "domiflist":
                return self.result(args, "vnet0 network default virtio 52:54:00:00:00:01")
            if action == "net-dhcp-leases":
                return self.result(args, f"2027-01-01 01:00:00 52:54:00:00:00:01 ipv4 {self.ip_address}/24\n" + self.other_lease)
            if action == "net-dumpxml":
                return self.result(args, '<network><forward mode="nat"/><bridge name="virbr0"/><ip address="192.168.122.1" netmask="255.255.255.0"/></network>')
            return super().run(*args, **kwargs)
        if args[:4] == ("ip", "-j", "link", "show"):
            if args[-1] == "virbr0":
                return self.result(args, json.dumps([{"ifname": "virbr0", "ifindex": 10}]))
            return self.result(args, json.dumps([{"ifname": "vnet0", "ifindex": self.tap_index, "master": "virbr0"}]))
        if args[:4] == ("ip", "-j", "-4", "address"):
            return self.result(args, json.dumps([{"addr_info": [{"local": "127.0.0.1"}, {"local": "192.168.1.100"}]}]))
        if args[:2] == ("systemctl", "show"):
            name = str(args[2])
            if name in self.units:
                return self.result(args, f"LoadState=loaded\nActiveState=active\nMainPID=123\nDescription={self.units[name]}\n")
            return self.result(args, "LoadState=not-found\nActiveState=inactive\n", 1, check)
        if args[:3] == ("sudo", "systemctl", "stop"):
            if self.stop_timeout:
                timeout = kwargs["timeout"]
                assert isinstance(timeout, float) and 0 < timeout <= 1
                raise subprocess.TimeoutExpired("systemctl stop", timeout)
            if self.fail_stop:
                return self.result(args, code=1, check=check)
            self.units.pop(str(args[3]), None)
            return self.result(args)
        if args[:5] == ("sudo", "nft", "-j", "list", "tables"):
            return self.result(args, json.dumps({"nftables": [{"table": {"family": family, "name": name}} for family, name in self.tables]}))
        if args[:5] == ("sudo", "nft", "-j", "list", "table"):
            records = json.loads(json.dumps(self.guards[str(args[5]), str(args[6])]))
            for handle, record in enumerate(records, 1):
                entry = next(iter(record.values()))
                entry["handle"] = handle
                for expression in entry.get("expr", []):
                    match = expression.get("match", {})
                    if match.get("left") == {"meta": {"key": "oif"}}:
                        names = {10: "virbr0", self.tap_index: "vnet0"}
                        match["right"] = names.get(match["right"], str(match["right"]))
            return self.result(args, json.dumps({"nftables": records}))
        if args[:2] == ("sudo", "ss"):
            return self.result(args, self.listeners)
        if args[:4] == ("sudo", "nft", "list", "table"):
            return self.result(args, f'table {args[4]} {args[5]} {{\n comment "{self.tables[str(args[4]), str(args[5])]}"\n}}')
        if args[:5] == ("sudo", "nft", "-j", "-f", "-"):
            for command in json.loads(str(kwargs["input"]))["nftables"]:
                if "create" in command:
                    table = command["create"]["table"]
                    key = (table["family"], table["name"])
                    assert key not in self.tables
                    self.tables[key] = table["comment"]
                    self.guards[key] = []
                else:
                    record = command["add"]
                    entry = next(iter(record.values()))
                    self.guards[entry["family"], entry["table"]].append(record)
            return self.result(args)
        if args[:4] == ("sudo", "nft", "-f", "-"):
            commands = str(kwargs["input"])
            for family, name in re.findall(r"delete table (\w+) (\w+)", commands):
                del self.tables[family, name]
                del self.guards[family, name]
            return self.result(args)
        if args[:2] == ("sudo", "systemd-run"):
            if args[-4] == self.fail_start_port:
                return self.result(args, code=1, check=check)
            unit = next(str(arg).removeprefix("--unit=") for arg in args if str(arg).startswith("--unit="))
            description = next(str(arg).removeprefix("--description=") for arg in args if str(arg).startswith("--description="))
            assert unit not in self.units
            assert len([table for family, table in self.tables if table + ".service" == unit]) == 2
            assert f"--property=BindsTo=sys-subsystem-net-devices-vnet0.device" in args
            self.units[unit] = description
            self.activations += 1
            return self.result(args)
        if args == ("sudo", "-v"):
            return self.result(args)
        if args[:2] == ("sudo", "/usr/bin/python3"):
            return self.result(args, code=int(self.fail_bind), check=check)
        if args[0] == "systemd-escape":
            return self.result(args, "sys-subsystem-net-devices-vnet0.device\n")
        if args[0] == "systemd-run" or args[:2] == ("systemctl", "list-units"):
            return self.result(args)
        return super().run(*args, **kwargs)


@pytest.fixture
def host(tmp_path: Path) -> PortHost:
    return PortHost(tmp_path)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("8080:80", PortMapping("127.0.0.1", 8080, 80)),
        ("192.168.1.100:8765:8765/tcp", PortMapping("192.168.1.100", 8765, 8765)),
        ("0.0.0.0:65535:1", PortMapping("0.0.0.0", 65535, 1)),
    ],
)
def test_parse(text: str, expected: PortMapping) -> None:
    assert PortMapping.parse(text) == expected
    assert PortMapping.parse(str(expected)) == expected


@pytest.mark.parametrize(
    "text", ["8080", "8080:", ":80", "-1:80", "0:80", "70000:80", "8080:70000", "8080:80/udp", "8080:80/", "invalid:8080:80", "::1:8080:80", "1:2:3:4"]
)
def test_invalid_mapping(text: str) -> None:
    with pytest.raises(ValueError):
        PortMapping.parse(text)


@pytest.mark.parametrize(
    "entry",
    [
        {"port": 0},
        {"port": 65536},
        {"port": "80"},
        {"port": True},
        {"port": 80, "protocol": "udp"},
        {"port": 80, "host_address": "0.0.0.0"},
        {"port": 80, "description": 1},
        {},
    ],
)
def test_invalid_recipe_exposed_ports(tmp_path: Path, entry: dict[str, object]) -> None:
    (tmp_path / "recipe.json").write_text(json.dumps({"exposed_ports": [entry]}))
    with pytest.raises(ValueError):
        VirtualMachine(VirtualMachineConfig("dev", recipe=tmp_path))


def test_recipe_resolution_and_precedence(tmp_path: Path) -> None:
    (tmp_path / "recipe.json").write_text(json.dumps({"exposed_ports": [{"port": 8080, "description": "web"}, {"port": 8765}]}))
    config = VirtualMachineConfig("dev", recipe=tmp_path, data_dir=tmp_path)
    assert VirtualMachine(config).settings.ports == PortConfiguration((ExposedPort(8080, description="web"), ExposedPort(8765)))
    default = VirtualMachine(VirtualMachineConfig("dev", recipe=tmp_path, publish_exposed=True, data_dir=tmp_path)).settings.ports
    assert default.published_ports == (PortMapping.parse("8080:8080"), PortMapping.parse("8765:8765"))
    manual = PortMapping.parse("9000:8765")
    ssh = PortMapping.parse("192.168.1.100:8765:22")
    resolved = VirtualMachine(
        VirtualMachineConfig(
            "dev", recipe=tmp_path, data_dir=tmp_path, publish_exposed=True, publish_address="192.168.1.100", published_ports=[manual, manual, ssh]
        )
    ).settings.ports
    assert resolved.published_ports == (PortMapping.parse("192.168.1.100:8080:8080"), manual, ssh)
    assert resolved.exposed_ports == default.exposed_ports
    with pytest.raises(ValueError, match="requires publish_exposed"):
        VirtualMachine(VirtualMachineConfig("dev", recipe=tmp_path, publish_address="0.0.0.0"))
    with pytest.raises(ValueError, match="requires a recipe"):
        VirtualMachine(VirtualMachineConfig("dev", publish_exposed=True))
    with pytest.raises(ValueError, match="Conflicting"):
        VirtualMachine(VirtualMachineConfig("dev", published_ports=[PortMapping.parse("0.0.0.0:8080:80"), PortMapping.parse("8080:81")]))
    (tmp_path / "recipe.json").write_text('{"exposed_ports": [{"port": 80}, {"port": 80, "protocol": "tcp"}]}')
    with pytest.raises(ValueError, match="Duplicate"):
        VirtualMachine(config)
    (tmp_path / "recipe.json").write_text('{"publish_exposed": true}')
    with pytest.raises(ValueError):
        VirtualMachine(config)


def test_running_add_remove_restart_and_exposed_metadata(host: PortHost) -> None:
    vm = host.vm
    ports = Ports(vm)
    ports.save(PortConfiguration((ExposedPort(80, description="web"), ExposedPort(443))), host.identity)
    web = PortMapping.parse("8080:80")
    ssh = PortMapping.parse("2222:22")
    assert [port.state for port in vm.list_ports()] == ["unpublished", "unpublished"]
    assert vm.ip() == host.ip_address
    with patch.object(vm, "wait_ready", side_effect=AssertionError("Running VM port addition requires no SSH readiness check")):
        vm.add_port(web)
    vm.add_port(web)
    vm.add_port(ssh)
    assert host.activations == 2
    assert vm.status().active_port_count == 2
    assert all(port.guest_ip == host.ip_address for port in vm.list_ports())
    assert [(port.guest_port, port.state, port.description) for port in vm.list_ports()] == [
        (443, "unpublished", ""),
        (80, "active", "web"),
        (22, "active", ""),
    ]
    vm.remove_port(web)
    assert len(host.units) == 1
    assert [(port.guest_port, port.state) for port in vm.list_ports()] == [(80, "unpublished"), (443, "unpublished"), (22, "active")]
    vm.shutdown()
    assert not host.units and not host.tables
    assert vm.list_ports()[-1].state == "inactive"
    host.ip_address = host.agent_address = "192.168.122.11"
    host.tap_index = 13
    vm = VirtualMachine(host.config, host.runner)
    vm.start()
    assert vm.list_ports()[-1].guest_ip == host.ip_address
    assert vm.list_ports()[-1].state == "active"
    assert host.activations == 3
    vm.start()
    assert host.activations == 3
    vm.destroy()
    assert not host.units and not host.tables
    assert not ports.path.exists()


def test_stopped_vm_and_guest_initiated_shutdown(host: PortHost) -> None:
    host.state = "shut off"
    mapping = PortMapping.parse("0.0.0.0:8080:80")
    host.vm.add_port(mapping)
    assert not host.units
    assert host.vm.list_ports()[0].state == "inactive"
    host.vm.start()
    assert host.vm.list_ports()[0].state == "active"
    # The device dependency stops the service independently of VM Factory.
    host.state = "shut off"
    host.units.clear()
    assert host.vm.list_ports()[0].state == "inactive"
    assert host.tables
    host.tap_index += 1
    host.vm.start()
    assert host.vm.list_ports()[0].state == "active"
    assert host.activations == 2


def test_stale_ip_and_unverified_target_fail_closed(host: PortHost) -> None:
    mapping = PortMapping.parse("8080:80")
    host.vm.add_port(mapping)
    resource = ForwardingResource(host.identity, mapping)
    target = Ports(host.vm).target(host.identity.uuid)
    guard = resource.rules(target)
    for family, index in (("inet", target.bridge_index), ("bridge", target.tap_index)):
        assert {"match": {"op": "!=", "left": {"meta": {"key": "oif"}}, "right": index}} in [
            expression
            for record in json.loads(guard)["nftables"]
            if "add" in record and "rule" in record["add"] and record["add"]["rule"]["family"] == family
            for expression in record["add"]["rule"]["expr"]
        ]
    host.ip_address = host.agent_address = "192.168.122.11"
    assert host.vm.list_ports()[0].state == "failed"
    host.vm.start()
    assert host.vm.list_ports()[0].state == "active"
    host.agent_address = "192.168.122.12"
    assert host.vm.list_ports()[0].state == "failed"
    assert host.vm.list_ports()[0].guest_ip is None
    with pytest.raises(PortError, match="does not match"):
        host.vm.start()
    assert not host.units and not host.tables
    host.fail_agent = True
    assert Ports(host.vm).target(host.identity.uuid).ip == host.ip_address
    host.other_lease = f"2027-01-01 01:00:00 52:54:00:00:00:02 ipv4 {host.ip_address}/24"
    with pytest.raises(PortError, match="unique IPv4"):
        Ports(host.vm).target(host.identity.uuid)


def test_changed_guard_is_failed_and_reconciled(host: PortHost) -> None:
    mapping = PortMapping.parse("8080:80")
    host.vm.add_port(mapping)
    resource = ForwardingResource(host.identity, mapping)
    # A rule with a different destination has the same number of records but
    # cannot prove forwarding to the intended interface.
    key = ("bridge", resource.name)
    host.guards[key] = json.loads(json.dumps(host.guards[key]).replace("52:54:00:00:00:01", "52:54:00:00:00:02"))
    assert host.vm.list_ports()[0].state == "failed"
    host.vm.start()
    assert host.activations == 2
    assert host.vm.list_ports()[0].state == "active"


def test_shutdown_timeout_includes_port_cleanup(host: PortHost) -> None:
    mapping = PortMapping.parse("8080:80")
    host.vm.add_port(mapping)
    host.stop_timeout = True
    with pytest.raises(GuestUnavailableError, match="did not shut down within 1 seconds"):
        host.vm.shutdown(wait=True, timeout=1)
    assert host.state == "running"
    assert Ports(host.vm).configuration().published_ports == (mapping,)
    host.stop_timeout = False
    host.vm.shutdown(wait=True, timeout=1)
    assert host.state == "shut off"
    assert not host.units and not host.tables


def test_conflicts_and_unavailable_addresses(host: PortHost) -> None:
    host.state = "shut off"
    host.vm.add_port(PortMapping.parse("0.0.0.0:8080:80"))
    second = PortHost(host.vm.settings.data_dir, "worker-two")
    second.state = "shut off"
    with pytest.raises(PortError, match="Host port conflict"):
        second.vm.add_port(PortMapping.parse("192.168.1.100:8080:81"))
    with pytest.raises(PortError, match="unavailable"):
        second.vm.add_port(PortMapping.parse("192.168.1.101:8081:81"))
    second.fail_bind = True
    with pytest.raises(PortError, match="Cannot bind"):
        second.vm.add_port(PortMapping.parse("8081:81"))
    assert not Ports(second.vm).path.exists()
    second.fail_bind = False
    second.vm.add_port(PortMapping.parse("8081:81"))
    assert len(second.vm.list_ports()) == 1


def test_partial_activation_and_cleanup_recovery(host: PortHost) -> None:
    host.state = "shut off"
    first, second = PortMapping.parse("8080:80"), PortMapping.parse("8443:443")
    host.vm.add_port(first)
    host.vm.add_port(second)
    host.fail_start_port = second.host_port
    with pytest.raises(PortError, match="Cannot activate"):
        host.vm.start()
    assert host.state == "running"
    assert not host.units and not host.tables
    assert all(port.state == "failed" for port in host.vm.list_ports())
    host.fail_start_port = 0
    host.vm.start()
    host.fail_stop = True
    with pytest.raises(CommandError, match="systemctl failed"):
        host.vm.remove_port(first)
    config = Ports(host.vm).configuration()
    assert config.pending_removals == (first,)
    assert config.published_ports == (second,)
    assert host.vm.settings.identity_path.exists()
    with pytest.raises(PortError, match="cleanup incomplete"):
        host.vm.destroy()
    assert host.defined
    host.fail_stop = False
    host.vm.start()
    assert Ports(host.vm).configuration().pending_removals == ()
    assert [port.host_port for port in host.vm.list_ports()] == [second.host_port]
    host.vm.destroy()
    assert not host.units and not host.tables


def test_refuse_unrelated_service_and_invalid_persistence(host: PortHost) -> None:
    mapping = PortMapping.parse("8080:80")
    host.vm.add_port(mapping)
    resource = ForwardingResource(host.identity, mapping)
    host.units[resource.unit] = "Unrelated service"
    with pytest.raises(OwnershipError, match="unrelated systemd"):
        host.vm.remove_port(mapping)
    assert host.units[resource.unit] == "Unrelated service"
    host.vm.settings.state_dir.joinpath("ports.json").write_text('{"uuid":"other","published_ports":[],"exposed_ports":[]}')
    with pytest.raises(OwnershipError, match="Invalid port configuration"):
        host.vm.destroy()
    assert host.defined


def test_concurrent_conflict_reservations(tmp_path: Path) -> None:
    first, second = PortHost(tmp_path, "one"), PortHost(tmp_path, "two")
    first.state = second.state = "shut off"
    mapping = PortMapping.parse("8080:80")
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def add(host: PortHost) -> None:
        barrier.wait()
        try:
            host.vm.add_port(mapping)
        except PortError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(host,)) for host in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert len(errors) == 1
    assert "Host port conflict" in str(errors[0])
    assert sum(Ports(host.vm).path.exists() for host in (first, second)) == 1


def test_cli_dispatch() -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        vm.return_value.create.return_value = VMStatus("dev", "running", None, "vmuser", Path("."))
        assert Application().start(["create", "dev", "-p", "8080:80", "--publish", "2222:22", "--publish-exposed", "--publish-address", "0.0.0.0"]) == 0
        config = vm.call_args.args[0]
        assert config.publish_exposed and config.publish_address == "0.0.0.0"
        assert config.published_ports == [PortMapping.parse("8080:80"), PortMapping.parse("2222:22")]
        for action in ("add", "remove"):
            assert Application().start(["port", action, "dev", "8080:80"]) == 0
            getattr(vm.return_value, action + "_port").assert_called_once_with(PortMapping.parse("8080:80"))
        vm.return_value.list_ports.return_value = []
        assert Application().start(["port", "list", "dev"]) == 0


def test_proxy_bidirectional_persistent_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real TCP relay is exercised over disposable loopback listeners. Only
    # the privileged Linux socket-mark operation is substituted.
    original_setsockopt = socket.socket.setsockopt
    marks: list[int] = []

    def setsockopt(sock: socket.socket, level: int, option: int, value: int) -> None:
        if option == socket.SO_MARK:
            marks.append(value)
        else:
            original_setsockopt(sock, level, option, value)

    monkeypatch.setattr(socket.socket, "setsockopt", setsockopt)

    async def run() -> None:
        async def guest(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                key = next(line.split(b":", 1)[1].strip() for line in request.splitlines() if line.startswith(b"Sec-WebSocket-Key:"))
                accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                await writer.drain()
                while not reader.at_eof():
                    header = await reader.read(2)
                    if not header:
                        break
                    assert len(header) == 2 and header[1] & 0x80
                    length = header[1] & 0x7F
                    mask = await reader.readexactly(4)
                    encoded = await reader.readexactly(length)
                    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(encoded))
                    writer.write(bytes([header[0], length]) + payload)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(guest, "127.0.0.1", 0) as guest_server:
            port = guest_server.sockets[0].getsockname()[1]

            async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                await proxy(reader, writer, "127.0.0.1", port, 123)

            async with await asyncio.start_server(accept, "127.0.0.1", 0) as host_server:
                reader, writer = await asyncio.open_connection("127.0.0.1", host_server.sockets[0].getsockname()[1])
                try:
                    writer.write(
                        b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
                    )
                    await writer.drain()
                    response = await reader.readuntil(b"\r\n\r\n")
                    assert response.startswith(b"HTTP/1.1 101")
                    assert b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in response
                    for opcode, payload in ((0x81, b"hello"), (0x82, b"\x00\x01\xff")):
                        await asyncio.sleep(0.02)
                        mask = b"abcd"
                        encoded = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
                        writer.write(bytes([opcode, 0x80 | len(payload)]) + mask + encoded)
                        await writer.drain()
                        assert await reader.readexactly(2 + len(payload)) == bytes([opcode, len(payload)]) + payload
                    writer.write_eof()
                    assert await reader.read() == b""
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(asyncio.wait_for(run(), 5))
    assert marks == [123]


@pytest.mark.parametrize("publish", [False, True])
@pytest.mark.parametrize("replace_existing", [False, True])
def test_creation_persists_recipe_before_installation(host: PortHost, tmp_path: Path, publish: bool, replace_existing: bool) -> None:
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    recipe_file = recipe / "recipe.json"
    recipe_file.write_text('{"exposed_ports": [{"port": 80, "description": "web"}]}')
    previous_mapping = PortMapping.parse("9443:443")
    previous_identity = host.identity
    if replace_existing:
        Ports(host.vm).save(PortConfiguration((ExposedPort(443),)), previous_identity)
        host.vm.add_port(previous_mapping)
    else:
        host.defined = False
        host.vm.settings.identity_path.unlink()
        host.vm.settings.disk_path.unlink()
    vm = VirtualMachine(replace(host.config, recipe=recipe, publish_exposed=publish), host.runner)
    vm.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 test-key")
    p = Provisioner(vm)

    def reserve(identity: Identity) -> Identity:
        assert Ports(vm).configuration().exposed_ports == (ExposedPort(80, description="web"),)
        assert not host.units
        vm.settings.disk_path.write_bytes(b"disk")
        info = vm.settings.disk_path.stat()
        owned = replace(identity, disk_device=info.st_dev, disk_inode=info.st_ino)
        owned.save(vm.settings.identity_path)
        return owned

    def install(iso: Path, identity: Identity) -> None:
        assert not host.units
        uuid_node = host.domain.find("uuid")
        assert uuid_node is not None
        uuid_node.text = identity.uuid
        host.identity = identity
        host.defined = True
        host.state = "running"

    with (
        patch.object(p, "check_host"),
        patch.object(p, "network"),
        patch.object(p, "download_iso", return_value=tmp_path / "iso"),
        patch.object(p, "reserve_disk", side_effect=reserve),
        patch.object(p, "credentials", return_value="$6$hash"),
        patch.object(p, "install", side_effect=install),
        patch.object(p, "wait", return_value=host.ip_address),
    ):
        status = p.create(replace=replace_existing)
    assert host.identity.uuid != previous_identity.uuid
    assert ForwardingResource(previous_identity, previous_mapping).unit not in host.units
    assert all(name != ForwardingResource(previous_identity, previous_mapping).name for _, name in host.tables)
    assert status.exposed_port_count == 1
    assert status.configured_port_count == int(publish)
    assert status.active_port_count == int(publish)
    recipe_file.write_text('{"exposed_ports": [{"port": 443}]}')
    reopened = VirtualMachine(host.config, host.runner)
    assert reopened.list_ports()[0].guest_port == 80
    recipe_file.unlink()
    recipe.rmdir()
    reopened.shutdown()
    reopened.start()
    assert reopened.list_ports()[0].description == "web"
    assert reopened.list_ports()[0].state == ("active" if publish else "unpublished")
    if publish:
        reopened.remove_port(PortMapping.parse("80:80"))
        reopened.shutdown()
        reopened.start()
        assert reopened.list_ports()[0].state == "unpublished"


def test_replacement_conflict_preserves_owned_vm(host: PortHost, tmp_path: Path) -> None:
    sentinel = host.vm.settings.snapshot_dir / "existing"
    sentinel.mkdir(parents=True)
    (sentinel / "sentinel").write_text("preserve")
    vm = VirtualMachine(replace(host.config, published_ports=[PortMapping.parse("8080:80")]), host.runner)
    p = Provisioner(vm)
    host.fail_bind = True
    with (
        patch.object(p, "check_host"),
        patch.object(p, "network"),
        patch.object(p, "download_iso", return_value=tmp_path / "iso"),
        pytest.raises(PortError, match="Cannot bind"),
    ):
        p.create(replace=True)
    assert host.defined and vm.identity() == host.identity
    assert vm.settings.disk_path.read_bytes() == b"owned disk"
    assert (sentinel / "sentinel").read_text() == "preserve"


def test_snapshot_restore_preserves_ports(tmp_path: Path) -> None:
    from test_snapshots import SnapshotHost

    host = SnapshotHost(tmp_path)

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("systemctl", "show"):
            return host.result(args, "LoadState=not-found\nActiveState=inactive\n", 1, check=False)
        if args[:5] == ("sudo", "nft", "-j", "list", "tables"):
            return host.result(args, '{"nftables":[]}')
        return host.run(*args, **kwargs)

    host.runner.run.side_effect = run
    ports = Ports(host.vm)
    # Exposed metadata and desired mappings are stored outside snapshot images.
    initial = PortConfiguration((ExposedPort(80, description="web"),), (PortMapping.parse("8080:80"),))
    ports.save(initial, host.identity)
    host.vm.create_snapshot("pristine")
    updated = PortConfiguration((ExposedPort(80, description="web"), ExposedPort(443, description="TLS")), (PortMapping.parse("8443:443"),))
    ports.save(updated, host.identity)
    host.vm.restore_snapshot("pristine")
    assert ports.configuration() == updated


def test_replacement_wildcard_detects_unrelated_listener(host: PortHost) -> None:
    mapping = PortMapping.parse("8080:80")
    host.vm.add_port(mapping)
    host.listeners = (
        'LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("python",pid=123,fd=5))\n'
        'LISTEN 0 128 192.168.1.100:8080 0.0.0.0:* users:(("unrelated",pid=456,fd=5))\n'
    )
    with pytest.raises(PortError, match="unrelated listener"):
        Ports(host.vm).check_conflicts((PortMapping.parse("0.0.0.0:8080:80"),), host.identity)
    assert host.vm.list_ports()[0].state == "active"
