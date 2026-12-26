.. _configuration:

Configuration and persistent state
==================================

A VM name and selected data root identify a local record across invocations.
For example:

.. code-block:: console

   $ vmf --data-dir ~/vm-data status development

In Python the corresponding input is
``VirtualMachineConfig("development", data_dir="~/vm-data")``.

Resolution
----------

:source:`vm_factory.settings.Settings.load` validates the name (1–63 letters,
digits, dots, underscores or hyphens, beginning with a letter or digit), then
merges settings in increasing precedence.

1. Dataclass defaults, including 8192 MiB RAM, 4 vCPUs, a 50 GiB disk,
   ``qemu:///system``, user ``vmuser``, Xubuntu 26.04, readiness timeout
   900 s and installer timeout 7200 s.
2. Explicit JSON config path or the first existing
   ``vm_factory_config.json`` / ``.vm_factory_config.json`` in the current
   directory, then home. :source:`vm_factory.settings.read_config` validates
   against the bundled JSON schema.
3. Guest settings from an explicitly selected local recipe (see :ref:`recipes`).
4. ``VM_FACTORY_<FIELD>`` environment variables (uppercase, except name, recipe and port publishing inputs).
   Guest package names are parsed with shell-style quoting.
5. Non-None :class:`vm_factory.VirtualMachineConfig` values, including the
   values populated by the CLI. The VM name comes from this input.

With a recipe, :source:`vm_factory.settings.configuration_values` combines
additional guest packages from the application config, recipe, environment
and explicit input in that order, dropping duplicates. Provisioning combines
these with mandatory packages. Without a recipe, the highest-priority
additional package list takes precedence.

The default data directory is an existing local ``.data`` directory, otherwise
``$XDG_DATA_HOME/vm-factory`` or ``~/.local/share/vm-factory``. Paths are
expanded and resolved, positive numeric settings converted to integers and
package sequences validated. Invalid state directories (including symlinks)
are rejected.

The persisted identity fixes the guest user and libvirt URI for an existing
VM. Any merged setting that explicitly conflicts raises
:class:`vm_factory.OwnershipError`. If unspecified, the recorded values win.
The :func:`vm_factory.list_machines` inventory uses the same data root
resolution through :source:`vm_factory.settings.configuration_values`.
A configured URI filters its results; without a URI filter, each retained
identity supplies its recorded connection.
Resource overrides supply the host and guest package lists and network
definition; the application config schema remains bundled.

Storage layout
--------------

The following example uses the name ``development``. See
:source:`vm_factory.settings.Settings` for the path properties.

.. code-block:: text

   DATA_DIR/
   ├── network.lock
   ├── ports.lock
   ├── iso/
   │   ├── download.lock
   │   └── xubuntu-...-minimal-amd64.iso
   └── vms/
       └── development/
           ├── images/
           │   └── development.qcow2
           ├── snapshots/
           │   └── <vm-uuid>/
           │       └── pristine/
           │           ├── metadata.json
           │           ├── disk.qcow2
           │           └── nvram.img
           └── state/
               ├── vm.lock
               ├── vm.json
               ├── ports.json
               ├── id_ed25519
               ├── id_ed25519.pub
               ├── known_hosts
               ├── guest.password
               ├── autoinstall/
               │   ├── user-data
               │   └── meta-data
               └── shares/
                   ├── <path-hash>.json
                   └── <path-hash>.xml

``vm.json``
   The UUID, URI, guest user and disk device/inode. Saved atomically before
   provisioning side effects and retained until cleanup succeeds.

``ports.json``
   Optional UUID-scoped exposed ports, desired TCP mappings and pending
   removals, atomically updated under the VM lock. Older VMs without this
   file have no declarations or mappings. The data-root port lock protects
   reservations across VMs. Active forwarding is observed independently.
   See :ref:`ports`.

``images/development.qcow2``
   The exclusively reserved VM disk. Its inode is recorded before formatting.
   QEMU is given narrowly scoped access to storage paths.

``id_ed25519[.pub]``, ``known_hosts``
   Dedicated SSH key pair and per-VM SSH host keys. The private key is
   mode 0600. Replacements reuse the key pair, clearing known hosts.

``guest.password``, ``autoinstall/``
   Private console password and cloud-init seed, including the password hash
   and optional script or recipe archive. Creation regenerates these. Keep their
   contents private. The recipe source path is not part of the persisted identity.

``shares/``
   Private per-export JSON records keyed by the SHA256 of the canonical
   host path and XML definitions for hotplug. See :ref:`sharing`.

``snapshots/<vm-uuid>/``
   Private local snapshot image pairs and metadata, scoped to a VM incarnation.
   A temporary ``.operation.json`` and ``.rollback/`` retain transaction and
   recovery data until commit or rollback completes. See :ref:`snapshots`.

``vm.lock``, ``network.lock``, ``iso/download.lock``
   File locks for VM mutation, network initialization and ISO caching
   respectively. Locks are released on context exit; lock files can remain.

``iso/``
   Shared cache for the selected data root. Checksums are verified on each use.

:ref:`destruction` lists which files survive successful deletion. Keeping the
data root stable is essential for ownership verification. If a VM is
defined but its identity is missing, VM Factory rejects the operation.

Tests
-----

:source:`Defaults <tests.test_settings.test_default_and_local_data>`,
:source:`Precedence <tests.test_settings.test_precedence>`,
:source:`Independent VMs and reopening <tests.test_settings.test_independent_vms_and_reopening>`,
and :source:`Malformed identity <tests.test_settings.test_corrupt_identity>`.
