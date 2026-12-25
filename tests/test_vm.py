"""Public lifecycle and share operations driven through a fake libvirt and SSH runner."""

from __future__ import annotations

import shlex
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from vm_factory import CommandError, OwnershipError, Runner, VirtualMachine, VirtualMachineConfig, list_machines
from vm_factory.settings import Identity


class FakeHost:
    def __init__(self, base: Path, name: str = "development", *, libvirt_uri: str | None = None) -> None:
        self.config = VirtualMachineConfig(name, data_dir=base, libvirt_uri=libvirt_uri)
        self.runner = Mock(spec=Runner)
        self.runner.run.side_effect = self.run
        self.vm = VirtualMachine(self.config, self.runner)
        settings = self.vm.settings
        settings.state_dir.mkdir(parents=True)
        settings.image_dir.mkdir(parents=True)
        settings.disk_path.write_bytes(b"owned disk")
        settings.ssh_key.write_text("test-key")
        info = settings.disk_path.stat()
        self.identity = Identity(str(uuid4()), settings.libvirt_uri, settings.guest_user, info.st_dev, info.st_ino)
        self.identity.save(settings.identity_path)
        self.domain = ET.Element("domain")
        ET.SubElement(self.domain, "name").text = settings.name
        ET.SubElement(self.domain, "uuid").text = self.identity.uuid
        devices = ET.SubElement(self.domain, "devices")
        disk = ET.SubElement(devices, "disk", device="disk")
        ET.SubElement(disk, "source", file=str(settings.disk_path))
        self.defined = True
        self.state = "running"
        self.mounts: dict[str, str] = {}
        self.fail_detach = False
        self.fail_attach = False
        self.fail_unmount = False
        self.fail_remove = False
        self.fail_list = False

    def result(self, args: tuple[object, ...], stdout: str = "", code: int = 0, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.CompletedProcess([], code, stdout, "")
        if code and check:
            raise CommandError([str(arg) for arg in args], result)
        return result

    def run(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        check = bool(kwargs.get("check", True))
        if "virsh" in args:
            action = args[args.index("-c") + 2]
            if action == "list":
                if self.fail_list:
                    return self.result(args, code=1, check=check)
                value = self.domain.findtext("uuid") if "--uuid" in args else self.domain.findtext("name")
                return self.result(args, f"{value}\n" if self.defined else "")
            if action == "dumpxml":
                return self.result(args, ET.tostring(self.domain, encoding="unicode"))
            if action == "domstate":
                return self.result(args, self.state)
            if action == "domifaddr":
                return self.result(args, "eth0 52:54:00:00:00:01 ipv4 192.168.122.10/24")
            if action == "shutdown" or action == "destroy":
                self.state = "shut off"
                devices = self.domain.find("devices")
                assert devices is not None
                for device in devices.findall("filesystem"):
                    devices.remove(device)
                self.mounts.clear()
            elif action == "start":
                self.state = "running"
            elif action == "undefine":
                self.defined = False
            elif action == "attach-device":
                devices = self.domain.find("devices")
                assert devices is not None
                devices.append(ET.parse(Path(str(args[-2]))).getroot())
                if self.fail_attach:
                    return self.result(args, code=1, check=check)
            elif action == "detach-device":
                if self.fail_detach:
                    return self.result(args, code=1, check=check)
                tag = ET.parse(Path(str(args[-2]))).getroot().find("target")
                devices = self.domain.find("devices")
                assert tag is not None and devices is not None
                for device in devices.findall("filesystem"):
                    target = device.find("target")
                    if target is not None and target.attrib == tag.attrib:
                        devices.remove(device)
            return self.result(args)
        if args[:2] == ("sudo", "rm"):
            if self.fail_remove:
                return self.result(args, code=1, check=check)
            Path(str(args[-1])).unlink()
            return self.result(args)
        if args[0] == "ssh":
            command = shlex.split(str(args[-1]))
            if "/usr/local/lib/vm-factory/project.py" in command:
                action, path, mount_tag = command[-3:]
                if action == "mount":
                    self.mounts[path] = mount_tag
                elif self.fail_unmount:
                    return self.result(args, code=1, check=check)
                else:
                    self.mounts.pop(path, None)
                return self.result(args)
            if command[0] == "findmnt":
                path = command[command.index("-M") + 1]
                if path in self.mounts:
                    return self.result(args, f"{self.mounts[path]} virtiofs\n")
                return self.result(args, code=1, check=check)
            if command[0] == "printf":
                return self.result(args, command[1], code=7, check=check)
            return self.result(args)
        raise AssertionError(f"Unexpected command: {args}")


@pytest.fixture
def host(tmp_path: Path) -> FakeHost:
    return FakeHost(tmp_path / "vm root")


def test_list_machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "vm root"
    running = FakeHost(data_dir, "zulu")
    stopped = FakeHost(data_dir, "alpha", libvirt_uri="qemu:///alternate")
    stopped.state = "shut off"
    undefined = FakeHost(data_dir, "pending")
    undefined.defined = False
    destroyed = FakeHost(data_dir, "destroyed")
    destroyed.vm.destroy()
    other = FakeHost(tmp_path / "other root", "other")
    (data_dir / "vms" / "linked").symlink_to(other.vm.settings.vm_dir, target_is_directory=True)
    hosts = [running, stopped, undefined]

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ("virsh", "--readonly")
        uri = args[args.index("-c") + 1]
        action = args[args.index("-c") + 2]
        connected = [host for host in hosts if host.vm.settings.libvirt_uri == uri and host.defined]
        if action == "list":
            values = [host.identity.uuid if "--uuid" in args else host.vm.settings.name for host in connected]
            values.append(str(uuid4()) if "--uuid" in args else "unrelated-domain")
            return subprocess.CompletedProcess([], 0, "\n".join(values), "")
        domain = args[args.index("-c") + 3]
        selected = next(host for host in connected if domain in (host.identity.uuid, host.vm.settings.name))
        return selected.run(*args, **kwargs)

    runner = Mock(spec=Runner)
    runner.run.side_effect = run
    machines = list_machines(data_dir=data_dir, runner=runner)
    assert [(vm.name, vm.state, vm.ip) for vm in machines] == [
        ("alpha", "shut off", None),
        ("pending", "undefined", None),
        ("zulu", "running", "192.168.122.10"),
    ]
    assert [vm.name for vm in list_machines(data_dir=data_dir, libvirt_uri="qemu:///system", runner=runner)] == ["pending", "zulu"]

    config_path = tmp_path / "config.json"
    config_path.write_text('{"data_dir": "vm root", "libvirt_uri": "qemu:///alternate"}')
    assert [vm.name for vm in list_machines(config_path=config_path, runner=runner)] == ["alpha"]
    monkeypatch.setenv("VM_FACTORY_DATA_DIR", str(tmp_path / "other root"))
    assert list_machines(config_path=config_path, runner=runner) == []
    assert [vm.name for vm in list_machines(data_dir=data_dir, config_path=config_path, runner=runner)] == ["alpha"]


def test_list_machines_empty_does_not_create_storage(tmp_path: Path) -> None:
    root = tmp_path / "unused"
    runner = Mock(spec=Runner)
    assert list_machines(data_dir=root, runner=runner) == []
    runner.run.assert_not_called()
    assert not root.exists()


def test_list_machines_reports_query_and_ownership_errors(host: FakeHost) -> None:
    host.fail_list = True
    with pytest.raises(CommandError):
        list_machines(data_dir=host.vm.settings.data_dir, runner=host.runner)
    host.fail_list = False
    uuid = host.domain.find("uuid")
    assert uuid is not None
    uuid.text = str(uuid4())
    with pytest.raises(OwnershipError, match="belongs to another VM"):
        list_machines(data_dir=host.vm.settings.data_dir, runner=host.runner)
    host.vm.settings.identity_path.write_text("invalid JSON")
    with pytest.raises(OwnershipError, match="Invalid VM identity"):
        list_machines(data_dir=host.vm.settings.data_dir, runner=host.runner)


def test_public_lifecycle_and_ssh_argument_boundaries(host: FakeHost) -> None:
    vm = VirtualMachine(host.config, host.runner)
    assert vm.status().state == "running"
    assert vm.ip() == "192.168.122.10"
    argument = "hello world; $(false) 'quoted'"
    result = vm.execute(["printf", argument, ""], timeout=10)
    assert result.stdout == argument
    assert result.returncode == 7
    assert shlex.split(host.runner.run.call_args.args[-1]) == ["printf", argument, ""]
    assert vm.wait_ready(5) == "192.168.122.10"
    vm.shutdown()
    assert vm.status().state == "shut off"
    assert vm.start().state == "running"
    vm.destroy()
    assert vm.status().state == "undefined"
    assert not vm.settings.disk_path.exists()
    assert vm.settings.ssh_key.exists()


def test_refuse_unrelated_domain_even_on_destroy(host: FakeHost) -> None:
    uuid = host.domain.find("uuid")
    assert uuid is not None
    uuid.text = str(uuid4())
    with pytest.raises(OwnershipError, match="another VM"):
        host.vm.destroy()
    assert host.vm.settings.disk_path.is_file()
    assert host.defined


def test_untracked_disk_and_failed_libvirt_query(host: FakeHost) -> None:
    host.defined = False
    host.vm.settings.identity_path.unlink()
    with pytest.raises(OwnershipError, match="ownership of disk"):
        host.vm.destroy()
    host.fail_list = True
    with pytest.raises(CommandError):
        host.vm.destroy()
    assert host.vm.settings.disk_path.exists()


def test_swapped_disk_is_never_deleted(host: FakeHost) -> None:
    disk = host.vm.settings.disk_path
    disk.rename(disk.with_suffix(".old"))
    disk.write_text("unrelated")
    with pytest.raises(OwnershipError):
        host.vm.destroy()
    assert disk.read_text() == "unrelated"
    assert host.defined


def test_partial_disk_cleanup_retries(host: FakeHost) -> None:
    host.fail_remove = True
    with pytest.raises(CommandError):
        host.vm.destroy()
    assert not host.defined
    assert host.vm.settings.identity_path.exists()
    host.fail_remove = False
    host.vm.destroy()
    assert not host.vm.settings.identity_path.exists()


def test_multiple_shares_spaces_restart_and_host_data_survival(host: FakeHost, tmp_path: Path) -> None:
    project = tmp_path / "host project"
    project.mkdir()
    sentinel = project / "sentinel"
    sentinel.write_text("preserve")
    other = tmp_path / "other"
    other.mkdir()
    vm = host.vm
    assert vm.attach_share(project, "work space").guest_state == "mounted"
    vm.attach_share(other)
    vm.attach_share(project, "work space")
    assert len(vm.share_status()) == 2
    assert all(share.guest_state == "mounted" for share in vm.share_status())
    with pytest.raises(ValueError, match="already used"):
        vm.attach_share(tmp_path, "work space")
    vm.shutdown()
    vm = VirtualMachine(host.config, host.runner)
    vm.start()
    assert len(host.mounts) == 2
    vm.detach_share("work space")
    assert sentinel.read_text() == "preserve"
    vm.attach_share(project, "work space")
    vm.destroy()
    assert sentinel.read_text() == "preserve"
    assert other.is_dir()
    assert not any("umount" in call.args for call in host.runner.run.call_args_list)


def test_failed_share_attach_and_detach_are_recoverable(host: FakeHost, tmp_path: Path) -> None:
    project = tmp_path / "host"
    project.mkdir()
    sentinel = project / "data"
    sentinel.write_text("keep")
    host.fail_attach = True
    with pytest.raises(CommandError):
        host.vm.attach_share(project)
    host.fail_attach = False
    vm = VirtualMachine(host.config, host.runner)
    vm.attach_share(project)
    host.fail_detach = True
    with pytest.raises(CommandError):
        vm.detach_share("host")
    assert vm.share_status()[0].pending_detach
    with pytest.raises(RuntimeError, match="Detach is incomplete"):
        vm.attach_share(project)
    host.fail_detach = False
    vm.detach_share("host")
    assert not vm.share_status()
    assert sentinel.read_text() == "keep"


def test_cleanup_failure_retains_identity(host: FakeHost, tmp_path: Path) -> None:
    host.vm.attach_share(tmp_path)
    with patch("vm_factory.shares.Shares.remove", side_effect=OSError("interrupted")):
        with pytest.raises(OSError):
            host.vm.destroy()
    assert host.vm.settings.identity_path.exists()
    assert host.vm.settings.disk_path.exists()
    host.vm.destroy()
    assert tmp_path.exists()


def test_ip_falls_back_to_matching_network_lease(host: FakeHost) -> None:
    with patch.object(host.vm, "virsh") as virsh:
        virsh.side_effect = [
            subprocess.CompletedProcess([], 1, "", ""),
            subprocess.CompletedProcess([], 0, "vnet0 network custom virtio 52:54:00:00:00:01\n", ""),
            subprocess.CompletedProcess(
                [], 0, "2026-01-01 01:00:00 52:54:00:00:00:02 ipv4 192.168.10.2/24\n2026-01-01 01:00:00 52:54:00:00:00:01 ipv4 192.168.10.3/24", ""
            ),
        ]
        assert host.vm._ip(host.identity.uuid) == "192.168.10.3"
        assert virsh.call_args.args == ("net-dhcp-leases", "custom")
