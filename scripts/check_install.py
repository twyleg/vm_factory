"""Smoke-check the installed distribution from the CLI test environment."""

import subprocess
import sys
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from vm_factory import VirtualMachine, VirtualMachineConfig, __version__

assert __version__ == version("vm-factory")
assert VirtualMachineConfig("smoke").name == "smoke"
assert VirtualMachine
resources = files("vm_factory.resources")
for name in ("default_network.xml", "host_packages_list", "packages_list", "application_config_schema.json"):
    assert resources.joinpath(name).read_text()
assert files("vm_factory").joinpath("py.typed").is_file()
assert files("vm_factory.guest").joinpath("project.py").is_file()

with TemporaryDirectory() as data_dir:
    for command in (["vmf"], ["virtual_machine_factory"], [sys.executable, "-m", "vm_factory"]):
        assert subprocess.check_output([*command, "--version"], text=True).strip() == __version__
        assert subprocess.check_output([*command, "--help"], text=True).startswith("usage: vmf ")
        assert subprocess.check_output([*command, "list", "--data-dir", data_dir], text=True).strip() == "No managed VMs found."
        assert "--recipe" in subprocess.check_output([*command, "create", "--help"], text=True)

    recipe = Path(data_dir) / "recipe"
    recipe.mkdir()
    (recipe / "recipe.json").write_text('{"memory_mb": 4096}')
    vm = VirtualMachine(VirtualMachineConfig("smoke", data_dir=data_dir, recipe=recipe))
    assert vm.settings.memory_mb == 4096
