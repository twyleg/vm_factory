"""Export native diagrams and resolve their stable source references."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
DIAGRAMS = ROOT / "docs" / "diagrams"
EXPORTS = DIAGRAMS / "exports"
MANIFEST = EXPORTS / "manifest.json"
SOURCE_PREFIX = "https://source.invalid/"
GITHUB = "https://github.com/twyleg/vm_factory/blob/"
SVG_ANCHOR = "{http://www.w3.org/2000/svg}a"
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"


def revision() -> str:
    """Use the source checkout's revision, or the documented branch fallback."""
    override = os.environ.get("VM_FACTORY_DOCS_REVISION")
    if override:
        return override
    try:
        top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
        if Path(top).resolve() == ROOT:
            return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    return "master"


def source_url(symbol: str, rev: str) -> str:
    """Resolve a module, class or function in the checkout without importing it."""
    parts = symbol.split(".")
    if parts[0] not in ("vm_factory", "tests") or not all(part.isidentifier() for part in parts):
        raise ValueError(f"Invalid source symbol: {symbol}")
    for end in range(len(parts), 0, -1):
        module = ROOT.joinpath(*parts[:end])
        candidates = (module.with_suffix(".py"), module / "__init__.py")
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if path is not None:
            break
    else:
        raise ValueError(f"No source module for {symbol}")

    source = path.read_text(encoding="utf-8")
    node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef = ast.parse(source, filename=str(path))
    start, finish = 1, max(1, len(source.splitlines()))
    for name in parts[end:]:
        # The last definition is the implementation when a function has overloads.
        definition = next(
            (child for child in reversed(node.body) if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == name),
            None,
        )
        if definition is None:
            raise ValueError(f"Unresolved source symbol: {symbol}")
        node = definition
        start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        assert node.end_lineno is not None
        finish = node.end_lineno
    return f"{GITHUB}{quote(rev, safe='')}/{path.relative_to(ROOT).as_posix()}#L{start}-L{finish}"


def source_links(path: Path) -> Counter[str]:
    """Read link attributes of editable draw.io shapes."""
    root = ET.parse(path).getroot()
    pages = root.findall("diagram")
    if len(pages) != 1 or pages[0].find("mxGraphModel") is None:
        raise ValueError(f"{path.name}: expected one uncompressed draw.io page")
    links = Counter(element.attrib["link"] for element in root.iter() if element.get("link"))
    if not links or any(not link.startswith(SOURCE_PREFIX) for link in links):
        raise ValueError(f"{path.name}: use {SOURCE_PREFIX}<qualified symbol> links")
    return links


def exported_links(path: Path) -> Counter[str]:
    """Check that the exporter preserved every linked activity and its target."""
    anchors = ET.parse(path).getroot().iter(SVG_ANCHOR)
    links: Counter[str] = Counter()
    for anchor in anchors:
        href = anchor.get(XLINK_HREF) or anchor.get("href")
        if not href or anchor.get("target") != "_blank":
            raise ValueError(f"{path.name}: expected source link opening in a new tab")
        links[href] += 1
    return links


def fingerprints(source: Path, export: Path) -> dict[str, str]:
    return {path.suffix: hashlib.sha256(path.read_bytes()).hexdigest() for path in (source, export)}


def checked_links(source: Path, export: Path, rev: str) -> dict[str, str]:
    links = source_links(source)
    if links != exported_links(export):
        raise ValueError(f"{source.name}: SVG links differ from editable diagram; re-export")
    return {link: source_url(link[len(SOURCE_PREFIX) :], rev) for link in links}


def validate(rev: str) -> dict[str, dict[str, str]]:
    """Check every source/export pair, then return the resolved link mappings."""
    sources = {path.stem: path for path in DIAGRAMS.glob("*.drawio")}
    exports = {path.stem: path for path in EXPORTS.glob("*.svg")}
    manifest = json.loads(MANIFEST.read_text())
    if not sources or sources.keys() != exports.keys() or sources.keys() != manifest.keys():
        raise ValueError("Diagram sources, SVG exports and manifest entries must have matching names")
    mappings = {}
    for name, source in sorted(sources.items()):
        export = exports[name]
        if fingerprints(source, export) != manifest[name]:
            raise ValueError(f"{name}: stale diagram export; run python docs/diagram_tools.py export {name}")
        mappings[name] = checked_links(source, export, rev)
    return mappings


def export_diagrams(names: list[str], command: str) -> None:
    sources = sorted(DIAGRAMS.glob("*.drawio"))
    available = {source.stem for source in sources}
    if set(names) - available:
        raise ValueError(f"Unknown diagrams: {', '.join(sorted(set(names) - available))}")
    EXPORTS.mkdir(exist_ok=True)
    manifest = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    rev = revision()
    for source in sources:
        name = source.stem
        if names and name not in names:
            continue
        destination = EXPORTS / f"{name}.svg"
        subprocess.run(
            [
                *shlex.split(command),
                "--export",
                "--format",
                "svg",
                "--svg-theme",
                "light",
                "--svg-links-target",
                "new-win",
                "--border",
                "12",
                "--output",
                str(destination),
                str(source),
            ],
            check=True,
        )
        checked_links(source, destination, rev)
        manifest[name] = fingerprints(source, destination)
    manifest = {name: entry for name, entry in manifest.items() if name in available}
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    export = subcommands.add_parser("export", help="Export all diagrams or the named diagrams using draw.io Desktop")
    export.add_argument("names", nargs="*")
    export.add_argument("--drawio", default="drawio", help="draw.io command, optionally including xvfb-run")
    subcommands.add_parser("check", help="Validate all source references and SVG exports")
    args = parser.parse_args()
    try:
        if args.action == "export":
            export_diagrams(args.names, args.drawio)
        else:
            mappings = validate(revision())
            print(f"Validated {len(mappings)} diagrams and {sum(map(len, mappings.values()))} source references")
    except (OSError, ValueError, ET.ParseError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
