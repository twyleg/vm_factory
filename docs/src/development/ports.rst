.. _ports:

TCP port publishing
===================

Exposed ports describe guest services. Published ports are explicit host
listeners forwarding raw IPv4 TCP to the selected guest. Both CLI and
Python callers resolve the same typed configuration. A recipe never
authorizes a listener.

.. activity-diagram:: port-resolution

   Recipe declarations are validated, generated mappings are overridden
   by explicit mappings, and the complete configuration is conflict-checked
   before persisting a new VM identity and its desired ports.

Resolution and state
--------------------

:source:`vm_factory.recipe.Recipe.load` validates the optional
``exposed_ports`` array against the schema and rejects duplicate
port/protocol pairs. :source:`vm_factory.port_config.PortConfiguration.resolve`
generates matching host/guest ports only when requested, applies the
publishing address to those generated entries, and suppresses generated
entries for guest ports explicitly mapped. Identical mappings are
deduplicated and wildcard and exact-address conflicts are rejected.

:source:`vm_factory.settings.Settings.load` resolves this configuration
before replacement can be confirmed. Publishing inputs are explicit
CLI/API inputs, separate from the application JSON and environment
configuration layers.

:source:`vm_factory.ports.Ports.check_conflicts` validates the local host
address, scans desired and pending mappings in the selected data root and
checks actual local bind availability before replacement. If an owned
listener is being replaced, other conflicting listeners are checked using
``ss``. The data-root ``ports.lock`` serializes checking and storing
the desired configuration across VMs. The real listener bind is the final
authority, including across independent data roots and non-VM Factory
applications.

:source:`vm_factory.ports.Ports.save` atomically writes ``state/ports.json``
with the current UUID, exposed declarations, published mappings and
pending removals. Missing configuration represents empty lists for older
VMs. No runtime IP or active flag is persisted. Each transient unit and
its guard tables are named using the VM UUID and a digest of the mapping.
Their ownership descriptions must match before cleanup. The VM lock
covers all lifecycle and port mutations.

.. activity-diagram:: port-runtime

   Addition stores the desired mapping before activation. Removal records
   the removal intent before stopping the listener. Start finishes pending
   removals and reconciles each configured mapping.

Backend and destination identity
--------------------------------

A systemd transient service per mapping supervises an asynchronous Python
TCP relay. A plain socket-activated ``systemd-socket-proxyd`` would be
suitable for stable destinations, but does not support setting an outbound
socket mark for the guest identity guard. A pure DNAT backend would also
need NAT/firewall integration for inbound and loopback traffic, and would
not reserve the host listening port. The relay uses ordinary TCP sockets
and the existing NAT network. It handles full-duplex streams and TCP
half-close, including persistent WebSocket sessions, without interpreting
the application protocol.

:source:`vm_factory.ports.Ports.target` verifies the domain UUID and
disk, the running state, exactly one live interface on the default NAT
network, and its MAC and tap. It verifies the bridge/tap relationship and
interface indices with iproute2. The guest agent and DHCP leases identify
a unique IPv4 address on that interface. When the agent is unavailable,
a matching unique DHCP lease is sufficient. Conflicting observations or
ambiguous addresses fail closed.

:source:`vm_factory.ports.ForwardingResource.rules` creates two narrowly
scoped nftables tables for each mapping. The relay marks its outbound
guest sockets with a mapping-derived mark. The inet output guard requires
the verified bridge index. The bridge output guard requires both the
verified tap index and destination MAC, including when a bridge floods
unknown-unicast traffic. A stale IP reassigned to a different guest or a
recreated tap cannot receive the marked traffic. The guard rules only
drop traffic, leaving the host firewall responsible for allowing incoming
connections. Administrators must preserve these VM Factory tables and
socket marks while forwarding is active.

:source:`vm_factory.ports.Ports._activate` stops stale resources, installs
the guard atomically and starts the transient service with
``BindsTo=`` and ``After=`` the tap device unit. This stops the
listener even when the guest powers off without VM Factory. The service
uses a dynamic system user with network capabilities for marking and
binding sockets, filesystem protections and no privilege escalation.
The validated arguments and relay code are captured in the systemd
command at activation, so there is no privileged executable loaded
from the per-VM state directory.

