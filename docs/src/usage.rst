Usage
=====

Install the Arch Linux host prerequisites described in the README and install
the Python package with pip or pipx. Create a guest with:

.. code-block:: console

   $ vm_factory create development --memory-mb 8192 --vcpus 4 --disk-size-gb 50
   $ vm_factory list
   $ vm_factory status development
   $ vm_factory ssh development -- uname -a
   $ vm_factory share attach development ~/dev/my-project
   $ vm_factory share status development
   $ vm_factory share detach development my-project
   $ vm_factory shutdown development
   $ vm_factory start development
   $ vm_factory destroy development

The root data directory is chosen from the explicit configuration, the
``VM_FACTORY_DATA_DIR`` environment variable or the local ``.data`` directory
when present. Otherwise it defaults to ``$XDG_DATA_HOME/vm-factory`` (or
``~/.local/share/vm-factory``). Each guest owns a separate directory and
persisted domain UUID. The README documents the full precedence rules,
customization, host setup, troubleshooting and manual verification.

Run ``vm_factory list`` to see the managed VMs in this data root, sorted by
name, including their state, IP if available and snapshot count. If a libvirt
URI is configured, only identities recorded for that URI are listed. The
Python equivalent is :func:`vm_factory.list_machines`.

Use the Python API for scripted workflows:

.. literalinclude:: ../../examples/example.py
   :language: python

Local VM recipes
----------------

A local recipe is a directory containing a required ``recipe.json``, an
optional ``setup.sh`` and an optional ``files/`` resource tree. It can be
reused for multiple VM names. A minimal recipe might contain:

.. code-block:: json

   {
       "memory_mb": 8192,
       "vcpus": 4,
       "guest_packages": ["git", "curl"]
   }

Create VMs with the CLI or Python API, applying optional overrides:

.. code-block:: console

   $ vm_factory create worker-01 --recipe ./my-recipe
   $ vm_factory create worker-02 --recipe ./my-recipe --vcpus 8 --guest-package vim

.. code-block:: python

   from pathlib import Path
   from vm_factory import VirtualMachine, VirtualMachineConfig

   vm = VirtualMachine(VirtualMachineConfig("worker-03", recipe=Path("my-recipe")))
   vm.create()

Recipe settings override application configuration. Environment variables
and explicit options override recipe settings. When a recipe is selected,
additional packages from all configuration layers are combined with the
mandatory packages, preserving order and removing duplicates.

After packages are installed, cloud-init copies the resources into
``/var/lib/vm-factory/recipe/`` and executes ``setup.sh`` once with Bash as
root in that directory. The script receives ``VM_FACTORY_GUEST_USER`` and
``VM_FACTORY_GUEST_HOME``. A recipe setup and an effective post-install script
are mutually exclusive. Setup failure prevents readiness and retains the VM
for diagnosis using ``cloud-init status --long`` and the guest's
``/var/log/cloud-init-output.log``.

Review recipe scripts before use and keep secrets out of resource files.
Only explicitly selected local recipes are loaded. The source directory
can be removed once the VM is created. See :ref:`recipes` for the supported
fields, validation and resource handling, and the README for a complete
recipe and manual smoke test.


Offline recovery points
-----------------------

Request a graceful shutdown with ``--wait`` (optionally ``--timeout 120``)
then create a recovery point.

.. code-block:: console

   $ vm_factory shutdown development --wait
   $ vm_factory snapshot create development pristine --description "Fresh installation"
   $ vm_factory snapshot list development
   $ vm_factory snapshot restore development pristine --yes
   $ vm_factory start development
   $ vm_factory shutdown development --wait
   $ vm_factory snapshot delete development pristine --yes

The Python equivalents are :meth:`vm_factory.VirtualMachine.create_snapshot`,
:meth:`vm_factory.VirtualMachine.list_snapshots`,
:meth:`vm_factory.VirtualMachine.restore_snapshot` and
:meth:`vm_factory.VirtualMachine.delete_snapshot`. ``shutdown(wait=True)``
waits for confirmed power-off. The default shutdown remains non-blocking.

Each recovery point contains a standalone QCOW2 disk and writable UEFI
firmware image. The guest must be fully shut off for creation, restoration
and deletion. Listing works while running. Restore and delete ask for
confirmation unless ``--yes`` is passed. Restoring preserves the VM UUID,
snapshot and host share records. Shared host files survive restoration.
Destroying or replacing a VM removes its snapshots.

Allow space for each image copy and an extra rollback pair during restore.
Snapshot data is kept private under the VM directory. Use independent backups
for important data. If a snapshot operation is interrupted, resolve the
reported cause and run ``vm_factory snapshot recover development`` before
using the VM. See :ref:`snapshots` for supported configurations and recovery
steps, and the README for the disposable-VM acceptance procedure.
