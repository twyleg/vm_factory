.. _lifecycle:

VM lifecycle
============

The CLI dispatches list, start, status and shutdown through the same public
operations as Python callers.

.. code-block:: console

   $ vm_factory list
   $ vm_factory status development
   $ vm_factory shutdown development --wait --timeout 120
   $ vm_factory start development

.. activity-diagram:: lifecycle

   Start validates ownership, boots a shut-off domain if necessary, waits for
   readiness and restores shares. Status observes the domain, optional IP and snapshot count.
   Shutdown optionally waits for power-off.

Start
-----

:meth:`vm_factory.VirtualMachine.start` takes the per-VM lock, requires a
matching owned domain and reads ``domstate``. It issues ``virsh start``
for ``shut off``, accepts ``running``, and rejects other states such as
paused. The guest must pass :ref:`readiness checks <provisioning>`;
:source:`vm_factory.shares.Shares.restore` then reconciles each share unless
its record has pending detach. A share restoration error propagates even
if the VM is already running. A successful call returns a running
:class:`vm_factory.VMStatus`.

Status and shutdown
-------------------

:func:`vm_factory.list_machines` resolves the selected data root using the
same configuration precedence as individual VM commands. It scans direct
VM directories for ``state/vm.json`` and filters by the configured libvirt
URI if present. It uses the recorded connection and guest account for each
matching identity and calls
:meth:`vm_factory.VirtualMachine.status` through the usual ownership checks.
Results are sorted by name. Persisted identities with no domain are reported
as ``undefined``; directories left after successful destruction have no
identity and are skipped. The inventory performs no VM mutations; an empty
inventory requires no libvirt queries. Invalid identities, ownership
conflicts and failed checked queries cause the listing to fail with an error.

:meth:`vm_factory.VirtualMachine.status` finds the owned domain using read-only
libvirt queries. No domain yields state ``undefined``. A running domain
triggers IP discovery, and an unavailable IP alone yields ``None``.
Ownership conflicts or failed checked queries propagate to the caller.
Status observes the domain and published snapshot directories without taking
the mutation lock. Explicit snapshot listing validates metadata under the lock.
An incomplete snapshot transaction blocks lifecycle operations until recovery.

:meth:`vm_factory.VirtualMachine.shutdown` takes the lock and validates
the domain, then issues ``virsh shutdown`` unless already shut off. This
requests graceful shutdown and returns by default. With ``wait=True`` or
``--wait``, the same lock covers a bounded poll of ``domstate`` until
``shut off``. The timeout defaults to 120 seconds and raises
:class:`vm_factory.GuestUnavailableError` without forcing power-off. The VM disk, credentials and share records persist across
shutdown and restart. Share devices are live attachments and are restored
by VM Factory after restart.

Tests
-----

:source:`Managed VM inventory <tests.test_vm.test_list_machines>`,
:source:`Public lifecycle sequence <tests.test_vm.test_public_lifecycle_and_ssh_argument_boundaries>`
and :source:`Shares across restart <tests.test_vm.test_multiple_shares_spaces_restart_and_host_data_survival>`.

See :ref:`configuration`, :ref:`sharing`, :ref:`destruction` and :ref:`snapshots`.
