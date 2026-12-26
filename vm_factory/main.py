"""Thin command-line interface using simple-python-app's subcommand registration."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from simple_python_app.subcommand_application import Command, SubcommandApplication

from vm_factory import PortMapping, VirtualMachine, VirtualMachineConfig, VMStatus, __version__, list_machines
from vm_factory.system import CommandError


def port_mapping(value: str) -> PortMapping:
    try:
        return PortMapping.parse(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def confirm(message: str, yes: bool) -> None:
    if not yes and input(f"{message} [y/N] ").strip().lower() not in ("y", "yes"):
        raise RuntimeError("Operation cancelled")


def print_status(status: VMStatus) -> None:
    print(
        f"VM: {status.name}\nState: {status.state}\nIP: {status.ip or 'unavailable'}\nGuest user: {status.guest_user}\nData: {status.data_dir}\nSnapshots: {status.snapshot_count}"
    )
    print(f"Ports: {status.exposed_port_count} exposed, {status.configured_port_count} configured, {status.active_port_count} active")


class Application(SubcommandApplication):
    def __init__(self) -> None:
        super().__init__(application_name="vm_factory", version=__version__, shell_enabled=False)
        self._arg_parser.prog = "vmf"
        self._arg_parser.description = "Create and manage disposable Xubuntu VMs"
        self._arg_parser.add_argument("-h", "--help", action="help")
        self._arg_parser.add_argument("-v", "--version", action="version", version=__version__)
        self.add_options(self._arg_parser)
        self.add_arguments()

    @staticmethod
    def add_options(parser: argparse.ArgumentParser) -> None:
        # Suppressed defaults permit options before or after a subcommand.
        parser.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help="VM data root")
        parser.add_argument("--libvirt-uri", default=argparse.SUPPRESS, help="Libvirt connection URI")
        parser.add_argument("--resource-dir", type=Path, default=argparse.SUPPRESS, help="Provisioning resource directory")
        parser.add_argument("-c", "--config", type=Path, default=argparse.SUPPRESS, help="JSON configuration file")

    def register(self, name: str, description: str, handler: Command.Handler, *, requires_name: bool = True) -> argparse.ArgumentParser:
        command = self.add_subcommand(name, help=description, description=description, handler=handler)
        parser = command.parser
        self.add_options(parser)
        if requires_name:
            parser.add_argument("name", help="VM name")
        return parser

    def add_arguments(self) -> None:
        create = self.register("create", "Install and start a VM", self.create)
        for option in ("memory-mb", "vcpus", "disk-size-gb", "ready-timeout", "install-timeout"):
            create.add_argument(f"--{option}", type=int)
        create.add_argument("--guest-package", dest="guest_packages", action="append", help="Additional guest package (repeatable)")
        create.add_argument("--post-install-script", type=Path)
        create.add_argument("--recipe", type=Path, help="Local recipe directory containing recipe.json")
        create.add_argument("--publish", "-p", action="append", type=port_mapping, default=[], help="[HOST_IP:]HOST_PORT:GUEST_PORT[/tcp]")
        create.add_argument("--publish-exposed", action="store_true", help="Publish all recipe-defined ports")
        create.add_argument("--publish-address", help="IPv4 listening address for published exposed ports")
        create.add_argument("--replace", action="store_true", help="Destroy and replace an owned VM, including snapshots")
        create.add_argument("--yes", "-y", action="store_true", help="Confirm replacement")
        create.add_argument("--install-host-packages", action="store_true", help="Explicitly install Arch host packages using pacman")
        self.register("list", "List managed VMs and their status", self.vm_list, requires_name=False)
        self.register("status", "Show VM status and IP", self.status)
        self.register("start", "Boot a VM and restore its shares", self.start_vm)
        shutdown = self.register("shutdown", "Request graceful shutdown", self.shutdown)
        shutdown.add_argument("--wait", action="store_true", help="Wait for confirmed power-off")
        shutdown.add_argument("--timeout", type=float, default=120, help="Shutdown wait timeout in seconds")
        destroy = self.register("destroy", "Destroy an owned VM, disk and snapshots", self.destroy)
        destroy.add_argument("--yes", "-y", action="store_true", help="Confirm destruction")
        ssh = self.register("ssh", "Open a guest shell or run a command", self.ssh)
        ssh.add_argument("command", nargs=argparse.REMAINDER, help="Remote command following --")
        share = self.root_command.add_subcommand("share", help="Manage virtiofs shares")
        self.add_options(share.parser)
        attach = self.register("share attach", "Attach a host directory", self.attach)
        attach.add_argument("path", type=Path)
        attach.add_argument("--alias", help="Guest directory name")
        self.register("share status", "Show tracked shares and mount status", self.share_status)
        detach = self.register("share detach", "Detach a share by alias or host path", self.detach)
        detach.add_argument("selector")
        port = self.root_command.add_subcommand("port", help="Manage TCP port publishing")
        self.add_options(port.parser)
        add_port = self.register("port add", "Publish a guest port", self.port_add)
        add_port.add_argument("mapping", type=port_mapping)
        self.register("port list", "List declared and published ports", self.port_list)
        remove_port = self.register("port remove", "Remove a TCP mapping", self.port_remove)
        remove_port.add_argument("mapping", type=port_mapping)
        snapshot = self.root_command.add_subcommand("snapshot", help="Manage offline VM snapshots")
        self.add_options(snapshot.parser)
        save = self.register("snapshot create", "Create an offline snapshot", self.snapshot_create)
        save.add_argument("snapshot_name")
        save.add_argument("--description")
        self.register("snapshot list", "List snapshots in creation order", self.snapshot_list)
        restore = self.register("snapshot restore", "Restore an offline snapshot", self.snapshot_restore)
        restore.add_argument("snapshot_name")
        restore.add_argument("--yes", "-y", action="store_true", help="Confirm restore")
        delete = self.register("snapshot delete", "Delete an offline snapshot", self.snapshot_delete)
        delete.add_argument("snapshot_name")
        delete.add_argument("--yes", "-y", action="store_true", help="Confirm deletion")
        self.register("snapshot recover", "Recover an interrupted snapshot operation", self.snapshot_recover)

    def vm(self, args: argparse.Namespace) -> VirtualMachine:
        config = VirtualMachineConfig(
            name=args.name,
            data_dir=getattr(args, "data_dir", None),
            libvirt_uri=getattr(args, "libvirt_uri", None),
            resource_dir=getattr(args, "resource_dir", None),
            memory_mb=getattr(args, "memory_mb", None),
            vcpus=getattr(args, "vcpus", None),
            disk_size_gb=getattr(args, "disk_size_gb", None),
            ready_timeout=getattr(args, "ready_timeout", None),
            install_timeout=getattr(args, "install_timeout", None),
            guest_packages=getattr(args, "guest_packages", None),
            post_install_script=getattr(args, "post_install_script", None),
            recipe=getattr(args, "recipe", None),
            published_ports=getattr(args, "publish", ()),
            publish_exposed=getattr(args, "publish_exposed", False),
            publish_address=getattr(args, "publish_address", None),
        )
        return VirtualMachine(config, config_path=getattr(args, "config", None))

    def create(self, args: argparse.Namespace) -> int:
        vm = self.vm(args)
        if args.replace:
            confirm(f"Replace VM '{args.name}' and delete its disk and snapshots?", args.yes)
        print_status(vm.create(replace=args.replace, install_host_packages=args.install_host_packages))
        return 0

    def status(self, args: argparse.Namespace) -> int:
        print_status(self.vm(args).status())
        return 0

    def vm_list(self, args: argparse.Namespace) -> int:
        machines = list_machines(
            data_dir=getattr(args, "data_dir", None),
            libvirt_uri=getattr(args, "libvirt_uri", None),
            resource_dir=getattr(args, "resource_dir", None),
            config_path=getattr(args, "config", None),
        )
        if not machines:
            print("No managed VMs found.")
            return 0
        name_width = max(4, max(len(machine.name) for machine in machines))
        print(f"{'NAME':<{name_width}}  {'STATE':<15}  {'IP':<15}  SNAPSHOTS")
        for machine in machines:
            print(f"{machine.name:<{name_width}}  {machine.state:<15}  {machine.ip or 'unavailable':<15}  {machine.snapshot_count}")
        return 0

    def start_vm(self, args: argparse.Namespace) -> int:
        print_status(self.vm(args).start())
        return 0

    def shutdown(self, args: argparse.Namespace) -> int:
        self.vm(args).shutdown(wait=args.wait, timeout=args.timeout)
        print("VM shut off." if args.wait else "Graceful shutdown requested.")
        return 0

    def destroy(self, args: argparse.Namespace) -> int:
        vm = self.vm(args)
        confirm(f"Destroy VM '{args.name}' and delete its disk and snapshots?", args.yes)
        vm.destroy()
        print("VM destroyed.")
        return 0

    def ssh(self, args: argparse.Namespace) -> int:
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        return self.vm(args).ssh(command)

    def attach(self, args: argparse.Namespace) -> int:
        status = self.vm(args).attach_share(args.path, args.alias)
        print(f"Mounted {status.host_path} at {status.guest_path}")
        return 0

    def detach(self, args: argparse.Namespace) -> int:
        self.vm(args).detach_share(args.selector)
        print("Share detached.")
        return 0

    def share_status(self, args: argparse.Namespace) -> int:
        shares = self.vm(args).share_status()
        if not shares:
            print("No tracked shares.")
        for share in shares:
            pending = " (detach pending)" if share.pending_detach else ""
            host = "available" if share.host_available else "unavailable"
            print(f"{share.alias}: {share.host_path} ({host}) -> {share.guest_path} ({share.guest_state}){pending}")
        return 0

    def port_add(self, args: argparse.Namespace) -> int:
        self.vm(args).add_port(args.mapping)
        return 0

    def port_remove(self, args: argparse.Namespace) -> int:
        self.vm(args).remove_port(args.mapping)
        return 0

    def port_list(self, args: argparse.Namespace) -> int:
        ports = self.vm(args).list_ports()
        print(f"{'GUEST PORT':<11} {'PROTOCOL':<8} {'HOST ADDRESS':<15} {'HOST PORT':<9} {'GUEST IP':<15} {'STATE':<11} DESCRIPTION")
        for port in ports:
            print(
                f"{port.guest_port:<11} {port.protocol:<8} {port.host_address or '-':<15} "
                f"{str(port.host_port or '-'):<9} {port.guest_ip or '-':<15} {port.state:<11} {port.description or '-'}"
            )
            if port.diagnostic:
                print(f"  {port.diagnostic}")
        return 0

    def snapshot_create(self, args: argparse.Namespace) -> int:
        snapshot = self.vm(args).create_snapshot(args.snapshot_name, description=args.description)
        print(f"Created snapshot '{snapshot.name}'.")
        return 0

    def snapshot_list(self, args: argparse.Namespace) -> int:
        snapshots = self.vm(args).list_snapshots()
        print(f"{'NAME':<24} {'CREATED (UTC)':<22} {'SIZE (MiB)':>12}  DESCRIPTION")
        for snapshot in snapshots:
            created = snapshot.created_at.strftime("%Y-%m-%d %H:%M:%S")
            size = f"{snapshot.size_bytes / 1024**2:.1f}" if snapshot.size_bytes is not None else "unknown"
            print(f"{snapshot.name:<24} {created:<22} {size:>12}  {snapshot.description or ''}")
        return 0

    def snapshot_restore(self, args: argparse.Namespace) -> int:
        confirm(
            f"Restore snapshot '{args.snapshot_name}' of VM '{args.name}'?\nAll changes to the guest disk and writable firmware since this snapshot was created will be lost.\nContinue?",
            args.yes,
        )
        self.vm(args).restore_snapshot(args.snapshot_name)
        print("Snapshot restored.")
        return 0

    def snapshot_delete(self, args: argparse.Namespace) -> int:
        confirm(f"Delete snapshot '{args.snapshot_name}' of VM '{args.name}'?", args.yes)
        self.vm(args).delete_snapshot(args.snapshot_name)
        print("Snapshot deleted.")
        return 0

    def snapshot_recover(self, args: argparse.Namespace) -> int:
        self.vm(args).recover_snapshots()
        print("Snapshot recovery complete.")
        return 0

    def start(self, argv: list[str] | None = None) -> int:
        # The framework's generic parser accepts unknown arguments and can
        # report malformed input as successful. Use strict parsing and its
        # SubcommandApplication dispatch without framework logging of argv.
        try:
            args = self._arg_parser.parse_args(argv)
            return self.run(args)
        except self.CustomHelpAction.HelpRequested:
            return 0
        except SystemExit as exc:
            return int(exc.code or 0)
        except argparse.ArgumentError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130
        except subprocess.TimeoutExpired:
            print("ERROR: Operation timed out. Check the VM state and retry.", file=sys.stderr)
            return 1
        except (OSError, ValueError, RuntimeError, EOFError, subprocess.SubprocessError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return max(1, exc.returncode) if isinstance(exc, CommandError) else 1


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(Application().start(argv))
