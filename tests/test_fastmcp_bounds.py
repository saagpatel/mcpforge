"""Every FastMCP requirement the project writes or ships carries an upper limit."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = "fastmcp>=4.2.11,<5"
# A fastmcp requirement as written in pyproject.toml, fastmcp.json and templates.
REQUIREMENT = re.compile(r"""["']fastmcp\s*[<>=~!][^"']*["']""")
SKIP_PARTS = {"node_modules", ".venv", "dist", "__pycache__", ".git"}


def _scanned_files() -> list[Path]:
    roots = [ROOT / "pyproject.toml", ROOT / "src", ROOT / "examples", ROOT / "docs"]
    patterns = ("pyproject.toml", "fastmcp.json", "*.j2", "*.py", "*.md")
    found: list[Path] = []
    for root in roots:
        if root.is_file():
            found.append(root)
            continue
        for pattern in patterns:
            found.extend(
                path
                for path in root.rglob(pattern)
                if not SKIP_PARTS.intersection(path.relative_to(ROOT).parts)
            )
    return sorted(set(found))


def _requirements() -> list[tuple[Path, str]]:
    hits = []
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        hits.extend((path, match.group(0).strip("\"'")) for match in REQUIREMENT.finditer(text))
    return hits


def test_every_fastmcp_requirement_has_the_same_bounds() -> None:
    hits = _requirements()
    assert hits, "expected to find fastmcp requirements"
    bad = [f"{path.relative_to(ROOT)}: {req}" for path, req in hits if req != REQUIRED]
    assert not bad, f"expected {REQUIRED!r} everywhere, found: {bad}"


def test_package_templates_and_examples_are_covered() -> None:
    covered = {path.relative_to(ROOT).as_posix() for path, _ in _requirements()}
    assert "pyproject.toml" in covered
    assert "src/mcpforge/templates/pyproject.toml.j2" in covered
    assert "src/mcpforge/templates/fastmcp.json.j2" in covered
    assert "src/mcpforge/pagination/examples_gen.py" in covered


def _without_the_limit(manifests: list[Path]) -> list[str]:
    """The manifests whose own dependency list lacks the exact FastMCP requirement."""
    return [
        path.as_posix()
        for path in manifests
        if REQUIRED
        not in tomllib.loads(path.read_text(encoding="utf-8"))
        .get("project", {})
        .get("dependencies", [])
    ]


def test_every_python_example_declares_the_limit() -> None:
    manifests = [
        path
        for path in sorted((ROOT / "examples").rglob("pyproject.toml"))
        if not SKIP_PARTS.intersection(path.relative_to(ROOT).parts)
    ]
    assert manifests, "expected bundled Python examples"
    assert _without_the_limit(manifests) == []


def test_an_example_that_drops_the_dependency_is_found(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    for dependencies, missing in (
        ([REQUIRED], False),
        (["httpx", REQUIRED], False),
        ([], True),
        (["httpx"], True),
        (["fastmcp"], True),
        (["fastmcp>=4.2.11"], True),
        (["fastmcp>=3.4.10,<4"], True),
    ):
        text = f'[project]\nname = "x"\nversion = "0"\ndependencies = {dependencies!r}\n'
        manifest.write_text(text + "# fastmcp in a comment does not count\n", encoding="utf-8")
        assert bool(_without_the_limit([manifest])) is missing, dependencies


def test_every_template_that_names_fastmcp_as_a_dependency_has_the_limit() -> None:
    templates = ROOT / "src" / "mcpforge" / "templates"
    for template in templates.glob("*.j2"):
        text = template.read_text(encoding="utf-8")
        if re.search(r'"fastmcp\b[^"]*"', text):
            assert REQUIRED in text, template.name


def _fastmcp_json_dependencies(path: Path) -> list[str]:
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data.get("environment", {}).get("dependencies", []))


def test_every_example_fastmcp_json_lists_the_bounded_requirement() -> None:
    files = [
        path
        for path in (ROOT / "examples").rglob("fastmcp.json")
        if not SKIP_PARTS.intersection(path.relative_to(ROOT).parts)
    ]
    assert files, "expected bundled examples with a fastmcp.json"
    bad = [
        path.relative_to(ROOT).as_posix()
        for path in files
        if REQUIRED not in _fastmcp_json_dependencies(path)
    ]
    assert not bad, f"fastmcp.json without {REQUIRED!r} in environment.dependencies: {bad}"


def test_fastmcp_json_check_rejects_bare_and_missing_requirements(tmp_path: Path) -> None:
    bare = tmp_path / "bare.json"
    bare.write_text('{"environment": {"dependencies": ["fastmcp"]}}', encoding="utf-8")
    missing = tmp_path / "missing.json"
    missing.write_text('{"environment": {"dependencies": []}}', encoding="utf-8")
    assert REQUIRED not in _fastmcp_json_dependencies(bare)
    assert REQUIRED not in _fastmcp_json_dependencies(missing)
