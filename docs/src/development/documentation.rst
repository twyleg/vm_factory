Maintaining developer documentation
===================================

The guide is written in reStructuredText in ``docs/src/development/``.
Keep it synchronized with the implementation and use Sphinx cross-references
to the :doc:`../api` for public API details. :ref:`creation` is the first
complete walkthrough and provides a pattern for new workflows.

Build and preview
-----------------

From the repository root, install the documentation extra into an activated
virtual environment (``pip install -e '.[docs]'``) or use the full
development extra. Run:

.. code-block:: console

   $ tox -e docs
   $ python -m http.server 8000 --directory docs/build/html

Open ``http://localhost:8000/`` in a browser. The generated HTML is in
``docs/build/html/index.html``. An alternative build in the current environment
is ``sphinx-build -W -b html docs/src docs/build/html``.
The build requires the Python sources and committed SVG exports; no
draw.io installation, VM, libvirt or GitHub credentials are required.

Create or edit a diagram
------------------------

1. Use draw.io Desktop or diagrams.net. Open a file in
   ``docs/diagrams/`` or create a new single-page diagram. Save as a native
   uncompressed ``.drawio`` XML file (disable compressed XML if offered).
   Preserve independent shapes, decision diamonds, edges, and editable labels.
2. Use the existing visual conventions. Host activities are blue, guest
   activities green, persistent state purple, decisions amber and error paths
   red. Use initial/final nodes and labeled decision branches where appropriate.
   Keep the layout compact and use a descriptive action plus the real Python
   symbol name in activity labels. Use explicitly broken lines for long labels
   so SVG text stays readable.
3. Assign the activity a link using draw.io's Edit Link action
   (right-click the shape). Enter a URL with the reserved prefix
   ``https://source.invalid/`` followed by the fully qualified Python symbol,
   for example ``https://source.invalid/vm_factory.provision.Provisioner.wait``.
   This is a stable reference convention, resolved during the Sphinx build.
4. Save the source and export with draw.io Desktop using the helper below.
   Review the diff for both the editable source and generated export.

Export and validation
---------------------

With draw.io Desktop on PATH, from the repository root run:

.. code-block:: console

   $ python docs/diagram_tools.py export create
   $ python docs/diagram_tools.py export
   $ python docs/diagram_tools.py check

The first command updates one diagram, the second regenerates every SVG.
If necessary, provide the executable or wrapper with ``--drawio``, for example
``--drawio "xvfb-run -a drawio"`` on Linux without a display.
The helper uses SVG export in light theme, links opening in a new window,
and a small border. Commit the matching SVG in ``docs/diagrams/exports/``
and updated ``manifest.json``. The manifest records SHA256 fingerprints
of the native source and generated SVG so stale or manually edited exports
fail validation. After deleting a diagram, remove its export and regenerate
the manifest with the helper.

To embed a diagram in a development page, use:

.. code-block:: rst

   .. activity-diagram:: create

      Short summary describing the workflow and important outcome.

The directive embeds an interactive SVG as an HTML object, provides a
full-size link, and generates fallback source links. Narrow screens can scroll
wide diagrams horizontally to preserve text size. In non-HTML builds
it provides the summary and links. Source links for surrounding explanations and tests can use the source role
with an optional explicit label.

.. code-block:: rst

   :source:`vm_factory.vm.VirtualMachine.create`
   :source:`Creation test <tests.test_cli.test_create_dispatch>`

Update the navigation in ``development/index.rst`` for new pages.

Source resolution
-----------------

``docs/diagram_tools.py`` uses Python syntax trees to find classes and
functions (including methods and decorators) in the source checkout,
without importing the target modules. It computes the inclusive line range
and constructs a GitHub blob URL. The Sphinx extension validates source
and export pairs, checks their hyperlinks and writes resolved SVGs into
the HTML output. The committed exports retain the stable references.
Never edit the generated SVGs manually.

The default revision is the checkout's Git HEAD. Set
``VM_FACTORY_DOCS_REVISION`` to a matching commit SHA or ref to override
it, particularly when building from an archive. Without Git metadata
or an override the links use the ``master`` branch; line numbers
still come from the local source and should be checked against that ref.
For uncommitted source edits, line ranges describe the working copy and
may differ from HEAD until the changes are committed and published.

No GitHub API calls are used. Missing sources, exports, stale fingerprints,
unresolved symbols and lost links fail the local documentation build.

Verification
------------

After changing a diagram, build with ``tox -e docs`` (warnings are errors).
Open the resulting page in a browser at desktop and narrow widths, inspect
decision branches and text, click activities and confirm new tabs point
to the intended implementation. Check the full-size view and fallback links.
Open the editable diagram in draw.io to check the layout and editability.
For a new diagram format or export option, make a temporary editor change,
re-export, verify links survive, then discard the temporary edit.
