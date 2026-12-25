from pathlib import Path
from unittest.mock import patch

import pytest

from vm_factory import VMStatus
from vm_factory.main import Application


@pytest.mark.parametrize("args", [["--version"], ["--help"], ["create", "--help"], ["list", "--help"], ["share", "attach", "--help"]])
def test_help_without_libvirt(args: list[str]) -> None:
    with patch("vm_factory.main.VirtualMachine") as vm, patch("vm_factory.main.list_machines") as inventory:
        assert Application().start(args) == 0
        vm.assert_not_called()
        inventory.assert_not_called()


def test_create_dispatch(tmp_path: Path) -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        vm.return_value.create.return_value = VMStatus("development", "running", "192.168.122.10", "vmuser", tmp_path)
        assert Application().start(["--data-dir", str(tmp_path), "create", "development", "--memory-mb", "8192", "--vcpus", "4", "--disk-size-gb", "50"]) == 0
        config = vm.call_args.args[0]
        assert config.data_dir == tmp_path
        assert config.name == "development"
        assert (config.memory_mb, config.vcpus, config.disk_size_gb) == (8192, 4, 50)
        vm.return_value.create.assert_called_once_with(replace=False, install_host_packages=False)


def test_list_dispatch_and_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path = tmp_path / "config.json"
    with patch("vm_factory.main.list_machines") as inventory:
        inventory.return_value = [
            VMStatus("alpha", "shut off", None, "vmuser", tmp_path, 2),
            VMStatus("beta", "running", "192.168.122.10", "vmuser", tmp_path),
        ]
        assert Application().start(["--config", str(config_path), "list", "--data-dir", str(tmp_path), "--libvirt-uri", "qemu:///system"]) == 0
        inventory.assert_called_once_with(data_dir=tmp_path, libvirt_uri="qemu:///system", resource_dir=None, config_path=config_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["NAME", "STATE", "IP", "SNAPSHOTS"]
    assert lines[1].split() == ["alpha", "shut", "off", "unavailable", "2"]
    assert lines[2].split() == ["beta", "running", "192.168.122.10", "0"]


def test_list_empty_and_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert Application().start(["list", "--data-dir", str(tmp_path)]) == 0
    assert "No managed VMs found." in capsys.readouterr().out
    with patch("vm_factory.main.list_machines", side_effect=RuntimeError("libvirt unavailable")):
        assert Application().start(["list"]) == 1
    assert "libvirt unavailable" in capsys.readouterr().err


def test_ssh_arguments_and_status() -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        vm.return_value.ssh.return_value = 17
        assert Application().start(["ssh", "development", "--", "printf", "quoted value", "$(false)"]) == 17
        vm.return_value.ssh.assert_called_once_with(["printf", "quoted value", "$(false)"])


def test_destroy_requires_confirmation() -> None:
    with patch("vm_factory.main.VirtualMachine") as vm, patch("builtins.input", return_value="no"):
        assert Application().start(["destroy", "development"]) == 1
        vm.return_value.destroy.assert_not_called()
        assert Application().start(["destroy", "development", "--yes"]) == 0
        vm.return_value.destroy.assert_called_once()


@pytest.mark.parametrize("args", [[], ["unknown"], ["create"], ["status", "dev", "--typo"], ["list", "dev"], ["share"]])
def test_invalid_args_nonzero(args: list[str]) -> None:
    assert Application().start(args) != 0


@pytest.mark.parametrize("action", ["restore", "delete"])
def test_snapshot_confirmation_and_yes(action: str) -> None:
    with patch("vm_factory.main.VirtualMachine") as vm, patch("builtins.input", return_value="no") as prompt:
        operation = getattr(vm.return_value, f"{action}_snapshot")
        assert Application().start(["snapshot", action, "development", "pristine"]) == 1
        operation.assert_not_called()
        assert "pristine" in prompt.call_args.args[0]
        assert Application().start(["snapshot", action, "development", "pristine", "--yes"]) == 0
        operation.assert_called_once_with("pristine")
        assert prompt.call_count == 1


def test_snapshot_create_list_and_recover(capsys: pytest.CaptureFixture[str]) -> None:
    from datetime import datetime, timezone

    from vm_factory import Snapshot

    snapshot = Snapshot("pristine", datetime(2026, 12, 25, 14, 32, 10, tzinfo=timezone.utc), "Fresh installation", 1048576)
    with patch("vm_factory.main.VirtualMachine") as vm:
        vm.return_value.create_snapshot.return_value = snapshot
        vm.return_value.list_snapshots.return_value = [snapshot]
        assert Application().start(["snapshot", "create", "development", "pristine", "--description", "Fresh installation"]) == 0
        vm.return_value.create_snapshot.assert_called_once_with("pristine", description="Fresh installation")
        assert Application().start(["snapshot", "list", "development"]) == 0
        assert "2026-12-25 14:32:10" in capsys.readouterr().out
        assert Application().start(["snapshot", "recover", "development"]) == 0
        vm.return_value.recover_snapshots.assert_called_once()


def test_shutdown_wait_dispatch() -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        assert Application().start(["shutdown", "development", "--wait", "--timeout", "42"]) == 0
        vm.return_value.shutdown.assert_called_once_with(wait=True, timeout=42)


def test_snapshot_help_without_libvirt() -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        assert Application().start(["snapshot", "create", "--help"]) == 0
        vm.assert_not_called()
