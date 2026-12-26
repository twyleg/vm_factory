.. _ssh:

SSH and remote commands
=======================

.. code-block:: console

   $ vmf ssh development
   $ vmf ssh development -- uname -a

.. code-block:: python

   result = vm.execute(["uname", "-a"])

.. activity-diagram:: ssh

   Application.ssh() calls the streaming API. Python callers can use execute()
   for a captured result. Both paths discover the guest IP, use dedicated
   SSH credentials and launch the host SSH client through Runner.

Argument boundaries and credentials
-----------------------------------

The CLI strips a leading ``--`` before calling
:meth:`vm_factory.VirtualMachine.ssh`. With no arguments this allocates a
TTY and opens a guest shell. With a command, both ssh() and
:meth:`vm_factory.VirtualMachine.execute` use ``shlex.join`` to quote
each argument for the POSIX guest shell, preserving spaces and metacharacters.
execute() requires a nonempty argument sequence.

:source:`vm_factory.vm.VirtualMachine.ip` first validates the domain.
It takes an address from the guest agent or a matching DHCP lease.
When the agent reports multiple IPv4 addresses, the address on the default
NAT interface takes precedence for SSH connectivity.
:source:`vm_factory.vm.VirtualMachine._ssh` checks the dedicated key and
known-hosts paths for unsafe files/symlinks and selects the persisted guest
user. It disables host SSH config and global known hosts, uses
``IdentitiesOnly=yes``, ``BatchMode=yes``, a five-second connection
timeout and per-VM ``StrictHostKeyChecking=accept-new``.
See :ref:`configuration` for the credential layout.

Results and failures
--------------------

:source:`vm_factory.system.Runner.run` invokes subprocess.run with an argv
list. It inherits terminal streams for ssh(), which returns the child exit
code. execute() captures stdout and stderr, sends optional text input to
stdin and accepts a subprocess timeout. It wraps the result as
:class:`vm_factory.ExecutionResult` containing stdout, stderr and returncode.

Both use ``check=False`` for the SSH client. A remote nonzero exit is
returned to the caller (255 also indicates SSH transport errors). The CLI
propagates the exit code. Missing keys, ownership conflicts, local command
launch failures or timeouts raise exceptions. The guest readiness path
adds retry behavior separately.

Tests
-----

* :source:`Argument quoting and exit codes <tests.test_vm.test_public_lifecycle_and_ssh_argument_boundaries>`
* :source:`CLI argument forwarding <tests.test_cli.test_ssh_arguments_and_status>`
* :source:`DHCP lease fallback <tests.test_vm.test_ip_falls_back_to_matching_network_lease>`

See :ref:`provisioning` and :ref:`lifecycle`.
