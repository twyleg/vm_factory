Usage
=====

Install the Arch Linux host prerequisites described in the README and install
the Python package with pip or pipx. The installed CLI commands are ``vmf``
and ``virtual_machine_factory``. You can also use ``python -m vm_factory``.
Create a guest with the shorter command:

.. code-block:: console

   $ vmf create development --memory-mb 8192 --vcpus 4 --disk-size-gb 50
   $ vmf list
   $ vmf status development
   $ vmf ssh development -- uname -a
   $ vmf share attach development ~/dev/my-project
   $ vmf share status development
   $ vmf share detach development my-project
   $ vmf shutdown development
   $ vmf start development
   $ vmf destroy development

The root data directory is chosen from the explicit configuration, the
``VM_FACTORY_DATA_DIR`` environment variable or the local ``.data`` directory
when present. Otherwise it defaults to ``$XDG_DATA_HOME/vm-factory`` (or
``~/.local/share/vm-factory``). Each guest owns a separate directory and
persisted domain UUID. The README documents the full precedence rules,
customization, host setup, troubleshooting and manual verification.

Run ``vmf list`` to see the managed VMs in this data root, sorted by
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

   $ vmf create worker-01 --recipe ./my-recipe
   $ vmf create worker-02 --recipe ./my-recipe --vcpus 8 --guest-package vim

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


TCP port publishing
-------------------

VMs use the default libvirt NAT network. The hypervisor can reach guest
addresses, but a desktop on the LAN normally cannot. Publish a TCP service
through a host IPv4 address with a systemd-supervised relay.

A recipe may declare its services in ``recipe.json``:

.. code-block:: json

   {
       "exposed_ports": [
           {"port": 8765, "description": "Management interface"},
           {"port": 8080, "protocol": "tcp", "description": "Web interface"}
       ]
   }

The protocol defaults to TCP and the description to an empty string.
Declarations are persisted upon creation, even when the recipe is subsequently
changed or deleted. Publishing requires an explicit CLI or API operation.

.. code-block:: console

   $ vmf create worker-01 --recipe ./my-recipe
   $ vmf port list worker-01
   $ vmf port add worker-01 192.168.1.100:8765:8765
   $ vmf create worker-02 --recipe ./my-recipe --publish-exposed --publish-address 192.168.1.100 -p 9000:8765 -p 2222:22
   $ vmf port remove worker-02 9000:8765

Use ``[HOST_IP:]HOST_PORT:GUEST_PORT[/tcp]``.
Unlike Docker, omitted host addresses bind to ``127.0.0.1``.
Specify a LAN address or ``0.0.0.0`` explicitly to allow network access.
``--publish-exposed`` generates matching host and guest ports.
``--publish-address`` affects generated mappings only and requires
``--publish-exposed``. Explicit mappings for the same guest port override
generated ones, and explicit mappings for other ports are also supported.
Repeat ``--publish`` or ``-p`` for multiple mappings.

.. code-block:: python

   from pathlib import Path
   from vm_factory import PortMapping, VirtualMachine, VirtualMachineConfig

   config = VirtualMachineConfig(
       "worker-03", recipe=Path("my-recipe"),
       publish_exposed=True, publish_address="192.168.1.100",
       published_ports=[PortMapping("127.0.0.1", 9001, 8765)],
   )
   vm = VirtualMachine(config)
   vm.create()

   mapping = PortMapping.parse("2223:22")
   vm.add_port(mapping)
   for port in vm.list_ports():
       print(port)
   vm.remove_port(mapping)

Port list reports guest IP, descriptions and actual forwarding state.
Status summarizes exposed, configured and active mappings. A stopped VM
retains its configuration, and start reactivates mappings. Guest power-off
stops listeners independently of the terminal. Use ``vmf start`` after
external startup, host reboot or an in-place DHCP change to reconcile.
Removing a mapping preserves a recipe declaration and does not recreate
the removed mapping at restart.

Publishing requires the local system libvirt connection, systemd, nftables,
iproute2 and system Python. On Arch install these explicitly with
``sudo pacman -S --needed nftables iproute2 python systemd`` or use
``--install-host-packages`` at VM creation. Sudo is needed for transient
services and their isolated traffic guards. The existing firewall must allow
connections to the chosen host address and port. The relay does not open the
firewall. Applications must listen on the guest NAT address or all guest
interfaces; a guest loopback-only listener cannot be reached this way.

The relay transports TCP, including HTTP, HTTPS, WebSockets and SSH. It
provides no encryption or authentication. Use HTTPS for sensitive credentials.
The guest sees the host NAT-network address as the client. A failed
activation leaves the VM available for inspection. Check the error and
systemd journal, confirm the guest application is listening and the host
port is free, and run ``vmf start`` to retry. See :ref:`ports` for state
and backend details.


Offline recovery points
-----------------------

Request a graceful shutdown with ``--wait`` (optionally ``--timeout 120``)
then create a recovery point.

.. code-block:: console

   $ vmf shutdown development --wait
   $ vmf snapshot create development pristine --description "Fresh installation"
   $ vmf snapshot list development
   $ vmf snapshot restore development pristine --yes
   $ vmf start development
   $ vmf shutdown development --wait
   $ vmf snapshot delete development pristine --yes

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
reported cause and run ``vmf snapshot recover development`` before
using the VM. See :ref:`snapshots` for supported configurations and recovery
steps, and the README for the disposable-VM acceptance procedure.
