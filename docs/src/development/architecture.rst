Architecture
============

VM Factory runs on the Arch Linux host. It uses libvirt's system QEMU
connection through command-line tools and communicates with the installed
Xubuntu guest through SSH. The CLI and Python callers share the same
:class:`vm_factory.VirtualMachine` operations.

.. activity-diagram:: architecture

   Application dispatches commands to VirtualMachine. The VM loads Settings
   and delegates installation, sharing and snapshots to Provisioner, Shares and Snapshots. Runner
   launches host processes. Libvirt manages the guest and its devices; SSH
   executes commands and helpers inside the guest.

Host components
---------------

* The ``vmf`` and ``virtual_machine_factory`` entry points and
  ``python -m vm_factory`` all use :source:`vm_factory.main.main`.
  :source:`vm_factory.main.Application` registers subcommands with
  ``SubcommandApplication``, strictly parses arguments and handles confirmation,
  formatting and exit codes. Help and version do not instantiate a VM.
* :class:`vm_factory.VirtualMachineConfig` and :source:`vm_factory.settings.Settings`
  resolve configuration and storage paths. :source:`vm_factory.settings.Identity`
  records which domain and disk belong to the VM. See :ref:`configuration`.
  :source:`vm_factory.recipe.Recipe` reads and validates explicitly requested
  local recipe directories, preparing any setup script and resource archive
  before provisioning. See :ref:`recipes`.
* :class:`vm_factory.VirtualMachine` provides lifecycle operations and SSH.
  :source:`vm_factory.vm.VirtualMachine.virsh` selects read-only virsh or
  privileged sudo virsh using the configured connection URI.
* :source:`vm_factory.provision.Provisioner` checks prerequisites, downloads
  and verifies the ISO, prepares credentials and installer input, and waits
  for provisioning. See :ref:`creation` and :ref:`provisioning`.
* :class:`vm_factory.Runner` is the injectable subprocess boundary. It uses a
  consistent host environment and raises :class:`vm_factory.CommandError`
  for checked nonzero exits. :source:`vm_factory.system.SudoSession` obtains
  and refreshes sudo authorization during creation; privilege failures are
  reported. File locks serialize mutations of one VM.
* :source:`vm_factory.shares.Shares` tracks individual exports and reconciles
  live devices with guest mounts. See :ref:`sharing`.

* :source:`vm_factory.snapshots.Snapshots` manages offline copies of the guest
  disk and writable UEFI firmware, and persists recovery state under the VM
  lock. See :ref:`snapshots`.

Guest components
----------------

The Xubuntu installer and cloud-init configure the guest account, SSH
server, QEMU guest agent, project mount helper and optional customization.
The guest helper :source:`vm_factory.guest.project` is copied into the guest
by :source:`vm_factory.provision.autoinstall`. It runs with guest sudo
privileges to mount and unmount one virtiofs device. All other VM Factory
Python code runs on the host.

The QEMU guest agent supplies IP information to libvirt when available.
The guest SSH server carries commands, readiness probes and mount operations.
There is no dependency on a coding agent.

Tests
-----

:source:`CLI help <tests.test_cli.test_help_without_libvirt>`,
:source:`Public lifecycle <tests.test_vm.test_public_lifecycle_and_ssh_argument_boundaries>`,
:source:`Sudo refresh <tests.test_sudo_session.SudoSessionTests.test_authorize_refresh_and_stop_on_error>`
and :source:`Host environment <tests.test_system.test_RunExternalCommand_FrozenEnvironment_RestoreHostLibraries>`
cover the component boundaries with fake runners.
