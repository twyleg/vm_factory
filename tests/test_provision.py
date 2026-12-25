import base64
import hashlib
import io
import subprocess
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

import pytest

from vm_factory import CommandError, GuestUnavailableError, ProvisioningError, Runner, VirtualMachine, VirtualMachineConfig
from vm_factory.provision import Provisioner, autoinstall, load_packages
from vm_factory.settings import Identity


def provisioner(tmp_path: Path) -> Provisioner:
    runner = Mock(spec=Runner, noninteractive_sudo=False)
    runner.run.return_value = subprocess.CompletedProcess([], 0, "$6$hash\n", "")
    return Provisioner(VirtualMachine(VirtualMachineConfig("dev", data_dir=tmp_path), runner))


def test_latest_cached_iso_verified(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    p.settings.iso_dir.mkdir()
    name = "xubuntu-26.04.10-minimal-amd64.iso"
    iso = p.settings.iso_dir / name
    iso.write_bytes(b"image")
    for checksum, succeeds in ((hashlib.sha256(b"image").hexdigest(), True), ("0" * 64, False)):
        responses = [io.BytesIO(f"xubuntu-26.04.2-minimal-amd64.iso\n{name}".encode()), io.BytesIO(f"{checksum} *{name}\n".encode())]
        with patch("urllib.request.urlopen", side_effect=responses):
            if succeeds:
                assert p.download_iso() == iso
            else:
                with pytest.raises(ProvisioningError, match="Checksum mismatch"):
                    p.download_iso()


def test_autoinstall_generic_and_customization(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    p.settings.state_dir.mkdir(parents=True)
    p.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 key")
    packages = load_packages(p.settings.resource_dir / "packages_list") + ["git"]
    script = b"exit 42\n"
    data = autoinstall(p.settings, packages, "$6$hash", script)["autoinstall"]
    assert data["source"]["id"] == "xubuntu-desktop-minimal"
    assert {"openssh-server", "qemu-guest-agent", "git"} <= set(data["packages"])
    assert data["ssh"]["allow-pw"] is False
    user_data = data["user-data"]
    script_file = next(file for file in user_data["write_files"] if file["path"].endswith("post-install.sh"))
    assert script_file["owner"] == "root:root"
    assert base64.b64decode(script_file["content"]) == script
    assert user_data["runcmd"][0][:2] == ["/bin/bash", "-ec"]
    commands = user_data["runcmd"][0][2]
    assert commands.index("post-install.sh") < commands.index("vm-factory-ready")
    assert (p.settings.seed_dir / "user-data").stat().st_mode & 0o777 == 0o600
    assert (p.settings.seed_dir / "meta-data").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure_index", [1, 2])
def test_provisioning_failure_is_immediate(tmp_path: Path, failure_index: int) -> None:
    p = provisioner(tmp_path)
    results = [subprocess.CompletedProcess([], 0, "", "") for _ in range(3)]
    results[failure_index].returncode = 1
    with (
        patch.object(p.vm, "require_domain", return_value="uuid"),
        patch.object(p.vm, "_ip", return_value="192.168.122.10"),
        patch.object(p.vm, "_ssh", side_effect=results),
        patch("time.sleep") as sleep,
    ):
        with pytest.raises(ProvisioningError):
            p.wait()
        sleep.assert_not_called()


def test_wait_retries_and_bounds_each_command(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    success = subprocess.CompletedProcess([], 0, "", "")
    failed = subprocess.CompletedProcess([], 255, "", "")
    with (
        patch.object(p.vm, "require_domain", return_value="uuid"),
        patch.object(p.vm, "_ip", side_effect=[GuestUnavailableError("no IP"), "192.168.122.10", "192.168.122.10"]),
        patch.object(p.vm, "_ssh", side_effect=[failed, success, success, success]) as ssh,
        patch("time.sleep"),
    ):
        assert p.wait(30) == "192.168.122.10"
        assert all(0 < call.kwargs["timeout"] <= 30 for call in ssh.call_args_list)


def test_wait_timeout(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    with patch.object(p.vm, "require_domain", return_value="uuid"), patch("time.monotonic", side_effect=[0, 0, 2]):
        with pytest.raises(GuestUnavailableError, match="did not become ready"):
            p.wait(1)


def test_create_without_implicit_package_install(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    p.settings.state_dir.mkdir(parents=True)
    p.settings.ssh_key.write_text("test-key")
    p.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 test-key")
    with (
        patch.object(p, "check_host") as host,
        patch.object(p, "network"),
        patch.object(p.vm, "owned_domain", return_value=None),
        patch.object(p, "download_iso", return_value=tmp_path / "iso"),
        patch.object(p, "install") as install,
        patch.object(p, "wait", return_value="192.168.122.10"),
    ):
        result = p.create()
        host.assert_called_once_with(False)
        identity = Identity.read(p.settings.identity_path)
        assert identity is not None
        install.assert_called_once_with(tmp_path / "iso", identity)
        assert p.vm.check_disk(identity)
        assert result.ip == "192.168.122.10"
        assert p.settings.password_file.stat().st_mode & 0o777 == 0o600
        assert p.settings.ssh_key.stat().st_mode & 0o777 == 0o600
        with pytest.raises(RuntimeError, match="Explicit replacement"):
            p.create()


def test_network_uses_bundled_definition(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    is_file = Path.is_file
    with (
        patch.object(Path, "is_file", lambda path: False if str(path) == "/usr/share/libvirt/networks/default.xml" else is_file(path)),
        patch.object(p.vm, "virsh") as virsh,
    ):
        virsh.return_value = subprocess.CompletedProcess([], 0, "", "")
        p.network()
    virsh.assert_any_call("net-define", p.settings.resource_dir / "default_network.xml", capture=True)
    virsh.assert_any_call("net-start", "default", capture=True)


@pytest.mark.parametrize("explicit", [False, True])
def test_host_package_installation_is_opt_in(tmp_path: Path, explicit: bool) -> None:
    p = provisioner(tmp_path)
    with patch("os.geteuid", return_value=1000), patch("shutil.which", return_value="/usr/bin/command"), patch.object(Path, "exists", return_value=True):
        p.check_host(explicit)
    commands = [call.args for call in cast(Mock, p.runner.run).call_args_list]
    assert any("pacman" in command and "-S" in command for command in commands) == explicit
    assert any("pacman" in command and "-Q" in command for command in commands)


def test_failed_installer_is_reported_without_readiness(tmp_path: Path) -> None:
    p = provisioner(tmp_path)
    p.settings.state_dir.mkdir(parents=True)
    p.settings.ssh_key.write_text("test-key")
    p.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 test-key")
    with (
        patch.object(p, "check_host"),
        patch.object(p, "network"),
        patch.object(p.vm, "owned_domain", return_value=None),
        patch.object(p, "download_iso", return_value=tmp_path / "iso"),
        patch.object(p, "install", side_effect=CommandError(["virt-install"], subprocess.CompletedProcess([], 1))),
        patch.object(p, "wait") as wait,
    ):
        with pytest.raises(ProvisioningError, match="installation failed"):
            p.create()
        wait.assert_not_called()
        assert p.settings.identity_path.exists()
        assert p.settings.disk_path.exists()
