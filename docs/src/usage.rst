Usage
=====

Install the Arch Linux host prerequisites described in the README and install
the Python package with pip or pipx. Create a guest with:

.. code-block:: console

   $ vm_factory create development --memory-mb 8192 --vcpus 4 --disk-size-gb 50
   $ vm_factory ssh development -- uname -a
   $ vm_factory share attach development ~/dev/my-project
   $ vm_factory share status development
   $ vm_factory share detach development my-project
   $ vm_factory shutdown development
   $ vm_factory start development
   $ vm_factory destroy development

The root data directory is chosen from the explicit configuration, the
``VM_FACTORY_DATA_DIR`` environment variable or the local ``.data`` directory
when present. Otherwise it defaults to ``$XDG_DATA_HOME/vm-factory`` (or
``~/.local/share/vm-factory``). Each guest owns a separate directory and
persisted domain UUID. The README documents the full precedence rules,
customization, host setup, troubleshooting and manual verification.

Use the Python API for scripted workflows:

.. literalinclude:: ../../examples/example.py
   :language: python
