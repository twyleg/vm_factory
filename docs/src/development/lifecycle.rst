.. _lifecycle:

VM lifecycle
============

The CLI dispatches start, status and shutdown through the same public
operations as Python callers.

.. code-block:: console

   $ vm_factory status development
   $ vm_factory shutdown development
   $ vm_factory start development

.. activity-diagram:: lifecycle

   Start validates ownership, boots a shut-off domain if necessary, waits for
   readiness and restores shares. Status observes the domain and optional IP.
   Shutdown requests a graceful stop and returns.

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

:meth:`vm_factory.VirtualMachine.status` finds the owned domain using read-only
libvirt queries. No domain yields state ``undefined``. A running domain
triggers IP discovery, and an unavailable IP alone yields ``None``.
Ownership conflicts or failed checked queries propagate to the caller.
Status observes without taking the mutation lock.

:meth:`vm_factory.VirtualMachine.shutdown` takes the lock and validates
the domain, then issues ``virsh shutdown`` unless already shut off. This
requests graceful shutdown; use status to confirm ``shut off`` before
starting again. The VM disk, credentials and share records persist across
shutdown and restart. Share devices are live attachments and are restored
by VM Factory after restart.

Tests
-----

:source:`Public lifecycle sequence <tests.test_vm.test_public_lifecycle_and_ssh_argument_boundaries>`
and :source:`Shares across restart <tests.test_vm.test_multiple_shares_spaces_restart_and_host_data_survival>`.

See :ref:`configuration`, :ref:`sharing` and :ref:`destruction`.
