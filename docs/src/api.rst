API
===

.. autoclass:: vm_factory.VirtualMachine
   :members: create, start, wait_ready, status, ip, shutdown, destroy, execute, ssh, attach_share, share_status, detach_share, create_snapshot, list_snapshots, restore_snapshot, delete_snapshot, recover_snapshots, add_port, list_ports, remove_port
   :undoc-members:

.. autoclass:: vm_factory.Runner
   :members: run
   :undoc-members:

.. autofunction:: vm_factory.list_machines

.. automodule:: vm_factory
   :members: VirtualMachineConfig, VMStatus, ExecutionResult, ShareStatus, Snapshot, SnapshotError, OwnershipError, GuestUnavailableError, ProvisioningError, CommandError, ExposedPort, PortMapping, PortStatus, PortError
   :imported-members:
