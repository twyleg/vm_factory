"""Unattended generic Xubuntu installation."""

from __future__ import annotations

import base64
import hashlib
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from vm_factory.ports import Ports
from vm_factory.settings import Identity, Settings, validate_package
from vm_factory.system import CommandError, SudoSession, file_lock
from vm_factory.vm import GUEST_DIR, GuestUnavailableError, VMStatus, VirtualMachine


class ProvisioningError(RuntimeError):
    """Installation or guest initialization failed."""


def load_packages(path: Path) -> list[str]:
    packages = [validate_package(value) for line in path.read_text().splitlines() if (value := line.split("#", 1)[0].strip())]
    if not packages:
        raise ValueError(f"Package list is empty: {path}")
    return packages


def private_write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def add_recipe_seed(settings: Settings, files: list[dict[str, str]], commands: list[str]) -> None:
    recipe = settings.recipe
    if recipe is None or recipe.archive is None:
        return
    directory = "/var/lib/vm-factory/recipe"
    archive_path = "/var/lib/vm-factory/recipe.tar.gz"
    files.append(
        {
            "path": archive_path,
            "owner": "root:root",
            "permissions": "0600",
            "encoding": "b64",
            "content": base64.b64encode(recipe.archive).decode(),
        }
    )
    commands.extend(
        [
            f"install -d -m 0700 {directory}",
            f"tar -xzf {archive_path} --no-same-owner -C {directory}",
            f"rm -- {archive_path}",
        ]
    )
    if recipe.has_setup:
        setup = shlex.join(
            [
                "env",
                f"VM_FACTORY_GUEST_USER={settings.guest_user}",
                f"VM_FACTORY_GUEST_HOME=/home/{settings.guest_user}",
                "/bin/bash",
                "-e",
                "./setup.sh",
            ]
        )
        commands.append(f"(cd {directory} && {setup})")


def autoinstall(settings: Settings, packages: list[str], password_hash: str, script: bytes | None = None) -> dict[str, Any]:
    home = f"/home/{settings.guest_user}"
    files = [
        {
            "path": f"/etc/sudoers.d/90-{settings.guest_user}",
            "owner": "root:root",
            "permissions": "0440",
            "content": f"{settings.guest_user} ALL=(ALL:ALL) NOPASSWD: ALL\n",
        },
        {
            "path": "/usr/local/lib/vm-factory/project.py",
            "owner": "root:root",
            "permissions": "0644",
            "content": (GUEST_DIR / "project.py").read_text(),
        },
    ]
    commands = [
        shlex.join(["install", "-d", "-m", "0755", "-o", settings.guest_user, "-g", settings.guest_user, f"{home}/workspace"]),
        "systemctl start qemu-guest-agent.service",
    ]
    add_recipe_seed(settings, files, commands)
    if script is not None:
        files.append(
            {
                "path": "/var/lib/vm-factory/post-install.sh",
                "owner": "root:root",
                "permissions": "0700",
                "encoding": "b64",
                "content": base64.b64encode(script).decode(),
            }
        )
        commands.append("/bin/bash -e /var/lib/vm-factory/post-install.sh")
    commands.append("touch /var/lib/vm-factory-ready")
    data = {
        "autoinstall": {
            "version": 1,
            "source": {"id": "xubuntu-desktop-minimal", "search_drivers": False},
            "locale": settings.locale,
            "keyboard": {"layout": settings.keyboard_layout, "variant": settings.keyboard_variant},
            "timezone": settings.timezone,
            "identity": {"hostname": "vm-factory", "username": settings.guest_user, "password": password_hash},
            "ssh": {
                "install-server": True,
                "allow-pw": False,
                "authorized-keys": [settings.ssh_key.with_suffix(".pub").read_text().strip()],
            },
            "storage": {"layout": {"name": "direct"}},
            "packages": packages,
            "updates": "security",
            "shutdown": "poweroff",
            "user-data": {
                "ssh_pwauth": False,
                "disable_root": True,
                "write_files": files,
                "runcmd": [["/bin/bash", "-ec", "\n".join(commands)]],
            },
        }
    }
    settings.seed_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if settings.seed_dir.is_symlink():
        raise ValueError("Autoinstall seed directory must not be a symlink")
    settings.seed_dir.chmod(0o700)
    private_write(settings.seed_dir / "user-data", "#cloud-config\n" + yaml.safe_dump(data, sort_keys=False))
    private_write(settings.seed_dir / "meta-data", yaml.safe_dump({"instance-id": f"{settings.name}-{time.time_ns()}", "local-hostname": "vm-factory"}))
    return data


