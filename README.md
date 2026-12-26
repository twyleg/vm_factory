# VM Factory

Create and manage disposable Xubuntu 26.04 LTS Minimal (amd64) VMs from Python or a standalone CLI. VM Factory targets Arch Linux hosts using QEMU/KVM and system libvirt. It requires Python 3.11 or newer.

## Installation and host prerequisites

Install the host packages explicitly as a normal user with sudo access.

```bash
sudo pacman -S --needed qemu-desktop libvirt virt-install virt-viewer dnsmasq edk2-ovmf virtiofsd curl openssh openssl acl
sudo systemctl enable --now libvirtd.service
```

Enable hardware virtualization in firmware and ensure `/dev/kvm` exists. Ensure your user can query system libvirt (for example via membership of the distribution's libvirt group, followed by a fresh login). Privileged operations use sudo. Creation checks the host commands and sets up the default NAT network if needed. You can also explicitly request installation with `create --install-host-packages`. Host packages are never installed implicitly.

Install from a built wheel (`pip install dist/vm_factory-*.whl`) or, once released, `pip install vm-factory` for the library and CLI. `pipx install vm-factory` installs the CLI in an isolated environment. The installed commands are `vmf` and `virtual_machine_factory`. All CLI examples use `vmf` and also work using `virtual_machine_factory` or `python -m vm_factory`.

## Python

```python
from vm_factory import VirtualMachine, VirtualMachineConfig, list_machines

config = VirtualMachineConfig(
    name="development",
    memory_mb=8192,
    vcpus=4,
    disk_size_gb=50,
)
vm = VirtualMachine(config)
vm.create()
result = vm.execute(["uname", "-a"])
print(result.stdout)
vm.shutdown()

for status in list_machines():
    print(status.name, status.state)
```

`create()` and `start()` return a `VMStatus` after the guest is ready. `shutdown()` requests graceful shutdown. Use `shutdown(wait=True, timeout=120)` to wait for confirmed power-off. The timeout includes forwarding cleanup and waiting for power-off after the graceful shutdown request. `status()` returns name, domain state, IP (if available), user, per-VM data directory, snapshot count and exposed, configured and active port counts. `ip()` discovers a usable IPv4 address. `wait_ready(timeout=120)` checks SSH, cloud-init completion and the provisioning success marker.

`execute()` accepts an argument sequence, quotes it for the guest shell, and returns `ExecutionResult(stdout, stderr, returncode)`. Remote nonzero exits are returned. SSH transport errors have exit status 255. Optional `input` sends text to stdin and `timeout` bounds the remote command. `ssh()` opens an interactive shell with no arguments, or streams a command to the terminal and returns its exit status.

Use `attach_share(path, alias=None)`, `share_status()` and `detach_share(alias_or_path)` for independent virtiofs shares. `destroy()` explicitly removes an owned domain, disk, snapshots, port configuration and share records. `create(replace=True)` explicitly replaces a previous VM. Both validate ownership. The library raises exceptions on local failures, including `OwnershipError`, `GuestUnavailableError`, `ProvisioningError` and `CommandError`. A `Runner` may be injected for tests.

## CLI

```bash
vmf --version
vmf create development --memory-mb 8192 --vcpus 4 --disk-size-gb 50
vmf list
vmf status development
vmf ssh development
vmf ssh development -- uname -a

vmf share attach development ~/dev/my-project
vmf share attach development "$HOME/another path" --alias "another project"
vmf share status development
vmf share detach development my-project

vmf shutdown development
vmf start development
vmf destroy development
```

VM-specific commands select a VM by name. Use `--data-dir /path/to/data`, `--libvirt-uri qemu:///system` or `--resource-dir /path/to/resources` to override selection. These options work before or after the command. Other libvirt URIs must address a local system QEMU instance with access to the same storage. Remote hosts and session-mode libvirt are outside the initial platform. Help and version work without a running libvirt daemon.

`vmf list` shows managed VMs in the selected data root, sorted by name, with their state, IP (when available) and snapshot count. It includes running and shut-off VMs as well as persisted identities whose domain is currently undefined. Successfully destroyed VMs and unrelated libvirt domains are excluded. If a URI is configured, the listing is restricted to that connection. Otherwise each VM's recorded URI is used. The command reports identity or libvirt query errors and needs no running daemon when the inventory is empty. The Python equivalent is `list_machines(data_dir=..., libvirt_uri=...)`, which returns a list of `VMStatus` values.

Destruction and `create --replace` remove all snapshots of the owned VM and ask for confirmation. Use `--yes` for unattended use. A matching name alone never authorizes adopting or deleting a domain. A replacement keeps the dedicated client SSH key, rotates the guest password and clears recorded SSH host keys.

## Configuration

Settings are resolved in increasing precedence.

1. Built-in defaults (8 GiB RAM, 4 vCPUs, 50 GiB disk, user `vmuser`, Xubuntu 26.04, UTC, US keyboard, 900-second readiness and 7200-second installer timeout).
2. The first `vm_factory_config.json` or `.vm_factory_config.json` in the current directory or home directory. Supply `--config PATH` (Python `config_path=Path(...)`) to select a JSON file explicitly.
3. Guest settings from an explicitly selected local recipe, when present.
4. Environment variables named `VM_FACTORY_<FIELD>` in uppercase, for example `VM_FACTORY_DATA_DIR`, `VM_FACTORY_LIBVIRT_URI`, `VM_FACTORY_READY_TIMEOUT`, `VM_FACTORY_GUEST_USER` and `VM_FACTORY_GUEST_PACKAGES` (space-separated package names).
5. Explicit CLI options or non-None fields of `VirtualMachineConfig`. Port publishing options are accepted only from explicit CLI or Python inputs.

The data root defaults to an existing local `.data` directory, otherwise `$XDG_DATA_HOME/vm-factory` or `~/.local/share/vm-factory`. Each name has a separate `vms/NAME/` directory, private state, lock, SSH key, known hosts, password, seed, disk and share records. The verified ISO cache is shared across VMs in the chosen root. The persisted identity fixes the libvirt URI and guest username for an existing VM. Explicit configuration conflicts fail, and the domain UUID and original disk inode are verified for every ownership-sensitive operation. Keep the data root stable while the domain exists.

Additional JSON/Python fields include `guest_user`, `xubuntu_series`, `timezone`, `locale`, `keyboard_layout`, `keyboard_variant`, `memory_mb`, `vcpus`, `disk_size_gb`, `ready_timeout`, `install_timeout`, `guest_packages` and `post_install_script`. See the bundled application configuration schema. Resource overrides supply `packages_list`, `host_packages_list` and `default_network.xml`.

## Guest customization

The default guest includes SSH, the QEMU guest agent, Python, sudo and SPICE integration. It uses a dedicated SSH key and disables SSH password authentication. The guest account has passwordless sudo inside the disposable VM. The randomly generated GUI password is stored in the private `state/guest.password` file for local console use.

```bash
vmf create custom --guest-package git --guest-package ripgrep --post-install-script examples/custom_guest.sh
```

Or pass `guest_packages=["git", "ripgrep"]` and `post_install_script=Path("examples/custom_guest.sh")` in Python. Additional packages are installed by the unattended installer. The optional local script is copied into the guest and executed once with Bash as root during cloud-init. Its nonzero exit causes provisioning to fail. Cloud-init and the success marker must both indicate success before readiness. Script output is available in the guest cloud-init log. Failed installs are retained for diagnosis and explicit replacement.

## Local VM recipes

A recipe bundles reusable VM settings and optional provisioning inputs in a local directory. Keep application-specific recipes in the corresponding application's repository.

```text
my-recipe/
├── recipe.json       # Required, may contain {}
├── setup.sh          # Optional
└── files/            # Optional, copied recursively
    └── config/
        └── example.conf
```

For example, `recipe.json` can contain:

```json
{
  "guest_user": "developer",
  "memory_mb": 8192,
  "vcpus": 4,
  "disk_size_gb": 50,
  "guest_packages": ["git", "curl"]
}
```

The supported fields are `memory_mb`, `vcpus`, `disk_size_gb`, `guest_user`, `xubuntu_series`, `timezone`, `locale`, `keyboard_layout`, `keyboard_variant`, `ready_timeout`, `install_timeout`, `guest_packages` and [`exposed_ports`](#exposed-ports-in-recipes). Unknown properties, including host paths, connection settings and VM names, are rejected. The configuration order above applies. With a recipe, mandatory packages and additional packages from the application configuration, recipe, environment and explicit options are combined in that order, with duplicates removed. Without a recipe, the highest-priority additional package list wins as before.

Create multiple independently owned VMs from the same recipe, optionally overriding individual settings:

```bash
vmf create worker-01 --recipe ./my-recipe
vmf create worker-02 --recipe ./my-recipe --vcpus 8 --guest-package vim
```

```python
from pathlib import Path
from vm_factory import VirtualMachine, VirtualMachineConfig

vm = VirtualMachine(VirtualMachineConfig("worker-03", recipe=Path("my-recipe"), memory_mb=16384))
vm.create()
```

Relative recipe paths are selected from the current directory and `~` and absolute paths are supported. Contents are always read relative to that recipe directory. Only `recipe.json`, `setup.sh` and `files/` are used. Nested directories, spaces and binary files are supported. Symbolic links and special files in recipe inputs are rejected.

After the installer adds packages, cloud-init extracts the resource files into the private root-owned directory `/var/lib/vm-factory/recipe/`. If `setup.sh` exists, it runs there as root using Bash, with `VM_FACTORY_GUEST_USER` and `VM_FACTORY_GUEST_HOME` set to the effective username and home directory. For example:

```bash
#!/usr/bin/env bash
set -euo pipefail
install -D -m 0644 files/config/example.conf /etc/example.conf
echo "Provisioned for $VM_FACTORY_GUEST_USER"
```

Review recipes before using them. Their setup scripts are trusted guest provisioning code. Keep secrets out of recipes and protect the private host seed and guest resources. The complete recipe is validated and read before privileged operations or replacement, and an effective `post_install_script` conflicts with a recipe's `setup.sh`. A failed setup leaves the VM available for diagnosis using `sudo cloud-init status --long` and `/var/log/cloud-init-output.log` in the guest. The success marker is created only after setup succeeds.

Recipes are read during VM construction for creation or explicit replacement. Ordinary commands select the existing VM by name and data root and need no recipe path. The source directory may be moved or removed after provisioning. Restart and snapshot restore use the existing guest state without rerunning setup.

### Disposable-VM recipe smoke test

On an Arch Linux host with the prerequisites above, run the following in Bash with a fresh VM name and data root. The recipe installs packages, copies a nested file and records each setup invocation inside the guest.

```bash
recipe_dir=$(mktemp -d)
data_dir=$(mktemp -d)
mkdir -p "$recipe_dir/files/config"
cat > "$recipe_dir/recipe.json" <<'EOF'
{
  "memory_mb": 4096,
  "vcpus": 2,
  "disk_size_gb": 30,
  "guest_packages": ["git", "ripgrep"]
}
EOF
printf 'recipe smoke test\n' > "$recipe_dir/files/config/example.conf"
cat > "$recipe_dir/setup.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
test "$VM_FACTORY_GUEST_HOME" = "/home/$VM_FACTORY_GUEST_USER"
install -D -m 0644 files/config/example.conf /etc/example.conf
echo setup >> /var/lib/vm-factory/recipe-runs
EOF

vmf --data-dir "$data_dir" create recipe-smoke --recipe "$recipe_dir"
sudo virsh -c qemu:///system dominfo recipe-smoke
vmf --data-dir "$data_dir" ssh recipe-smoke -- lsblk
vmf --data-dir "$data_dir" ssh recipe-smoke -- dpkg-query -W git ripgrep
vmf --data-dir "$data_dir" ssh recipe-smoke -- cat /etc/example.conf
vmf --data-dir "$data_dir" ssh recipe-smoke -- sudo wc -l /var/lib/vm-factory/recipe-runs
vmf --data-dir "$data_dir" shutdown recipe-smoke --wait
vmf --data-dir "$data_dir" start recipe-smoke
vmf --data-dir "$data_dir" ssh recipe-smoke -- sudo wc -l /var/lib/vm-factory/recipe-runs
rm -r -- "$recipe_dir"
vmf --data-dir "$data_dir" list
vmf --data-dir "$data_dir" shutdown recipe-smoke --wait
vmf --data-dir "$data_dir" start recipe-smoke
vmf --data-dir "$data_dir" ssh recipe-smoke -- cat /etc/example.conf
vmf --data-dir "$data_dir" destroy recipe-smoke --yes
```

Check for 4096 MiB RAM, 2 vCPUs and a 30 GiB disk, installed packages, the text `recipe smoke test` and a line count of one before and after restart. The guest should remain usable after the recipe is removed.

## TCP port publishing

VMs use libvirt's default NAT network. The hypervisor can reach the guest's
private IPv4 address. To make a service reachable through the hypervisor,
publish a TCP port explicitly:

```bash
vmf create development -p 8080:80 --publish 8443:443
vmf port add worker-01 192.168.1.100:8765:8765
vmf port add worker-02 192.168.1.100:8766:8765
vmf port list worker-01
vmf port remove worker-01 192.168.1.100:8765:8765
```

With the example hypervisor address, the two worker services are accessible
at `192.168.1.100:8765` and `192.168.1.100:8766` if the host firewall
allows incoming connections. Substitute the host's actual LAN address.

The mapping syntax is `[HOST_IP:]HOST_PORT:GUEST_PORT[/tcp]`. Ports must be
between 1 and 65535. IPv4 TCP is supported, including HTTP, HTTPS, WebSockets
and SSH. Unlike Docker, an omitted host IP defaults to **127.0.0.1**.
Specify the LAN IPv4 address explicitly or use `0.0.0.0` for all IPv4
interfaces. Host addresses must be available locally. Host port conflicts
(including wildcard listeners) fail instead of allocating a different port.

### Exposed ports in recipes

Recipes describe services independently of the host listener configuration.
For example, create `my-recipe/recipe.json` containing:

```json
{
    "guest_packages": ["curl"],
    "exposed_ports": [
        {"port": 8080, "description": "Web interface"},
        {"port": 8765, "protocol": "tcp", "description": "Management API"}
    ]
}
```

Each declaration requires an integer `port`. The protocol defaults to
`tcp` and the description to an empty string. Duplicate declarations,
unknown properties and other protocols are rejected. Host-side publishing
settings are not recipe properties.

```bash
# Record the declarations without publishing them.
vmf create worker-01 --recipe ./my-recipe
vmf port list worker-01

# Explicitly publish all declarations on host loopback.
vmf create worker-local --recipe ./my-recipe --publish-exposed

# Publish on the LAN, override the management port, and add local SSH.
vmf create worker-02 --recipe ./my-recipe \
    --publish-exposed --publish-address 192.168.1.100 \
    --publish 127.0.0.1:9000:8765 -p 2222:22
```

The last example publishes guest port 8080 at `192.168.1.100:8080`,
guest port 8765 at `127.0.0.1:9000`, and guest SSH at
`127.0.0.1:2222`. Generated mappings use matching host and guest ports;
explicit mappings override generated mappings for the same guest port and
protocol. Additional explicit mappings are included and identical mappings
deduplicated before checking conflicts. `--publish-address` requires
`--publish-exposed` and applies only to generated mappings.
`--publish-exposed` requires at least one exposed declaration.

### Python API

```python
from pathlib import Path
from vm_factory import PortMapping, VirtualMachine, VirtualMachineConfig

vm = VirtualMachine(
    VirtualMachineConfig(
        name="worker-01",
        recipe=Path("my-recipe"),
        publish_exposed=True,
        publish_address="192.168.1.100",
        published_ports=[PortMapping("127.0.0.1", 9000, 8765)],
    )
)
vm.create()

# Later, reopen the VM without the recipe.
vm = VirtualMachine(VirtualMachineConfig(name="worker-01"))
mapping = PortMapping.parse("2222:22")
vm.add_port(mapping)
for port in vm.list_ports():
    print(port.guest_port, port.host_address, port.host_port, port.state, port.description)
vm.remove_port(mapping)
```

### Runtime, persistence and host requirements

Port list reports declared and published ports, the current guest IP,
descriptions and observed `unpublished`, `inactive`, `active` or `failed`
states. VM status includes exposed, configured and active port counts.
The per-VM `state/ports.json` records declarations, desired mappings and
pending removals under the VM UUID. Starting older VMs without this file
requires no migration. The original recipe is no longer needed, and editing
it does not change an existing VM. Snapshot restoration preserves port
configuration.

Running VMs can acquire or remove mappings immediately. Stopped VMs
store desired mappings for their next start. Shutdown releases host ports,
and start verifies the current guest address and restores desired mappings.
A removal preserves the exposed declaration and is not recreated at restart.
Destroy and explicit replacement clean up the old identity's listeners.

Publishing requires the local `qemu:///system` connection, default NAT
network, systemd, nftables, iproute2 and system Python 3.11+. On Arch:

```bash
sudo pacman -S --needed nftables iproute2 python systemd
```

These publishing dependencies are included in explicit creation-time
`--install-host-packages` if publishing is requested. Ordinary VMs do not
require additional publishing components. VM Factory uses sudo for transient
systemd services, bind checks and isolated nftables traffic guards.

A systemd-supervised, sandboxed asynchronous TCP relay binds each configured
host endpoint and forwards to the verified guest NAT interface. The kernel
guards restrict marked outbound connections to the guest's bridge, tap and
MAC. The listener survives logout and is tied to the tap device, so a guest
power-off stops it. Stale guard tables are reconciled on the next start
or destruction. Host reboot removes transient resources; use
`vmf start VM_NAME` after reboot or after external VM startup. In-place
DHCP changes also require `vmf start` to reconcile; the guard prevents
forwarding to a different guest in the interim.

A userspace relay adds a TCP connection and copying overhead. The guest
sees the host NAT-network address as the client. The relay does not provide
encryption or authentication. Use HTTPS for applications handling sensitive
credentials. The host firewall remains responsible for permitting incoming
connections, and VM Factory's isolated guard tables must remain intact while
forwarding is active. The guest application must listen on its NAT address
or all guest interfaces; a service bound exclusively to guest `127.0.0.1`
cannot be reached through publishing.

### Troubleshooting and verification

- Inspect `vmf port list VM_NAME` for failed or pending-removal diagnostics.
  If service activation fails, check `journalctl -u UNIT` using the unit
  named by the error. Check dependencies, sudo authorization and whether
  the chosen address and port are free.
- Verify that the guest application listens on the guest NAT address and
  that the host firewall permits the host-side connection. An active
  mapping indicates a ready forwarding listener, independent of application
  readiness.
- Resolve conflicts or unavailable addresses before retrying
  `vmf start VM_NAME`. Failed activation retains the VM and its desired
  configuration. Retrying removal or start finishes pending cleanup.
- VM Factory reserves desired endpoints across VMs sharing a data root;
  actual socket binds enforce availability across independent roots and
  existing host applications.

For a disposable-VM smoke test, run `python3 -m http.server 8765 --bind 0.0.0.0`
inside a guest. Add the mapping using the LAN address, then curl the host
endpoint from another machine. Verify access after logout, shut down the
VM with `vmf shutdown VM_NAME --wait`, verify the host listener closes,
then start the VM and repeat the request. Repeat with a different host port
on a second guest. Remove one mapping and verify only its endpoint closes.
For recipe-backed VMs, rename the recipe directory and repeat listing and
restart. Test a WebSocket endpoint with a long-lived bidirectional session,
then remove or restart the VM and verify reconnection after reactivation.

## Sharing

Shares are mounted under `/home/vmuser/workspace/ALIAS` (adjust for a custom guest user). They export the actual host directory read-write with numeric Unix ownership preserved. For ordinary access, match the host user's UID/GID to the guest user's (normally 1000:1000). Guest changes affect host files immediately. Multiple distinct paths and aliases with spaces are supported. Repeat an attachment to recover a missing device or mount. Shares are live devices, restored automatically by `start()` after shutdown or reboot. After a restart outside VM Factory, repeat attach or run `start` to reconcile.

Detach unmounts only the guest virtiofs device. A failed detach leaves the share record pending. Retry detach before reattaching. Destruction removes the owned domain before deleting tracking records. No host bind mounts are created and neither operation removes shared host data.

## Offline snapshots

Save local recovery points of a fully shut-off VM. Snapshots contain independent copies of its QCOW2 guest disk and writable UEFI NVRAM. Restoring resets the guest disk and firmware together, preserving the VM UUID, disk inode, SSH credentials and host-side share records. Host directories shared over virtiofs remain live host data throughout the VM's lifetime. Changes to these files survive restoration. Host-side pending detach records also persist.

```bash
vmf shutdown development --wait --timeout 120
vmf snapshot create development pristine --description "Fresh Xubuntu installation"
vmf snapshot list development
vmf snapshot restore development pristine --yes
vmf start development
vmf shutdown development --wait
vmf snapshot delete development pristine --yes
```

Creation, restoration and deletion require confirmed power-off. Listing and the snapshot count in `status` also work while the VM runs. Restore and delete require confirmation unless `--yes` is supplied. Restore preserves the selected snapshot for repeated use and leaves the VM shut off.

The Python API provides the same operations directly.

```python
vm.shutdown(wait=True, timeout=120)
vm.create_snapshot("pristine", description="Fresh installation")
for snapshot in vm.list_snapshots():
    print(snapshot.name, snapshot.created_at, snapshot.description, snapshot.size_bytes)
vm.restore_snapshot("pristine")
vm.start()
```

Snapshots are stored privately in `DATA_DIR/vms/NAME/snapshots/VM_UUID/NAME/`, with metadata, `disk.qcow2` and `nvram.img`. Size in the listing is allocated filesystem space for the two image files. Copies use QEMU's sparse conversion and image locking. Allow space for each independent image, a temporary rollback pair during restore and potential growth of the target image. Copying, comparing and validating checksums can take time for large disks. Data is local and sensitive. Maintain independent backups for important data.

The initial implementation supports the default local `qemu:///system` configuration with one standalone QCOW2 disk, read-only UEFI pflash and libvirt's per-VM raw or QCOW2 NVRAM in `/var/lib/libvirt/qemu/nvram/`. It rejects active domains, managed-save state, external libvirt snapshots/checkpoints, autostart, backing chains, encryption, additional persistent devices and unsupported firmware. For a VM Factory guest, shut down fully and remove any external managed-save state or additional unsupported devices through libvirt before retrying. Firmware configuration, firmware file identity and image capacity must match the recovery point. VM Factory temporarily undefines the inactive domain with NVRAM retained during copying and restores its saved definition on completion. Avoid manually redefining, starting or accessing its storage externally during snapshot operations.

If creation or restoration is interrupted, VM Factory retains a transaction journal and any rollback images and blocks lifecycle changes until recovery. After resolving the reported cause (for example insufficient disk space or an image lock), use `vmf snapshot recover development` or `vm.recover_snapshots()`. Recovery rolls back an unfinished restore or reinstates the domain definition after a committed restore. If it cannot complete, preserve the snapshot directory and journal for inspection. See the [developer snapshot guide](docs/src/development/snapshots.rst) for the recorded phases and recovery behavior. Deletion is retryable using the same delete command. Destroy and explicit replacement remove every snapshot owned by the VM.

### Manual snapshot acceptance test

On a disposable host VM, use a fresh name and data directory. Adjust `vmuser` if configured differently.

```bash
export VM_FACTORY_DATA_DIR="$(mktemp -d)"
host_share="$(mktemp -d)"
vmf create development
vmf ssh development -- touch /tmp/example
vmf share attach development "$host_share" --alias project
vmf shutdown development --wait
vmf snapshot create development pristine --description "Fresh installation"
vmf start development
vmf ssh development -- touch /home/vmuser/after-snapshot
vmf ssh development -- touch /home/vmuser/workspace/project/host-change
vmf shutdown development --wait
vmf snapshot create development modified
vmf snapshot list development
vmf snapshot restore development pristine --yes
vmf start development
vmf ssh development -- test ! -e /home/vmuser/after-snapshot
vmf ssh development -- test -f /home/vmuser/workspace/project/host-change
vmf shutdown development --wait
vmf snapshot restore development modified --yes
vmf start development
vmf ssh development -- test -f /home/vmuser/after-snapshot
vmf ssh development -- test -f /home/vmuser/workspace/project/host-change
vmf snapshot list development
vmf shutdown development --wait
vmf snapshot delete development pristine --yes
vmf snapshot list development
vmf destroy development --yes
vmf snapshot list development
test -f "$host_share/host-change"
test -z "$(find "$VM_FACTORY_DATA_DIR/vms/development/snapshots" -mindepth 1 -print -quit)"
```

Confirm both restores boot and accept SSH commands, the first listing contains both snapshots, the deletion leaves only `modified`, and the final listing is empty. The host file and its contents survive both restores and destruction.

## Troubleshooting

- For libvirt connection errors, check `systemctl status libvirtd`, `virsh -c qemu:///system list --all`, group membership and sudo authorization.
- For installation problems, inspect `sudo virsh console NAME` or open the guest in virt-viewer. A finite installer timeout covers failures that leave the installer running.
- If the guest fails readiness, check its console and `sudo cloud-init status --long` / `/var/log/cloud-init-output.log` inside the VM.
- ISO cache contents are checked against SHA256SUMS on every use. Remove a corrupt cached ISO manually before retrying.
- Ownership errors require inspecting the domain UUID, stored identity and disk. Preserve identity records when diagnosing a conflict. An interruption between exclusive disk creation and identity persistence can require manual examination of the untracked disk.
- If a share is busy, stop processes using it inside the guest and retry detach. If the guest reports an existing mount or nonempty target, inspect the guest mount path before retrying.

## Manual end-to-end verification (disposable VM)

On an Arch Linux KVM host with the prerequisites above, run these steps as a normal user. Use a fresh name and data directory. The explicit destroy confirmation is appropriate only for this disposable test.

```bash
export VM_FACTORY_DATA_DIR="$(mktemp -d)"
host_share="$(mktemp -d)"
printf 'keep me\n' > "$host_share/sentinel.txt"
vmf create vm-factory-smoke
vmf status vm-factory-smoke
vmf ssh vm-factory-smoke -- uname -a
vmf share attach vm-factory-smoke "$host_share" --alias 'test share'
vmf ssh vm-factory-smoke -- cat '/home/vmuser/workspace/test share/sentinel.txt'
vmf share status vm-factory-smoke
vmf share detach vm-factory-smoke 'test share'
test "$(cat "$host_share/sentinel.txt")" = 'keep me'
vmf shutdown vm-factory-smoke --wait
vmf start vm-factory-smoke
vmf share attach vm-factory-smoke "$host_share" --alias 'test share'
vmf destroy vm-factory-smoke --yes
test "$(cat "$host_share/sentinel.txt")" = 'keep me'
```

## Development and attribution

Create a virtual environment from the repository root and install the complete development environment.

**Bash**

```bash
python -m venv venv
source venv/bin/activate
pip install -e '.[dev]'
```

**Fish**

```fish
python -m venv venv
source venv/bin/activate.fish
pip install -e '.[dev]'
```

An editable installation makes the local source available to Python and installs the `vmf` and `virtual_machine_factory` CLI entry points. Changes to Python source take effect in subsequent invocations without reinstalling. Reinstall after changing project metadata, dependencies or entry points, or to refresh installed version metadata after changing Git revisions or tags.

For a regular installation from source, run `pip install .`. Use `pip install -e .` for an editable installation with runtime dependencies only. Each optional dependency group can also be installed individually, for example `pip install -e '.[test]'`.

| Extra | Tools |
| --- | --- |
| `test` | pytest |
| `lint` | Black and Ruff (tox checks formatting with Black) |
| `type` | mypy and PyYAML type stubs |
| `docs` | Sphinx and its Read the Docs theme |
| `dev` | All of the above, plus tox, build and Twine |

Run the full Python 3.11–3.14, pytest, formatting, typing, installed CLI and Sphinx checks, or select individual environments. Tox installs wheels with the matching extras in isolated environments. Tests use fake command runners and temporary files.

```bash
tox
tox -e pytest -- tests/test_provision.py
tox -e lint,type,cli,docs
```

For implementation walkthroughs, see the [Sphinx developer guide](docs/src/development/index.rst).
Run `tox -e docs` and open `docs/build/html/index.html` in a browser.
The guide includes clickable activity diagrams and source links. See
[documentation maintenance](docs/src/development/documentation.rst) for
editing, exporting and validating native draw.io diagrams.

Build and validate the wheel and source distribution locally.

```bash
python -m build
python -m twine check dist/*
```

Package metadata, dependencies and tool configuration live in `pyproject.toml`. Versioneer 0.29 is a build-time dependency connected to setuptools through the minimal `setup.py`. The generated `vm_factory/_version.py` derives the version from Git tags, revisions and working tree state in source checkouts and supports Git archives. Built distributions embed their version and can report it without Git or Versioneer installed.

GPLv3. Copyright (C) 2024 Torsten Wylegala (twyleg). Initialized using [template_project_python at 1a7855da288716919a68dbdc1e3c5d603368e9ca](https://github.com/twyleg/template_project_python/tree/1a7855da288716919a68dbdc1e3c5d603368e9ca). VM provisioning, lifecycle, system and share behavior adapted from [agent_worker at 98e365f864bc4e454c0551447782732bc3f66100](https://github.com/twyleg/agent_worker/tree/98e365f864bc4e454c0551447782732bc3f66100). The root contributor guidance is adapted from [agent_worker_service at e9c760d103da506f115911a21c60efe58e15ce09](https://github.com/twyleg/agent_worker_service/blob/e9c760d103da506f115911a21c60efe58e15ce09/AGENTS.md).
