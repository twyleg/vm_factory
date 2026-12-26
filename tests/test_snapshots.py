"""Offline snapshots through fake libvirt and temporary disk/firmware files."""

from __future__ import annotations

import errno
import json
import os
import select
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from test_vm import FakeHost

from vm_factory import CommandError, GuestUnavailableError, OwnershipError, SnapshotError, VirtualMachine, VMStatus
from vm_factory.provision import Provisioner
from vm_factory.snapshots import write_record


class SnapshotHost(FakeHost):
    def __init__(self, base: Path) -> None:
        super().__init__(base)
        self.state = "shut off"
        self.firmware = base / "firmware.fd"
        self.firmware.write_bytes(b"firmware pristine")
        self.firmware_path = Path("/var/lib/libvirt/qemu/nvram/development_VARS.fd")
        os_element = ET.SubElement(self.domain, "os", firmware="efi")
        ET.SubElement(os_element, "loader", readonly="yes", type="pflash").text = "/usr/share/edk2/x64/OVMF_CODE.fd"
        ET.SubElement(os_element, "nvram", format="raw").text = str(self.firmware_path)
        disk = self.domain.find("./devices/disk")
        assert disk is not None
        disk.set("type", "file")
        ET.SubElement(disk, "driver", name="qemu", type="qcow2")
        self.managed_save = False
        self.autostart = False
        self.libvirt_snapshot = False
        self.external_start = False
        self.transient = False
        self.fail_define = False
        self.locked = False
        self.backing_file = False
        self.before_convert: Callable[[Path, Path, bool], None] | None = None
        self.other_domain: ET.Element | None = None

    @property
    def root(self) -> Path:
        return self.vm.settings.snapshot_dir / self.identity.uuid

    @property
    def disk(self) -> Path:
        return self.vm.settings.disk_path

    def local(self, arg: object) -> Path:
        path = Path(str(arg))
        return self.firmware if path == self.firmware_path else path

    def run(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "virsh" in args:
            action = args[args.index("-c") + 2]
            if action == "dominfo":
                return self.result(
                    args,
                    f"Persistent: {'no' if self.transient else 'yes'}\nManaged save: {'yes' if self.managed_save else 'no'}\nAutostart: {'enable' if self.autostart else 'disable'}\n",
                )
            if action == "snapshot-list":
                return self.result(args, "external\n" if self.libvirt_snapshot else "")
            if action == "checkpoint-list":
                return self.result(args)
            if action == "undefine" and "--keep-nvram" in args:
                if self.external_start:
                    self.state = "running"
                    self.transient = True
                    return self.result(args)
                self.defined = False
                return self.result(args)
            if action == "define":
                if self.fail_define:
                    return self.result(args, code=1)
                self.domain = ET.parse(Path(str(args[-1]))).getroot()
                self.defined = True
                self.transient = False
                return self.result(args)
            if self.other_domain is not None:
                other_uuid = self.other_domain.findtext("uuid")
                if action == "list" and "--uuid" in args:
                    current = f"{self.identity.uuid}\n" if self.defined else ""
                    return self.result(args, f"{current}{other_uuid}\n")
                if action == "dumpxml" and other_uuid in args:
                    return self.result(args, ET.tostring(self.other_domain, encoding="unicode"))
        if args[:2] == ("sudo", "realpath"):
            return self.result(args, str(args[-1]))
        if args[:2] == ("sudo", "stat"):
            info = self.local(args[-1]).lstat()
            return self.result(args, f"{info.st_dev} {info.st_ino} {info.st_nlink} {info.st_mode:x}")
        if args[:2] == ("sudo", "sync") or args == ("sudo", "-v"):
            return self.result(args)
        if args[:2] == ("sudo", "qemu-img"):
            return self.image_command(args)
        if args[:2] == ("qemu-img", "create"):
            self.local(args[-2]).write_bytes(b"new disk")
            return self.result(args)
        return super().run(*args, **kwargs)

    def image_command(self, args: tuple[object, ...]) -> subprocess.CompletedProcess[str]:
        action = args[2]
        if action == "info":
            path = self.local(args[-1])
            if self.locked and path == self.disk:
                return self.result(args, code=1)
            fmt = "qcow2" if path.suffix == ".qcow2" else "raw"
            info = {"format": fmt, "virtual-size": 1024, "backing-filename": "base.qcow2" if self.backing_file and path == self.disk else None}
            return self.result(args, json.dumps(info))
        source = self.local(args[-2])
        target = self.local(args[-1])
        if action == "convert":
            assert not self.defined, "Storage conversion occurred while libvirt could start the VM"
            if self.before_convert is not None:
                self.before_convert(source, target, "-n" in args)
            target.write_bytes(source.read_bytes())
            return self.result(args)
        if action == "compare":
            assert source.read_bytes() == target.read_bytes()
            return self.result(args)
        raise AssertionError(args)


@pytest.fixture
def host(tmp_path: Path) -> SnapshotHost:
    return SnapshotHost(tmp_path / "snapshot VM")


def test_create_restore_repeatedly_list_and_delete(host: SnapshotHost) -> None:
    vm = host.vm
    assert vm.list_snapshots() == []
    original_inode = host.disk.stat().st_ino
    pristine = vm.create_snapshot("pristine", description="Fresh installation")
    assert pristine.description == "Fresh installation"
    assert pristine.created_at.tzinfo == timezone.utc
    assert pristine.size_bytes is not None
    assert host.defined and host.state == "shut off"
    assert (host.root / "pristine" / "disk.qcow2").stat().st_mode & 0o777 == 0o600
    host.disk.write_bytes(b"changed disk")
    host.firmware.write_bytes(b"changed firmware")
    modified = vm.create_snapshot("modified")
    vm.start()
    assert vm.status().snapshot_count == 2
    assert vm.list_snapshots() == [pristine, modified]
    vm.shutdown(wait=True)
    for _ in range(2):
        vm.restore_snapshot("pristine")
        assert host.disk.read_bytes() == b"owned disk"
        assert host.firmware.read_bytes() == b"firmware pristine"
        assert host.disk.stat().st_ino == original_inode
        assert vm.identity() == host.identity
        assert vm.start().snapshot_count == 2
        vm.shutdown(wait=True)
        vm.restore_snapshot("modified")
        assert host.disk.read_bytes() == b"changed disk"
        assert host.firmware.read_bytes() == b"changed firmware"
    vm.delete_snapshot("pristine")
    assert vm.list_snapshots() == [modified]
    assert host.disk.read_bytes() == b"changed disk"
    vm.destroy()
    assert not host.root.exists()


def test_independent_vm_snapshots_and_foreign_storage(host: SnapshotHost, tmp_path: Path) -> None:
    other = SnapshotHost(tmp_path / "other")
    host.vm.create_snapshot("pristine")
    other.vm.create_snapshot("pristine")
    host.vm.destroy()
    assert other.vm.list_snapshots()[0].name == "pristine"
    assert other.disk.exists()


@pytest.mark.parametrize("name", ["", ".", "..", "../escape", "/tmp/snap", "space name", "a/b", "x" * 64])
def test_invalid_names(host: SnapshotHost, name: str) -> None:
    for operation in (host.vm.create_snapshot, host.vm.restore_snapshot, host.vm.delete_snapshot):
        with pytest.raises(ValueError):
            operation(name)


def test_duplicate_missing_and_corrupt_metadata(host: SnapshotHost) -> None:
    vm = host.vm
    for operation in (vm.restore_snapshot, vm.delete_snapshot):
        with pytest.raises(SnapshotError):
            operation("missing")
    vm.create_snapshot("first")
    with pytest.raises(SnapshotError, match="already exists"):
        vm.create_snapshot("first")
    metadata = host.root / "first" / "metadata.json"
    data = json.loads(metadata.read_text())
    data["uuid"] = str(uuid4())
    metadata.write_text(json.dumps(data))
    with pytest.raises(SnapshotError, match="Invalid or incomplete"):
        vm.restore_snapshot("first")
    metadata.unlink()
    with pytest.raises(SnapshotError, match="metadata"):
        vm.list_snapshots()
    assert host.defined


@pytest.mark.parametrize("state", ["running", "paused", "pmsuspended", "crashed", "in shutdown"])
def test_active_domains_rejected(host: SnapshotHost, state: str) -> None:
    host.vm.create_snapshot("first")
    host.state = state
    for operation in (lambda: host.vm.create_snapshot("second"), lambda: host.vm.restore_snapshot("first"), lambda: host.vm.delete_snapshot("first")):
        with pytest.raises(SnapshotError, match="fully shut off"):
            operation()
    assert len(host.vm.list_snapshots()) == 1


@pytest.mark.parametrize("attribute", ["managed_save", "autostart", "libvirt_snapshot", "backing_file", "locked"])
def test_unsupported_states_and_locked_disk(host: SnapshotHost, attribute: str) -> None:
    setattr(host, attribute, True)
    with pytest.raises((SnapshotError, CommandError)):
        host.vm.create_snapshot("first")
    assert host.defined and not host.root.exists()


@pytest.mark.parametrize("conflict", ["missing_identity", "foreign_identity", "disk_inode", "tpm", "firmware", "other_domain", "extra_disk"])
def test_ownership_and_configuration_conflicts(host: SnapshotHost, conflict: str) -> None:
    if conflict == "missing_identity":
        host.vm.settings.identity_path.unlink()
    elif conflict == "foreign_identity":
        uuid = host.domain.find("uuid")
        assert uuid is not None
        uuid.text = str(uuid4())
    elif conflict == "disk_inode":
        host.disk.rename(host.disk.with_suffix(".old"))
        host.disk.write_bytes(b"foreign")
    elif conflict == "firmware":
        nvram = host.domain.find("./os/nvram")
        assert nvram is not None
        nvram.text = "/foreign/nvram.fd"
    elif conflict == "other_domain":
        host.other_domain = ET.fromstring(ET.tostring(host.domain))
        uuid = host.other_domain.find("uuid")
        assert uuid is not None
        uuid.text = str(uuid4())
    else:
        devices = host.domain.find("devices")
        assert devices is not None
        ET.SubElement(devices, "tpm" if conflict == "tpm" else "disk", device="disk")
    with pytest.raises((OwnershipError, SnapshotError)):
        host.vm.create_snapshot("first")
    assert host.defined
    assert not host.root.exists()


def test_snapshot_symlink_and_corrupted_image_rejected(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    image = host.root / "first" / "disk.qcow2"
    image.write_bytes(b"bad bytes!")
    with pytest.raises(SnapshotError, match="Invalid or incomplete"):
        host.vm.restore_snapshot("first")
    image.unlink()
    image.symlink_to(host.disk)
    with pytest.raises(OwnershipError):
        host.vm.delete_snapshot("first")
    assert host.disk.read_bytes() == b"owned disk"


def test_interrupted_creation_and_insufficient_space(host: SnapshotHost) -> None:
    def interrupt(source: Path, target: Path, existing: bool) -> None:
        raise KeyboardInterrupt

    host.before_convert = interrupt
    with pytest.raises(KeyboardInterrupt):
        host.vm.create_snapshot("first")
    assert not host.defined
    assert host.vm.list_snapshots() == []
    with pytest.raises(SnapshotError, match="recover"):
        host.vm.start()
    host.before_convert = None
    host.vm.recover_snapshots()
    assert host.defined and host.state == "shut off"

    def no_space(source: Path, target: Path, existing: bool) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    host.before_convert = no_space
    with pytest.raises(OSError, match="No space"):
        host.vm.create_snapshot("first")
    assert host.defined and host.vm.list_snapshots() == []
    assert not (host.root / ".operation.json").exists()


@pytest.mark.parametrize("target_name", ["disk", "firmware"])
def test_restore_write_failure_rolls_back_both_images(host: SnapshotHost, target_name: str) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"new disk")
    host.firmware.write_bytes(b"new firmware")

    def fail(source: Path, target: Path, existing: bool) -> None:
        if existing and target == getattr(host, target_name):
            host.before_convert = None
            target.write_bytes(b"partial write")
            raise OSError("write failed")

    host.before_convert = fail
    with pytest.raises(OSError, match="write failed"):
        host.vm.restore_snapshot("first")
    assert host.disk.read_bytes() == b"new disk"
    assert host.firmware.read_bytes() == b"new firmware"
    assert host.defined and not (host.root / ".operation.json").exists()


def test_interrupted_restore_reopen_and_recover(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"modified disk")
    host.firmware.write_bytes(b"modified firmware")

    def interrupt(source: Path, target: Path, existing: bool) -> None:
        if existing and target == host.firmware:
            raise KeyboardInterrupt

    host.before_convert = interrupt
    with pytest.raises(KeyboardInterrupt):
        host.vm.restore_snapshot("first")
    assert host.disk.read_bytes() == b"owned disk"
    assert not host.defined
    reopened = VirtualMachine(host.config, host.runner)
    for operation in (reopened.start, reopened.destroy, lambda: reopened.create_snapshot("second"), lambda: reopened.delete_snapshot("first")):
        with pytest.raises(SnapshotError, match="recover"):
            operation()
    host.before_convert = None
    reopened.recover_snapshots()
    assert host.disk.read_bytes() == b"modified disk"
    assert host.firmware.read_bytes() == b"modified firmware"
    assert host.defined and reopened.list_snapshots()[0].name == "first"


def test_failed_commit_metadata_rolls_back(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"modified disk")
    host.firmware.write_bytes(b"modified firmware")

    def fail_commit(path: Path, data: object) -> None:
        if isinstance(data, dict) and data.get("phase") == "committed":
            raise OSError("metadata update failed")
        write_record(path, data)

    with patch("vm_factory.snapshots.write_record", side_effect=fail_commit):
        with pytest.raises(OSError, match="metadata update failed"):
            host.vm.restore_snapshot("first")
    assert host.disk.read_bytes() == b"modified disk"
    assert host.firmware.read_bytes() == b"modified firmware"
    assert host.defined


def test_failed_rollback_retains_original_files_for_retry(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"modified disk")
    host.firmware.write_bytes(b"modified firmware")

    def fail(source: Path, target: Path, existing: bool) -> None:
        if existing and target == host.firmware:
            raise OSError("firmware inaccessible")

    host.before_convert = fail
    with pytest.raises(SnapshotError, match="recover"):
        host.vm.restore_snapshot("first")
    assert not host.defined
    assert (host.root / ".rollback" / "disk.qcow2").read_bytes() == b"modified disk"
    assert (host.root / ".rollback" / "nvram.img").read_bytes() == b"modified firmware"
    host.before_convert = None
    host.vm.recover_snapshots()
    assert host.defined
    assert host.firmware.read_bytes() == b"modified firmware"


def test_failed_define_after_commit_recovers_restored_state(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"modified disk")
    host.fail_define = True
    with pytest.raises(SnapshotError, match="recover"):
        host.vm.restore_snapshot("first")
    assert not host.defined
    assert (host.root / ".rollback").exists()
    host.fail_define = False
    host.vm.recover_snapshots()
    assert host.defined and host.disk.read_bytes() == b"owned disk"


def test_external_start_race_prevents_storage_mutation(host: SnapshotHost) -> None:
    host.external_start = True
    with pytest.raises(SnapshotError, match="recover"):
        host.vm.create_snapshot("first")
    assert host.disk.read_bytes() == b"owned disk"
    assert host.vm.list_snapshots() == []
    # The raced undefine made the active guest transient; shut it off externally.
    host.defined = False
    host.state = "shut off"
    host.vm.recover_snapshots()
    assert host.defined and not host.transient


def test_delete_and_destroy_cleanup_retry(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.vm.create_snapshot("second")
    with patch("vm_factory.snapshots.shutil.rmtree", side_effect=OSError("cleanup failed")):
        with pytest.raises(OSError, match="cleanup failed"):
            host.vm.delete_snapshot("first")
    assert [s.name for s in host.vm.list_snapshots()] == ["second"]
    host.vm.delete_snapshot("first")
    with patch("vm_factory.snapshots.shutil.rmtree", side_effect=OSError("cleanup failed")):
        with pytest.raises(OSError, match="cleanup failed"):
            host.vm.destroy()
    assert host.vm.identity() == host.identity
    host.vm.destroy()
    assert not host.root.exists() and host.vm.identity() is None


def test_replace_cleans_old_snapshots(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    with (
        patch.object(Provisioner, "check_host"),
        patch.object(Provisioner, "network"),
        patch.object(Provisioner, "download_iso", return_value=Path("iso")),
        patch.object(Provisioner, "credentials", return_value="hash"),
        patch("vm_factory.provision.autoinstall"),
        patch.object(Provisioner, "install"),
        patch.object(Provisioner, "wait", return_value="192.168.122.10"),
    ):
        host.vm.create(replace=True)
    assert not host.root.exists()
    assert host.vm.identity() != host.identity


def test_preserve_share_config_and_host_files(host: SnapshotHost, tmp_path: Path) -> None:
    project = tmp_path / "host project"
    project.mkdir()
    sentinel = project / "data"
    sentinel.write_text("original")
    host.vm.start()
    host.vm.attach_share(project)
    host.vm.shutdown(wait=True)
    host.vm.create_snapshot("first")
    host.vm.start()
    sentinel.write_text("modified host content")
    host.vm.shutdown(wait=True)
    host.vm.restore_snapshot("first")
    host.vm.start()
    assert host.vm.share_status()[0].guest_state == "mounted"
    assert sentinel.read_text() == "modified host content"
    host.vm.destroy()
    assert sentinel.read_text() == "modified host content"


def test_lifecycle_waits_for_snapshot_lock(host: SnapshotHost) -> None:
    entered = threading.Event()
    release = threading.Event()
    starting = threading.Event()

    def pause(source: Path, target: Path, existing: bool) -> None:
        entered.set()
        assert release.wait(5)

    def start_vm() -> VMStatus:
        starting.set()
        return host.vm.start()

    host.before_convert = pause
    with ThreadPoolExecutor(max_workers=2) as pool:
        create = pool.submit(host.vm.create_snapshot, "first")
        assert entered.wait(5)
        start = pool.submit(start_vm)
        try:
            assert starting.wait(5)
            with pytest.raises(TimeoutError):
                start.result(timeout=0.1)
            assert not host.defined
        finally:
            release.set()
        assert create.result(timeout=5).name == "first"
        assert start.result(timeout=5).state == "running"


def test_shutdown_timeout_and_nonblocking_default(host: SnapshotHost) -> None:
    host.state = "running"
    original = host.run

    def never_shuts_down(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "virsh" in args and "shutdown" in args:
            return host.result(args)
        return original(*args, **kwargs)

    host.runner.run.side_effect = never_shuts_down
    host.vm.shutdown()
    assert host.state == "running"
    with pytest.raises(GuestUnavailableError, match="did not shut down"):
        host.vm.shutdown(wait=True, timeout=0.01)
    assert host.state == "running"
    assert not any("destroy" in call.args for call in host.runner.run.call_args_list)


@pytest.mark.skipif(shutil.which("qemu-img") is None or shutil.which("qemu-io") is None, reason="QEMU image tools unavailable")
@pytest.mark.parametrize("firmware_format", ["raw", "qcow2"])
def test_real_qcow2_and_firmware_copy(tmp_path: Path, firmware_format: str) -> None:
    class RealImageHost(SnapshotHost):
        def image_command(self, args: tuple[object, ...]) -> subprocess.CompletedProcess[str]:
            command = [str(self.local(arg)) if isinstance(arg, Path) else str(arg) for arg in args[1:]]
            result = subprocess.run(command, capture_output=True, text=True)
            return self.result(args, result.stdout, code=result.returncode)

    host = RealImageHost(tmp_path / "real images")
    subprocess.run(["qemu-img", "create", "-f", "qcow2", str(host.disk), "4M"], check=True, capture_output=True)
    nvram = host.domain.find("./os/nvram")
    assert nvram is not None
    nvram.set("format", firmware_format)
    subprocess.run(["qemu-img", "create", "-f", firmware_format, str(host.firmware), "4M"], check=True, capture_output=True)
    subprocess.run(["qemu-io", "-f", firmware_format, "-c", "write -P 0xaa 0 64k", str(host.firmware)], check=True, capture_output=True)
    inode = host.disk.stat().st_ino
    firmware_inode = host.firmware.stat().st_ino
    subprocess.run(["qemu-io", "-f", "qcow2", "-c", "write -P 0xab 0 64k", str(host.disk)], check=True, capture_output=True)
    # An external QEMU writer must block even read-only snapshot preparation.
    with subprocess.Popen(["qemu-io", "-f", "qcow2", str(host.disk)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as writer:
        try:
            assert writer.stdout is not None
            assert select.select([writer.stdout], [], [], 5)[0]
            assert b"qemu-io>" in os.read(writer.stdout.fileno(), 1024)
            with pytest.raises(SnapshotError, match="Cannot inspect image"):
                host.vm.create_snapshot("locked")
            assert host.defined
        finally:
            writer.communicate(b"quit\n", timeout=5)
    host.vm.create_snapshot("first")
    subprocess.run(["qemu-io", "-f", "qcow2", "-c", "write -P 0xcd 64k 64k", str(host.disk)], check=True, capture_output=True)
    subprocess.run(["qemu-io", "-f", firmware_format, "-c", "write -P 0xbb 0 64k", str(host.firmware)], check=True, capture_output=True)
    host.vm.create_snapshot("second")
    host.vm.restore_snapshot("first")
    subprocess.run(["qemu-io", "-f", "qcow2", "-c", "read -P 0xab 0 64k", "-c", "read -P 0 64k 64k", str(host.disk)], check=True, capture_output=True)
    subprocess.run(["qemu-io", "-f", firmware_format, "-c", "read -P 0xaa 0 64k", str(host.firmware)], check=True, capture_output=True)
    assert host.disk.stat().st_ino == inode and host.firmware.stat().st_ino == firmware_inode
    host.vm.restore_snapshot("second")
    subprocess.run(["qemu-io", "-f", "qcow2", "-c", "read -P 0xcd 64k 64k", str(host.disk)], check=True, capture_output=True)
    subprocess.run(["qemu-io", "-f", firmware_format, "-c", "read -P 0xbb 0 64k", str(host.firmware)], check=True, capture_output=True)


def test_pending_detach_survives_snapshot_restore(host: SnapshotHost, tmp_path: Path) -> None:
    project = tmp_path / "host"
    project.mkdir()
    host.vm.start()
    host.vm.attach_share(project)
    host.fail_detach = True
    with pytest.raises(CommandError):
        host.vm.detach_share("host")
    host.vm.shutdown(wait=True)
    host.vm.create_snapshot("first")
    host.vm.restore_snapshot("first")
    host.vm.start()
    assert host.vm.share_status()[0].pending_detach
    assert not host.mounts
    host.fail_detach = False
    host.vm.detach_share("host")
    assert project.exists()


def test_virt_install_empty_cdrom_and_spice_redirection(host: SnapshotHost) -> None:
    devices = host.domain.find("devices")
    assert devices is not None
    cdrom = ET.SubElement(devices, "disk", type="file", device="cdrom")
    ET.SubElement(cdrom, "source", startupPolicy="optional")
    ET.SubElement(devices, "redirdev", bus="usb", type="spicevmc")
    host.vm.create_snapshot("first")
    assert host.vm.list_snapshots()[0].name == "first"
    # The host re-parses the persistent domain when recovering the definition.
    source = host.domain.find("./devices/disk[@device='cdrom']/source")
    assert source is not None
    source.set("file", "/installer.iso")
    with pytest.raises(SnapshotError, match="installation media"):
        host.vm.create_snapshot("second")


def test_firmware_inode_change_refuses_restore(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.firmware.rename(host.firmware.with_suffix(".old"))
    host.firmware.write_bytes(b"foreign firmware")
    with pytest.raises(SnapshotError, match="incompatible"):
        host.vm.restore_snapshot("first")
    assert host.firmware.read_bytes() == b"foreign firmware"
    assert host.defined


def test_other_domain_snapshot_reference_blocks_cleanup(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.other_domain = ET.Element("domain")
    ET.SubElement(host.other_domain, "uuid").text = str(uuid4())
    devices = ET.SubElement(host.other_domain, "devices")
    disk = ET.SubElement(devices, "disk", type="file", device="disk")
    ET.SubElement(disk, "source", file=str(host.root / "first" / "disk.qcow2"))
    with pytest.raises(OwnershipError, match="Another libvirt domain"):
        host.vm.delete_snapshot("first")
    with pytest.raises(OwnershipError, match="Another libvirt domain"):
        host.vm.destroy()
    assert (host.root / "first" / "disk.qcow2").exists()
    assert host.vm.identity() == host.identity
    host.other_domain = None
    host.vm.destroy()
    assert not host.root.exists()


def test_restore_backup_failure_leaves_current_state(host: SnapshotHost) -> None:
    host.vm.create_snapshot("first")
    host.disk.write_bytes(b"modified disk")
    host.firmware.write_bytes(b"modified firmware")

    def no_space(source: Path, target: Path, existing: bool) -> None:
        assert not existing, "Restore started without a complete rollback copy"
        raise OSError(errno.ENOSPC, "No space for rollback")

    host.before_convert = no_space
    with pytest.raises(OSError, match="No space for rollback"):
        host.vm.restore_snapshot("first")
    assert host.defined and not (host.root / ".operation.json").exists()
    assert host.disk.read_bytes() == b"modified disk"
    assert host.firmware.read_bytes() == b"modified firmware"


def test_status_observes_snapshot_count_without_mutation_lock(host: SnapshotHost) -> None:
    from vm_factory.system import file_lock

    host.vm.create_snapshot("first")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with file_lock(host.vm.settings.lock_path):
            assert pool.submit(host.vm.status).result(timeout=2).snapshot_count == 1
