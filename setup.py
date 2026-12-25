# Copyright (C) 2024 twyleg
from pathlib import Path

from setuptools import find_packages, setup

import versioneer

setup(
    name="vm-factory",
    version=versioneer.get_version(),
    cmdclass=versioneer.get_cmdclass(),
    author="Torsten Wylegala",
    author_email="mail@twyleg.de",
    description="Create and manage disposable Xubuntu VMs with QEMU and libvirt",
    license="GPL-3.0-only",
    keywords="vm qemu kvm libvirt xubuntu",
    url="https://github.com/twyleg/vm_factory",
    packages=find_packages(),
    python_requires=">=3.11",
    long_description=(Path(__file__).parent / "README.md").read_text(encoding="utf-8"),
    long_description_content_type="text/markdown",
    include_package_data=True,
    package_data={"vm_factory": ["py.typed", "resources/*"]},
    install_requires=["simple-python-app==0.4.1", "PyYAML>=6.0.2,<7", "jsonschema~=4.20.0"],
    extras_require={"test": ["pytest>=8.3,<10"]},
    entry_points={"console_scripts": ["vm_factory = vm_factory.main:main"]},
)
