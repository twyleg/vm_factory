"""Sphinx embedding for interactive SVGs with revision-specific source links."""

from __future__ import annotations

from collections import Counter
from html import escape
from pathlib import Path
from xml.etree.ElementTree import ParseError

from docutils import nodes
from docutils.parsers.rst import Directive
from docutils.parsers.rst.states import Inliner
from sphinx.application import Sphinx
from sphinx.environment import BuildEnvironment
from sphinx.errors import SphinxError
from sphinx.util.nodes import split_explicit_title
from sphinx.util.osutil import relative_uri

from diagram_tools import EXPORTS, SOURCE_PREFIX, exported_links, revision, source_url, validate


class ActivityDiagram(Directive):
    required_arguments = 1
    final_argument_whitespace = False
    has_content = True

    def run(self) -> list[nodes.Node]:
        env = self.state.document.settings.env
        name = self.arguments[0]
        mappings = env.app._diagram_links
        if name not in mappings:
            raise self.error(f"Missing diagram: {name}")
        if not self.content:
            raise self.error("Provide a short textual summary of the diagram")
        summary = " ".join(self.content)
        result: list[nodes.Node] = []
        if env.app.builder.format == "html":
            path = relative_uri(env.app.builder.get_target_uri(env.docname), f"_static/diagrams/{name}.svg")
            result.append(
                nodes.raw(
                    "",
                    f'<div style="overflow-x:auto"><object class="activity-diagram" type="image/svg+xml" data="{escape(path)}" '
                    f'aria-label="{escape(summary)}" style="display:block;width:100%;min-width:640px;height:auto">'
                    f'<a href="{escape(path)}">Open diagram</a></object></div>'
                    f'<p><a href="{escape(path)}" target="_blank" rel="noopener">Open full-size diagram</a></p>',
                    format="html",
                )
            )
        result.append(nodes.paragraph(text=summary))
        links = nodes.paragraph(text="Source code: ")
        for index, (marker, url) in enumerate(mappings[name].items()):
            if index:
                links += nodes.Text(" · ")
            symbol = marker.removeprefix(SOURCE_PREFIX)
            label = ".".join(symbol.split(".")[2:])
            links += nodes.reference(text=label, refuri=url)
        result.append(links)
        return result


def source_role(
    name: str,
    rawtext: str,
    text: str,
    lineno: int,
    inliner: Inliner,
    options: dict | None = None,
    content: list[str] | None = None,
) -> tuple[list[nodes.Node], list[nodes.system_message]]:
    explicit, title, symbol = split_explicit_title(text)
    try:
        url = source_url(symbol, inliner.document.settings.env.app.config.diagram_revision)
    except ValueError as exc:
        error = inliner.reporter.error(str(exc), line=lineno)
        return [inliner.problematic(rawtext, rawtext, error)], [error]
    return [nodes.reference(rawtext, title if explicit else symbol, refuri=url)], []


def prepare(app: Sphinx) -> None:
    try:
        app._diagram_links = validate(app.config.diagram_revision)
    except (OSError, ValueError, ParseError) as exc:
        raise SphinxError(f"Diagram validation failed: {exc}") from exc


def reread(app: Sphinx, env: BuildEnvironment, added: set[str], changed: set[str], removed: set[str]) -> set[str]:
    # Source line ranges can change even when no diagram or RST file changed.
    return env.found_docs - removed - added - changed


def write_diagrams(app: Sphinx, exception: Exception | None) -> None:
    if exception is not None or app.builder.format != "html":
        return
    directory = Path(app.outdir) / "_static" / "diagrams"
    directory.mkdir(parents=True, exist_ok=True)
    for name, links in app._diagram_links.items():
        svg = (EXPORTS / f"{name}.svg").read_text(encoding="utf-8")
        for marker, url in links.items():
            svg = svg.replace(f'"{marker}"', f'"{escape(url, quote=True)}"')
            svg = svg.replace(f"'{marker}'", f"'{escape(url, quote=True)}'")
        destination = directory / f"{name}.svg"
        destination.write_text(svg, encoding="utf-8")
        expected = Counter()
        for marker, count in exported_links(EXPORTS / f"{name}.svg").items():
            expected[links[marker]] += count
        if exported_links(destination) != expected:
            raise SphinxError(f"{name}: resolved SVG links differ from expected source links")


def setup(app: Sphinx) -> dict[str, bool]:
    app.add_config_value("diagram_revision", revision(), "env")
    app.add_directive("activity-diagram", ActivityDiagram)
    app.add_role("source", source_role)
    app.connect("builder-inited", prepare)
    app.connect("env-get-outdated", reread)
    app.connect("build-finished", write_diagrams)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
