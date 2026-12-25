API
===

.. autoclass:: vm_factory.VirtualMachine
   :members: create, start, wait_ready, status, ip, shutdown, destroy, execute, ssh, attach_share, share_status, detach_share
   :undoc-members:

.. autoclass:: vm_factory.Runner
   :members: run
   :undoc-members:

.. automodule:: vm_factory
   :members: VirtualMachineConfig, VMStatus, ExecutionResult, ShareStatus, OwnershipError, GuestUnavailableError, ProvisioningError, CommandError
   :imported-members:
