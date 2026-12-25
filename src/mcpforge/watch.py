"""`generate --watch`: save a trust card for the new server, without ever blocking generation.

The card comes from MCPAudit (`mcp-audit trust local:PATH`, 3.2.0 or newer), which copies the
project into a sealed container with no network and records what it touches. Every problem
here is reported as one clear line. Generation has already succeeded by the time this runs.
A clean card is evidence, not proof of safety.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from mcpforge.models import ServerPlan

MIN_MCP_AUDIT = (3, 2, 0)
MIN_TEXT = ".".join(map(str, MIN_MCP_AUDIT))
INSTALL_HINT = f"uv tool install 'mcp-audits>={MIN_TEXT}'"
CARD_JSON = "trust-card.json"
CARD_HTML = "trust-card.html"
NOT_PROOF = "A clean card is evidence, not proof of safety."
_KEYISH = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH)", re.IGNORECASE)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")

Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class WatchOutcome:
    status: Literal["card", "not_run", "no_card"]
    message: str
    files: list[Path] = field(default_factory=list)
    verdict: str | None = None
    mismatches: list[str] = field(default_factory=list)


def needs_real_keys(plan: ServerPlan) -> list[str]:
    """Names of settings or tools that point at real credentials. Such a server is not run."""
    names = {name for name in plan.env_vars if _KEYISH.search(name)}
    names |= {tool.auth_env_var for tool in plan.tools if tool.auth_env_var}
    return sorted(names)


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION.search(text)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def check_mcp_audit(
    which: Callable[[str], str | None] = shutil.which, run: Run = subprocess.run
) -> str:
    """The mcp-audit executable, or a ValueError whose text says what to do."""
    binary = which("mcp-audit")
    if binary is None:
        raise ValueError(
            f"--watch needs MCPAudit {MIN_TEXT} or newer, and mcp-audit was not found. "
            f"Install: {INSTALL_HINT}"
        )
    try:
        result = run([binary, "--version"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(
            f"--watch could not read the version of mcp-audit. Install: {INSTALL_HINT}"
        ) from None
    found = parse_version(result.stdout + result.stderr)
    if found is None or found < MIN_MCP_AUDIT:
        shown = ".".join(map(str, found)) if found else "an unknown version"
        raise ValueError(
            f"--watch needs MCPAudit {MIN_TEXT} or newer; found {shown}. Upgrade: {INSTALL_HINT}"
        )
    return binary


def container_running(binary: str = "docker", run: Run = subprocess.run) -> bool:
    try:
        result = run([binary, "info"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _summarize(card_text: str) -> tuple[str | None, list[str]]:
    import json

    try:
        card = json.loads(card_text)
        found = []
        for m in card.get("mismatches", []):
            tool = f"[{m['tool']}] " if m.get("tool") else ""
            found.append(f"{m.get('rule', '?')} {tool}{m.get('summary', '')}")
        return card.get("verdict"), found
    except (ValueError, AttributeError, TypeError):
        return None, []


def run_watch(
    project: Path,
    plan: ServerPlan,
    language: str = "python",
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Run = subprocess.run,
) -> WatchOutcome:
    """Make `trust-card.json` and `trust-card.html` beside the code, or say why not."""
    if language != "python":
        return WatchOutcome(
            "no_card", "No card was made: only Python projects are supported by --watch."
        )
    keys = needs_real_keys(plan)
    if keys:
        return WatchOutcome(
            "not_run",
            f"No card was made: the server needs real keys ({', '.join(keys)}), so it was not run.",
        )
    try:
        binary = check_mcp_audit(which, run)
    except ValueError as exc:
        return WatchOutcome("no_card", f"No card was made. {exc}")
    if not container_running(run=run):
        return WatchOutcome(
            "no_card",
            "No card was made: no container app is running. Start Docker Desktop, colima "
            f"or OrbStack, then run: mcp-audit trust local:{project}",
        )
    with tempfile.TemporaryDirectory(prefix="mcpforge-watch-") as scratch:
        try:
            result = run(
                [binary, "trust", f"local:{project}", "--out", scratch],
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return WatchOutcome(
                "no_card", f"No card was made: mcp-audit did not finish ({type(exc).__name__})."
            )
        card, page = Path(scratch) / "card.json", Path(scratch) / "card.html"
        if not card.is_file() or not page.is_file():
            tail = (result.stderr or result.stdout).strip().splitlines()[-2:]
            return WatchOutcome(
                "no_card", "No card was made: mcp-audit reported: " + " | ".join(tail)
            )
        text = card.read_text(encoding="utf-8")
        saved = [project / CARD_JSON, project / CARD_HTML]
        saved[0].write_text(text, encoding="utf-8")
        saved[1].write_text(page.read_text(encoding="utf-8"), encoding="utf-8")
    verdict, found = _summarize(text)
    return WatchOutcome(
        "card",
        f"Trust card saved: {saved[0].name} and {saved[1].name}. {NOT_PROOF}",
        files=saved,
        verdict=verdict,
        mismatches=found,
    )
