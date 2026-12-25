.. _sharing:

Directory sharing
=================

Shares export the selected actual host directory read-write through virtiofs.
Aliases select mount points under ``/home/GUEST_USER/workspace/``; paths
and aliases can include spaces.

.. code-block:: console

   $ vm_factory share attach development ~/dev/my-project
   $ vm_factory share status development
   $ vm_factory share detach development my-project

The API exposes :meth:`vm_factory.VirtualMachine.attach_share`,
:meth:`vm_factory.VirtualMachine.share_status` and
:meth:`vm_factory.VirtualMachine.detach_share`.

Attach and reconcile
--------------------

.. activity-diagram:: sharing

   Shares.attach() validates ownership, canonicalizes the path and saves a
   record before hotplug. Shares._attach() reconciles the actual virtiofs
   device and mounts it inside the guest, including on repeated attachment.

:source:`vm_factory.shares.Share.create` derives a key from the canonical
absolute host path (SHA256) and a virtiofs tag from that key. The alias
defaults to the final path component. :source:`vm_factory.shares.Shares.attach`
takes the VM lock, requires a running owned domain, checks that the path is
a directory and validates the alias and record. A matching path/alias
reuses the record; mismatched aliases for the same path or the same alias
for distinct paths are rejected.

Records are written atomically **before hotplug**. A failed virsh response
can still mean the device was attached, so the record allows retry to detect
and reuse the live export. :source:`vm_factory.shares.Shares.live_export`
checks the tag, source path and virtiofs driver, rejecting conflicting tags
or multiple matches. If no export exists, attach generates device XML and
issues ``virsh attach-device --live``. A missing host directory or pending
detach prevents attachment.

The host then calls the installed helper over SSH as
``sudo -n python3 /usr/local/lib/vm-factory/project.py mount PATH TAG``.
Inside the guest :source:`vm_factory.guest.project.mount` checks for
symlinks, existing mounts and nonempty directories. A matching mount is
idempotent; another filesystem or nonempty target is rejected. Ordinary
host Unix ownership is preserved. Matching UID/GID allows ordinary
guest access. Host data is affected immediately by guest writes.

State, restoration and status
------------------------------

.. activity-diagram:: sharing-status

   The host path is exported with a tag and mounted at the alias in the
   guest. On start, restore reconciles nonpending records. Status compares
   records with live devices and guest mounts without mutating them.

Each JSON record in ``state/shares/`` contains the host path, alias, tag
and ``pending_detach``. Its accompanying XML describes the source
directory and target tag. The live device disappears when the guest is
powered off; the JSON record survives until detach or destruction.
:source:`vm_factory.shares.Shares.restore` runs after start readiness and
reattaches all records except those pending detach. A restart initiated
outside the library can be reconciled by repeating attach or start.

:source:`vm_factory.shares.Shares.status` takes the VM lock and checks
domain state, host path availability and the live export. When the domain
is running and the export exists, guest ``findmnt`` compares its source
and type. Each :class:`vm_factory.ShareStatus` reports pending detach,
host availability and one of ``mounted``, ``not mounted``,
``conflict`` or ``unavailable``. SSH probe errors can result in
unavailable; a conflicting live device raises an ownership error.

Detach and recovery
-------------------

.. activity-diagram:: share-detach

   Detach checks ownership and saves pending_detach before unmounting and
   removing the live device. Tracking files are deleted only once the
   required cleanup succeeds.

:source:`vm_factory.shares.Shares.detach` accepts a path or alias and
requires exactly one matching record. It requires a persisted identity
and a running or fully shut-off domain (an absent domain is treated as
shut off). The pending flag is persisted before side effects so interrupted
detach will not be undone by restore.

For a running domain, it validates the live device and calls
:source:`vm_factory.guest.project.unmount` through SSH. The helper accepts
an absent mount, unmounts only a matching tag/type, and rejects symlinks
and unrelated mounts. If a live device existed, the host requests
``detach-device --live`` and polls for disappearance for up to 30 seconds.
With no running domain, only the tracking files require cleanup.
A failure leaves the pending record. Resolve the cause (for example a busy
guest mount), then retry detach before attaching again.

Destruction removes the owned domain before calling
:source:`vm_factory.shares.Shares.cleanup`. No host bind mounts are created.
Detach and destruction preserve the exported host directory and files.
See :ref:`destruction`.

Tests
-----

* :source:`Multiple shares, spaces, restart and data survival <tests.test_vm.test_multiple_shares_spaces_restart_and_host_data_survival>`
* :source:`Interrupted attach/detach <tests.test_vm.test_failed_share_attach_and_detach_are_recoverable>`
* :source:`Guest mount identity <tests.test_guest_shares.test_mount_is_idempotent_and_preserves_existing_mount>`
* :source:`Guest mount path validation <tests.test_guest_shares.test_mount_rejects_nonempty_directory_and_symlink>`

See also :ref:`configuration`, :ref:`ssh` and :ref:`lifecycle`.
