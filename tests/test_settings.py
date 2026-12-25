import json
from pathlib import Path
from uuid import uuid4

import pytest

from vm_factory import OwnershipError, VirtualMachineConfig
from vm_factory.settings import Identity, Settings


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_default_and_local_data(tmp_path: Path) -> None:
    config = VirtualMachineConfig("dev")
    assert Settings.load(config, environ={}).data_dir == tmp_path / "home/.local/share/vm-factory"
    local = tmp_path / ".data"
    local.mkdir()
    assert Settings.load(config, environ={}).data_dir == local
    assert list(local.iterdir()) == []


def test_precedence(tmp_path: Path) -> None:
    config = tmp_path / "vm_factory_config.json"
    config.write_text(json.dumps({"memory_mb": 2048, "data_dir": str(tmp_path / "file")}))
    env = {"VM_FACTORY_MEMORY_MB": "4096", "VM_FACTORY_DATA_DIR": str(tmp_path / "env")}
    assert Settings.load(VirtualMachineConfig("dev"), environ={}).memory_mb == 2048
    assert Settings.load(VirtualMachineConfig("dev"), environ=env).memory_mb == 4096
    settings = Settings.load(VirtualMachineConfig("dev", memory_mb=8192, data_dir=tmp_path / "explicit"), environ=env)
    assert settings.memory_mb == 8192
    assert settings.data_dir == tmp_path / "explicit"


def test_independent_vms_and_reopening(tmp_path: Path) -> None:
    first = Settings.load(VirtualMachineConfig("first", data_dir=tmp_path, guest_user="developer", libvirt_uri="qemu:///alternate"), environ={})
    second = Settings.load(VirtualMachineConfig("second", data_dir=tmp_path), environ={})
    for field in ("state_dir", "disk_path", "ssh_key", "known_hosts", "seed_dir", "password_file", "lock_path"):
        assert getattr(first, field) != getattr(second, field)
    assert first.iso_dir == second.iso_dir
    first.state_dir.mkdir(parents=True)
    identity = Identity(str(uuid4()), first.libvirt_uri, first.guest_user)
    identity.save(first.identity_path)
    assert first.identity_path.stat().st_mode & 0o777 == 0o600
    loaded = Settings.load(VirtualMachineConfig("first", data_dir=tmp_path), environ={})
    assert loaded.guest_user == "developer"
    assert loaded.libvirt_uri == "qemu:///alternate"
    with pytest.raises(OwnershipError, match="conflicts"):
        Settings.load(VirtualMachineConfig("first", data_dir=tmp_path, libvirt_uri="qemu:///system"), environ={})


@pytest.mark.parametrize("name", ["../other", "", ".", "-arg", "a/b"])
def test_name_validation(name: str) -> None:
    with pytest.raises(ValueError, match="VM name"):
        Settings.load(VirtualMachineConfig(name), environ={})


@pytest.mark.parametrize("identity", [{}, [], {"uuid": "invalid", "libvirt_uri": "qemu:///system", "guest_user": "vmuser"}])
def test_corrupt_identity(tmp_path: Path, identity: object) -> None:
    config = VirtualMachineConfig("dev", data_dir=tmp_path)
    settings = Settings.load(config, environ={})
    settings.state_dir.mkdir(parents=True)
    settings.identity_path.write_text(json.dumps(identity))
    with pytest.raises(OwnershipError, match="Invalid VM identity"):
        Settings.load(config, environ={})
