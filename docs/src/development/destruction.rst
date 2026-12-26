.. _destruction:

Destruction and ownership
=========================

.. code-block:: console

   $ vmf destroy development

The CLI requests confirmation unless ``--yes`` is given. The Python API
:meth:`vm_factory.VirtualMachine.destroy` is already an explicit destructive
operation. Creation with replacement uses the same internal cleanup.

.. activity-diagram:: destruction

   VirtualMachine destroys only a proven owned domain and disk, checks for
   other disk references, removes share tracking after domain removal, and
   removes snapshots of the owning UUID and clears the identity when cleanup completes.

Safety checks
-------------

:source:`vm_factory.vm.VirtualMachine._destroy_locked` runs under the VM lock.
It reads :source:`vm_factory.settings.Identity` and calls
:source:`vm_factory.vm.VirtualMachine.owned_domain`. The latter lists domain
names and, when needed, UUIDs to detect a renamed domain. It checks UUID,
disk source path and disk identity against persisted state. Failed libvirt
queries abort rather than being interpreted as absence.

:source:`vm_factory.vm.VirtualMachine.check_disk` requires a regular file
with a single hard link and the recorded device/inode. A missing disk is
an ownership error if the domain is present; a missing disk after domain
removal can be valid recovery state. Without identity, destruction can
return successfully only if no conflicting domain or disk exists.

After ownership verification, :source:`vm_factory.ports.Ports.deactivate_all`
stops forwarding and removes its guard tables. A cleanup error retains the
identity and state for retry. An owned defined domain is forcibly stopped if necessary and undefined
(with ``--nvram``, falling back to plain undefine on failure). Another
ownership query must confirm absence. Only then does
:source:`vm_factory.shares.Shares.cleanup` remove share XML and JSON.
If the owned disk exists, all remaining domains are queried for references
to the disk's resolved path. A reference aborts disk deletion, even after
the original domain has been removed. The disk is checked again before
``sudo rm -- DISK``. Then :source:`vm_factory.snapshots.Snapshots.cleanup` validates and removes
the snapshots for this UUID, including pending deletions. The identity is
retained if this cleanup fails. An unresolved snapshot journal blocks
destruction at the initial ownership check. Finally the port configuration, known_hosts and the
identity are removed.

Recovery and surviving files
-----------------------------

A conflict or failed cleanup propagates as an error. Re-run destroy after
resolving the cause while preserving recovery records; subsequent calls can
clean up a disk when its original domain is already absent. If the disk
was interrupted between exclusive reservation and identity save, its
ownership cannot be proven and manual inspection is required.

Successful destruction removes the domain, disk, share tracking files, snapshots,
``ports.json``, ``known_hosts`` and ``vm.json``. The VM directory, key pair, console
password, seed files and per-VM lock remain. Shared caches and locks,
the default libvirt network and any parent-directory ACL changes also remain.
A later creation with the same name creates a new UUID, reserves a new disk,
rotates the password and reuses the SSH key pair. The original host share
directories and their contents survive.

Tests
-----

* :source:`Unrelated domain rejection <tests.test_vm.test_refuse_unrelated_domain_even_on_destroy>`
* :source:`Untracked disk and query failure <tests.test_vm.test_untracked_disk_and_failed_libvirt_query>`
* :source:`Swapped disk <tests.test_vm.test_swapped_disk_is_never_deleted>`
* :source:`Retry after disk cleanup failure <tests.test_vm.test_partial_disk_cleanup_retries>`
* :source:`Identity survives share cleanup failure <tests.test_vm.test_cleanup_failure_retains_identity>`
* :source:`CLI confirmation <tests.test_cli.test_destroy_requires_confirmation>`

See :ref:`creation`, :ref:`configuration`, :ref:`sharing` and :ref:`snapshots`.
