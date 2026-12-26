.. _provisioning:

Guest provisioning and readiness
================================

Creation first performs a bounded unattended installation, then waits for
the installed guest to finish initialization. A caller can wait again using
:meth:`vm_factory.VirtualMachine.wait_ready`.

.. code-block:: console

   $ vm_factory create development --guest-package git --post-install-script examples/custom_guest.sh

Installation and first boot
---------------------------

.. activity-diagram:: provisioning

   Provisioner.install() prepares storage access and invokes virt-install.
   The Xubuntu installer powers off after installation. VM Factory verifies
   the stopped domain, starts it, and waits while cloud-init initializes
   the installed guest.

:source:`vm_factory.provision.Provisioner.storage_access` reads libvirt DAC
capabilities for the QEMU UID/GID. Directory ACLs grant traversal where needed,
and the ISO gets read permission. The private state directory is kept private.
Unknown QEMU identity or failure to verify access aborts installation.

:source:`vm_factory.provision.Provisioner.install` launches virt-install with
the reserved disk, recorded UUID, ISO kernel/initrd, cloud-init seed, NAT network,
QEMU guest-agent channel and shared memfd memory backing (required for virtiofs).
The installer is configured to power off. The host command is bounded by
``install_timeout``, even though virt-install uses ``--wait=-1``.
The owned domain must be shut off before the installed guest is started.

:source:`vm_factory.provision.autoinstall` writes cloud-config with the
minimal Xubuntu source, locale, keyboard, timezone, SSH key and package list.
The default packages include OpenSSH, QEMU guest agent, Python and sudo;
additional validated packages come from ``guest_packages``.
On first boot cloud-init writes the guest helper and sudoers file, then runs
Bash with ``-ec`` as root. It creates the workspace and starts the agent.
:source:`vm_factory.provision.add_recipe_seed` adds commands to extract any
recipe archive in a private directory and execute its setup script there.
The optional standalone post-install script uses the same first-boot sequence
and is mutually exclusive with recipe setup. The sequence touches
``/var/lib/vm-factory-ready`` only after those commands succeed. A script
error stops the sequence. See :ref:`recipes`.

Readiness
---------

.. activity-diagram:: readiness

   Provisioner.wait() uses a shared deadline to retry IP discovery and SSH,
   then checks cloud-init and the success marker. Provisioning errors are
   reported immediately after a failed guest check.

Both :meth:`vm_factory.VirtualMachine.wait_ready` and creation use
:source:`vm_factory.provision.Provisioner.wait`. It requires an owned domain,
tries the guest agent first for a usable IPv4 address, then looks up a
DHCP lease for a matching NIC MAC address. Each command uses the remaining
deadline; the initial SSH probe is limited to 10 seconds.

If discovery or the initial probe fails, it retries after sleeping at most
three seconds. Once SSH responds, ``cloud-init status --wait`` must succeed
and the marker must exist. SSH exit 255 during either final check returns
to the retry loop. A timeout during either final check ends the wait.
Other nonzero status or marker results raise
:class:`vm_factory.ProvisioningError` immediately. Deadline expiration raises
:class:`vm_factory.GuestUnavailableError`.

Troubleshooting
---------------

While virt-install is running, inspect the host console with
``sudo virsh -c qemu:///system console development`` or virt-viewer.
The installer command failing or timing out is reported as a provisioning
failure. After first boot, lack of SSH can still indicate initialization in
progress. Once SSH works, inspect ``sudo cloud-init status --long`` and
``/var/log/cloud-init-output.log`` inside the guest (use the guest console
if SSH is unavailable). A missing marker after cloud-init completes is a
provisioning failure. Failed guests retain their identity and disk for
diagnosis; use explicit replacement or :ref:`destruction` once diagnosed.

Tests
-----

* :source:`Generic seed and customization <tests.test_provision.test_autoinstall_generic_and_customization>`
* :source:`Recipe first boot and marker failure <tests.test_recipes.test_first_boot_seed_and_setup_failure>`
* :source:`Prompt provisioning failure <tests.test_provision.test_provisioning_failure_is_immediate>`
* :source:`Readiness retries and time bounds <tests.test_provision.test_wait_retries_and_bounds_each_command>`
* :source:`Installer failure <tests.test_provision.test_failed_installer_is_reported_without_readiness>`
* :source:`Scoped storage access <tests.test_storage_access.test_private_parent_access_is_repaired_without_opening_state>`
* :source:`IP lease fallback <tests.test_vm.test_ip_falls_back_to_matching_network_lease>`

See :ref:`creation`, :ref:`configuration` and :ref:`ssh`.
