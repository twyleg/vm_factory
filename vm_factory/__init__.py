# Copyright (C) 2024 twyleg
"""Create and manage disposable Xubuntu virtual machines."""

from vm_factory import _version
from vm_factory.settings import OwnershipError, VirtualMachineConfig
from vm_factory.shares import ShareStatus
from vm_factory.snapshots import Snapshot, SnapshotError
from vm_factory.system import CommandError, Runner
from vm_factory.vm import ExecutionResult, GuestUnavailableError, VirtualMachine, VMStatus, list_machines
from vm_factory.provision import ProvisioningError

__version__ = _version.get_versions()["version"]

__all__ = [
    "VirtualMachine",
    "VirtualMachineConfig",
    "VMStatus",
    "list_machines",
    "ExecutionResult",
    "ShareStatus",
    "Snapshot",
    "SnapshotError",
    "OwnershipError",
    "GuestUnavailableError",
    "ProvisioningError",
    "CommandError",
    "Runner",
]
