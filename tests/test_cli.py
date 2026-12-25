from pathlib import Path
from unittest.mock import patch

import pytest

from vm_factory import VMStatus
from vm_factory.main import Application


@pytest.mark.parametrize("args", [["--version"], ["--help"], ["create", "--help"], ["share", "attach", "--help"]])
def test_help_without_libvirt(args: list[str]) -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        assert Application().start(args) == 0
        vm.assert_not_called()


def test_create_dispatch(tmp_path: Path) -> None:
    with patch("vm_factory.main.VirtualMachine") as vm:
        vm.return_value.create.return_value = VMStatus("development", "running", "192.168.122.10", "vmuser", tmp_path)
        assert Application().start(["--data-dir", str(tmp_path), "create", "development", "--memory-mb", "8192", "--vcpus", "4", "--disk-size-gb", "50"]) == 0
        config = vm.call_args.args[0]
        assert config.data_dir == tmp_path
        assert config.name == "development"
        assert (config.memory_mb, config.vcpus, config.disk_size_gb) == (8192, 4, 50)
        vm.return_value.create.assert_called_once_with(replace=False, install_host_packages=False)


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


@pytest.mark.parametrize("args", [[], ["unknown"], ["create"], ["status", "dev", "--typo"], ["share"]])
def test_invalid_args_nonzero(args: list[str]) -> None:
    assert Application().start(args) != 0
