"""Validated IPv4 TCP port declarations and publishing configuration."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal


def validate_port(port: int) -> None:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"Port must be an integer between 1 and 65535: {port!r}")


def validate_protocol(protocol: str) -> None:
    if protocol != "tcp":
        raise ValueError("Only the tcp protocol is supported")


def validate_address(address: str) -> None:
    if not isinstance(address, str):
        raise ValueError("Host address must be an IPv4 address")
    try:
        ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid host IPv4 address: {address}") from exc


@dataclass(frozen=True)
class ExposedPort:
    port: int
    protocol: str = "tcp"
    description: str = ""

    def __post_init__(self) -> None:
        validate_port(self.port)
        validate_protocol(self.protocol)
        if not isinstance(self.description, str):
            raise ValueError("Port description must be a string")


@dataclass(frozen=True)
class PortMapping:
    host_address: str
    host_port: int
    guest_port: int
    protocol: str = "tcp"

    def __post_init__(self) -> None:
        validate_address(self.host_address)
        validate_port(self.host_port)
        validate_port(self.guest_port)
        validate_protocol(self.protocol)

    @classmethod
    def parse(cls, value: str) -> PortMapping:
        mapping, separator, protocol = value.partition("/")
        protocol = protocol if separator else "tcp"
        parts = mapping.split(":")
        if len(parts) == 2:
            parts.insert(0, "127.0.0.1")
        if len(parts) != 3 or not all(re.fullmatch(r"[0-9]+", port) for port in parts[1:]):
            raise ValueError(f"Invalid port mapping {value!r}; expected [HOST_IP:]HOST_PORT:GUEST_PORT[/tcp]")
        address, host, guest = parts
        return cls(address, int(host), int(guest), protocol)

    def __str__(self) -> str:
        return f"{self.host_address}:{self.host_port}:{self.guest_port}/{self.protocol}"

    def conflicts(self, other: PortMapping) -> bool:
        return self.host_port == other.host_port and (self.host_address == other.host_address or "0.0.0.0" in (self.host_address, other.host_address))


def exposed_ports(value: Any) -> tuple[ExposedPort, ...]:
    if not isinstance(value, list):
        raise ValueError("exposed_ports must be an array")
    result: list[ExposedPort] = []
    for entry in value:
        try:
            port = ExposedPort(**entry)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid exposed_ports entry: {exc}") from exc
        if any((port.port, port.protocol) == (existing.port, existing.protocol) for existing in result):
            raise ValueError(f"Duplicate exposed port {port.port}/{port.protocol}")
        result.append(port)
    return tuple(result)


def validate_mappings(mappings: Sequence[PortMapping]) -> tuple[PortMapping, ...]:
    if not isinstance(mappings, Sequence) or isinstance(mappings, (str, bytes)):
        raise ValueError("published_ports must be a sequence of PortMapping instances")
    result: list[PortMapping] = []
    for mapping in mappings:
        if not isinstance(mapping, PortMapping):
            raise ValueError("published_ports must contain PortMapping instances")
        if mapping in result:
            continue
        for existing in result:
            if mapping.conflicts(existing):
                raise ValueError(f"Conflicting port mappings: {mapping} and {existing}")
        result.append(mapping)
    return tuple(result)


@dataclass(frozen=True)
class PortConfiguration:
    exposed_ports: tuple[ExposedPort, ...] = ()
    published_ports: tuple[PortMapping, ...] = ()
    pending_removals: tuple[PortMapping, ...] = ()

    @classmethod
    def resolve(
        cls,
        exposed: tuple[ExposedPort, ...],
        explicit: Sequence[PortMapping],
        publish_exposed: bool,
        publish_address: str | None,
    ) -> PortConfiguration:
        if type(publish_exposed) is not bool:
            raise ValueError("publish_exposed must be a boolean")
        if publish_address is not None and not publish_exposed:
            raise ValueError("publish_address requires publish_exposed")
        if publish_exposed and not exposed:
            raise ValueError("publish_exposed requires a recipe with exposed ports")
        explicit = validate_mappings(explicit)
        generated: list[PortMapping] = []
        if publish_exposed:
            address = publish_address if publish_address is not None else "127.0.0.1"
            validate_address(address)
            overridden = {(mapping.guest_port, mapping.protocol) for mapping in explicit}
            generated = [PortMapping(address, port.port, port.port, port.protocol) for port in exposed if (port.port, port.protocol) not in overridden]
        return cls(exposed, validate_mappings([*generated, *explicit]))


@dataclass(frozen=True)
class PortStatus:
    guest_port: int
    protocol: str
    description: str
    state: Literal["unpublished", "inactive", "active", "failed"]
    host_address: str | None = None
    host_port: int | None = None
    guest_ip: str | None = None
    diagnostic: str = ""