class Provisioner:
    def __init__(self, vm: VirtualMachine) -> None:
        self.vm = vm
        self.settings = vm.settings
        self.runner = vm.runner

    def check_host(self, install_host_packages: bool) -> None:
        if os.geteuid() == 0:
            raise RuntimeError("Run as your normal user. VM Factory uses sudo where needed.")
        if not Path("/dev/kvm").exists():
            raise RuntimeError("/dev/kvm does not exist. Enable virtualization and load the KVM modules.")
        if not shutil.which("pacman"):
            raise RuntimeError("Creation currently targets an Arch Linux host (pacman not found).")
        packages = load_packages(self.settings.resource_dir / "host_packages_list")
        if self.settings.ports.published_ports:
            packages = list(dict.fromkeys([*packages, "nftables", "iproute2", "python", "systemd"]))
        if install_host_packages:
            self.runner.run("sudo", "pacman", "-S", "--needed", "--noconfirm", *packages)
        if self.runner.run("pacman", "-Q", *packages, capture=True, check=False).returncode:
            raise RuntimeError("Host packages are missing. Install the documented Arch prerequisites or use --install-host-packages.")
        missing = [
            command
            for command in ("virsh", "virt-install", "qemu-img", "curl", "ssh", "ssh-keygen", "openssl", "setfacl", "systemctl")
            if not shutil.which(command)
        ]
        if missing:
            raise RuntimeError(f"Missing host commands: {', '.join(missing)}. Install the documented Arch packages or use --install-host-packages.")

    def network(self) -> None:
        vm = self.vm
        settings = self.settings
        self.runner.run("sudo", "systemctl", "enable", "--now", "libvirtd.service", capture=True)
        if "default" not in vm.virsh("net-list", "--all", "--name", capture=True).stdout.splitlines():
            definition = Path("/usr/share/libvirt/networks/default.xml")
            if not definition.is_file():
                definition = settings.resource_dir / "default_network.xml"
            vm.virsh("net-define", definition, capture=True)
        vm.virsh("net-autostart", "default", capture=True)
        if "default" not in vm.virsh("net-list", "--name", capture=True).stdout.splitlines():
            vm.virsh("net-start", "default", capture=True)

    def download_iso(self) -> Path:
        settings = self.settings
        release = f"https://cdimage.ubuntu.com/xubuntu/releases/{settings.xubuntu_series}/release"

        def fetch(url: str) -> str:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read().decode()

        with file_lock(settings.iso_dir / "download.lock"):
            listing = fetch(release + "/")
            matches = set(re.findall(rf"xubuntu-{re.escape(settings.xubuntu_series)}(?:\.\d+)?-minimal-amd64\.iso", listing))
            if not matches:
                raise ProvisioningError(f"Could not determine a Xubuntu Minimal ISO from {release}")
            name = max(matches, key=lambda value: tuple(map(int, re.findall(r"\d+", value))))
            path = settings.iso_dir / name
            expected = next(
                (line.split()[0] for line in fetch(release + "/SHA256SUMS").splitlines() if len(line.split()) == 2 and line.split()[1].lstrip("*") == name),
                None,
            )
            if expected is None or not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
                raise ProvisioningError(f"Could not find checksum for {name}")

            def verify(candidate: Path) -> None:
                with candidate.open("rb") as source:
                    actual = hashlib.file_digest(source, "sha256").hexdigest()
                if actual != expected.lower():
                    raise ProvisioningError(f"Checksum mismatch for {candidate}")

            if path.is_file():
                verify(path)
                return path
            with tempfile.NamedTemporaryFile(dir=settings.iso_dir, suffix=".iso.part", delete=False) as output:
                partial = Path(output.name)
            try:
                self.runner.run(
                    "curl",
                    "-fL",
                    "--silent",
                    "--show-error",
                    "--max-time",
                    settings.install_timeout,
                    "-o",
                    partial,
                    f"{release}/{name}",
                    capture=True,
                    timeout=settings.install_timeout,
                )
                verify(partial)
                partial.replace(path)
            finally:
                partial.unlink(missing_ok=True)
            return path

    def credentials(self) -> str:
        settings = self.settings
        for path in (settings.ssh_key, settings.ssh_key.with_suffix(".pub"), settings.known_hosts):
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                raise RuntimeError(f"Invalid dedicated SSH credential path: {path}")
        if not settings.ssh_key.is_file():
            self.runner.run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vm-factory", "-f", settings.ssh_key, capture=True)
        settings.ssh_key.chmod(0o600)
        private_write(settings.password_file, secrets.token_hex(16) + "\n")
        return self.runner.run("openssl", "passwd", "-6", "-stdin", capture=True, input=settings.password_file.read_text()).stdout.strip()

    def reserve_disk(self, identity: Identity) -> Identity:
        settings = self.settings
        settings.image_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Reserve a new inode exclusively before allowing qemu-img to format it.
        fd = os.open(settings.disk_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            identity = replace(identity, disk_device=info.st_dev, disk_inode=info.st_ino)
            identity.save(settings.identity_path)
        finally:
            os.close(fd)
        self.runner.run("qemu-img", "create", "-f", "qcow2", settings.disk_path, f"{settings.disk_size_gb}G", capture=True)
        self.vm.check_disk(identity, required=True)
        return identity

    def install(self, iso: Path, identity: Identity) -> None:
        settings = self.settings
        self.storage_access(iso)
        self.runner.run(
            "sudo",
            "virt-install",
            "--connect",
            settings.libvirt_uri,
            "--name",
            settings.name,
            "--uuid",
            identity.uuid,
            "--memory",
            settings.memory_mb,
            "--vcpus",
            settings.vcpus,
            "--cpu",
            "host-passthrough",
            "--machine",
            "q35",
            "--boot",
            "uefi",
            "--disk",
            f"path={settings.disk_path},format=qcow2,bus=virtio,discard=unmap",
            "--location",
            f"{iso},kernel=casper/vmlinuz,initrd=casper/initrd",
            "--extra-args",
            "autoinstall console=ttyS0,115200n8",
            "--cloud-init",
            f"user-data={settings.seed_dir}/user-data,meta-data={settings.seed_dir}/meta-data",
            "--network",
            "network=default,model=virtio",
            "--graphics",
            "spice",
            "--video",
            "virtio",
            "--console",
            "pty,target.type=serial",
            "--channel",
            "unix,target.type=virtio,target.name=org.qemu.guest_agent.0",
            "--memorybacking",
            "source.type=memfd,access.mode=shared",
            "--osinfo",
            "detect=on,require=off",
            "--noreboot",
            "--noautoconsole",
            "--wait=-1",
            capture=True,
            timeout=settings.install_timeout,
        )
        domain = self.vm.require_domain()
        if self.vm.virsh("domstate", domain, readonly=True, capture=True).stdout.strip() != "shut off":
            raise ProvisioningError("Installer did not power off. Inspect the guest console before retrying.")
        self.vm.virsh("start", domain, capture=True)

    def storage_access(self, iso: Path) -> None:
        """Allow the configured QEMU account to reach images in private paths."""
        capabilities = ET.fromstring(self.vm.virsh("capabilities", readonly=True, capture=True).stdout)
        label = capabilities.findtext("./host/secmodel[model='dac']/baselabel[@type='kvm']", default="")
        identity = re.fullmatch(r"\+?(\d+):\+?(\d+)", label.strip())
        if identity is None:
            raise RuntimeError("Cannot determine QEMU's UID:GID from libvirt capabilities; cannot prepare storage permissions.")
        uid, gid = identity.groups()

        def accessible(flag: str, path: Path) -> bool:
            return self.runner.run("sudo", "-u", f"#{uid}", "-g", f"#{gid}", "--", "test", flag, path, capture=True, check=False).returncode == 0

        def grant(path: Path, permission: str, flag: str) -> None:
            if accessible(flag, path):
                return
            self.runner.run("sudo", "setfacl", "-m", f"u:{uid}:{permission}", "--", path)
            if not accessible(flag, path):
                raise RuntimeError(f"QEMU (UID:GID {uid}:{gid}) still cannot access {path} after setting its ACL.")

        # Resolve symlinks and walk from root down so each access check can reach
        # its target. Never grant listing/write access to parent directories or
        # recurse into data/state, which contains private SSH keys and seeds.
        directories = set(self.settings.disk_path.resolve().parents) | set(iso.resolve().parents)
        for directory in sorted(directories, key=lambda path: (len(path.parts), str(path))):
            grant(directory, "--x", "-x")
        grant(iso.resolve(), "r--", "-r")
        # Libvirt labels the reserved disk for QEMU during virt-install.

    def wait(self, timeout: float | None = None) -> str:
        duration = self.settings.ready_timeout if timeout is None else timeout
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Readiness timeout must be positive")
        deadline = time.monotonic() + duration

        def remaining() -> float:
            return max(0.001, deadline - time.monotonic())

        domain = self.vm.require_domain(timeout=remaining())
        while time.monotonic() < deadline:
            try:
                ip = self.vm._ip(domain, timeout=remaining())
                result = self.vm._ssh("true", ip, capture=True, check=False, timeout=min(10, remaining()))
            except (GuestUnavailableError, CommandError, subprocess.TimeoutExpired):
                result = None
            if result is not None and result.returncode == 0:
                try:
                    status = self.vm._ssh("cloud-init status --wait", ip, capture=True, check=False, timeout=remaining())
                    if status.returncode == 255:
                        continue
                    if status.returncode != 0:
                        raise ProvisioningError("Guest cloud-init failed. Inspect cloud-init status and /var/log/cloud-init-output.log inside the guest.")
                    marker = self.vm._ssh("test -f /var/lib/vm-factory-ready", ip, capture=True, check=False, timeout=remaining())
                    if marker.returncode == 255:
                        continue
                    if marker.returncode:
                        raise ProvisioningError("Guest provisioning did not complete successfully. Inspect /var/log/cloud-init-output.log inside the guest.")
                    return ip
                except subprocess.TimeoutExpired:
                    break
            time.sleep(min(3, remaining()))
        raise GuestUnavailableError(f"VM '{self.settings.name}' did not become ready within {duration} seconds. Inspect the guest console.")

    def create(self, *, replace: bool = False, install_host_packages: bool = False) -> VMStatus:
        settings = self.settings
        packages = list(
            dict.fromkeys(
                [
                    *load_packages(settings.resource_dir / "packages_list"),
                    "openssh-server",
                    "qemu-guest-agent",
                    "python3",
                    "sudo",
                    *map(validate_package, settings.guest_packages),
                ]
            )
        )
        script = settings.post_install_script.read_bytes() if settings.post_install_script is not None else None
        settings.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        settings.state_dir.chmod(0o700)
        self.check_host(install_host_packages)
        with file_lock(settings.lock_path), SudoSession(self.runner):
            with file_lock(settings.data_dir / "network.lock"):
                self.network()
            domain = self.vm.owned_domain(readonly=False)
            identity = self.vm.identity()
            self.vm.check_disk(identity)
            if domain or identity:
                if not replace:
                    raise RuntimeError(f"VM '{settings.name}' already exists or has incomplete state. Explicit replacement is required.")
            ports = Ports(self.vm)
            ports.configuration()
            iso = self.download_iso()
            with file_lock(settings.data_dir / "ports.lock"):
                ports.check_conflicts(settings.ports.published_ports, identity)
                if identity:
                    self.vm._destroy_locked()
                identity = Identity(str(uuid.uuid4()), settings.libvirt_uri, settings.guest_user)
                identity.save(settings.identity_path)
                if settings.ports.exposed_ports or settings.ports.published_ports:
                    ports.save(settings.ports, identity)
            identity = self.reserve_disk(identity)
            password_hash = self.credentials()
            autoinstall(settings, packages, password_hash, script)
            try:
                self.install(iso, identity)
            except (CommandError, subprocess.TimeoutExpired) as exc:
                raise ProvisioningError(
                    f"Xubuntu installation failed or timed out. Inspect the console for '{settings.name}' and retry with explicit replacement."
                ) from exc
            ip = self.wait()
            if settings.ports.published_ports:
                ports.reconcile(self.vm.require_domain())
            return self.vm._status("running", ip)
