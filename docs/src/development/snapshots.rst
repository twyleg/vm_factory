.. _snapshots:

Offline snapshots
=================

Snapshots are host-side recovery points for the guest disk and writable UEFI
NVRAM. They are managed through the per-VM lock, independently of other VM
incarnations. The :class:`vm_factory.Snapshot` representation contains the
name, UTC creation time, optional description and allocated image size.

.. code-block:: console

   $ vmf shutdown development --wait
   $ vmf snapshot create development pristine --description "Fresh installation"
   $ vmf snapshot list development
   $ vmf snapshot restore development pristine --yes
   $ vmf snapshot delete development pristine --yes

The :class:`vm_factory.VirtualMachine` methods delegate to
:source:`vm_factory.snapshots.Snapshots`. The CLI handles confirmations for
restore and delete. The Python methods are explicit operations and have no
interactive confirmation. The caller must wait for full power-off before
mutating snapshots.

Storage and compatibility
-------------------------

The implementation uses QEMU image conversion to create independent sparse
copies. QCOW2 internal snapshots link recovery points to the live image and
would require additional handling for writable UEFI variables. Libvirt-managed
snapshots also involve domain and firmware snapshot state. Independent copies
have explicit ownership and can be validated individually. They require more
local storage and I/O but isolate recovery points from guest disk corruption.
Reflinks depend on filesystem support and copying privileged NVRAM safely.
QEMU conversion handles both image formats using normal image locks (see the
`QEMU image tool reference <https://www.qemu.org/docs/master/tools/qemu-img.html>`_
and `libvirt domain XML reference <https://libvirt.org/formatdomain.html>`_).

The supported configuration is a local system QEMU domain with exactly one
standalone, writable QCOW2 disk and a read-only pflash loader with a separate
writable file-backed NVRAM in the default libvirt NVRAM directory. Both raw
and QCOW2 NVRAM are accepted. The VM's original disk device and inode must
match its identity. The firmware file is checked for its canonical path,
regular-file type, link count and inode. Other domain definitions are checked
for references to either image. Unsupported additional devices, attached
media, backing files, external data files, internal snapshots, encryption,
bitmaps, managed-save state, autostart and libvirt snapshot/checkpoint metadata
are rejected before any storage mutation. QEMU image queries and conversions
use normal locking, without force-sharing. External administrators should avoid
manual domain or image changes while VM Factory owns the transaction.

The private directory ``snapshots/<vm-uuid>/<name>/`` contains ``disk.qcow2``,
``nvram.img`` and ``metadata.json``. Metadata records the schema and format,
owning UUID and connection, UTC timestamp, description, the firmware and
storage compatibility fields, file lengths and SHA256 checksums. The
configuration includes the canonicalized OS XML, firmware file identity and
virtual image sizes.
Snapshots require matching configuration and sizes on restore. The list reads
metadata and image file sizes without opening the guest disk through QEMU,
so it works even when the VM is running. Status counts published snapshot
directories without waiting for a long-running VM operation. Allocated size is derived from
filesystem block counts. Independent copies consume space for each image.
Restoration additionally needs space for a rollback pair and any target image
growth. Checksumming and comparing large images can take time.

Creation
--------

.. activity-diagram:: snapshot-create

   Validate the offline VM, persist a journal and temporarily remove its
   definition while retaining NVRAM. Copy and verify the images, publish the
   completed snapshot, then reinstate the persistent domain.

:source:`vm_factory.snapshots.Snapshots.create` holds the VM lock with a sudo
session. :source:`vm_factory.snapshots.Snapshots._offline` checks ownership,
state and storage. Duplicate names are rejected and name validation prevents
directory traversal. :source:`vm_factory.snapshots.Snapshots._begin` writes
``.operation.json`` with the original inactive domain XML before issuing
``virsh undefine --keep-nvram``. It rechecks absence of the domain, disk and
firmware identity, QEMU image locks and references by other domains.
Undefining the domain prevents an ordinary external start during disk work.
If a libvirt start races with undefine, the active transient domain remains
visible and the operation stops before copying.

:source:`vm_factory.snapshots.Snapshots._save_copy` creates a private staging
directory and copies each image using ``qemu-img convert``. It compares each
copy with its source and synchronizes the files, records checksums and writes
metadata atomically. The staging directory is renamed to the snapshot name
only after the copies and ownership checks succeed. Finally
:source:`vm_factory.snapshots.Snapshots._finish` restores the saved domain
configuration and cleans up the journal and staged data. A failed copy remains
invisible to listing, and ordinary failures trigger recovery automatically.

Restoration
-----------

.. activity-diagram:: snapshot-restore

   Validate metadata and checksums, preserve a rollback pair and record the
   applying phase before writing either live image. Commit only after both
   images have been compared and the storage ownership rechecked.

