.. _recipes:

Local VM recipes
================

Recipes augment an ordinary VM creation with reusable guest settings,
package selections and optional first-boot files. The caller supplies the
VM name. Both entry points construct a :class:`vm_factory.VirtualMachineConfig`
with a recipe path.

.. code-block:: console

   $ vmf create development --recipe ./my-recipe --vcpus 8

.. activity-diagram:: recipes

   Settings.load() reads the selected recipe, validates its configuration and
   captures its files before any privileged or destructive operations. It then
   resolves configured overrides and checks the existing identity.

Loading and validation
----------------------

:source:`vm_factory.recipe.Recipe.load` opens the selected directory and reads
``recipe.json`` using the bundled application configuration schema filtered
to the following properties:

* ``memory_mb``, ``vcpus``, ``disk_size_gb``
* ``guest_user``, ``xubuntu_series``
* ``timezone``, ``locale``, ``keyboard_layout``, ``keyboard_variant``
* ``ready_timeout``, ``install_timeout``, ``guest_packages``
* ``exposed_ports`` (optional TCP service declarations with descriptions)

An empty object is valid. Host configuration, VM names and unknown properties
are rejected, even if a higher-priority override would otherwise supersede an
invalid value. The same validators check positive integers, package names,
guest usernames and Xubuntu series. See :ref:`configuration` for precedence.

The loader uses directory descriptors and opens regular files without following
symbolic links. This confines traversal to the explicitly selected recipe
directory. Its optional ``setup.sh`` and recursive ``files/`` tree are read
into a compressed tar archive in memory, including empty directories and
binary contents. Other top-level entries are ignored. Selected unreadable
entries, symlinks or special files cause validation to fail. The loader
preserves guest resource contents, relative names and the owner's executable
bit while assigning private file and directory permissions.

The recipe is captured when the VM is constructed, so source files need not
remain present or be reread during provisioning. Before returning settings,
the library merges package lists and rejects a recipe setup script together
with an effective standalone post-install script. Existing ownership checks
still apply to the effective guest user and libvirt URI. Input errors happen
before the CLI confirmation or any replacement of an existing VM and its
snapshots. Exposed declarations are copied into the new VM state. The caller
must explicitly publish ports, and explicit mappings override generated
ones. See :ref:`ports`.

Guest provisioning
------------------

:source:`vm_factory.provision.Provisioner.create` combines mandatory and
additional packages, removing duplicates, and calls
:source:`vm_factory.provision.autoinstall` to generate the private seed in the
VM's state directory. :source:`vm_factory.provision.add_recipe_seed` embeds
the archive using cloud-init's base64 file encoding. It is transferred with
the existing installer seed, so there is no separate SSH transfer or live share.

On first boot after package installation, root's Bash command sequence creates
``/var/lib/vm-factory/recipe/`` with mode 0700, extracts the archive and
removes the transferred archive. It invokes ``/bin/bash -e ./setup.sh`` from
that directory when present, with ``VM_FACTORY_GUEST_USER`` and
``VM_FACTORY_GUEST_HOME`` derived from effective settings. Filenames are tar
entries and are never interpolated into shell commands. Review recipes as
trusted guest code and avoid placing secrets in provisioning inputs.

The host seed remains private, containing a copy of the recipe resources.
Use recipes for provisioning-sized inputs since the compressed archive and
base64 seed consume memory and storage during creation. No recipe dependency
is persisted in the VM identity. Normal lifecycle operations and snapshot
restoration use the installed guest and its existing identity. The first-boot
cloud-init command is run once per installation.

If extraction or setup fails, Bash exits before the ready marker. The existing
readiness checks detect failed cloud-init status or a missing marker and
raise :class:`vm_factory.ProvisioningError`. Inspect the guest's
``/var/log/cloud-init-output.log`` before explicit replacement or destruction.
See :ref:`provisioning` for the installer and readiness workflow.

Tests
-----

* :source:`Recipe paths and resources <tests.test_recipes.test_complete_recipe_paths_and_contents>`
* :source:`Validation <tests.test_recipes.test_invalid_recipe_before_overrides>`
* :source:`Precedence and packages <tests.test_recipes.test_precedence_and_additive_packages>`
* :source:`First boot and failure <tests.test_recipes.test_first_boot_seed_and_setup_failure>`
* :source:`Replacement safety <tests.test_recipes.test_invalid_recipe_preserves_vm_and_snapshots>`
* :source:`Lifecycle after recipe removal <tests.test_recipes.test_lifecycle_after_recipe_removed>`
