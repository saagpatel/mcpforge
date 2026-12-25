"""Writer: renders Jinja2 templates and writes the generated server to disk."""

import importlib.resources
import json
import os
import re
from pathlib import Path

from jinja2 import BaseLoader
from jinja2.sandbox import SandboxedEnvironment

from mcpforge.failure import effective_contracts, plan_declares_contracts
from mcpforge.models import ServerPlan

_JINJA_SYNTAX_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")


def resolve_output_dir(
    output_dir: Path, *, root: Path | None = None, allow_root: bool = True
) -> Path:
    """Resolve the actual destination and enforce a selected output boundary."""
    resolved = output_dir.resolve()
    if root is not None:
        # Callers capture the canonical boundary before generation. Do not follow
        # a replacement symlink and move that boundary during the final check.
        root = root.absolute()
        if not resolved.is_relative_to(root) or (not allow_root and resolved == root):
            raise ValueError(f"Output path {output_dir!s} is outside its project root {root!s}")
    return resolved


def resolve_default_output_dir(plan: ServerPlan, root: Path) -> Path:
    """Revalidate copied/mutated plans before deriving an untrusted default path."""
    slug = ServerPlan.validate_slug(plan.slug)
    if not slug:
        raise ValueError("Invalid server slug: the default output requires a project identifier")
    return resolve_output_dir(root / slug, root=root, allow_root=False)


def _validate_template_context(plan: ServerPlan) -> None:
    """Reject plan fields containing Jinja2 template syntax to prevent SSTI."""

    def walk(value: object, path: str) -> None:
        if isinstance(value, str):
            if _JINJA_SYNTAX_RE.search(value):
                raise ValueError(
                    f"Plan {path} contains Jinja2 template syntax — this is not allowed: {value!r}"
                )
            return
        if isinstance(value, list):
            for idx, item in enumerate(value):
                walk(item, f"{path}[{idx}]")
            return
        if isinstance(value, dict):
            for key, item in value.items():
                walk(str(key), f"{path}.key")
                walk(item, f"{path}.{key}")
            return
        if hasattr(value, "model_dump"):
            walk(value.model_dump(), path)

    walk(plan, "plan")


def _validate_rel_path(rel_path: str, output_dir: Path) -> Path:
    """Validate a relative path from LLM output stays within output_dir.

    Rejects null bytes, absolute paths, '..' components, and dotfiles/hidden dirs.
    Returns the resolved destination path.
    """
    if "\x00" in rel_path:
        raise ValueError(f"Unsafe path rejected (null byte): {rel_path!r}")
    if os.path.isabs(rel_path):
        raise ValueError(f"Unsafe path rejected (absolute): {rel_path!r}")
    parts = rel_path.replace("\\", "/").split("/")
    for part in parts:
        if part == "..":
            raise ValueError(f"Unsafe path rejected (directory traversal): {rel_path!r}")
        if part.startswith(".") and part not in (".", ""):
            raise ValueError(f"Unsafe path rejected (hidden file/directory): {rel_path!r}")
    return _confined_path(rel_path, output_dir)


def _confined_path(rel_path: str, output_dir: Path) -> Path:
    """Resolve a destination, links included, and require it to stay in output_dir."""
    resolved_output = output_dir.resolve()
    dest = (resolved_output / rel_path).resolve()
    if not dest.is_relative_to(resolved_output):
        raise ValueError(f"Unsafe path rejected (escapes output directory): {rel_path!r}")
    return dest


def _load_template(name: str) -> str:
    """Load a Jinja2 template from the mcpforge templates directory."""
    return (
        importlib.resources.files("mcpforge")
        .joinpath("templates", name)
        .read_text(encoding="utf-8")
    )


