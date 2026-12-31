#!/usr/bin/env python3
"""Simple import-graph generator for docs/graph/ (stdlib only; no network).

It parses the Python files under backend/app with ``ast`` and writes:
  docs/graph/import_graph.md    - human-readable graph, edges, fan-in, missing
  docs/graph/import_graph.json  - the same data as JSON

Run from the repo root:
  python scripts/import_graph.py
"""

from __future__ import annotations

import ast
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
APP = BACKEND / "app"
OUT_DIR = ROOT / "docs" / "graph"


def module_name(path: Path) -> str:
    rel = path.relative_to(BACKEND).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def parse_module(path: Path) -> tuple[set[str], set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    name = module_name(path)
    is_package = path.name == "__init__.py"
    package = name if is_package else name.rsplit(".", 1)[0]
    internal: set[str] = set()
    external: set[str] = set()

    def add(module: str, level: int = 0) -> None:
        if level:
            base = package.split(".")
            up = level - 1
            base = base[: len(base) - up] if up else base
            target = ".".join(base + ([module] if module else []))
        else:
            target = module
        if not target:
            return
        top = target.split(".")[0]
        if top == "app":
            internal.add(target)
        else:
            external.add(top)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            add(node.module or "", node.level)
            if node.level and not node.module:
                # from . import x, y  -> x / y may be submodules
                for alias in node.names:
                    internal.add(f"{package}.{alias.name}")
    return internal, external


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in APP.rglob("*.py") if "__pycache__" not in p.parts)
    modules = {module_name(f): f for f in files}
    parsed: dict[str, dict] = {}
    for name, path in modules.items():
        internal, external = parse_module(path)
        parsed[name] = {
            "path": path.relative_to(ROOT).as_posix(),
            "is_package": path.name == "__init__.py",
            "internal_raw": sorted(internal),
            "external": sorted(external),
        }

    # Resolve internal targets to a module in the graph.
    edges: dict[str, list[str]] = {name: [] for name in modules}
    missing: list[dict[str, str]] = []
    for name, info in parsed.items():
        for target in info["internal_raw"]:
            resolved = None
            if target in modules:
                resolved = target
            elif target in parsed and any(f"{target}.{sub}" == target for sub in []):
                resolved = target
            else:
                submodules = [m for m in modules if m.startswith(target + ".")]
                if submodules:
                    resolved = target if target in modules else f"{target}.__init__"
            if resolved is None or resolved not in modules:
                # `from . import name` style: try package + alias
                missing.append({"module": name, "import": target})
                continue
            if resolved != name and resolved not in edges[name]:
                edges[name].append(resolved)
        edges[name].sort()

    # Drop noisy duplicate edges where a package __init__ re-exports a submodule:
    # keep real edges only for information; the table shows raw targets too.
    imported_by: dict[str, list[str]] = {name: [] for name in modules}
    for src, targets in edges.items():
        for tgt in targets:
            imported_by[tgt].append(src)
    for k in imported_by:
        imported_by[k].sort()

    data = {
        "tool": "scripts/import_graph.py (stdlib ast)",
        "generated": date.today().isoformat(),
        "scope": "backend/app/**/*.py",
        "modules": {
            name: {
                "path": parsed[name]["path"],
                "is_package": parsed[name]["is_package"],
                "imports": edges[name],
                "external": parsed[name]["external"],
                "imported_by": imported_by[name],
            }
            for name in sorted(modules)
        },
        "edges": [[src, tgt] for src in sorted(edges) for tgt in edges[src]],
        "missing": missing,
    }
    (OUT_DIR / "import_graph.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    lines: list[str] = []
    lines.append("# Python import graph (backend/app)")
    lines.append("")
    lines.append(f"Generated {data['generated']} by `scripts/import_graph.py` (stdlib `ast`, no network).")
    lines.append("")
    lines.append(f"- Modules: {len(modules)}")
    lines.append(f"- Internal import edges: {len(data['edges'])}")
    lines.append(f"- Unresolved imports: {len(missing)}")
    lines.append("")
    lines.append("## Graph (mermaid)")
    lines.append("")
    lines.append("```mermaid")
    lines.append("flowchart LR")
    ids = {}
    for i, name in enumerate(sorted(modules)):
        ids[name] = "m" + str(i)
        lines.append(f'  {ids[name]}["{name}"]')
    for src, tgt in data["edges"]:
        lines.append(f"  {ids[src]} --> {ids[tgt]}")
    lines.append("```")
    lines.append("")
    lines.append("## Modules, internal imports, imported by, external imports")
    lines.append("")
    lines.append("| Module | Path | Imports (internal) | Imported by | External top-level |")
    lines.append("|---|---|---|---|---|")
    for name in sorted(modules):
        info = data["modules"][name]
        imp = ", ".join(info["imports"]) or "-"
        by = ", ".join(info["imported_by"]) or "-"
        ext = ", ".join(info["external"]) or "-"
        lines.append(f"| `{name}` | `{info['path']}` | {imp} | {by} | {ext} |")
    lines.append("")
    lines.append("## Unresolved / optional imports")
    lines.append("")
    if missing:
        for item in missing:
            lines.append(f"- `{item['module']}` imports `{item['import']}` (not found under backend/app)")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Notes:")
    lines.append("- Edges are module-level imports found by AST; imports inside functions count too.")
    lines.append("- `try/except` optional imports (rasterio, shapely) appear in the external column.")
    lines.append("- `app.tools.*` are manual CLI tools, not imported by the API.")
    lines.append("")
    (OUT_DIR / "import_graph.md").write_text("\n".join(lines), encoding="utf-8")
    print(
        f"Wrote docs/graph/import_graph.md and .json ({len(modules)} modules, {len(data['edges'])} edges, {len(missing)} unresolved)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
