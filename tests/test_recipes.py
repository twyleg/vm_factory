"""Local recipe validation, configuration and first-boot seed generation."""

from __future__ import annotations

import base64
import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml
from test_snapshots import SnapshotHost

from vm_factory import ProvisioningError, Runner, VirtualMachine, VirtualMachineConfig, list_machines
from vm_factory.main import Application
from vm_factory.provision import Provisioner, autoinstall
from vm_factory.recipe import Recipe
from vm_factory.settings import Settings


@pytest.fixture
def recipe_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    recipe = tmp_path / "recipe with spaces"
    recipe.mkdir()
    (recipe / "recipe.json").write_text("{}")
    return recipe


def test_minimal_recipe_and_explicit_selection(recipe_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VM_FACTORY_RECIPE", str(recipe_dir / "missing"))
    settings = Settings.load(VirtualMachineConfig("plain"))
    assert settings.recipe is None
    settings = Settings.load(VirtualMachineConfig("dev", recipe=recipe_dir.name))
    assert settings.recipe is not None
    assert settings.recipe.path == recipe_dir
    assert settings.recipe.archive is None
    assert settings.memory_mb == 8192
    assert settings.vcpus == 4
    assert settings.disk_size_gb == 50


def test_complete_recipe_paths_and_contents(recipe_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = b"#!/bin/bash\nexit 0\n"
    resource = b"\x00\xff\n"
    (recipe_dir / "setup.sh").write_bytes(setup)
    nested = recipe_dir / "files/nested directory"
    nested.mkdir(parents=True)
    (nested / "binary ; $(false)").write_bytes(resource)
    (nested / "empty").mkdir()
    (nested / "helper.sh").write_text("exit 0\n")
    (nested / "helper.sh").chmod(0o755)
    (recipe_dir / "ignored.txt").write_text("not a resource")
    first = Recipe.load(recipe_dir.name)
    monkeypatch.chdir(recipe_dir.parent.parent)
    second = Recipe.load(recipe_dir)
    assert first.archive == second.archive
    for recipe in (first, second):
        assert recipe.has_setup
        assert recipe.archive is not None
        with tarfile.open(fileobj=io.BytesIO(recipe.archive)) as archive:
            assert set(archive.getnames()) == {
                "setup.sh",
                "files",
                "files/nested directory",
                "files/nested directory/binary ; $(false)",
                "files/nested directory/empty",
                "files/nested directory/helper.sh",
            }
            script_file = archive.extractfile("setup.sh")
            resource_file = archive.extractfile("files/nested directory/binary ; $(false)")
            assert script_file is not None and script_file.read() == setup
            assert resource_file is not None and resource_file.read() == resource
            assert archive.getmember("files/nested directory/empty").isdir()
            assert archive.getmember("files/nested directory/helper.sh").mode == 0o700
            assert archive.getmember("files/nested directory/binary ; $(false)").mode == 0o600
    assert (recipe_dir / "setup.sh").read_bytes() == setup
    assert (nested / "binary ; $(false)").read_bytes() == resource
    assert (nested / "helper.sh").stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("entry", ["setup.sh", "files"])
def test_optional_recipe_entries(recipe_dir: Path, entry: str) -> None:
    if entry == "setup.sh":
        (recipe_dir / entry).write_text("exit 0")
    else:
        (recipe_dir / entry).mkdir()
    recipe = Recipe.load(recipe_dir)
    assert recipe.has_setup == (entry == "setup.sh")
    assert recipe.archive is not None


@pytest.mark.parametrize(
    "payload",
    [
        "{",
        "[]",
        '{"memory_mb": true}',
        '{"memory_mb": 0}',
        '{"vcpus": 1.0}',
        '{"xubuntu_series": "../26.04"}',
        '{"guest_user": "root"}',
        '{"guest_packages": ["--option"]}',
        '{"guest_packages": "git"}',
        '{"timezone": 2}',
        '{"keyboard_layout": []}',
        '{"name": "other"}',
        '{"data_dir": "/tmp"}',
        '{"resource_dir": "/tmp"}',
        '{"libvirt_uri": "qemu:///session"}',
        '{"post_install_script": "script"}',
        '{"recipe": "other"}',
        '{"unknown": 1}',
    ],
)
def test_invalid_recipe_before_overrides(recipe_dir: Path, payload: str) -> None:
    (recipe_dir / "recipe.json").write_text(payload)
    with pytest.raises(ValueError, match="recipe.json"):
        Settings.load(VirtualMachineConfig("dev", recipe=recipe_dir, memory_mb=8192, vcpus=4, guest_user="developer"))


def test_missing_recipe_and_wrong_entry_types(recipe_dir: Path) -> None:
    with pytest.raises(ValueError, match="missing"):
        Recipe.load(recipe_dir / "missing")
    with pytest.raises(ValueError, match="recipe.json"):
        Recipe.load(recipe_dir / "recipe.json")
    (recipe_dir / "recipe.json").unlink()
    with pytest.raises(ValueError, match="recipe.json"):
        Recipe.load(recipe_dir)
    (recipe_dir / "recipe.json").write_text("{}")
    (recipe_dir / "setup.sh").mkdir()
    with pytest.raises(ValueError, match="setup.sh"):
        Recipe.load(recipe_dir)
    (recipe_dir / "setup.sh").rmdir()
    (recipe_dir / "files").write_text("wrong type")
    with pytest.raises(ValueError, match="files"):
        Recipe.load(recipe_dir)


@pytest.mark.parametrize("entry", ["recipe.json", "setup.sh", "files", "files/nested link"])
@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_reject_unsafe_recipe_entries(recipe_dir: Path, entry: str, kind: str) -> None:
    path = recipe_dir / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if kind == "symlink":
        path.symlink_to(recipe_dir.parent / "outside")
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError, match=path.name):
        Recipe.load(recipe_dir)


def test_reject_recipe_directory_link(recipe_dir: Path) -> None:
    link = recipe_dir.parent / "linked"
    link.symlink_to(recipe_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        Recipe.load(link)


@pytest.mark.parametrize("entry", ["setup.sh", "files/blocked"])
def test_unreadable_input(recipe_dir: Path, entry: str) -> None:
    path = recipe_dir / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test")
    original_open = os.open

    def deny_file(name: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, *args: int, dir_fd: int | None = None) -> int:
        if name == Path(path.name):
            raise PermissionError(13, "Permission denied")
        return original_open(name, flags, *args, dir_fd=dir_fd)

    with patch("vm_factory.recipe.os.open", side_effect=deny_file):
        with pytest.raises(ValueError, match=path.name):
            Recipe.load(recipe_dir)


def test_precedence_and_additive_packages(recipe_dir: Path) -> None:
    values = {"memory_mb": 4096, "vcpus": 4, "disk_size_gb": 60, "guest_user": "recipeuser", "guest_packages": ["git", "curl"]}
    (recipe_dir / "recipe.json").write_text(json.dumps(values))
    config_path = recipe_dir.parent / "config.json"
    config_path.write_text(json.dumps({"memory_mb": 2048, "disk_size_gb": 20, "timezone": "Europe/Berlin", "guest_packages": ["vim", "git"]}))
    env = {"VM_FACTORY_VCPUS": "6", "VM_FACTORY_GUEST_USER": "envuser", "VM_FACTORY_GUEST_PACKAGES": "curl ripgrep"}
    config = VirtualMachineConfig("dev", recipe=recipe_dir, vcpus=8, guest_packages=["ripgrep", "htop"])
    settings = Settings.load(config, config_path=config_path, environ=env)
    assert (settings.memory_mb, settings.vcpus, settings.disk_size_gb) == (4096, 8, 60)
    assert settings.guest_user == "envuser"
    assert settings.timezone == "Europe/Berlin"
    assert settings.guest_packages == ("vim", "git", "curl", "ripgrep", "htop")
    plain = Settings.load(VirtualMachineConfig("plain", guest_packages=["htop"]), config_path=config_path, environ=env)
    assert plain.guest_packages == ("htop",)
    assert plain.memory_mb == 2048
    assert plain.vcpus == 6


@pytest.mark.parametrize("layer", ["application", "environment", "explicit"])
def test_conflicting_post_install_script(recipe_dir: Path, layer: str) -> None:
    (recipe_dir / "setup.sh").write_text("exit 0")
    config_path = recipe_dir.parent / "config.json"
    config_path.write_text(json.dumps({"post_install_script": "post.sh"} if layer == "application" else {}))
    env = {"VM_FACTORY_POST_INSTALL_SCRIPT": "post.sh"} if layer == "environment" else {}
    config = VirtualMachineConfig("dev", recipe=recipe_dir, post_install_script="post.sh" if layer == "explicit" else None)
    with pytest.raises(ValueError, match="conflicts with post_install_script"):
        Settings.load(config, config_path=config_path, environ=env)
    (recipe_dir / "setup.sh").unlink()
    assert Settings.load(config, config_path=config_path, environ=env).post_install_script is not None


def test_cli_and_api_equivalence(recipe_dir: Path) -> None:
    (recipe_dir / "recipe.json").write_text('{"memory_mb": 4096, "guest_packages": ["git"]}')
    data_dir = recipe_dir.parent / "data"
    args = ["create", "dev", "--recipe", str(recipe_dir), "--data-dir", str(data_dir), "--vcpus", "8", "--guest-package", "vim"]
    with patch.object(VirtualMachine, "create", autospec=True) as create:
        create.return_value = Mock()
        assert Application().start(args) == 0
        cli_vm = create.call_args.args[0]
    api_vm = VirtualMachine(VirtualMachineConfig("dev", recipe=recipe_dir, data_dir=data_dir, vcpus=8, guest_packages=["vim"]))
    assert cli_vm.settings == api_vm.settings


@pytest.mark.parametrize("exit_code", [0, 42])
def test_first_boot_seed_and_setup_failure(recipe_dir: Path, exit_code: int) -> None:
    (recipe_dir / "recipe.json").write_text('{"guest_user": "recipeuser", "guest_packages": ["git"]}')
    setup = f"""test "$VM_FACTORY_GUEST_USER" = developer
test "$VM_FACTORY_GUEST_HOME" = /home/developer
test "$(cat 'files/config name/value')" = 'resource content'
exit {exit_code}
"""
    (recipe_dir / "setup.sh").write_text(setup)
    nested = recipe_dir / "files/config name"
    nested.mkdir(parents=True)
    (nested / "value").write_text("resource content")
    settings = Settings.load(VirtualMachineConfig("dev", data_dir=recipe_dir.parent / "data", recipe=recipe_dir, guest_user="developer"))
    # Provisioning uses the already validated input even if the source disappears.
    shutil.rmtree(recipe_dir)
    settings.state_dir.mkdir(parents=True)
    settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 key")
    data = autoinstall(settings, ["git"], "$6$hash")["autoinstall"]
    assert data["packages"] == ["git"]
    assert data["identity"]["username"] == "developer"
    user_data = data["user-data"]
    archive = next(file for file in user_data["write_files"] if file["path"].endswith("recipe.tar.gz"))
    assert archive["owner"] == "root:root"
    assert archive["permissions"] == "0600"
    assert archive["encoding"] == "b64"
    commands = user_data["runcmd"][0]
    assert commands[:2] == ["/bin/bash", "-ec"]
    assert commands[2].index("tar -xzf") < commands[2].index("./setup.sh") < commands[2].index("vm-factory-ready")
    assert commands[2].count("./setup.sh") == 1
    assert (settings.seed_dir / "user-data").stat().st_mode & 0o777 == 0o600

    # Exercise only the recipe portion of the generated Bash in a temporary
    # stand-in for the guest filesystem, with a harmless test fixture script.
    guest = recipe_dir.parent / "guest"
    guest.mkdir()
    (guest / "recipe.tar.gz").write_bytes(base64.b64decode(archive["content"]))
    recipe_commands = "\n".join(commands[2].splitlines()[2:])
    for guest_path, local_path in (
        ("/var/lib/vm-factory/recipe.tar.gz", guest / "recipe.tar.gz"),
        ("/var/lib/vm-factory/recipe", guest / "recipe"),
        ("/var/lib/vm-factory-ready", guest / "ready"),
    ):
        recipe_commands = recipe_commands.replace(guest_path, shlex.quote(str(local_path)))
    result = subprocess.run(["/bin/bash", "-ec", recipe_commands], capture_output=True)
    assert result.returncode == exit_code, result.stderr
    assert (guest / "ready").exists() == (exit_code == 0)
    assert (guest / "recipe/setup.sh").read_text() == setup
    assert (guest / "recipe").stat().st_mode & 0o777 == 0o700
    assert not (guest / "recipe.tar.gz").exists()


def test_failed_recipe_retains_owned_vm(recipe_dir: Path) -> None:
    (recipe_dir / "setup.sh").write_text("exit 42")
    runner = Mock(spec=Runner, noninteractive_sudo=False)
    runner.run.return_value = subprocess.CompletedProcess([], 0, "$6$hash\n", "")
    vm = VirtualMachine(VirtualMachineConfig("dev", recipe=recipe_dir, data_dir=recipe_dir.parent / "data"), runner)
    vm.settings.state_dir.mkdir(parents=True)
    vm.settings.ssh_key.write_text("test-key")
    vm.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 key")
    with (
        patch.object(Provisioner, "check_host"),
        patch.object(Provisioner, "network"),
        patch.object(vm, "owned_domain", return_value=None),
        patch.object(Provisioner, "download_iso", return_value=Path("iso")),
        patch.object(Provisioner, "install"),
        patch.object(vm, "require_domain", return_value="uuid"),
        patch.object(vm, "_ip", return_value="192.168.122.10"),
        patch.object(vm, "_ssh", side_effect=[subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 1, "", "")]),
    ):
        with pytest.raises(ProvisioningError, match="cloud-init-output.log"):
            vm.create()
    assert vm.check_disk(vm.identity())
    assert vm.settings.seed_dir.joinpath("user-data").is_file()


def test_create_two_vms_from_same_recipe(recipe_dir: Path) -> None:
    (recipe_dir / "recipe.json").write_text('{"memory_mb": 4096, "guest_packages": ["git", "openssh-server"]}')
    (recipe_dir / "setup.sh").write_text("exit 0")
    runner = Mock(spec=Runner, noninteractive_sudo=False)
    runner.run.return_value = subprocess.CompletedProcess([], 0, "$6$hash\n", "")
    for name, memory in (("one", None), ("two", 16384)):
        vm = VirtualMachine(VirtualMachineConfig(name, recipe=recipe_dir, data_dir=recipe_dir.parent / "state", memory_mb=memory), runner)
        vm.settings.state_dir.mkdir(parents=True)
        vm.settings.ssh_key.write_text("test-key")
        vm.settings.ssh_key.with_suffix(".pub").write_text("ssh-ed25519 key")
        with (
            patch.object(Provisioner, "check_host"),
            patch.object(Provisioner, "network"),
            patch.object(vm, "owned_domain", return_value=None),
            patch.object(Provisioner, "download_iso", return_value=Path("iso")),
            patch.object(Provisioner, "install"),
            patch.object(Provisioner, "wait", return_value="192.168.122.10"),
        ):
            assert vm.create().state == "running"
        seed = yaml.safe_load((vm.settings.seed_dir / "user-data").read_text())["autoinstall"]
        assert seed["packages"].count("openssh-server") == 1
        assert "git" in seed["packages"]
        assert vm.settings.memory_mb == (memory or 4096)
        assert vm.check_disk(vm.identity())
    assert (recipe_dir / "recipe.json").read_text() == '{"memory_mb": 4096, "guest_packages": ["git", "openssh-server"]}'
    assert (recipe_dir / "setup.sh").read_text() == "exit 0"


def test_invalid_recipe_preserves_vm_and_snapshots(recipe_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    host = SnapshotHost(recipe_dir.parent / "data")
    host.vm.create_snapshot("pristine")
    (recipe_dir / "files").mkdir()
    (recipe_dir / "files/bad").symlink_to("/etc/passwd")
    host.runner.reset_mock()
    with patch.object(Provisioner, "check_host") as check_host:
        with pytest.raises(ValueError, match="bad"):
            VirtualMachine(VirtualMachineConfig(host.config.name, data_dir=host.config.data_dir, recipe=recipe_dir), host.runner).create(replace=True)
        assert (
            Application().start(["create", host.config.name, "--data-dir", str(host.config.data_dir), "--recipe", str(recipe_dir), "--replace", "--yes"]) == 1
        )
        check_host.assert_not_called()
    assert "bad" in capsys.readouterr().err
    host.runner.run.assert_not_called()
    assert host.vm.identity() == host.identity
    assert host.disk.read_bytes() == b"owned disk"
    assert [s.name for s in host.vm.list_snapshots()] == ["pristine"]


def test_lifecycle_after_recipe_removed(recipe_dir: Path) -> None:
    host = SnapshotHost(recipe_dir.parent / "data")
    (recipe_dir / "setup.sh").write_text("exit 0")
    vm = VirtualMachine(VirtualMachineConfig(host.config.name, recipe=recipe_dir, data_dir=host.config.data_dir), host.runner)
    share = recipe_dir.parent / "shared"
    share.mkdir()
    sentinel = share / "sentinel"
    sentinel.write_text("original")
    vm.start()
    vm.attach_share(share)
    shutil.rmtree(recipe_dir)
    with patch("vm_factory.provision.autoinstall") as provision, patch.object(Recipe, "load") as load:
        vm.shutdown(wait=True)
        reopened = VirtualMachine(host.config, host.runner)
        reopened.create_snapshot("pristine")
        sentinel.write_text("updated")
        reopened.restore_snapshot("pristine")
        assert reopened.start().state == "running"
        assert vm.status().state == "running"
        assert reopened.share_status()[0].guest_state == "mounted"
        assert sentinel.read_text() == "updated"
        assert reopened.execute(["printf", "hello"]).stdout == "hello"
        assert list_machines(data_dir=host.config.data_dir, runner=host.runner)[0].name == host.config.name
        reopened.destroy()
        assert not host.vm.settings.disk_path.exists()
        assert sentinel.read_text() == "updated"
        provision.assert_not_called()
        load.assert_not_called()