:source:`vm_factory.port_proxy.serve` signals readiness only after its
listener binds successfully. :source:`vm_factory.ports.Ports._active`
checks the actual service state, the current verified destination
fingerprint, and the owned guard tables, chain properties and rule
expressions. The nftables JSON rules are generated from the same
representation used to verify their runtime content. An active listener
does not imply that the application inside the guest is running.

Privileged operations require sudo for systemd service management, scoped
nftables table management and bind preflight. The host needs systemd
(with systemd-run, systemd-escape and device units), nftables with inet and
bridge output hooks, iproute2 and system Python 3.11+. These are additional
requirements only for publishing. There is one asynchronous process per
active mapping. Each connection creates a second TCP stream and incurs
userspace copying. The guest sees the host's NAT-network address as the
client. The relay does not add authentication or encryption.

Lifecycle and failure recovery
------------------------------

* Creation persists the resolved state before provisioning and reconciles
  after readiness. Activation failure retains the provisioned VM and desired
  mappings. Newly activated resources from the same reconciliation are
  stopped if a subsequent activation fails.
* Start reconciles from current ownership and network observations. A
  stopped VM's stale resources are cleared before boot. Repeated start
  reuses healthy resources; changed IP or tap identity replaces stale ones.
* Runtime addition to a running VM verifies the current guest network
  identity directly. The guest application and SSH service can be unavailable
  while the host listener is active.
* Shutdown stops listeners before requesting power-off and leaves the desired
  mapping list intact. The shutdown wait deadline includes port cleanup.
  The tap device dependency stops listeners on external
  power-off too. Dormant guard tables from an external shutdown are removed
  on the next reconciliation or destruction.
* Transient units are not enabled at boot and kernel rules are not written
  into the host firewall configuration. Run ``vmf start NAME`` after a
  host reboot or an external VM start to reconcile. An in-place DHCP
  address change is detected by status and requires a new reconciliation.
  The tap/MAC guard blocks delivery to other guests during this interval.
* Removal first moves the mapping into ``pending_removals``. A subsequent
  start completes cleanup instead of recreating that mapping. Descriptions
  remain in ``exposed_ports``.
* Snapshot restoration clears residual forwarding resources before changing
  disk and firmware and preserves the current desired configuration.
* Destruction verifies ownership, stops all listeners, removes only matching
  VM Factory guard tables, and removes the port file after other cleanup
  succeeds. Errors preserve the identity and recovery records.

:source:`vm_factory.ports.Ports.statuses` reports unpublished, inactive,
active or failed from observed state, with a diagnostic for activation or
cleanup failures. Re-run ``vmf start NAME`` after resolving the reported
failure. The systemd journal for the unit named in an activation error
contains bind/startup diagnostics. A pending removal is retried by
``vmf port remove`` or start. See :doc:`../usage` for CLI and Python
examples.

Tests
-----

* :source:`Mapping resolution <tests.test_ports.test_recipe_resolution_and_precedence>`
* :source:`Recipe persistence <tests.test_ports.test_creation_persists_recipe_before_installation>`
* :source:`Lifecycle <tests.test_ports.test_running_add_remove_restart_and_exposed_metadata>`
* :source:`Stale address <tests.test_ports.test_stale_ip_and_unverified_target_fail_closed>`
* :source:`Changed guard <tests.test_ports.test_changed_guard_is_failed_and_reconciled>`
* :source:`Shutdown timeout <tests.test_ports.test_shutdown_timeout_includes_port_cleanup>`
* :source:`Recovery <tests.test_ports.test_partial_activation_and_cleanup_recovery>`
* :source:`Concurrent conflicts <tests.test_ports.test_concurrent_conflict_reservations>`
* :source:`TCP/WebSocket relay <tests.test_ports.test_proxy_bidirectional_persistent_connection>`
