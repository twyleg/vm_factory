"""Create a disposable development VM and execute a command."""

from vm_factory import VirtualMachine, VirtualMachineConfig


def main() -> None:
    config = VirtualMachineConfig(name="development", memory_mb=8192, vcpus=4, disk_size_gb=50)
    vm = VirtualMachine(config)
    vm.create()
    try:
        result = vm.execute(["uname", "-a"])
        print(result.stdout)
        if result.returncode:
            raise RuntimeError(result.stderr)
    finally:
        vm.shutdown()


if __name__ == "__main__":
    main()
