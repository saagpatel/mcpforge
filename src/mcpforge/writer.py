"""Writer: renders Jinja2 templates and writes the generated server to disk."""

import importlib.resources
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from jinja2 import BaseLoader
from jinja2.sandbox import SandboxedEnvironment

from mcpforge.failure import check_tool_names, effective_contracts, plan_declares_contracts
from mcpforge.models import ServerPlan
from mcpforge.utils import refuse_linked_environment, refuse_links, refuse_links_above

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


def _write_failure_artifacts(plan: ServerPlan, output_dir: Path) -> None:
    """Write effective per-tool contracts and the standalone Python runtime."""
    contracts = effective_contracts(plan)
    (output_dir / "failure_contracts.json").write_text(
        json.dumps(contracts, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    runtime_path = importlib.resources.files("mcpforge").joinpath("failure", "runtime_py.py")
    (output_dir / "failure_runtime.py").write_text(
        runtime_path.read_text(encoding="utf-8"), encoding="utf-8"
    )


def check_output_dir(
    plan: ServerPlan,
    output_dir: Path,
    *,
    force: bool,
    language: str = "python",
    extra: Iterable[str] = (),
) -> None:
    """Refuse a folder that is not empty, a link in place of a file, or repeated tool names.

    Callers also use this before the model calls. Files that the model names (`extra`)
    are only known afterwards.
    """
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FileExistsError(
            f"{output_dir} already exists and is not empty. "
            "Choose another folder, or use --force on the command line to overwrite."
        )
    if language == "typescript":
        names = ["src/server.ts", "src/server.test.ts"]
        names += [name for _template, name in _TYPESCRIPT_TEMPLATES]
    else:
        check_tool_names(plan)
        names = ["server.py", "test_server.py", *(name for _template, name in _PYTHON_TEMPLATES)]
        names += ["uv.lock", "uv.toml"]  # used by the `uv sync` that follows
        refuse_links_above(output_dir)  # and that may read a workspace above
        refuse_linked_environment(output_dir)
        if plan_declares_contracts(plan):
            names += ["failure_contracts.json", "failure_runtime.py"]
    refuse_links(output_dir, [*names, *extra])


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
    check_output_dir(plan, output_dir, force=force)
    output_dir.mkdir(parents=True, exist_ok=True)

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    (output_dir / "server.py").write_text(server_code, encoding="utf-8")
    (output_dir / "test_server.py").write_text(test_code, encoding="utf-8")
    if plan_declares_contracts(plan):
        _write_failure_artifacts(plan, output_dir)

    for tmpl_name, out_name in _PYTHON_TEMPLATES:
        template_src = _load_template(tmpl_name)
        rendered = env.from_string(template_src).render(**context)
        (output_dir / out_name).write_text(rendered, encoding="utf-8")

    return output_dir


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
    _validate_template_context(plan)
    for rel_path in files:
        _validate_rel_path(rel_path, output_dir)
    check_output_dir(plan, output_dir, force=force, extra=files)
    output_dir.mkdir(parents=True, exist_ok=True)

    for rel_path, content in files.items():
        dest = _validate_rel_path(rel_path, output_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    # Write test file
    (output_dir / "test_server.py").write_text(test_code, encoding="utf-8")
    if plan_declares_contracts(plan):
        _write_failure_artifacts(plan, output_dir)

    # Render standard scaffolding templates
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}
    for tmpl_name, out_name in _PYTHON_TEMPLATES:
        template_src = _load_template(tmpl_name)
        rendered = env.from_string(template_src).render(**context)
        (output_dir / out_name).write_text(rendered, encoding="utf-8")

    return output_dir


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
    check_output_dir(plan, output_dir, force=force, language="typescript")
    output_dir.mkdir(parents=True, exist_ok=True)

    _validate_template_context(plan)
    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    src_dir = output_dir / "src"
    src_dir.mkdir(exist_ok=True)

    (src_dir / "server.ts").write_text(server_code, encoding="utf-8")
    (src_dir / "server.test.ts").write_text(test_code, encoding="utf-8")

    for tmpl_name, out_name in _TYPESCRIPT_TEMPLATES:
        template_src = _load_template(tmpl_name)
        rendered = env.from_string(template_src).render(**context)
        (output_dir / out_name).write_text(rendered, encoding="utf-8")

    return output_dir