def _failure_artifacts(plan: ServerPlan) -> dict[str, str]:
    """Render effective per-tool contracts and the standalone Python runtime."""
    runtime_path = importlib.resources.files("mcpforge").joinpath("failure", "runtime_py.py")
    return {
        "failure_contracts.json": json.dumps(effective_contracts(plan), indent=2, sort_keys=True)
        + "\n",
        "failure_runtime.py": runtime_path.read_text(encoding="utf-8"),
    }


def _write_outputs(outputs: dict[str, str], output_dir: Path) -> Path:
    """Write rendered files after checking every destination.

    A forced run meets existing files, which may be links. Checking all of them
    first means a link that leaves output_dir stops the run before any change.
    """
    destinations = {
        _confined_path(rel_path, output_dir): text for rel_path, text in outputs.items()
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    for dest, text in destinations.items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return output_dir


def write_server(
    plan: ServerPlan,
    server_code: str,
    test_code: str,
    output_dir: Path,
    force: bool = False,
) -> Path:
    """Write a generated server to the output directory.

    Creates the directory if it doesn't exist. Raises FileExistsError if the
    directory already exists and is non-empty unless force=True.

    Returns:
        The resolved output directory path.
    """
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FileExistsError(
            f"{output_dir} already exists and is not empty. Use force=True to overwrite."
        )

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    outputs = {"server.py": server_code, "test_server.py": test_code}
    if plan_declares_contracts(plan):
        outputs.update(_failure_artifacts(plan))

    for tmpl_name, out_name in [
        ("pyproject.toml.j2", "pyproject.toml"),
        ("README.md.j2", "README.md"),
        ("config.json.j2", "config.json"),
        ("env.example.j2", ".env.example"),
        ("fastmcp.json.j2", "fastmcp.json"),
    ]:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    return _write_outputs(outputs, output_dir)


def write_server_multi(
    plan: ServerPlan,
    files: dict[str, str],
    test_code: str,
    output_dir: Path,
    force: bool = False,
) -> Path:
    """Write a multi-file generated server to the output directory.

    `files` maps relative paths (e.g. 'server.py', 'tools/crud.py') to content.
    `test_code` is written as test_server.py in the output directory root.
    """
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FileExistsError(
            f"{output_dir} already exists and is not empty. Use force=True to overwrite."
        )

    # Validate generated paths to prevent traversal. Normalized names also let the
    # files below replace a generated one that was spelled differently.
    outputs = {
        str(_validate_rel_path(rel_path, output_dir).relative_to(output_dir)): content
        for rel_path, content in files.items()
    }
    outputs["test_server.py"] = test_code
    if plan_declares_contracts(plan):
        outputs.update(_failure_artifacts(plan))

    # Render standard scaffolding templates
    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}
    for tmpl_name, out_name in [
        ("pyproject.toml.j2", "pyproject.toml"),
        ("README.md.j2", "README.md"),
        ("config.json.j2", "config.json"),
        ("env.example.j2", ".env.example"),
        ("fastmcp.json.j2", "fastmcp.json"),
    ]:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    return _write_outputs(outputs, output_dir)


def write_server_ts(
    plan: ServerPlan,
    server_code: str,
    test_code: str,
    output_dir: Path,
    force: bool = False,
) -> Path:
    """Write a generated TypeScript server to the output directory.

    Creates the directory if it doesn't exist. Raises FileExistsError if the
    directory already exists and is non-empty unless force=True.

    Returns:
        The resolved output directory path.
    """
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FileExistsError(
            f"{output_dir} already exists and is not empty. Use force=True to overwrite."
        )

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    outputs = {"src/server.ts": server_code, "src/server.test.ts": test_code}

    for tmpl_name, out_name in [
        ("ts/package.json.j2", "package.json"),
        ("ts/tsconfig.json.j2", "tsconfig.json"),
        ("ts/config.json.j2", "config.json"),
        ("ts/gitignore.j2", ".gitignore"),
        ("ts/env.example.j2", ".env.example"),
        ("ts/README.md.j2", "README.md"),
    ]:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    return _write_outputs(outputs, output_dir)