:source:`vm_factory.snapshots.Snapshots.restore` validates the current VM,
snapshot file identities, checksums, firmware configuration and image sizes.
After undefining the inactive domain, it copies the current disk and firmware
to ``.rollback/`` and writes a journal phase indicating that applying the new
state can begin. :source:`vm_factory.snapshots.Snapshots._apply_pair` uses
``qemu-img convert -n`` to write into the existing images, with QEMU writer
locks, and compares each restored image to the selected snapshot. The existing
inodes, permissions and libvirt labels persist. Keeping the original disk
inode avoids a window where the on-disk VM identity could disagree with the
new storage. The rollback copies preserve the previous guest-visible data
until both images have been restored and the transaction committed.

On completion the original domain definition and UUID are restored while
powered off. The named snapshot remains available. The next ``start()``
recovers guest connectivity and restores virtiofs exports using the current
host-side records, including pending detach. Host share contents and host
credentials are outside the saved image pair. A guest disk restore can change
files inside the guest, including guest-side mount directories, so existing
share restoration still applies its mount safety checks.

Recovery and ownership
----------------------

.. activity-diagram:: snapshot-recovery

   Recover using the journal phase and recorded storage identity. Roll back
   an applying transaction before re-defining the domain. Retain the journal
   if recovery cannot safely complete.

The journal prevents lifecycle operations through
:source:`vm_factory.vm.VirtualMachine.owned_domain` until recovery completes.
All image mutations are serialized through the per-VM lock. A transaction
has three persisted phases.

``prepared``
   The original definition is saved. The live images have not been modified,
   or a rollback has completed. Recovery reinstates the original definition
   if it is absent and removes incomplete staging/rollback files.

``applying``
   A verified rollback pair is durable. One or both target images may have
   been modified. Recovery requires the domain to remain absent, revalidates
   ownership and copies both rollback images back before changing the phase
   to ``prepared``. A failure keeps the journal and rollback copies intact.

``committed``
   Both restored images were compared and synchronized. Recovery reinstates
   the domain definition if necessary and finishes cleanup. The restored
   state is retained.

A caught failure attempts this recovery immediately. Interruptions can leave
an undefined domain, a partial staging directory or a partially written live
image pair. The domain stays undefined until the pair is reconciled, so the
partially restored state cannot boot through the normal VM lifecycle. After
resolving disk space, image locks, sudo or libvirt failures, run the recovery command.

.. code-block:: console

   $ vmf snapshot recover development

Use the original data directory and libvirt connection options, or
:meth:`vm_factory.VirtualMachine.recover_snapshots`. A transient domain caused
by an external start race must first be shut off using libvirt. Verify its UUID
against ``state/vm.json`` before requesting ``sudo virsh -c qemu:///system
shutdown NAME``, then wait for the transient domain to disappear. If the journal
reports an identity conflict or an image cannot be opened, preserve the
journal, its private saved domain XML and verified rollback pair. Inspect the
recorded firmware and disk paths and ownership before attempting further
storage repair. The rollback files provide independent copies for manual
recovery even if an interrupted write leaves a target QCOW2 image damaged.
Do not remove the journal to bypass ownership protection. Successful recovery
leaves a persistent owned definition and removes temporary data.

Deletion and destruction
------------------------

.. activity-diagram:: snapshot-delete

   Validate the inactive owned VM and selected snapshot, then rename it to a
   pending-deletion directory and remove it. Retry cleanup after a failure.

:source:`vm_factory.snapshots.Snapshots.delete` validates power-off, ownership
and selected snapshot metadata and storage, checks for references by other
domains, then renames the snapshot to a hidden pending-deletion directory.
It removes that directory, leaving other snapshots and the current images
intact. If removal fails, repeating the delete command finishes cleanup.

:source:`vm_factory.snapshots.Snapshots.cleanup` is called during destruction
and replacement after domain removal. It validates visible snapshot metadata,
renames each to pending deletion, removes the owning UUID's snapshot data and
retains the VM identity if cleanup fails. Snapshots for other UUIDs and host
share contents are preserved. See :ref:`destruction` and :ref:`sharing`.

Tests
-----

* :source:`Repeated create, restore and delete <tests.test_snapshots.test_create_restore_repeatedly_list_and_delete>`
* :source:`Ownership and configuration conflicts <tests.test_snapshots.test_ownership_and_configuration_conflicts>`
* :source:`Interrupted restore and recovery <tests.test_snapshots.test_interrupted_restore_reopen_and_recover>`
* :source:`Failed recovery retains rollback copies <tests.test_snapshots.test_failed_rollback_retains_original_files_for_retry>`
* :source:`Snapshot lock serialization <tests.test_snapshots.test_lifecycle_waits_for_snapshot_lock>`
* :source:`Host share preservation <tests.test_snapshots.test_preserve_share_config_and_host_files>`
* :source:`Real QCOW2 conversion and image locking <tests.test_snapshots.test_real_qcow2_and_firmware_copy>` (requires QEMU image tools)
* :source:`CLI confirmations <tests.test_cli.test_snapshot_confirmation_and_yes>`

See the README for the disposable-VM acceptance procedure. Local recovery
points share a storage failure domain with the live VM. Retain independent
backups for important data.

Port declarations and desired mappings are host-side state. Restoration clears
residual forwarding resources after validating the offline snapshot and preserves
current mappings. The next VM Factory start reconciles them against the current
address. See :ref:`ports`.
