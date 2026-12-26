.. _creation:

VM creation
===========

Creation installs a new guest and returns a running :class:`vm_factory.VMStatus`
only after provisioning succeeds.

.. code-block:: console

   $ vmf create development

The equivalent Python entry point is
:meth:`vm_factory.VirtualMachine.create` on a VM constructed with
:class:`vm_factory.VirtualMachineConfig`.

.. activity-diagram:: create

   CLI and Python callers converge at VirtualMachine.create(). Provisioner
   checks the host and ownership, prepares the disk and private installer seed,
   then installs and waits for the guest.

Entry and ownership
-------------------

* :source:`vm_factory.main.Application.create` calls
  :source:`vm_factory.main.Application.vm` to construct the configuration and
  VM. The constructor loads settings. CLI replacement confirmation happens
  before the library call unless ``--yes`` was specified.
  An explicitly selected recipe is loaded and completely read here, before
  confirmation, privileged operations or destruction. See :ref:`recipes`.
* :source:`vm_factory.provision.Provisioner.create` reads the package list and
  optional script, makes the state directory private and checks the host.
  Package installation requires explicit opt-in.
* A per-VM :source:`vm_factory.system.file_lock` and
  :source:`vm_factory.system.SudoSession` cover provisioning. The network lock
  serializes default-network setup across VMs. The network is defined if missing,
  marked for autostart and started if inactive.
* Domain lookup checks the persisted UUID and disk path/inode. A domain or
  identity already present requires ``replace=True`` / ``--replace``.
  Ownership conflicts and failed libvirt queries abort immediately.

Preparing and installing
------------------------

ISO discovery chooses the highest matching Xubuntu Minimal amd64 release
and verifies SHA256SUMS even for a cached ISO. Download is serialized by
the ISO cache lock, verified in a temporary file and then renamed into place.
This happens before destroying a previous owned VM. The resolved port
mappings are checked for host conflicts under the data-root port lock
before destructive replacement. Explicit replacement
removes that VM’s owned snapshots through the destruction workflow. A pending
snapshot transaction must be recovered first.

The new :source:`vm_factory.settings.Identity` is saved before disk
reservation. Exposed declarations and desired mappings are saved with the
new UUID before provisioning. The disk is exclusively created, its device and inode recorded,
then formatted with qemu-img. The dedicated SSH key is reused if present;
a new password is generated and hashed for the seed. See :ref:`configuration`
for the files and :ref:`provisioning` for the installer and readiness handshake.

Failures propagate to the caller. Once identity has been recorded, failed
installation and readiness leave resources available for inspection and
explicit replacement or destruction. After guest readiness, configured TCP
listeners are reconciled. A forwarding activation failure retains the VM
and its desired configuration. See :ref:`ports`. CLI errors are translated to nonzero exit
codes by :source:`vm_factory.main.Application.start`.

Tests
-----

* :source:`CLI dispatch <tests.test_cli.test_create_dispatch>`
* :source:`Invalid recipe preserves VM and snapshots <tests.test_recipes.test_invalid_recipe_preserves_vm_and_snapshots>`
* :source:`Creation and explicit replacement <tests.test_provision.test_create_without_implicit_package_install>`
* :source:`Opt-in host installation <tests.test_provision.test_host_package_installation_is_opt_in>`
* :source:`Verified ISO cache <tests.test_provision.test_latest_cached_iso_verified>`
* :source:`Fallback network definition <tests.test_provision.test_network_uses_bundled_definition>`

See also :ref:`destruction` and :ref:`lifecycle`.
