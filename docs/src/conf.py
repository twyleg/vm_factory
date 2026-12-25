import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vm_factory import __version__

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
    "diagram_extension",
]

html_theme = "sphinx_rtd_theme"

master_doc = "index"
project = "vm_factory"
copyright = "2023, twyleg"
author = "Torsten Wylegala"
version = release = __version__
