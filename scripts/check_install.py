"""Smoke-check the installed distribution from the CLI test environment."""

from importlib.metadata import version
from importlib.resources import files

from vm_factory import VirtualMachine, VirtualMachineConfig, __version__

assert __version__ == version("vm-factory")
assert VirtualMachineConfig("smoke").name == "smoke"
assert VirtualMachine
resources = files("vm_factory.resources")
for name in ("default_network.xml", "host_packages_list", "packages_list", "application_config_schema.json"):
    assert resources.joinpath(name).read_text()
assert files("vm_factory").joinpath("py.typed").is_file()
assert files("vm_factory.guest").joinpath("project.py").is_file()
