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
from mcpforge.project_files import (
    check_project_files,
    confined_path,
    name_key,
    write_project_files,
)

_JINJA_SYNTAX_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")
_PYTHON_TEMPLATES = (
    ("pyproject.toml.j2", "pyproject.toml"),
    ("README.md.j2", "README.md"),
    ("config.json.j2", "config.json"),
    ("env.example.j2", ".env.example"),
    ("fastmcp.json.j2", "fastmcp.json"),
)
_TYPESCRIPT_TEMPLATES = (
    ("ts/package.json.j2", "package.json"),
    ("ts/tsconfig.json.j2", "tsconfig.json"),
    ("ts/config.json.j2", "config.json"),
    ("ts/gitignore.j2", ".gitignore"),
    ("ts/env.example.j2", ".env.example"),
    ("ts/README.md.j2", "README.md"),
)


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
    return confined_path(rel_path, output_dir)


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


def _refuse_nonempty(output_dir: Path, force: bool) -> None:
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FileExistsError(
            f"{output_dir} already exists and is not empty. Use force=True to overwrite."
        )


def check_output_dir(
    plan: ServerPlan, output_dir: Path, *, language: str = "python", force: bool = False
) -> None:
    """Refuse before the model calls what the writers would refuse after them.

    This covers the files that every generated project has. Other files that the
    model names are checked when they are written.
    """
    output_dir = output_dir.resolve()
    _refuse_nonempty(output_dir, force)
    if language == "typescript":
        names = ["src/server.ts", "src/server.test.ts"]
        names += [name for _template, name in _TYPESCRIPT_TEMPLATES]
    else:
        names = ["server.py", "test_server.py", *(name for _template, name in _PYTHON_TEMPLATES)]
        if plan_declares_contracts(plan):
            names += _failure_artifacts(plan)
    check_project_files(names, output_dir)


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
    _refuse_nonempty(output_dir, force)

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    outputs = {"server.py": server_code, "test_server.py": test_code}
    if plan_declares_contracts(plan):
        outputs.update(_failure_artifacts(plan))

    for tmpl_name, out_name in _PYTHON_TEMPLATES:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    return write_project_files(outputs, output_dir)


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
    _refuse_nonempty(output_dir, force)

    # Validate generated paths to prevent traversal. Compare them by the name the model
    # gave, not by where a link leads, so that no file is dropped because of a link.
    generated = {}
    for rel_path, content in files.items():
        _validate_rel_path(rel_path, output_dir)
        generated[os.path.normpath(rel_path)] = content
    outputs = {"test_server.py": test_code}
    if plan_declares_contracts(plan):
        outputs.update(_failure_artifacts(plan))

    # Render standard scaffolding templates
    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}
    for tmpl_name, out_name in _PYTHON_TEMPLATES:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    # These files replace a generated one, also if its name is spelled differently.
    own = {name_key(name) for name in outputs}
    generated = {name: text for name, text in generated.items() if name_key(name) not in own}
    return write_project_files(generated | outputs, output_dir)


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
    _refuse_nonempty(output_dir, force)

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    outputs = {"src/server.ts": server_code, "src/server.test.ts": test_code}

    for tmpl_name, out_name in _TYPESCRIPT_TEMPLATES:
        template_src = _load_template(tmpl_name)
        outputs[out_name] = env.from_string(template_src).render(**context)

    return write_project_files(outputs, output_dir)
